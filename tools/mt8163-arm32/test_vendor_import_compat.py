#!/usr/bin/env python3
"""Regression tests for the 0.13.15 owner-local MT8163 importer contract."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


TOOLS_DIR = Path(__file__).resolve().parent
IMPORTER = TOOLS_DIR / "initramfs/libreecho-vendor-import"
SHIPPED_SPEC_DIR = TOOLS_DIR / "initramfs/vendor-assets"
V2_SPEC = SHIPPED_SPEC_DIR / "mt8163-v181-stock-v2.tsv"
TARGETS = (
    "ROMv2_lm_patch_1_0_hdr.bin",
    "ROMv2_lm_patch_1_1_hdr.bin",
    "WIFI_RAM_CODE_8163",
    "WMT_SOC.cfg",
)


def patch_payload(meta: bytes, fill: int) -> bytes:
    payload = bytearray([fill] * 28)
    payload[22:28] = meta
    return bytes(payload)


def unknown_payloads() -> dict[str, bytes]:
    return {
        "ROMv2_lm_patch_1_0_hdr.bin": patch_payload(bytes.fromhex("8a0022000600"), 0x31),
        "ROMv2_lm_patch_1_1_hdr.bin": patch_payload(bytes.fromhex("8a0021000ef0"), 0x42),
        "WIFI_RAM_CODE_8163": b"unknown-owner-local-wifi-code",
        "WMT_SOC.cfg": b"unknown-owner-local-wmt-config\n",
    }


def write_payloads(root: Path, payloads: dict[str, bytes]) -> Path:
    layout = root / "system/vendor/firmware"
    layout.mkdir(parents=True, exist_ok=True)
    for name, payload in payloads.items():
        (layout / name).write_bytes(payload)
    return layout


def manifest_lines(payloads: dict[str, bytes], source_layout: str = "system/vendor/firmware") -> str:
    lines = []
    for name in TARGETS:
        payload = payloads[name]
        lines.append(
            f"{hashlib.sha256(payload).hexdigest()}|{len(payload)}|"
            f"{source_layout}/{name}|{name}\n"
        )
    return "".join(lines)


class VendorImporterCompatTests(unittest.TestCase):
    def run_importer(
        self,
        root: Path,
        source: Path,
        *,
        spec_dir: Path = SHIPPED_SPEC_DIR,
        force: bool = False,
        firmware_seed: dict[str, bytes] | None = None,
        importer: Path = IMPORTER,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        data = root / "data"
        config = data / "libreecho/config"
        firmware = root / "runtime-firmware"
        config.mkdir(parents=True, exist_ok=True)
        firmware.mkdir(parents=True, exist_ok=True)
        for name, payload in (firmware_seed or {}).items():
            (firmware / name).write_bytes(payload)
        force_marker = config / "vendor-import-force-next-boot"
        if force:
            force_marker.write_text("force-unverified-owner-local-import-v1\n")
            force_marker.chmod(0o600)
        environment = {
            **os.environ,
            "LIBREECHO_VENDOR_TEST_MODE": "1",
            "DATA_ROOT": str(data),
            "LIBREECHO_VENDOR_SOURCE_ROOT": str(source),
            "LIBREECHO_VENDOR_FIRMWARE_ROOT": str(firmware),
            "LIBREECHO_VENDOR_SPEC_DIR": str(spec_dir),
            "LIBREECHO_VENDOR_STAGE_PARENT": str(root / "vendor-stage"),
            "LIBREECHO_VENDOR_STATUS_PATH": str(root / "run/libreecho/vendor-import.status"),
        }
        result = subprocess.run(
            ["/bin/sh", str(importer)],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=15,
        )
        return result, config / "vendor-assets.tsv", Path(environment["LIBREECHO_VENDOR_STATUS_PATH"])

    def test_second_validated_revision_is_shipped_as_one_atomic_manifest(self) -> None:
        self.assertEqual(
            V2_SPEC.read_text(),
            "".join(
                (
                    "b4460117f51a43f3284594ec08d8c8861ecc0e42b17820987da03ecabdebac1e|128720|etc/firmware/ROMv2_lm_patch_1_0_hdr.bin|ROMv2_lm_patch_1_0_hdr.bin\n",
                    "10c4ed22a10b8a136bffd7ffce4d552300d76f8e593627d2a9841c3b11a5697e|50148|etc/firmware/ROMv2_lm_patch_1_1_hdr.bin|ROMv2_lm_patch_1_1_hdr.bin\n",
                    "9669cc9b03cfdc5e8fd4fd6e14c4c4050e8c196738ca4707eea12f14a6a8e64c|373840|etc/firmware/WIFI_RAM_CODE_8163|WIFI_RAM_CODE_8163\n",
                    "302bd4462de99c028c04092e561c1500d65582ce42a93c4c72ccae6e2c99013d|119|etc/firmware/WMT_SOC.cfg|WMT_SOC.cfg\n",
                )
            ),
        )

    def test_forced_unknown_set_enrols_hashes_then_verifies_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            payloads = unknown_payloads()
            write_payloads(source, payloads)

            first, enrolled, status = self.run_importer(root, source, force=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("verification=forced-unverified\n", status.read_text())
            self.assertTrue(enrolled.is_file())
            self.assertFalse(enrolled.is_symlink())
            self.assertEqual(stat.S_IMODE(enrolled.stat().st_mode), 0o600)
            self.assertEqual(enrolled.read_text(), manifest_lines(payloads))
            self.assertNotIn(b"unknown-owner-local-wifi-code", enrolled.read_bytes())

            # A cold boot discards all runtime bytes and status. Only the
            # persisted hash/size contract may authorise the second import.
            self.assertFalse(enrolled.with_name("vendor-import-force-next-boot").exists())
            self.assertEqual(sorted(p.name for p in enrolled.parent.iterdir()), ["vendor-assets.tsv"])
            self.assertFalse((root / "vendor-stage").exists())
            shutil.rmtree(root / "runtime-firmware")
            shutil.rmtree(root / "run")
            second, enrolled_again, status_again = self.run_importer(root, source)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(enrolled_again.read_text(), manifest_lines(payloads))
            self.assertIn("verification=owner-local-enrolled\n", status_again.read_text())
            self.assertFalse(enrolled.with_name("vendor-import-force-next-boot").exists())
            for name, payload in payloads.items():
                self.assertEqual((root / "runtime-firmware" / name).read_bytes(), payload)
            self.assertEqual((root / "runtime-firmware/WIFI_RAM_CODE").read_bytes(), payloads["WIFI_RAM_CODE_8163"])

    def test_changed_enrolled_set_is_reimported_and_reenrolled(self) -> None:
        """An owner who updates their stock ROM keeps Wi-Fi: the new set is used."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            payloads = unknown_payloads()
            layout = write_payloads(source, payloads)
            first, enrolled, _ = self.run_importer(root, source, force=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertTrue(enrolled.exists())

            (layout / "WIFI_RAM_CODE_8163").write_bytes(b"changed-after-enrolment")
            payloads["WIFI_RAM_CODE_8163"] = b"changed-after-enrolment"
            shutil.rmtree(root / "runtime-firmware")  # a cold boot starts from RAM
            shutil.rmtree(root / "run")
            second, enrolled_again, status = self.run_importer(root, source)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("verification=forced-unverified\n", status.read_text())
            self.assertEqual(enrolled_again.read_text(), manifest_lines(payloads))

    def test_rows_from_different_approved_revisions_are_never_mixed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            spec_dir = root / "specs"
            spec_dir.mkdir()
            revision_one = {
                name: f"revision-one-{name}".encode() for name in TARGETS
            }
            revision_two = {
                name: f"revision-two-{name}".encode() for name in TARGETS
            }
            (spec_dir / "mt8163-v181-stock-v1.tsv").write_text(manifest_lines(revision_one))
            (spec_dir / "mt8163-v181-stock-v2.tsv").write_text(manifest_lines(revision_two))
            mixed = {
                TARGETS[0]: revision_one[TARGETS[0]],
                TARGETS[1]: revision_one[TARGETS[1]],
                TARGETS[2]: revision_two[TARGETS[2]],
                TARGETS[3]: revision_two[TARGETS[3]],
            }
            write_payloads(source, mixed)

            result, _, status = self.run_importer(root, source, spec_dir=spec_dir)
            self.assertEqual(result.returncode, 2)
            self.assertIn("VENDOR_IMPORT_NO_COMPATIBLE_SET", result.stderr)
            self.assertIn("error=VENDOR_IMPORT_NO_COMPATIBLE_SET\n", status.read_text())

    def test_safe_structurally_compatible_unknown_set_is_imported(self) -> None:
        """An uncatalogued stock revision is the owner's firmware: import it."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            source.mkdir()
            outside = root / "outside-firmware"
            outside.mkdir()
            (source / "vendor").mkdir()
            (source / "vendor/firmware").symlink_to(outside, target_is_directory=True)
            write_payloads(source, unknown_payloads())

            result, enrolled, status = self.run_importer(root, source)
            self.assertEqual(result.returncode, 0, result.stderr)
            status_text = status.read_text()
            self.assertIn("verification=forced-unverified\n", status_text)
            self.assertIn("source_layout=system/vendor/firmware\n", status_text)
            self.assertTrue(enrolled.exists(), "the imported set is enrolled for later boots")

    def test_malformed_unknown_set_is_not_offerable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            payloads = unknown_payloads()
            payloads["ROMv2_lm_patch_1_0_hdr.bin"] = patch_payload(b"broken", 0x31)
            write_payloads(source, payloads)

            result, _, status = self.run_importer(root, source)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("VENDOR_IMPORT_UNKNOWN_COMPATIBLE_SET", result.stderr)
            self.assertIn("VENDOR_IMPORT_NO_COMPATIBLE_SET", result.stderr)
            status_text = status.read_text()
            self.assertIn("error=VENDOR_IMPORT_NO_COMPATIBLE_SET\n", status_text)
            self.assertNotIn("NO_HASH_PINNED_SET", status_text)
            # The failed check is recorded per layout: names and reasons only.
            self.assertIn(
                "diagnostics=etc/firmware:no-directory,vendor/firmware:no-directory,"
                "system/vendor/firmware:header-mismatch-ROMv2_lm_patch_1_0_hdr.bin,"
                "system/etc/firmware:no-directory\n",
                status_text,
            )

    def test_oversized_wmt_cfg_and_missing_file_are_diagnosed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            payloads = unknown_payloads()
            payloads["WMT_SOC.cfg"] = b"x" * 65537
            write_payloads(source, payloads)
            result, _, status = self.run_importer(root, source)
            self.assertEqual(result.returncode, 2)
            self.assertIn(
                "system/vendor/firmware:size-out-of-range-WMT_SOC.cfg",
                status.read_text(),
            )
            (source / "system/vendor/firmware/WIFI_RAM_CODE_8163").unlink()
            result, _, status = self.run_importer(root, source)
            self.assertIn(
                "system/vendor/firmware:missing-WIFI_RAM_CODE_8163",
                status.read_text(),
            )

    def test_damaged_enrolment_copy_is_rejected_before_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "system-a"
            write_payloads(source, unknown_payloads())
            bindir = root / "bin"
            bindir.mkdir()
            # Corrupt only the enrolled manifest copy, preserving its schema.
            # Schema validation alone must not bless different trust records.
            copier = bindir / "cp"
            copier.write_text(
                "#!/bin/sh\n"
                "/bin/cp \"$@\" || exit $?\n"
                "case \"$2\" in\n"
                "  */.vendor-assets.tsv.enrol.*)\n"
                "    sed '1s/^[^|]*/" + "0" * 64 + "/' \"$2\" > \"$2.damage\"\n"
                "    mv \"$2.damage\" \"$2\"\n"
                "    chmod 0600 \"$2\"\n"
                "    ;;\n"
                "esac\n"
            )
            copier.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}):
                result, enrolled, status = self.run_importer(root, source, force=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("VENDOR_IMPORT_ENROLLED_SPEC_COPY_MISMATCH", result.stderr)
            self.assertFalse(enrolled.exists())
            self.assertIn("state=failed\n", status.read_text())
            self.assertEqual(list(enrolled.parent.iterdir()), [])

    def test_image_builder_pins_the_current_importer(self) -> None:
        expected = hashlib.sha256(IMPORTER.read_bytes()).hexdigest()
        self.assertIn(
            f'CONNECTIVITY_IMPORTER_SHA256 = "{expected}"',
            (TOOLS_DIR / "build_recovery_image.py").read_text(),
        )

    def test_product_importer_selects_matching_sibling_revision_atomically(self) -> None:
        product_importer = TOOLS_DIR / "initramfs/product/libreecho-vendor-import"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = root / "specs"
            spec_dir.mkdir()
            (spec_dir / "import-profile").write_text(
                "mode=product-per-unit-v1\n"
                "bundle_id=lidar-mt7668-stock-v1\n"
                "status_state=imported\n"
                "verification=lidar-hash-pinned-ram-per-unit-calibration\n",
                encoding="utf-8",
            )
            ram1_v1 = b"v1-ram1"
            ram1_v2 = b"v2-ram1-longer"
            ram2 = b"shared-ram2"
            eeprom = b"\x00" * 1024
            txpwr = b"txpwr"
            wificfg = b"cfg"
            for name, r1 in (("v1", ram1_v1), ("v2", ram1_v2)):
                (spec_dir / f"lidar-mt7668-stock-{name}.tsv").write_text(
                    f"{hashlib.sha256(r1).hexdigest()}|{len(r1)}|system/vendor/firmware/WIFI_RAM_CODE_MT7668.bin|WIFI_RAM_CODE_MT7668.bin\n"
                    f"{hashlib.sha256(ram2).hexdigest()}|{len(ram2)}|system/vendor/firmware/WIFI_RAM_CODE2_SDIO_MT7668.bin|WIFI_RAM_CODE2_SDIO_MT7668.bin\n"
                    "per-unit|1024|system/vendor/firmware/EEPROM_MT7668.bin|EEPROM_MT7668.bin\n"
                    "per-unit|1-1048576|system/vendor/firmware/TxPwrLimit_MT76x8.dat|TxPwrLimit_MT76x8.dat\n"
                    "per-unit|1-65536|system/vendor/firmware/wifi.cfg|wifi.cfg\n",
                    encoding="utf-8",
                )

            source = root / "source"
            write_payloads(
                source,
                {
                    "WIFI_RAM_CODE_MT7668.bin": ram1_v2,
                    "WIFI_RAM_CODE2_SDIO_MT7668.bin": ram2,
                    "EEPROM_MT7668.bin": eeprom,
                    "TxPwrLimit_MT76x8.dat": txpwr,
                    "wifi.cfg": wificfg,
                },
            )
            result, enrolled, status = self.run_importer(
                root, source, spec_dir=spec_dir, importer=product_importer,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("VENDOR_IMPORT_PRODUCT_INSTALLED", result.stdout)
            status_text = status.read_text(encoding="utf-8")
            self.assertIn("state=imported", status_text)
            self.assertIn("verification=lidar-hash-pinned-ram-per-unit-calibration", status_text)
            self.assertEqual((root / "runtime-firmware/WIFI_RAM_CODE_MT7668.bin").read_bytes(), ram1_v2)
            self.assertFalse(enrolled.exists())

            # Mixed rows across v1 and v2 must fail closed.
            bad_source = root / "bad-source"
            write_payloads(
                bad_source,
                {
                    "WIFI_RAM_CODE_MT7668.bin": ram1_v1,
                    "WIFI_RAM_CODE2_SDIO_MT7668.bin": b"wrong-ram2",
                    "EEPROM_MT7668.bin": eeprom,
                    "TxPwrLimit_MT76x8.dat": txpwr,
                    "wifi.cfg": wificfg,
                },
            )
            bad_root = root / "bad"
            bad_root.mkdir()
            bad_result, _, bad_status = self.run_importer(
                bad_root, bad_source, spec_dir=spec_dir, importer=product_importer,
            )
            self.assertNotEqual(bad_result.returncode, 0)
            self.assertIn("VENDOR_IMPORT_PRODUCT_SET_INVALID", bad_result.stderr)
            self.assertIn("error=VENDOR_IMPORT_PRODUCT_SET_INVALID", bad_status.read_text(encoding="utf-8"))

            # LIBREECHO_VENDOR_SPEC override must stay pinned to the overridden spec alone.
            override_root = root / "override"
            override_root.mkdir()
            with mock.patch.dict(os.environ, {"LIBREECHO_VENDOR_SPEC": str(spec_dir / "lidar-mt7668-stock-v1.tsv")}):
                ovr_result, _, ovr_status = self.run_importer(
                    override_root, source, spec_dir=spec_dir, importer=product_importer,
                )
            self.assertNotEqual(ovr_result.returncode, 0)
            self.assertIn("VENDOR_IMPORT_PRODUCT_SET_INVALID", ovr_result.stderr)
            self.assertIn("error=VENDOR_IMPORT_PRODUCT_SET_INVALID", ovr_status.read_text(encoding="utf-8"))


class ProductImportProfileTests(unittest.TestCase):
    """The import profile lives only in the product importer."""

    PRODUCT_IMPORTER = TOOLS_DIR / "initramfs/product/libreecho-vendor-import"

    def _function(self, name: str) -> str:
        text = self.PRODUCT_IMPORTER.read_text(encoding="utf-8")
        start = text.index(f"{name}()\n")
        return text[start:text.index("\n}\n", start) + 3]

    def _load_profile(self, profile: bytes) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "import-profile").write_bytes(profile)
            script = root / "load.sh"
            script.write_text(
                "set -eu\n"
                f"IMPORT_PROFILE={shlex.quote(str(root / 'import-profile'))}\n"
                "SPEC_DIR=/nonexistent\nSPEC_OVERRIDE=\nBUNDLE_ID=shared\nSPEC=\n"
                "ACTIVE_SPEC=\nPRODUCT_STATUS_STATE=ready\nPRODUCT_VERIFICATION=none\n"
                "fail() { echo \"FAIL:$1\"; exit 9; }\n"
                + self._function("load_import_profile") + "\n"
                "load_import_profile\n"
                "printf 'mode=%s bundle=%s state=%s verification=%s\\n' "
                "\"$PRODUCT_MODE\" \"$BUNDLE_ID\" \"$PRODUCT_STATUS_STATE\" \"$PRODUCT_VERIFICATION\"\n")
            return subprocess.run(["/bin/sh", str(script)], capture_output=True,
                                  text=True, timeout=30)

    def test_final_profile_line_without_newline_is_read(self) -> None:
        result = self._load_profile(
            b"mode=product-per-unit-v1\nbundle_id=lidar-test-v1\n"
            b"status_state=ready\nverification=product-pinned")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(),
                         "mode=1 bundle=lidar-test-v1 state=ready verification=product-pinned")

    def test_profile_with_trailing_newline_is_unchanged(self) -> None:
        result = self._load_profile(
            b"mode=product-per-unit-v1\nbundle_id=lidar-test-v1\n"
            b"status_state=ready\nverification=product-pinned\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(),
                         "mode=1 bundle=lidar-test-v1 state=ready verification=product-pinned")

    def test_unsupported_final_line_mode_is_refused(self) -> None:
        result = self._load_profile(b"mode=legacy\nbundle_id=lidar-test-v1")
        self.assertEqual(result.returncode, 9)
        self.assertIn("FAIL:VENDOR_IMPORT_PROFILE_MODE_INVALID", result.stdout)

    def test_shared_importer_has_no_import_profile(self) -> None:
        shared = (TOOLS_DIR / "initramfs/libreecho-vendor-import").read_text(encoding="utf-8")
        self.assertNotIn("IMPORT_PROFILE", shared)
        self.assertNotIn("PRODUCT_MODE", shared)


if __name__ == "__main__":
    unittest.main()
