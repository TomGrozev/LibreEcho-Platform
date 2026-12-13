"""Issue #441: prove the image that booted is the image the updater installed.

On a pinned boot chain some bootloaders follow the selected slot, so an update
that wrote the candidate to boot_a but selected slot b booted the old image from
boot_b.  It passed health checks and was confirmed against boot_a's hash while a
different kernel and initramfs ran.  The boot image therefore carries an id in
its last sector, the initramfs names itself with the same id, and the generation
transaction refuses to activate, confirm or commit when they differ.
"""
import hashlib
import importlib.util
from pathlib import Path
import sys
import unittest

import test_ota_v3_activation as activation

TOOLS = Path(__file__).resolve().parent
SECTOR = 512
ID_A = 'a1' * 32
ID_B = 'b2' * 32


def load_tool(name):
    spec = importlib.util.spec_from_file_location(f'issue441_{name}', TOOLS / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def footer(boot_image_id):
    return (b'LIBREECHO_BOOT_ID=' + boot_image_id.encode() + b'\n').ljust(SECTOR, b'\0')


class BootImageIdFooterTests(unittest.TestCase):
    """Pure-Python checks of the builder's footer writer and the verifier's reader."""

    @classmethod
    def setUpClass(cls):
        cls.builder = load_tool('build_recovery_image')
        cls.verifier = load_tool('verify_recovery_image')

    def test_stage_requires_id_only_for_footer_images(self):
        from unittest.mock import patch
        stage = Path('fixture')
        missing = {stage / self.builder.BOOT_IMAGE_ID_PATH,
                   stage / 'etc/init.d/libreecho-mdnsd.init'}
        with patch.object(Path, 'exists', lambda path: path not in missing):
            with self.assertRaisesRegex(SystemExit, 'missing etc/libreecho/boot-image-id'):
                self.builder.validate_stage(stage)
            # The zero-trailer Lidar format still enforces the shared inventory.
            with self.assertRaisesRegex(SystemExit, 'missing etc/init.d/libreecho-mdnsd.init'):
                self.builder.validate_stage(stage, boot_id_footer=False)

    def test_builder_footer_round_trips_through_the_verifier(self):
        data = self.builder.format_boot_image_id_footer(ID_A)
        self.assertEqual(len(data), SECTOR)
        self.assertEqual(data, footer(ID_A))
        self.assertEqual(self.verifier.parse_boot_image_id_footer(data), ID_A)

    def test_builder_rejects_a_malformed_id(self):
        for bad in ('', 'a' * 63, 'a' * 65, 'A' * 64, 'g' * 64, ('a' * 63) + '\n'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.builder.format_boot_image_id_footer(bad)

    def test_verifier_rejects_a_malformed_footer(self):
        good = footer(ID_A)
        cases = {
            'short': good[:-1],
            'long': good + b'\0',
            'prefix': b'LIBREECHO_BOOT_ID:' + good[len(b'LIBREECHO_BOOT_ID='):],
            'no newline': good.replace(b'\n', b'\0', 1),
            'uppercase': footer(ID_A).replace(b'a1', b'A1', 1),
            'non hex': footer(ID_A).replace(b'a1', b'zz', 1),
            'trailing data': good[:-1] + b'\x01',
            'all zero': bytes(SECTOR),
        }
        for name, data in cases.items():
            with self.subTest(case=name), self.assertRaises(SystemExit):
                self.verifier.parse_boot_image_id_footer(data)

    def test_builder_and_verifier_agree_on_the_contract(self):
        for name in ('BOOT_IMAGE_ID_PATH', 'BOOT_IMAGE_ID_FOOTER_SIZE', 'BOOT_IMAGE_ID_FOOTER_PREFIX'):
            self.assertEqual(getattr(self.builder, name), getattr(self.verifier, name), name)
        self.assertEqual(self.builder.IMAGE_SIZE // SECTOR - 1, 32767,
                         'the transaction reads the footer 32767 sectors into the image')
        transaction = (TOOLS / 'initramfs/libreecho-generation-transaction').read_text()
        self.assertIn('BOOT_ID_FOOTER_SKIP:-32767}', transaction)
        self.assertIn('RUNNING_BOOT_ID_FILE:-/' + self.builder.BOOT_IMAGE_ID_PATH + '}', transaction)

    def test_package_boot_puts_the_footer_in_the_last_sector(self):
        builder = self.builder
        zimage = bytearray(0x30)
        zimage[0x24:0x28] = builder.ZIMAGE_MAGIC.to_bytes(4, 'little')
        zimage[0x28:0x30] = (0).to_bytes(4, 'little') + len(zimage).to_bytes(4, 'little')
        raw_dtb = bytes.fromhex('d00dfeed') + (0x40).to_bytes(4, 'big') + bytes(0x38)
        envelope = builder.generate_boot_envelope()
        boot, record = builder.package_boot(envelope, bytes(zimage), b'ramdisk-bytes', raw_dtb,
                                            builder.RAMDISK_ADDR, None, ID_A)
        self.assertEqual(len(boot), builder.IMAGE_SIZE)
        self.assertEqual(boot[-SECTOR:], footer(ID_A))
        self.assertEqual(self.verifier.parse_boot_image_id_footer(boot[-SECTOR:]), ID_A)
        self.assertFalse(any(boot[builder.align(builder.PAGE_SIZE + 1):-SECTOR][-4096:]))
        self.assertEqual(record['android']['boot_image_id_footer_offset'],
                         f'0x{builder.IMAGE_SIZE - SECTOR:x}')


class RunningBootIdentityTests(activation.ActivationTests):
    """libreecho-generation-transaction against fake stores carrying footers."""

    def setUp(self):
        super().setUp()
        self.image_sha = hashlib.sha256(b'boot-target').hexdigest()
        self.running_id = self.root / 'boot-image-id'
        self.env.update(RUNNING_BOOT_ID_FILE=str(self.running_id), BOOT_ID_FOOTER_SKIP='1')

    def install_image(self, image):
        """Make `image` the signed candidate, in both stores."""
        digest = hashlib.sha256(image).hexdigest()
        self.text = self.text.replace(self.image_sha, digest)
        self.image_sha = digest
        self.p, self.s = self.signed(self.text)
        self.boot.write_bytes(image)
        self.boot_a.write_bytes(image)

    @staticmethod
    def image_with(boot_image_id):
        body = b'boot-target'.ljust(SECTOR, b'\0')
        return body + (footer(boot_image_id) if boot_image_id else b'')

    def test_matching_running_and_image_ids_activate_and_commit(self):
        self.install_image(self.image_with(ID_A))
        self.running_id.write_text(ID_A + '\n')
        self.prepared()
        result = self.verb('activate')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.control / 'current').read_text(), 'test-target\n')

    def test_a_different_running_image_is_refused_everywhere(self):
        # Issue #441: boot_a holds the candidate but an older image is running.
        self.install_image(self.image_with(ID_A))
        self.running_id.write_text(ID_B + '\n')
        self.prepared()
        result = self.verb('activate')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-boot-id', result.stderr)
        self.assertFalse(self.mount_log.exists())
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-boot-id', result.stderr)
        self.assertTrue((self.control / 'pending').exists())
        self.assertEqual((self.control / 'current').read_text(), 'prior\n')
        result = self.verb('verify-running')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-boot-id', result.stderr)

    def test_a_running_image_that_names_itself_needs_an_image_that_does_too(self):
        self.install_image(self.image_with(None))
        self.running_id.write_text(ID_A + '\n')
        self.prepared()
        result = self.verb('activate')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-boot-id', result.stderr)

    def test_an_image_that_names_itself_refuses_an_older_running_image(self):
        self.install_image(self.image_with(ID_A))
        self.prepared()
        result = self.verb('activate')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-boot-id', result.stderr)

    def test_images_that_predate_the_id_keep_working(self):
        self.install_image(self.image_with(None))
        self.prepared()
        result = self.verb('activate')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_malformed_or_linked_running_id_fails_closed(self):
        self.install_image(self.image_with(ID_A))
        self.prepared()
        for text in ('not-a-hash\n', '', ID_A.upper() + '\n', ID_A[:-1] + '\n'):
            with self.subTest(text=text):
                self.running_id.write_text(text)
                self.assertNotEqual(self.verb('activate').returncode, 0)
        real = self.root / 'real-boot-image-id'
        real.write_text(ID_A + '\n')
        self.running_id.unlink()
        self.running_id.symlink_to(real)
        self.assertNotEqual(self.verb('activate').returncode, 0)

    def test_fixed_a_store_is_checked_in_boot_a(self):
        self.install_image(self.image_with(ID_A))
        self.running_id.write_text(ID_A + '\n')
        self.prepared()
        self.bcb.write_text('selected_slot=b\nslot_a_success=1\nslot_b_success=0\n'
                            'boot_store_mode=fixed-a\n')
        self.assertEqual(self.verb('activate').returncode, 0)
        self.boot_a.write_bytes(self.image_with(ID_A).replace(ID_A.encode(), ID_B.encode()))
        result = self.verb('activate')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('boot-hash', result.stderr)

    def test_committed_activation_reports_a_mismatch_and_keeps_booting(self):
        self.install_image(self.image_with(ID_A))
        self.running_id.write_text(ID_B + '\n')
        self.prepared()
        (self.control / 'current').write_text('test-target\n')
        (self.control / 'pending').unlink()
        result = self.verb('activate-committed')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARN:boot-image-modified', result.stderr)
        self.assertTrue(self.mount_log.exists(), 'features still mount')


def load_tests(loader, standard_tests, pattern):
    # Run only the tests this module defines: the transaction fixture subclasses
    # ActivationTests for its setUp, and its inherited tests already run there.
    suite = unittest.TestSuite()
    for case in (BootImageIdFooterTests, RunningBootIdentityTests):
        for name in sorted(vars(case)):
            if name.startswith('test_'):
                suite.addTest(case(name))
    return suite


if __name__ == '__main__':
    unittest.main()
