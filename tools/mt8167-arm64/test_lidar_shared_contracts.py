#!/usr/bin/env python3
"""Lidar identity contracts for the shared MT8163 userspace.

The shared loaders carry no product rows: they read release_slug, soc and
hardware from the image's own /etc/libreecho/target.  These cases prove the
MT8167 builder renders that file and that every shared consumer follows it.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SHARED = HERE.parent / 'mt8163-arm32'
sys.path.insert(0, str(HERE))
sys.path.append(str(SHARED))
sys.path.append(str(SHARED / 'ota'))

import libreecho_platform_targets as targets  # noqa: E402
import build_recovery_image as builder  # noqa: E402
import verify_recovery_image as verifier  # noqa: E402
import test_ota_v3_manifest as grammar  # noqa: E402
import test_ota_v3_integration as integration  # noqa: E402

BUSYBOX = '/bin/busybox' if Path('/bin/busybox').is_file() else shutil.which('busybox')
PARSERS = (
    ('initramfs/libreecho-init', 'load_image_target'),
    ('initramfs/libreecho-update', 'load_image_target'),
    ('initramfs/libreecho-target-manifest', 'load_image_target'),
    ('initramfs/libreecho-update-fetch', 'load_fetch_target'),
    ('initramfs/libreecho-ping', 'hardware'),
)


def function(source: str, name: str) -> str:
    start = source.index(name + '()')
    end = source.index('\n}', start) + 2
    return source[start:end] + '\n'


def identity_file() -> bytes:
    return targets.identity_bytes('lidar')


@unittest.skipUnless(BUSYBOX, 'busybox is required')
class LidarManifestTests(grammar.SignedFixture):
    def lidar_target(self) -> None:
        (self.root / 'target').write_bytes(identity_file())

    def test_accepts_lidar_identity_with_mt8167_soc(self):
        self.lidar_target()
        result = self.check(grammar.manifest(board='lidar', soc='mt8167', slug='lidar'))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lidar_refuses_the_mt8163_soc(self):
        self.lidar_target()
        for soc in ('mt8163', 'wrong'):
            with self.subTest(soc=soc):
                result = self.check(grammar.manifest(board='lidar', soc=soc, slug='lidar'))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('manifest-soc', result.stderr)


@unittest.skipUnless(BUSYBOX, 'busybox is required')
class LidarParserTests(unittest.TestCase):
    def test_identity_bytes_map_in_every_shared_parser(self):
        identity = identity_file()
        self.assertEqual(identity,
                         b'target_id=lidar\nrelease_slug=lidar\nhw_profile=lidar@1\n'
                         b'soc=mt8167\nhardware=lidar\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'target'
            target.write_bytes(identity)
            for name, function_name in PARSERS:
                source = (SHARED / name).read_text()
                body = function(source, function_name)
                body = body.replace('/etc/libreecho/target', shlex.quote(str(target)))
                if function_name == 'hardware':
                    invoke = 'hw=$(hardware) || exit 3\nprintf \'%s\\n\' "$hw"'
                    expected = 'lidar'
                elif function_name == 'load_fetch_target':
                    invoke = ('TARGET_SLUG=\nload_fetch_target || exit 3\n'
                              'printf \'%s\\n\' "$TARGET_SLUG"')
                    expected = 'lidar'
                else:
                    invoke = ('TARGET_ID=; TARGET_SLUG=\n'
                              'load_image_target || exit 3\n'
                              'printf \'%s %s\\n\' "$TARGET_ID" "$TARGET_SLUG"')
                    expected = 'lidar lidar'
                script = root / 'parser.sh'
                script.write_text(
                    'BB=' + shlex.quote(BUSYBOX) + '\n'
                    'TARGET_FILE=' + shlex.quote(str(target)) + '\n'
                    'die() { echo "$*" >&2; exit 1; }\nlog() { :; }\n'
                    'value_of() { $BB sed -n "s/^$1=//p" "$2" 2>/dev/null | $BB head -n 1; }\n'
                    + body + '\n' + invoke + '\n')
                result = subprocess.run([BUSYBOX, 'sh', str(script)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0,
                                 f'{name}:{function_name}: {result.stderr}')
                self.assertEqual(result.stdout.strip(), expected,
                                 f'{name}:{function_name}')

    def test_target_id_alone_does_not_select_a_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'target'
            target.write_text('target_id=not_a_board\n')
            source = (SHARED / 'initramfs/libreecho-init').read_text()
            body = function(source, 'load_image_target')
            body = body.replace('/etc/libreecho/target', shlex.quote(str(target)))
            script = root / 'parser.sh'
            script.write_text('BB=' + shlex.quote(BUSYBOX) + '\nlog() { :; }\n'
                              + body + '\nTARGET_ID=; TARGET_SLUG=\nload_image_target\n')
            result = subprocess.run([BUSYBOX, 'sh', str(script)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)


class SharedHookTests(unittest.TestCase):
    def test_builder_and_verifier_agree_on_the_hook_set(self):
        self.assertEqual(set(builder.LIDAR_HOOK_NAMES),
                         set(verifier.PRODUCT_HOOKS))
        # The Wi-Fi service owns its repair hook; the shared init calls the
        # rest, and the verifier checks that split in the staged bytes.
        self.assertEqual(set(verifier.SHARED_INIT_HOOKS),
                         set(builder.LIDAR_HOOK_NAMES) - {'wifi-profile-repair'})

    def test_shared_init_calls_every_product_hook(self):
        init = (SHARED / 'initramfs/libreecho-init').read_text()
        for hook in ('wireless-activate', 'wireless-post-activate', 'radio-health',
                     'radio-devnodes', 'radio-service',
                     'vendor-import-ready'):
            self.assertIn(f'le_hook {hook}', init)
        # The product gate must come from the shipped hook, not a target-id
        # branch in the shared loader.
        self.assertNotIn('"${TARGET_ID:-}" = lidar', init)

    def test_shared_wifi_calls_the_profile_repair_hook(self):
        wifi = (SHARED / 'initramfs/libreecho-wifi').read_text()
        self.assertIn('le_hook wifi-profile-repair', wifi)
        self.assertNotIn('lidar', wifi)


class LidarBootctlLayoutTests(unittest.TestCase):
    """The MT8167 partition set only compiles into the Lidar product build."""

    @classmethod
    def setUpClass(cls):
        cls.cc = shutil.which('cc')
        if cls.cc is None:
            raise unittest.SkipTest('cc is not available')

    def preprocess(self, *arguments):
        result = subprocess.run(
            [self.cc, '-E', '-P', *arguments,
             str(SHARED / 'ota/libreecho_bootctl.c')],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_lidar_layout_requires_the_product_define(self):
        lidar = self.preprocess('-DLIBREECHO_TARGET_LIDAR')
        self.assertIn('partitions_lidar[]', lidar)
        self.assertIn('boot_layout = "lidar"', lidar)
        self.assertIn('"misc", 1024', lidar)
        self.assertIn('"swdl", 65536', lidar)
        # The Lidar table carries userdata at the shared floor; the live size
        # from the target descriptor must sit inside the shared accepted range.
        live = next(size for _, name, size in targets.PARTITIONS if name == 'userdata')
        self.assertIn('"userdata", 2137088', lidar)
        self.assertTrue(2137088 <= live <= 33554432)
        shared = self.preprocess()
        self.assertNotIn('partitions_lidar[]', shared)
        self.assertNotIn('boot_layout = "lidar"', shared)


@unittest.skipUnless(Path('/bin/busybox').is_file(), '/bin/busybox is required')
class LidarV3AcceptanceTests(unittest.TestCase):
    BOOT = b'ANDROID!' + b'\x00' * (16777216 - 8)

    def check(self, raw, consumer):
        fixture = integration.UpdaterTests()
        fixture.setUp()
        try:
            (fixture.root / 'target').write_bytes(identity_file())
            if consumer == 'libreecho-update':
                return fixture.inspect(raw)
            p, sig = fixture.signed(raw)
            return subprocess.run(
                [BUSYBOX, 'sh', str(SHARED / 'initramfs/libreecho-feature-transaction'),
                 'preflight', str(p), str(sig)],
                env=fixture.env, capture_output=True, text=True)
        finally:
            fixture.doCleanups()

    def manifest(self, soc='mt8167'):
        return grammar.manifest(board='lidar', soc=soc, slug='lidar').replace(
            'boot_sha256=' + 'a' * 64,
            'boot_sha256=' + hashlib.sha256(self.BOOT).hexdigest())

    def test_lidar_v3_acceptance_requires_mt8167(self):
        for consumer in ('libreecho-update', 'libreecho-feature-transaction'):
            result = self.check(self.manifest(), consumer)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.check(self.manifest(soc='mt8163'), consumer)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('manifest-soc', result.stderr)


class LidarBootctlStoreModeTests(unittest.TestCase):
    """The compiled product bootctl maps the MT8167 stores and fails closed."""

    @classmethod
    def setUpClass(cls):
        cls.cc = shutil.which('cc')
        if cls.cc is None:
            raise unittest.SkipTest('cc is not available')
        cls.work = tempfile.TemporaryDirectory()
        cls.binary = Path(cls.work.name) / 'bootctl-partnames'
        result = subprocess.run(
            [cls.cc, '-Wall', '-Wextra', '-Werror', '-DLIBREECHO_TARGET_LIDAR',
             '-o', str(cls.binary), str(SHARED / 'ota/test_bootctl_partnames.c')],
            capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    @staticmethod
    def call(command):
        return subprocess.run(command, capture_output=True, text=True)

    def layout_call(self, records):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, (name, size) in records.items():
                directory = root / f'mmcblk0p{index}'
                directory.mkdir()
                (directory / 'size').write_text(str(size) + '\n')
                (directory / 'uevent').write_text('DEVTYPE=partition\nPARTNAME=' + name + '\n')
            return self.call([str(self.binary), str(root), 'status'])

    def layout_status(self, records):
        result = self.layout_call(records)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split('=', 1) for line in result.stdout.splitlines())

    def lidar_records(self):
        return {8: ('misc', 1024), 9: ('persist', 32768),
                10: ('boot_a', 32768), 11: ('boot_b', 32768),
                12: ('swdl', 65536), 16: ('userdata', 9647071)}

    def test_lidar_layout_is_slotted_and_has_no_wrappers(self):
        status = self.layout_status(self.lidar_records())
        self.assertEqual(status['boot_layout'], 'lidar')
        self.assertEqual(status['boot_store_mode'], 'slotted')
        self.assertEqual(status['slot_a_image'], '/dev/mmcblk0p10')
        self.assertEqual(status['slot_b_image'], '/dev/mmcblk0p11')
        self.assertNotIn('backup_image', status)
        self.assertEqual(status['wrapper_a'], '-')
        self.assertEqual(status['wrapper_b'], '-')

    def test_lidar_userdata_accepts_the_installer_range(self):
        # The reviewed units are 9647071 sectors and 9974751 sectors (4 MiB
        # boot areas); the installer also accepts every size between its
        # USERDATA_MIN_BYTES and USERDATA_MAX_BYTES bounds.
        for sectors in (9647071, 9974751, 2137088, 33554432):
            with self.subTest(sectors=sectors):
                records = self.lidar_records()
                records[16] = ('userdata', sectors)
                self.assertEqual(self.layout_status(records)['boot_layout'], 'lidar')
        for sectors in (2137087, 33554433):
            with self.subTest(sectors=sectors):
                records = self.lidar_records()
                records[16] = ('userdata', sectors)
                result = self.layout_call(records)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotIn('boot_layout=lidar', result.stdout)

    def test_lidar_near_miss_geometry_is_rejected(self):
        # misc is the MT8163 size, and p12 is absent or short: neither the
        # MT8163 sets nor the Lidar set may match, so the probe fails closed.
        for field, value in (('misc', 1023), ('swdl', 65535), ('swdl', 32768)):
            with self.subTest(field=field, value=value):
                records = self.lidar_records()
                for index, (name, _) in list(records.items()):
                    if name == field:
                        records[index] = (name, value)
                        break
                else:
                    self.fail(f'no {field} record')
                result = self.layout_call(records)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotIn('boot_layout=lidar', result.stdout)

    def test_lidar_missing_swdl_partition_is_rejected(self):
        records = self.lidar_records()
        del records[12]
        self.assertNotEqual(self.layout_call(records).returncode, 0)


@unittest.skipUnless(BUSYBOX, 'busybox is required')
class LidarInstallTests(integration.UpdaterFixture):
    def test_lidar_install_and_confirm_use_slotted_stores(self):
        """The Lidar identity installs to boot_b and confirms the same slot."""
        (self.root / 'target').write_text(
            'target_id=lidar\nrelease_slug=lidar\nhw_profile=lidar@1\n'
            'soc=mt8167\nhardware=lidar\n')
        self.text = grammar.manifest(board='lidar', soc='mt8167', slug='lidar').replace(
            'boot_sha256=' + 'a' * 64, 'boot_sha256=' + hashlib.sha256(self.boot).hexdigest())
        p, sig = self.signed(self.text)
        directory = self.data / 'libreecho/generations/test-target'
        directory.mkdir(parents=True)
        (directory.parent / 'test-target.pin').write_text('test-target\n')
        (directory / 'target.manifest').write_bytes(p.read_bytes())
        (directory / 'target.manifest.sig').write_bytes(sig.read_bytes())
        (directory / 'COMPLETE').write_text(hashlib.sha256(p.read_bytes()).hexdigest() + '\n')
        for f in grammar.FEATURES:
            feature = directory / 'features' / f
            feature.mkdir(parents=True)
            (feature / 'payload.squashfs').write_bytes(('payload:' + f).encode())
            (feature / 'manifest.json').write_bytes(('manifest:' + f).encode())
        (self.control_file('current')).write_text('prior\n')
        (self.root / 'boot.img').write_bytes(self.boot)
        package = self.root / 'package.tar'
        with tarfile.open(package, 'w') as tar:
            for path, name in ((p, 'manifest'), (sig, 'manifest.sig'), (self.root / 'boot.img', 'boot.img')):
                tar.add(path, arcname=name)
        boot_b = self.root / 'mmcblk0p11'
        boot_b.write_bytes(b'old')
        bootctl = self.root / 'bootctl'
        bootctl.write_text('#!/bin/sh\ncase "$1" in status) echo selected_slot=a; echo inactive_slot=b; '
                           'echo slot_a_success=1;; activate) echo "$2" > "$ACTIVATED";; esac\n')
        bootctl.chmod(0o755)
        script = self.script('install_package "$1"')
        text = script.read_text().replace('BOOTCTL=/usr/local/sbin/libreecho-bootctl', 'BOOTCTL=' + str(bootctl))
        text = text.replace('install_package "$1"',
                            'target_device_for_slot() { target_device="' + str(boot_b) + '"; }\ninstall_package "$1"')
        script.write_text(text)
        env = dict(self.env, GENERATION_TOOL=str(SHARED / 'initramfs/libreecho-generation'),
                   GENERATIONS=str(directory.parent), ROOT=str(self.update),
                   ACTIVATED=str(self.root / 'activated'))
        result = subprocess.run(['/bin/busybox', 'sh', str(script), str(package)], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(boot_b.read_bytes(), self.boot)
        self.assertIn('slot=b\n', self.control_file('pending').read_text())
        self.assertEqual((self.root / 'activated').read_text(), 'b\n')

        calls = self.root / 'calls'
        helper = self.root / 'transaction'
        helper.write_text('#!/bin/sh\necho "transaction:$1" >> "$CALLS"\n')
        helper.chmod(0o755)
        confirm_bootctl = self.root / 'confirm-bootctl'
        confirm_bootctl.write_text('#!/bin/sh\necho "bootctl:$1:$2" >> "$CALLS"\n')
        confirm_bootctl.chmod(0o755)
        confirm = self.script('target_device_for_slot() { :; }\nconfirm_pending')
        confirm.write_text(confirm.read_text().replace(
            'FEATURE_TRANSACTION=/usr/local/sbin/libreecho-feature-transaction', 'FEATURE_TRANSACTION=' + str(helper)
        ).replace('BOOTCTL=/usr/local/sbin/libreecho-bootctl', 'BOOTCTL=' + str(confirm_bootctl)))
        result = subprocess.run(['/bin/busybox', 'sh', str(confirm)],
                                env=dict(self.env, CALLS=str(calls)),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('UPDATE_CONFIRMED slot=b', result.stdout)
        self.assertEqual(calls.read_text().splitlines(),
                         ['transaction:verify-running', 'bootctl:confirm:b', 'transaction:commit'])


IMPORTER = SHARED / 'initramfs/product/libreecho-vendor-import'
VENDOR_ASSETS = HERE / 'initramfs/vendor-assets'
PRODUCT_SPEC = VENDOR_ASSETS / 'lidar-mt7668-stock-v1.tsv'
PRODUCT_BUNDLE = 'lidar-mt7668-stock-v1'
PER_UNIT_FIXTURE_SIZES = {
    'EEPROM_MT7668.bin': 1024,
    'TxPwrLimit_MT76x8.dat': 64,
    'wifi.cfg': 32,
}


def shipped_vendor_rows() -> list[tuple[str, str, str, str]]:
    rows = []
    for line in PRODUCT_SPEC.read_text().splitlines():
        digest, size, source, name = line.split('|')
        rows.append((digest, size, source, name))
    return rows


def sized_fixture(size: int, seed: bytes) -> bytes:
    return (seed * (size // len(seed) + 1))[:size]


def per_unit_size_ok(cell: str) -> bool:
    if '-' in cell:
        low, high = cell.split('-', 1)
        return (low.isdigit() and high.isdigit()
                and int(low) >= 1 and int(low) <= int(high))
    return cell.isdigit() and int(cell) >= 1


def product_fixture(root: Path) -> tuple[Path, Path, dict[str, bytes]]:
    """A product spec and import profile with synthetic payload bytes.

    The shipped digest rows are replaced by the digests of the synthetic
    payloads; per-unit size cells are copied verbatim so the size contract is
    still the shipped one.
    """
    layout = root / 'system/vendor/firmware'
    layout.mkdir(parents=True)
    payloads: dict[str, bytes] = {}
    rows = []
    for digest, size, source, name in shipped_vendor_rows():
        if digest == 'per-unit':
            payload = sized_fixture(PER_UNIT_FIXTURE_SIZES[name],
                                    f'per-unit-{name}\n'.encode())
            rows.append(f'per-unit|{size}|{source}|{name}\n')
        else:
            payload = sized_fixture(int(size), f'pinned-{name}\n'.encode())
            rows.append(f'{hashlib.sha256(payload).hexdigest()}|'
                        f'{len(payload)}|{source}|{name}\n')
        payloads[name] = payload
    spec_dir = root / 'specs'
    spec_dir.mkdir()
    (spec_dir / (PRODUCT_BUNDLE + '.tsv')).write_text(''.join(rows))
    (spec_dir / 'import-profile').write_bytes(builder.IMPORT_PROFILE_BYTES)
    return layout, spec_dir, payloads


def run_product_importer(
    root: Path,
    source: Path,
    spec_dir: Path,
    *,
    force: bool = False,
    firmware_seed: dict[str, bytes] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    data = root / 'data'
    config = data / 'libreecho/config'
    firmware = root / 'runtime-firmware'
    config.mkdir(parents=True, exist_ok=True)
    firmware.mkdir(parents=True, exist_ok=True)
    for name, payload in (firmware_seed or {}).items():
        (firmware / name).write_bytes(payload)
    if force:
        marker = config / 'vendor-import-force-next-boot'
        marker.write_text('force-unverified-owner-local-import-v1\n')
        marker.chmod(0o600)
    environment = {
        **os.environ,
        'LIBREECHO_VENDOR_TEST_MODE': '1',
        'DATA_ROOT': str(data),
        'LIBREECHO_VENDOR_SOURCE_ROOT': str(source),
        'LIBREECHO_VENDOR_FIRMWARE_ROOT': str(firmware),
        'LIBREECHO_VENDOR_SPEC_DIR': str(spec_dir),
        'LIBREECHO_VENDOR_STAGE_PARENT': str(root / 'vendor-stage'),
        'LIBREECHO_VENDOR_STATUS_PATH':
            str(root / 'run/libreecho/vendor-import.status'),
    }
    result = subprocess.run(
        ['/bin/sh', str(IMPORTER)],
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=15,
    )
    return (result, config / 'vendor-assets.tsv',
            Path(environment['LIBREECHO_VENDOR_STATUS_PATH']))


class ProductVendorImportTests(unittest.TestCase):
    def test_pinned_product_set_imports_runtime_files_and_keeps_the_patch(self):
        patch = b'image-owned-mt7668-patch\n'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout, spec_dir, payloads = product_fixture(root)
            for name, payload in payloads.items():
                (layout / name).write_bytes(payload)
            result, enrolled, status = run_product_importer(
                root, root, spec_dir,
                firmware_seed={'mt7668_patch_e2_hdr.bin': patch})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                'VENDOR_IMPORT_PRODUCT_INSTALLED '
                'verification=lidar-hash-pinned-ram-per-unit-calibration '
                'source_layout=system/vendor/firmware\n', result.stdout)
            self.assertEqual(status.read_text(),
                             'state=imported\n'
                             'verification=lidar-hash-pinned-ram-per-unit-calibration\n'
                             'source_partition=system_a\n'
                             'source_layout=system/vendor/firmware\n'
                             'force_requested=0\nerror=none\n')
            self.assertFalse(enrolled.exists())
            runtime = root / 'runtime-firmware'
            for name, payload in payloads.items():
                target = runtime / name
                self.assertEqual(target.read_bytes(), payload)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual((runtime / 'mt7668_patch_e2_hdr.bin').read_bytes(),
                             patch)
            self.assertFalse((runtime / 'WIFI_RAM_CODE').exists())

    def test_a_failed_import_leaves_a_record_that_success_clears(self):
        # The rollback reboot wipes the tmpfs status, so only this userdata
        # record explains why the radio was never brought up.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout, spec_dir, payloads = product_fixture(root)
            record = root / 'data/libreecho/update/vendor-import-failure'
            record.parent.mkdir(parents=True)
            failed, _, _ = run_product_importer(root, root, spec_dir)
            self.assertNotEqual(failed.returncode, 0)
            fields = dict(line.split('=', 1)
                          for line in record.read_text().splitlines())
            self.assertEqual(fields['exit_code'], str(failed.returncode))
            self.assertEqual(fields['state'], 'failed')
            self.assertNotEqual(fields['error'], 'none')
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            for name, payload in payloads.items():
                (layout / name).write_bytes(payload)
            passed, _, _ = run_product_importer(root, root, spec_dir)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertFalse(record.exists())

    def test_per_unit_calibration_is_replaced_on_every_boot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout, spec_dir, payloads = product_fixture(root)
            for name, payload in payloads.items():
                (layout / name).write_bytes(payload)
            first, _, _ = run_product_importer(
                root, root, spec_dir)
            self.assertEqual(first.returncode, 0, first.stderr)
            (layout / 'EEPROM_MT7668.bin').write_bytes(bytes([0x5a]) * 1024)
            shutil.rmtree(root / 'runtime-firmware')
            shutil.rmtree(root / 'run')
            second, _, _ = run_product_importer(
                root, root, spec_dir)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(
                (root / 'runtime-firmware/EEPROM_MT7668.bin').read_bytes(),
                bytes([0x5a]) * 1024)

    def test_force_marker_is_refused_for_a_per_unit_spec(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout, spec_dir, payloads = product_fixture(root)
            for name, payload in payloads.items():
                (layout / name).write_bytes(payload)
            result, enrolled, status = run_product_importer(
                root, root, spec_dir, force=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('VENDOR_IMPORT_FORCE_PER_UNIT_UNSUPPORTED',
                          result.stderr)
            self.assertNotIn('VENDOR_IMPORT_PRODUCT_INSTALLED', result.stdout)
            self.assertEqual(status.read_text(),
                             'state=failed\nverification=none\n'
                             'source_partition=system_a\nsource_layout=none\n'
                             'force_requested=0\n'
                             'error=VENDOR_IMPORT_FORCE_PER_UNIT_UNSUPPORTED\n')
            self.assertFalse(enrolled.exists())
            self.assertEqual(list((root / 'runtime-firmware').iterdir()), [])

    def test_unpinned_product_set_is_a_hard_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout, spec_dir, payloads = product_fixture(root)
            for name, payload in payloads.items():
                (layout / name).write_bytes(payload)
            (layout / 'WIFI_RAM_CODE_MT7668.bin').write_bytes(
                b'not-the-pinned-ram-code')
            result, enrolled, status = run_product_importer(
                root, root, spec_dir)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('VENDOR_IMPORT_PRODUCT_SET_INVALID', result.stderr)
            self.assertNotIn('VENDOR_IMPORT_PRODUCT_INSTALLED', result.stdout)
            self.assertIn('error=VENDOR_IMPORT_PRODUCT_SET_INVALID\n',
                          status.read_text())
            self.assertFalse(enrolled.exists())

    def test_shipped_spec_is_selected_by_the_shipped_profile(self):
        profile = dict(
            line.split('=', 1)
            for line in builder.IMPORT_PROFILE_BYTES.decode().splitlines())
        self.assertEqual(profile['mode'], 'product-per-unit-v1')
        self.assertEqual(profile['bundle_id'], PRODUCT_BUNDLE)
        self.assertEqual(profile['status_state'], 'imported')
        self.assertEqual(PRODUCT_SPEC.name, profile['bundle_id'] + '.tsv')
        rows = shipped_vendor_rows()
        self.assertEqual(
            {name for _digest, _size, _source, name in rows},
            set(PER_UNIT_FIXTURE_SIZES) | {
                'WIFI_RAM_CODE_MT7668.bin',
                'WIFI_RAM_CODE2_SDIO_MT7668.bin',
            })
        for digest, size, source, name in rows:
            self.assertEqual(source.rsplit('/', 1)[-1], name)
            if digest == 'per-unit':
                self.assertTrue(per_unit_size_ok(size), (name, size))
            else:
                self.assertRegex(digest, r'^[0-9a-f]{64}$')
                self.assertGreater(int(size), 0)


if __name__ == '__main__':
    unittest.main()
