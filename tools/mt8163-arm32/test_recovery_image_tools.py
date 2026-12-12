#!/usr/bin/env python3
"""Fail-closed unit tests for the MT8163 recovery image tools."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent

# The reconciler's topology and failure-copy tests live in their own module.
# Import them here so the CI suite, which names this module, runs them too.
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
from test_reconcile_topology_failure import (  # noqa: E402,F401
    PreserveFailureLogsTests,
    TopologyFailureTests,
)


def pipeline_text(name: str) -> str:
    pipeline_root = os.environ.get("LIBREECHO_PIPELINE_ROOT")
    if not pipeline_root:
        raise unittest.SkipTest("set LIBREECHO_PIPELINE_ROOT for pipeline contract tests")
    root = Path(pipeline_root)
    path = root / name
    if not path.is_file():
        raise unittest.SkipTest(f"canonical pipeline unavailable: {path}")
    return path.read_text()


def pipeline_file(name: str) -> Path:
    pipeline_root = os.environ.get("LIBREECHO_PIPELINE_ROOT")
    if not pipeline_root:
        raise unittest.SkipTest("set LIBREECHO_PIPELINE_ROOT for pipeline contract tests")
    path = Path(pipeline_root) / name
    if not path.is_file():
        raise unittest.SkipTest(f"canonical pipeline unavailable: {path}")
    return path


def kernel_source_file(relative: str) -> Path:
    kernel_root = os.environ.get("LIBREECHO_KERNEL_SRC")
    if not kernel_root:
        raise unittest.SkipTest("set LIBREECHO_KERNEL_SRC for kernel contract tests")
    path = Path(kernel_root) / relative
    if not path.is_file():
        raise unittest.SkipTest(f"kernel source unavailable: {path}")
    return path


def load_tool(name: str):
    path = TOOLS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mt8163_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


builder = load_tool("build_recovery_image")
verifier = load_tool("verify_recovery_image")


def newc_member(name: bytes, mode: int = stat.S_IFREG | 0o644,
                payload: bytes = b"", *, ino: int = 1, nlink: int = 1,
                uid: int = 0, gid: int = 0, mtime: int = 0,
                devmajor: int = 0, devminor: int = 0,
                rdevmajor: int = 0, rdevminor: int = 0, checksum: int = 0) -> bytes:
    name_field = name + b"\0"
    values = (
        ino, mode, uid, gid, nlink, mtime, len(payload), devmajor, devminor,
        rdevmajor, rdevminor, len(name_field), checksum,
    )
    header = b"070701" + b"".join(f"{value:08x}".encode() for value in values)
    record = header + name_field
    record += b"\0" * (-len(record) & 3)
    record += payload
    record += b"\0" * (-len(record) & 3)
    return record


def newc_archive(*members: bytes, tail: bytes = b"") -> bytes:
    return b"".join(members) + newc_member(b"TRAILER!!!", 0) + tail


def shell_for_blocks(source: str, header: str) -> list[str]:
    """Return each ``for ... in \\ ... do ... done`` block introduced by ``header``."""
    return [
        source[match.start():source.index("done\n", match.end())]
        for match in re.finditer(re.escape(header), source)
    ]


def shell_for_items(block: str) -> list[str]:
    """Return the item list of a shell ``for <x> in \\ ... do`` block."""
    head = block[:block.index("do\n")]
    return head[head.index("\\\n"):].replace("\\\n", " ").split()


def python_string_list(source: str, header: str) -> list[str]:
    """Return the quoted names of the Python tuple introduced by ``header``."""
    start = source.index(header) + len(header)
    return re.findall(r'"([^"]+)"', source[start:source.index("):", start)])


def production_service_graphs(init_source: str) -> list[list[str]]:
    """Return every service list the PID 1 script can select, in file order.

    A graph is a base ``services="..."`` assignment plus each following
    ``services="$services ..."`` append.  The commented deferred-contract
    snapshots are documentation and are ignored.
    """
    graphs: list[list[str]] = []
    for line in init_source.splitlines():
        if line.lstrip().startswith("#"):
            continue
        appended = re.match(r'^\s*services="\$services ([^"]*)"\s*$', line)
        if appended:
            graphs[-1].extend(appended.group(1).split())
            continue
        base = re.match(r'^\s*services="([^"]*)"\s*$', line)
        if base:
            graphs.append(base.group(1).split())
    return graphs


class NewcTests(unittest.TestCase):
    def test_canonical_member_and_zero_padding(self) -> None:
        entries = verifier.parse_newc(
            newc_archive(newc_member(b"./foo", payload=b"value"), tail=b"\0" * 17)
        )
        self.assertEqual(entries["foo"].data, b"value")

    def test_unsafe_or_ambiguous_names_are_rejected(self) -> None:
        unsafe_names = (
            b"/absolute", b"../escape", b"a/../escape", b"././alias",
            b"a//alias", b"a/./alias", b"interior\0nul",
        )
        for name in unsafe_names:
            with self.subTest(name=name), self.assertRaises(SystemExit):
                verifier.parse_newc(newc_archive(newc_member(name)))

    def test_duplicate_normalized_member_is_rejected(self) -> None:
        archive = newc_archive(newc_member(b"foo"), newc_member(b"./foo"))
        with self.assertRaises(SystemExit):
            verifier.parse_newc(archive)

    def test_duplicate_trailer_and_nonzero_tail_are_rejected(self) -> None:
        for archive in (
            newc_archive() + newc_member(b"TRAILER!!!", 0),
            newc_archive(tail=b"\x01"),
            newc_member(b"TRAILER!!!", 0) + newc_member(b"late"),
        ):
            with self.subTest(size=len(archive)), self.assertRaises(SystemExit):
                verifier.parse_newc(archive)


class SymlinkTests(unittest.TestCase):
    @staticmethod
    def entry(name: str, mode: int, payload: bytes = b""):
        return verifier.Entry(name, mode, 0, 0, 0, payload)

    def test_relative_in_tree_symlink_is_accepted(self) -> None:
        entries = {
            "bin": self.entry("bin", stat.S_IFDIR | 0o755),
            "bin/target": self.entry("bin/target", stat.S_IFREG | 0o755),
            "bin/link": self.entry("bin/link", stat.S_IFLNK | 0o777, b"target"),
        }
        verifier.validate_symlinks(entries)

    def test_absolute_escape_dangling_and_loop_are_rejected(self) -> None:
        cases = (
            {"link": self.entry("link", stat.S_IFLNK | 0o777, b"/outside")},
            {"nested/link": self.entry("nested/link", stat.S_IFLNK | 0o777, b"../../outside")},
            {"link": self.entry("link", stat.S_IFLNK | 0o777, b"missing")},
            {
                "one": self.entry("one", stat.S_IFLNK | 0o777, b"two"),
                "two": self.entry("two", stat.S_IFLNK | 0o777, b"one"),
            },
        )
        for entries in cases:
            with self.subTest(entries=tuple(entries)), self.assertRaises(SystemExit):
                verifier.validate_symlinks(entries)

    def test_member_beneath_symlink_parent_is_rejected(self) -> None:
        entries = {
            "real": self.entry("real", stat.S_IFDIR | 0o755),
            "alias": self.entry("alias", stat.S_IFLNK | 0o777, b"real"),
            "alias/file": self.entry("alias/file", stat.S_IFREG | 0o644),
        }
        with self.assertRaises(SystemExit):
            verifier.validate_archive_tree(entries)


class SourceTests(unittest.TestCase):
    @staticmethod
    def vendor_import_fixture(
            root: Path, source_symlink_component: str | None = None
    ) -> tuple[Path, Path, Path, Path, dict[str, str], tuple[tuple[str, str, bytes], ...]]:
        importer = TOOLS_DIR / "initramfs/libreecho-vendor-import"
        data = root / "data"
        source = root / "system-a"
        firmware = root / "firmware"
        data.mkdir()
        firmware.mkdir()
        records = (
            ("system/vendor/firmware/ROMv2_lm_patch_1_0_hdr.bin", "ROMv2_lm_patch_1_0_hdr.bin", b"patch-zero"),
            ("system/vendor/firmware/ROMv2_lm_patch_1_1_hdr.bin", "ROMv2_lm_patch_1_1_hdr.bin", b"patch-one"),
            ("system/vendor/firmware/WIFI_RAM_CODE_8163", "WIFI_RAM_CODE_8163", b"wifi-code"),
            ("system/vendor/firmware/WMT_SOC.cfg", "WMT_SOC.cfg", b"wmt-config"),
        )
        if source_symlink_component == "system":
            outside = root / "outside-system"
            payload_root = outside / "vendor/firmware"
            payload_root.mkdir(parents=True)
            source.mkdir()
            (source / "system").symlink_to(outside, target_is_directory=True)
        elif source_symlink_component == "vendor":
            outside = root / "outside-vendor"
            payload_root = outside / "firmware"
            payload_root.mkdir(parents=True)
            (source / "system").mkdir(parents=True)
            (source / "system/vendor").symlink_to(outside, target_is_directory=True)
        elif source_symlink_component == "firmware":
            outside = root / "outside-firmware"
            outside.mkdir()
            (source / "system/vendor").mkdir(parents=True)
            (source / "system/vendor/firmware").symlink_to(
                outside, target_is_directory=True
            )
            payload_root = outside
        elif source_symlink_component is None:
            payload_root = source / "system/vendor/firmware"
            payload_root.mkdir(parents=True)
        else:
            raise ValueError(f"unsupported source symlink component: {source_symlink_component}")
        lines = []
        for source_name, target_name, payload in records:
            (payload_root / Path(source_name).name).write_bytes(payload)
            lines.append(
                f"{hashlib.sha256(payload).hexdigest()}|{len(payload)}|"
                f"{source_name}|{target_name}\n"
            )
        specification = root / "assets.tsv"
        specification.write_text("".join(lines))
        environment = {
            **os.environ,
            "LIBREECHO_VENDOR_TEST_MODE": "1",
            "DATA_ROOT": str(data),
            "LIBREECHO_VENDOR_SOURCE_ROOT": str(source),
            "LIBREECHO_VENDOR_FIRMWARE_ROOT": str(firmware),
            "LIBREECHO_VENDOR_SPEC": str(specification),
            "LIBREECHO_VENDOR_STAGE_PARENT": str(root / "vendor-stage"),
            "LIBREECHO_VENDOR_STATUS_PATH": str(root / "run/libreecho/vendor-import.status"),
        }
        return importer, data, source, firmware, environment, records

    def test_platform_root_documentation_is_project_specific(self) -> None:
        repo_root = TOOLS_DIR.parents[1]
        readme = repo_root / "README.md"
        historical = repo_root / "docs/historical/upstream-linux-3x-README"
        self.assertTrue(readme.is_file())
        self.assertTrue(historical.is_file())
        source = readme.read_text()
        normalized = source.casefold()
        for required in (
            "libreecho-platform",
            "github.com/aslater3/libreecho-linux)",
            "libreecho-linux-6.1",
            "libreecho-ui",
            "libreecho-build",
            "owner-local firmware",
            "historical linux 3.18",
            "libreecho_pipeline_root",
        ):
            self.assertIn(required, normalized)
        self.assertNotIn("/home/andy/", source)
        self.assertIn("Linux kernel release 3.x", historical.read_text())

    def test_release_tools_cannot_bundle_startup_audio(self) -> None:
        for name in ("build_recovery_image.py", "verify_recovery_image.py"):
            source = (TOOLS_DIR / name).read_text()
            with self.subTest(name=name):
                self.assertNotIn("windows95", source.lower())
                self.assertNotIn("startup_audio", source)
                self.assertNotIn("startup_playback", source)
                self.assertNotIn("--startup-audio", source)

        pipeline_root = pipeline_file("build.sh").parent
        self.assertFalse((pipeline_root / "inputs/windows95-startup.wav").exists())
        self.assertNotIn(
            "windows95", (pipeline_root / "inputs/SHA256SUMS").read_text().lower()
        )

    def test_connectivity_helpers_strip_toolchain_debug_paths(self) -> None:
        source = (TOOLS_DIR / "connectivity/build_connectivity_helpers.sh").read_text()
        self.assertIn("-Wl,--strip-all", source)
        self.assertIn("contains a host/build path", source)

    def test_wakeword_runtime_uses_explicit_re2_archive(self) -> None:
        source = (TOOLS_DIR / "wakeword/build_runtime.sh").read_text()
        self.assertIn(
            "${LIBREECHO_WAKE_RE2_ARCHIVE:?ERROR:", source
        )
        self.assertIn('RE2_ARCHIVE="$RE2_ARCHIVE"', source)

    def test_wakeword_runtime_maps_paths_for_reproducible_archives(self) -> None:
        # ORT logging macros expand __FILE__ into compiled objects.  Without
        # canonical path prefixes, every per-run build directory produces
        # different bytes for identical inputs, and the fail-closed wake-ort
        # component cache refuses to store over its own key.  Both the build
        # directory and the source checkout must be rewritten to stable
        # prefixes on every reduced-ORT build.
        source = (TOOLS_DIR / "wakeword/build_runtime.sh").read_text()
        self.assertIn(
            'ort_repro_flags="-ffile-prefix-map=$ORT_BUILD=ort-build '
            '-ffile-prefix-map=$ORT_SOURCE=ort-src"',
            source,
        )
        self.assertIn(
            "-DCMAKE_C_FLAGS=\"-march=armv7-a -mfpu=neon-vfpv4 -mfloat-abi=hard "
            "-ffunction-sections -fdata-sections $ort_repro_flags\"",
            source,
        )
        self.assertIn(
            "-DCMAKE_CXX_FLAGS=\"-march=armv7-a -mfpu=neon-vfpv4 -mfloat-abi=hard "
            "-ffunction-sections -fdata-sections $ort_repro_flags\"",
            source,
        )
        # The reduced-ORT build must never run without the reproducibility
        # flags attached to the compile lines.
        self.assertNotIn(
            '-DCMAKE_C_FLAGS="-march=armv7-a -mfpu=neon-vfpv4 -mfloat-abi=hard '
            '-ffunction-sections -fdata-sections"',
            source,
        )

    def test_wakeword_speex_metadata_uses_canonical_prefix(self) -> None:
        # The cached wake-runtime payload includes the SpeexDSP install prefix,
        # which is a per-run directory.  The static archive and headers carry
        # no path bytes, but libtool/pkg-config metadata does; rewrite it to a
        # canonical prefix so identical inputs keep identical output bytes.
        source = (TOOLS_DIR / "wakeword/build_runtime.sh").read_text()
        self.assertIn(
            "prefix=/opt/libreecho/speexdsp", source
        )
        self.assertIn(
            "libdir='/opt/libreecho/speexdsp/lib'", source
        )
        self.assertIn('$SPEEX_PREFIX/lib/pkgconfig/speexdsp.pc', source)
        self.assertIn('$SPEEX_PREFIX/lib/libspeexdsp.la', source)

    def test_wakeword_runtime_snapshots_relink_objects(self) -> None:
        source = (TOOLS_DIR / "wakeword/build_runtime.sh").read_text()
        self.assertIn(
            "${LIBREECHO_WAKE_RELINK_OUTPUT:?ERROR:", source
        )
        for object_name in (
            "waked.wake.arm.o", "voice_aec.wake.arm.o",
            "voice_reference.wake.arm.o", "voice_dsp.wake.arm.o",
            "voice_stream.wake.arm.o", "wake_worker.wake.arm.o",
            "wake_led.wake.arm.o", "adapter_client.wake.arm.o",
            "adapter_server.wake.arm.o", "log.wake.arm.o",
            "wake_engine_onnx.arm.o",
        ):
            self.assertIn(object_name, source)
        self.assertIn("wakeword_relink_object_count=%s", source)

    def test_pinned_source_rejects_symlink_components(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "real").mkdir()
            (root / "real/file").write_bytes(b"pinned")
            (root / "alias").symlink_to("real", target_is_directory=True)
            self.assertEqual(
                builder.pinned_source(root, "real/file", "test"), root / "real/file"
            )
            with self.assertRaises(SystemExit):
                builder.pinned_source(root, "alias/file", "test")
            (root / "file-link").symlink_to("real/file")
            with self.assertRaises(SystemExit):
                builder.pinned_source(root, "file-link", "test")

    def test_pinned_source_rejects_noncanonical_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for relative in ("../file", "/file", "a//file", "a/./file"):
                with self.subTest(relative=relative), self.assertRaises(SystemExit):
                    builder.pinned_source(root, relative, "test")

    def test_vendor_firmware_is_locally_imported_runtime_only(self) -> None:
        importer = TOOLS_DIR / "initramfs/libreecho-vendor-import"
        specification = (
            TOOLS_DIR / "initramfs/vendor-assets/mt8163-v181-stock-v1.tsv"
        )
        self.assertTrue(importer.is_file())
        self.assertTrue(specification.is_file())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            source = root / "system-a"
            firmware = root / "firmware"
            data.mkdir()
            firmware.mkdir()
            records = (
                ("system/vendor/firmware/ROMv2_lm_patch_1_0_hdr.bin", "ROMv2_lm_patch_1_0_hdr.bin", b"patch-zero"),
                ("system/vendor/firmware/ROMv2_lm_patch_1_1_hdr.bin", "ROMv2_lm_patch_1_1_hdr.bin", b"patch-one"),
                ("system/vendor/firmware/WIFI_RAM_CODE_8163", "WIFI_RAM_CODE_8163", b"wifi-code"),
                ("system/vendor/firmware/WMT_SOC.cfg", "WMT_SOC.cfg", b"wmt-config"),
            )
            spec = root / "assets.tsv"
            lines = []
            for source_name, target_name, payload in records:
                source_path = source / source_name
                source_path.parent.mkdir(parents=True, exist_ok=True)
                source_path.write_bytes(payload)
                lines.append(
                    f"{hashlib.sha256(payload).hexdigest()}|{len(payload)}|"
                    f"{source_name}|{target_name}\n"
                )
            spec.write_text("".join(lines))
            environment = {
                **os.environ,
                "LIBREECHO_VENDOR_TEST_MODE": "1",
                "DATA_ROOT": str(data),
                "LIBREECHO_VENDOR_SOURCE_ROOT": str(source),
                "LIBREECHO_VENDOR_FIRMWARE_ROOT": str(firmware),
                "LIBREECHO_VENDOR_SPEC": str(spec),
                "LIBREECHO_VENDOR_STAGE_PARENT": str(root / "vendor-stage"),
                "LIBREECHO_VENDOR_STATUS_PATH": str(root / "run/libreecho/vendor-import.status"),
            }

            first = subprocess.run(
                ["/bin/sh", str(importer)], env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            for _source_name, target_name, payload in records:
                self.assertEqual((firmware / target_name).read_bytes(), payload)
                self.assertFalse((firmware / target_name).is_symlink())
            self.assertEqual((firmware / "WIFI_RAM_CODE").read_bytes(), b"wifi-code")
            self.assertFalse((firmware / "WIFI_RAM_CODE").is_symlink())
            for _source_name, target_name, _payload in records:
                self.assertEqual(stat.S_IMODE((firmware / target_name).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((firmware / "WIFI_RAM_CODE").stat().st_mode), 0o600)
            self.assertFalse((data / "libreecho/vendor").exists())
            self.assertFalse(Path(environment["LIBREECHO_VENDOR_STAGE_PARENT"]).exists())

            legacy_cache = data / "libreecho/vendor/mt8163-v181-stock-v1"
            legacy_cache.mkdir(parents=True)
            (legacy_cache / "WMT_SOC.cfg").write_bytes(b"legacy-generated-cache")
            cleanup = subprocess.run(
                ["/bin/sh", str(TOOLS_DIR / "initramfs/libreecho-data-cleanup")],
                env={**os.environ, "LIBREECHO_DATA_TEST_MODE": "1", "DATA_ROOT": str(data)},
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
            self.assertFalse((data / "libreecho/vendor").exists())

            # Runtime-only delivery must depend on the owner's source partition
            # again after every reboot; no reusable vendor bytes remain in /data.
            subprocess.run(["rm", "-rf", str(source)], check=True)
            subprocess.run(["rm", "-rf", str(firmware)], check=True)
            firmware.mkdir()
            second = subprocess.run(
                ["/bin/sh", str(importer)], env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertNotEqual(second.returncode, 0)
            self.assertFalse((firmware / "WIFI_RAM_CODE").exists())

    def test_vendor_import_probes_stock_system_root_layouts(self) -> None:
        for layout in ("etc/firmware", "vendor/firmware", "system/etc/firmware"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                importer, _data, source, firmware, environment, records = (
                    self.vendor_import_fixture(root)
                )
                original = source / "system/vendor/firmware"
                replacement = source / layout
                replacement.parent.mkdir(parents=True, exist_ok=True)
                original.rename(replacement)
                result = subprocess.run(
                    ["/bin/sh", str(importer)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"source_layout={layout}", result.stdout)
                for _source_name, target_name, payload in records:
                    self.assertEqual((firmware / target_name).read_bytes(), payload)

    def test_vendor_import_force_is_one_boot_structurally_gated_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            importer, data, source, firmware, environment, _records = (
                self.vendor_import_fixture(root)
            )
            shutil.rmtree(source / "system")
            payload_root = source / "etc/firmware"
            payload_root.mkdir(parents=True)
            patch_zero = bytearray(4096)
            patch_zero[22:28] = bytes.fromhex("8a0022000600")
            patch_one = bytearray(4096)
            patch_one[22:28] = bytes.fromhex("8a0021000ef0")
            forced = {
                "ROMv2_lm_patch_1_0_hdr.bin": bytes(patch_zero),
                "ROMv2_lm_patch_1_1_hdr.bin": bytes(patch_one),
                "WIFI_RAM_CODE_8163": b"W" * 8192,
                "WMT_SOC.cfg": b"coex_wmt_ant_mode=0\n",
            }
            for name, payload in forced.items():
                (payload_root / name).write_bytes(payload)
            force_marker = data / "libreecho/config/vendor-import-force-next-boot"
            force_marker.parent.mkdir(parents=True)
            force_marker.write_text("force-unverified-owner-local-import-v1\n")
            force_marker.chmod(0o600)
            environment["LIBREECHO_VENDOR_FORCE_MARKER"] = str(force_marker)
            result = subprocess.run(
                ["/bin/sh", str(importer)], env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("verification=forced-unverified", result.stdout)
            self.assertFalse(force_marker.exists())
            status = Path(environment["LIBREECHO_VENDOR_STATUS_PATH"]).read_text()
            self.assertIn("state=ready\n", status)
            self.assertIn("verification=forced-unverified\n", status)
            for name, payload in forced.items():
                self.assertEqual((firmware / name).read_bytes(), payload)

    def test_vendor_import_force_rejects_incompatible_patch_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            importer, data, source, firmware, environment, _records = (
                self.vendor_import_fixture(root)
            )
            for patch in (source / "system/vendor/firmware").glob("ROMv2_*.bin"):
                patch.write_bytes(b"X" * 4096)
            force_marker = data / "libreecho/config/vendor-import-force-next-boot"
            force_marker.parent.mkdir(parents=True)
            force_marker.write_text("force-unverified-owner-local-import-v1\n")
            force_marker.chmod(0o600)
            environment["LIBREECHO_VENDOR_FORCE_MARKER"] = str(force_marker)
            result = subprocess.run(
                ["/bin/sh", str(importer)], env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("VENDOR_IMPORT_FORCED_SET_INCOMPATIBLE", result.stderr)
            self.assertFalse((firmware / "WIFI_RAM_CODE").exists())

    def test_vendor_import_rejects_symlinked_transient_stage_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            importer, _data, _source, firmware, environment, _records = (
                self.vendor_import_fixture(root)
            )
            stage_parent = Path(environment["LIBREECHO_VENDOR_STAGE_PARENT"])
            outside = root / "outside-stage"
            outside.mkdir()
            stage_parent.symlink_to(outside, target_is_directory=True)

            imported = subprocess.run(
                ["/bin/sh", str(importer)], env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertNotEqual(imported.returncode, 0)
            self.assertIn("VENDOR_IMPORT_STAGE_PATH_SYMLINK", imported.stderr)
            self.assertFalse((firmware / "WIFI_RAM_CODE").exists())

    def test_vendor_import_rejects_symlinked_stock_source_parent(self) -> None:
        for component in ("system", "vendor", "firmware"):
            with self.subTest(component=component), tempfile.TemporaryDirectory() as temporary:
                importer, _data, _source, firmware, environment, _records = (
                    self.vendor_import_fixture(
                        Path(temporary), source_symlink_component=component
                    )
                )
                imported = subprocess.run(
                    ["/bin/sh", str(importer)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertNotEqual(imported.returncode, 0)
                self.assertIn("VENDOR_IMPORT_SOURCE_PATH_SYMLINK", imported.stderr)
                self.assertFalse((firmware / "WIFI_RAM_CODE").exists())

    def test_vendor_import_rejects_insecure_existing_modes(self) -> None:
        cases = (
            ("runtime-file", "runtime-file", 0o644, "VENDOR_IMPORT_RUNTIME_MODE_MISMATCH"),
            ("runtime-alias", "runtime-alias", 0o644, "VENDOR_IMPORT_RUNTIME_MODE_MISMATCH"),
        )
        for label, target_kind, insecure_mode, expected_error in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                importer, _data, _source, firmware, environment, _records = (
                    self.vendor_import_fixture(root)
                )
                first = subprocess.run(
                    ["/bin/sh", str(importer)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                targets = {
                    "runtime-file": firmware / "WMT_SOC.cfg",
                    "runtime-alias": firmware / "WIFI_RAM_CODE",
                }
                targets[target_kind].chmod(insecure_mode)
                reused = subprocess.run(
                    ["/bin/sh", str(importer)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertNotEqual(reused.returncode, 0)
                self.assertIn(expected_error, reused.stderr)

    def test_imported_wifi_firmware_reaches_kernel_literal_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            (stage / "etc").mkdir()
            (stage / "lib/firmware").mkdir(parents=True)
            wifi = stage / "lib/firmware/WIFI_RAM_CODE"
            wifi.write_bytes(b"wifi-code")

            symlinks = builder.add_connectivity_runtime_symlinks(stage)

            compatibility_root = stage / "etc/firmware"
            self.assertTrue(compatibility_root.is_symlink())
            self.assertEqual(os.readlink(compatibility_root), "../lib/firmware")
            self.assertEqual((compatibility_root / "WIFI_RAM_CODE").read_bytes(), b"wifi-code")
            self.assertEqual(symlinks, {"etc/firmware": "../lib/firmware"})

    def test_vendor_import_precedes_wmt_and_wifi_activation(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        userdata = source.index("if userdata_mount; then")
        vendor_import = source.index("/usr/local/sbin/libreecho-vendor-import", userdata)
        vendor_ready = source.index("log vendor-assets-ready", vendor_import)
        wmt_nodes = source.index("log wmt-nodes-created", vendor_ready)
        activation_definition = source.index("\nstart_wifi_network()\n", wmt_nodes)
        activation_end = source.index("\n}\n", activation_definition)
        vendor_gate = source.index(
            'if [ "${VENDOR_ASSETS_OK:-0}" -ne 1 ]; then', activation_definition
        )
        sequence_call = source.index("\n    start_wifi_network_sequence\n", vendor_gate)
        startup_call = source.index(
            "\n    start_wifi_network >>/tmp/wifi-boot.log 2>&1 &\n", activation_end
        )
        self.assertLess(userdata, vendor_import)
        self.assertLess(vendor_import, vendor_ready)
        self.assertLess(vendor_ready, wmt_nodes)
        self.assertLess(wmt_nodes, activation_definition)
        self.assertLess(activation_definition, vendor_gate)
        self.assertLess(vendor_gate, sequence_call)
        self.assertLess(sequence_call, activation_end)
        self.assertLess(activation_end, startup_call)

    def test_wifi_runtime_contract_matches_kernel_source(self) -> None:
        driver = kernel_source_file(
            "drivers/misc/mediatek/mt8163-connectivity/conn_soc/drv_wlan/"
            "mt_wifi/wlan/os/linux/gl_kal.c"
        ).read_text()
        config = kernel_source_file(
            "drivers/misc/mediatek/mt8163-connectivity/conn_soc/drv_wlan/"
            "mt_wifi/wlan/include/config.h"
        ).read_text()
        wmt = kernel_source_file(
            "drivers/misc/mediatek/mt8163-connectivity/conn_soc/common/linux/pri/"
            "wmt_dev.c"
        ).read_text()
        importer = (TOOLS_DIR / "initramfs/libreecho-vendor-import").read_text()

        self.assertIn('#define CFG_FW_FILENAME             "WIFI_RAM_CODE"', config)
        self.assertIn(
            'filp_open("/etc/firmware/" CFG_FW_FILENAME, O_RDONLY, 0)', driver
        )
        self.assertIn("wifi_source=$STAGE/WIFI_RAM_CODE_8163", importer)
        self.assertIn("alias=$FIRMWARE_ROOT/WIFI_RAM_CODE", importer)

        open_start = wmt.index("static int WMT_open(")
        open_end = wmt.index("\n}\n", open_start)
        init_start = wmt.index("static int WMT_init(")
        init_end = wmt.index("\n}\n", init_start)
        userspace_start = wmt.index("static INT32 wmt_userspace_init(void)\n{")
        userspace_end = wmt.index("\n}\n", userspace_start)
        self.assertIn("wmt_userspace_init();", wmt[open_start:open_end])
        self.assertNotIn("wmt_lib_init();", wmt[init_start:init_end])
        self.assertIn("wmt_lib_init();", wmt[userspace_start:userspace_end])

    def test_pipeline_contains_no_stock_connectivity_root(self) -> None:
        pipeline_root = pipeline_file("build.sh").parent
        source = (pipeline_root / "build.sh").read_text()
        self.assertNotIn("stock-root-v181", source)
        self.assertNotIn("--connectivity-stock-root", source)
        self.assertFalse((pipeline_root / "inputs/stock-root-v181").exists())

    def test_feature_packagers_require_explicit_pipeline_root(self) -> None:
        for feature in ("airplay", "assistant", "tts", "wakeword", "stt"):
            source = (TOOLS_DIR / feature / "package_feature.sh").read_text()
            with self.subTest(feature=feature):
                self.assertIn("LIBREECHO_PIPELINE_ROOT", source)
                self.assertNotIn("../../../../pipeline", source)

    def test_release_payloads_embed_exact_license_closure(self) -> None:
        tts = TOOLS_DIR / "tts"
        self.assertIn("CC-BY-SA-4.0", (tts / "THIRD_PARTY_NOTICES.md").read_text())
        self.assertIn("OpenSLR SLR83", (tts / "NORTHERN-MALE-MODEL-CARD.md").read_text())
        self.assertTrue((tts / "CC-BY-SA-4.0.txt").stat().st_size > 10000)
        tts_packager = (tts / "package_feature.sh").read_text()
        self.assertIn("northern-male", tts_packager)
        self.assertNotIn("ALAN_MODEL", tts_packager)
        for required in (
            "THIRD_PARTY_NOTICES.md",
            "NORTHERN-MALE-MODEL-CARD.md",
            "SOUTHERN-FEMALE-MODEL-CARD.md",
            "CC-BY-SA-4.0.txt",
        ):
            self.assertIn(required, tts_packager)

        wakeword = TOOLS_DIR / "wakeword"
        wake_notice = (wakeword / "MODEL-LICENSE.txt").read_text()
        self.assertIn("public payload", wake_notice)
        self.assertIn("NonCommercial-ShareAlike", wake_notice)
        self.assertTrue((wakeword / "CC-BY-NC-SA-4.0.txt").stat().st_size > 10000)
        self.assertIn(
            "CC-BY-NC-SA-4.0.txt",
            (wakeword / "package_feature.sh").read_text(),
        )

        airplay_builder = (TOOLS_DIR / "airplay/build_airplay.sh").read_text()
        airplay_packager = (TOOLS_DIR / "airplay/package_feature.sh").read_text()
        for required in ("COMPONENTS.tsv", "debian", "nqptp", "shairport-sync", "ffmpeg", "tinyalsa"):
            self.assertIn(required, airplay_builder)
            self.assertIn(required, airplay_packager)

        common = TOOLS_DIR / "third-party-licenses"
        for required in (
            "RUNTIME-NOTICES.txt", "ONNX-Runtime-MIT.txt",
            "sherpa-onnx-Apache-2.0.txt", "SpeexDSP-COPYING.txt",
            "OpenSSL-copyright", "glibc-copyright", "gcc-runtime-copyright",
        ):
            self.assertTrue((common / required).is_file(), required)
        for feature in ("stt", "tts", "wakeword"):
            packager = (TOOLS_DIR / feature / "package_feature.sh").read_text()
            self.assertIn("COMMON_LICENSE_DIR", packager)
            self.assertIn("runtime_license_root", packager)
        assistant_packager = (TOOLS_DIR / "assistant/package_feature.sh").read_text()
        self.assertIn("OpenSSL-copyright", assistant_packager)
        self.assertIn("THIRD_PARTY_NOTICES.txt", assistant_packager)

        core = TOOLS_DIR / "initramfs/usr/local/share/licenses/libreecho-core"
        components = json.loads((core / "COMPONENTS.json").read_text())
        component_ids = {component["id"] for component in components["components"]}
        self.assertTrue({"busybox", "wpa-supplicant", "libnl", "musl", "tinyalsa", "libsodium", "mt8163-audio-fpga"}.issubset(component_ids))
        audio = next(component for component in components["components"] if component["id"] == "mt8163-audio-fpga")
        self.assertTrue(audio["included_in_public_artifact"])
        self.assertEqual(audio["redistribution_status"], "blocked")
        core_notice = (core / "THIRD_PARTY_NOTICES.md").read_text()
        self.assertIn("owner's", core_notice)
        self.assertIn("`system_a`", core_notice)
        self.assertIn("audio-capable candidate includes", core_notice)
        self.assertNotIn("public base therefore makes no speaker or microphone claim", core_notice)
        for required in (
            "GPL-2.0-only.txt", "Apache-2.0.txt", "wpa_supplicant-BSD.txt",
            "wireless-tools-copyright", "wireless-regdb-copyright",
            "musl-1.2.5-COPYRIGHT.txt", "libsodium-1.0.18-LICENSE.txt",
        ):
            self.assertTrue((core / required).is_file(), required)

    def test_public_core_runtime_is_rebuilt_from_locked_source(self) -> None:
        expected = {
            "busybox": (
                "3311dff32e746499f4df0d5df04d7eb396382d7e108bb9250e7b519b837043a4",
                "build_busybox.sh",
            ),
            "musl": (
                "a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4",
                "build_musl.sh",
            ),
            "wpa-supplicant": (
                "20df7ae5154b3830355f8ab4269123a87affdea59fe74fe9292a91d0d7e17b2f",
                "build_wpa_supplicant.sh",
            ),
        }
        for component, (archive_sha256, builder_name) in expected.items():
            component_dir = TOOLS_DIR / component
            lock = json.loads((component_dir / "SOURCE.lock").read_text())
            self.assertEqual(lock["source_sha256"], archive_sha256)
            builder = component_dir / builder_name
            self.assertTrue(builder.is_file(), builder)
            self.assertTrue(builder.stat().st_mode & 0o111, builder)
            builder_source = builder.read_text()
            self.assertIn("source_sha256", builder_source)
            self.assertIn("-ffile-prefix-map", builder_source)
            self.assertIn("source.json", builder_source)

        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        image_verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        for expected_argument in (
            "--expected-busybox-sha256",
            "--expected-musl-loader-sha256",
        ):
            self.assertIn(expected_argument, image_builder)
            self.assertIn(expected_argument, image_verifier)
        for obsolete_hash in (
            "d4c8fd2aea01abd851c703f39b29c0de748b2751e4e1a85cae570fa53ad8f4fb",
            "1063871174f1bd4f08f4d330e20b07aeb0820327ee739a4d8d1b644df842cb6b",
        ):
            self.assertNotIn(obsolete_hash, image_builder)
            self.assertNotIn(obsolete_hash, image_verifier)

        connectivity = TOOLS_DIR / "connectivity"
        connectivity_builder = (connectivity / "build_connectivity_helpers.sh").read_text()
        self.assertTrue((connectivity / "SOURCE.lock").is_file())
        for helper in (
            "wmt_configure", "wmt_responder", "wmt_bt_on",
            "wmt_stock_compat", "wmt_launcher",
        ):
            self.assertTrue((connectivity / f"{helper}.c").is_file())
            self.assertIn(helper, connectivity_builder)
        self.assertIn("GPL-2.0-only", connectivity_builder)

        audio_tools = TOOLS_DIR / "audio-tools"
        audio_lock = json.loads((audio_tools / "SOURCE.lock").read_text())
        self.assertEqual(
            audio_lock["source_sha256"],
            "dc75977453304fcce0b91cbfd2b27942641c93479f87898d230cdc440a042d4f",
        )
        self.assertEqual(
            audio_lock["patch_sha256"],
            "f63cacae35b0eb5291c8f4fa49c276c7aac3927426e529c50d74ab244c3ba7aa",
        )
        audio_builder = (audio_tools / "build_audio_tools.sh").read_text()
        for tool in ("tinyplay", "tinycap", "tinymix"):
            self.assertIn(tool, audio_builder)
        self.assertIn("tinyalsa-source.json", audio_builder)
        self.assertIn("--fuzz=0", audio_builder)
        self.assertIn(
            "/home/buildozer/aports/main/musl/src/musl-1.2.5",
            audio_builder,
        )
        self.assertIn(
            "grep -E '/home/|libreecho-tinyalsa-build'",
            audio_builder,
        )
        self.assertIn(
            "grep -Fvx \"$allowed_musl_provenance\"",
            audio_builder,
        )
        self.assertFalse(any((audio_tools / tool).exists() for tool in ("tinyplay", "tinycap", "tinymix")))

        pipeline = pipeline_text("build.sh")
        self.assertIn("build_connectivity_helpers.sh", pipeline)
        self.assertIn("build_audio_tools.sh", pipeline)
        self.assertNotIn('$INPUTS/connectivity-helpers', pipeline)
        self.assertNotIn('AUDIO_TOOLS_DIR="$TOOLS_DIR/audio-tools"', pipeline)
        self.assertNotIn('sha256sum -c SHA256SUMS', pipeline)
        self.assertIn('verify_pinned_input', pipeline)
        for product_field in (
            'product_git_head=', 'product_git_state=',
            'product_git_diff_sha256=', 'public_release_mode=',
        ):
            self.assertIn(product_field, pipeline)

    def test_busybox_builder_pins_utc_timezone(self) -> None:
        builder = (
            TOOLS_DIR / "busybox" / "build_busybox.sh"
        ).read_text()
        self.assertIn("export TZ=UTC", builder)

    def test_busybox_builder_sanitizes_host_linker_environment(self) -> None:
        builder = (
            TOOLS_DIR / "busybox" / "build_busybox.sh"
        ).read_text()
        self.assertIn("unset LD_LIBRARY_PATH", builder)

    def test_busybox_builder_allows_only_runtime_home_template(self) -> None:
        builder = (
            TOOLS_DIR / "busybox" / "build_busybox.sh"
        ).read_text()
        self.assertIn("grep -E '/home/|libreecho-busybox-build'", builder)
        self.assertIn("grep -Fvx '/home/%s'", builder)

    def test_wpa_builder_sanitizes_host_environment_before_extraction(self) -> None:
        builder = (
            TOOLS_DIR / "wpa-supplicant" / "build_wpa_supplicant.sh"
        ).read_text()
        self.assertIn("unset LD_LIBRARY_PATH", builder)
        self.assertLess(
            builder.index("unset LD_LIBRARY_PATH"),
            builder.index('tar -xf "$ARCHIVE"'),
        )

    def test_wpa_builder_emits_static_non_pie(self) -> None:
        builder = (
            TOOLS_DIR / "wpa-supplicant" / "build_wpa_supplicant.sh"
        ).read_text()
        self.assertRegex(builder, r'LDFLAGS=["\x27]-static -no-pie')
        self.assertIn("Type:[[:space:]]+EXEC", builder)

    def test_wpa_builder_requires_exported_linux_uapi_headers(self) -> None:
        builder = (
            TOOLS_DIR / "wpa-supplicant" / "build_wpa_supplicant.sh"
        ).read_text()
        self.assertIn("--kernel-headers DIR", builder)
        self.assertIn("KERNEL_HEADERS=", builder)
        self.assertIn("-idirafter $KERNEL_HEADERS", builder)
        self.assertIn("kernel_uapi_sha256", builder)
        self.assertNotIn("/usr/arm-linux-gnueabihf/include", builder)
        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("--wpa-source-metadata", image_builder)
        self.assertIn("wpa source provenance is missing or mismatched", verifier)

    def test_wpa_supplicant_prefers_nl80211_with_wext_fallback(self) -> None:
        config = (
            TOOLS_DIR / "wpa-supplicant" / "wpa_supplicant-2.10.config"
        ).read_text()
        builder = (
            TOOLS_DIR / "wpa-supplicant" / "build_wpa_supplicant.sh"
        ).read_text()
        source_lock = json.loads(
            (TOOLS_DIR / "wpa-supplicant" / "SOURCE.lock").read_text()
        )
        wifi = (TOOLS_DIR / "initramfs/libreecho-wifi").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("CONFIG_DRIVER_NL80211=y", config)
        self.assertIn("CONFIG_LIBNL32=y", config)
        self.assertIn("CONFIG_DRIVER_WEXT=y", config)
        self.assertNotIn("CONFIG_BGSCAN_SIMPLE=y", config)
        self.assertIn("le_hook wifi-profile-repair", wifi)
        self.assertNotIn("bgscan", wifi)
        self.assertNotIn("lidar", wifi)
        self.assertIn("--libnl-archive FILE", builder)
        self.assertIn("--config FILE", builder)
        self.assertIn("libnl_source_sha256", builder)
        self.assertIn('LIBNL_INC="$libnl_src/include"', builder)
        self.assertIn(
            'EXTRA_CFLAGS="$common_cflags -I$libnl_src/include', builder
        )
        self.assertIn("for tool in ar ranlib strip; do", builder)
        self.assertIn('AR="$wrappers/ar"', builder)
        self.assertIn('RANLIB="$wrappers/ranlib"', builder)
        self.assertIn('STRIP="$wrappers/strip"', builder)
        self.assertEqual(source_lock["drivers"], ["nl80211", "wext"])
        self.assertEqual(source_lock["libnl_version"], "3.11.0")
        self.assertEqual(
            source_lock["libnl_source_sha256"],
            "2a56e1edefa3e68a7c00879496736fdbf62fc94ed3232c0baba127ecfa76874d",
        )
        self.assertIn("-Dnl80211,wext", wifi)
        image_builder = (
            TOOLS_DIR / "build_recovery_image.py"
        ).read_text()
        self.assertIn("WPA_CONFIG_SHA256", image_builder)
        self.assertIn('wpa_metadata["drivers"] != ["nl80211", "wext"]', image_builder)
        self.assertIn('wpa_metadata["libnl_source_sha256"] != LIBNL_SOURCE_SHA256', image_builder)
        self.assertIn("LIBNL_SOURCE_SHA256", verifier)
        self.assertIn("--expected-wpa-supplicant-sha256", verifier)
        self.assertIn("expected_wpa_supplicant_sha256", verifier)
        self.assertIn(
            'source_record.get("libnl_source_sha256") != LIBNL_SOURCE_SHA256',
            verifier,
        )
        self.assertIn(
            'source_record.get("libnl_source_url") != LIBNL_SOURCE_URL',
            verifier,
        )

    def test_feature_policy_is_immutable_and_fail_closed(self) -> None:
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        pipeline = pipeline_text("build.sh")
        for source in (builder, verifier, updater, pipeline):
            self.assertIn("feature_policy", source)
        self.assertIn("--feature-policy", builder)
        self.assertIn("--expected-feature-policy", verifier)
        self.assertIn("/etc/libreecho/feature-policy", init)
        self.assertIn("feature exclusion requires --service-profile diagnostic", pipeline)
        self.assertIn('FEATURE_POLICY="${LIBREECHO_FEATURE_POLICY:-preserve}"', pipeline)

    def test_redistributable_policy_is_four_payloads_without_wakeword(self) -> None:
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        ota = (TOOLS_DIR / "ota/make_ota_bundle.py").read_text()
        for source in (builder, verifier, ota):
            self.assertIn("redistributable", source)
        self.assertIn("redistributable policy requires external AirPlay, TTS, STT, and assistant payloads", builder)
        self.assertIn("wakeword payload inputs are forbidden by feature_policy=redistributable", builder)
        self.assertIn("redistributable feature policy manifest mismatch", verifier)
        self.assertIn("preserve|redistributable|community-noncommercial|exclude", init)
        self.assertIn('if [ "$FEATURE_POLICY" = preserve ] ||', init)
        self.assertIn("ui-services-redistributable-without-wakeword", init)

    def test_community_noncommercial_policy_is_five_payloads_with_wakeword(self) -> None:
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        ota = (TOOLS_DIR / "ota/make_ota_bundle.py").read_text()
        for source in (builder, verifier, init, ota):
            self.assertIn("community-noncommercial", source)
        self.assertIn(
            "community-noncommercial policy requires external AirPlay, TTS, "
            "wakeword, STT, and assistant payloads",
            builder,
        )
        self.assertIn("community-noncommercial feature policy manifest mismatch", verifier)
        self.assertIn("ui-services-community-noncommercial-with-wakeword", init)

    def test_recovery_init_pin_matches_policy_source(self) -> None:
        init_hash = hashlib.sha256(
            (TOOLS_DIR / "initramfs/libreecho-init").read_bytes()
        ).hexdigest()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("/run/libreecho-control/runme", init)
        self.assertIn('b"/run/libreecho-control/runme"', builder)
        self.assertNotIn('b"/tmp/runme"', builder)
        self.assertIn('b"/run/libreecho-control/runme"', verifier)
        self.assertNotIn('b"/tmp/runme"', verifier)
        pins = {
            "build_recovery_image.py": "RECOVERY_INIT_SHA256",
            "verify_recovery_image.py": "INIT_SHA256",
        }
        for name, constant in pins.items():
            source = (TOOLS_DIR / name).read_text()
            self.assertIn(f'{constant} = "{init_hash}"', source)

    def test_pid1_traps_the_signals_busybox_reboot_sends(self) -> None:
        # Issue aslater3/LibreEcho#105: busybox halt/poweroff/reboot do their
        # work by signalling PID 1, assuming busybox init is there to catch it.
        # PID 1 here is this shell script, so without traps the signal is
        # discarded and `reboot` exits 0 having done nothing -- which reads as
        # success and made a documented recovery step a silent no-op.
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("signal_transition()", init)
        self.assertIn("trap 'signal_transition reboot'   TERM", init)
        self.assertIn("trap 'signal_transition reboot'   INT", init)
        self.assertIn("trap 'signal_transition halt'     USR1", init)
        self.assertIn("trap 'signal_transition poweroff' USR2", init)
        # Each signal maps to the matching forced transition.
        self.assertIn("$BB halt -f", init)
        self.assertIn("$BB poweroff -f", init)
        # The traps must be installed in the main shell, after the recovery
        # supervisor starts and before PID 1 parks in its idle loop.
        supervisor = init.index("log reboot-supervisor-started")
        installed = init.index("log reboot-signal-traps-installed")
        idle_loop = init.index("$BB sleep 3600 &")
        self.assertLess(supervisor, installed)
        self.assertLess(installed, idle_loop)

    def test_pid1_idle_loop_is_interruptible_by_a_trap(self) -> None:
        # A trap only runs between commands, so a foreground `sleep 3600` would
        # sit on the signal for up to an hour. Backgrounding the sleep and
        # waiting on it makes the transition immediate, because wait is
        # interruptible.
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("$BB sleep 3600 &\n    wait $!", init)
        self.assertNotIn("\n    $BB sleep 3600\ndone", init)

    def test_pid1_signal_delivery_harness(self) -> None:
        harness = TOOLS_DIR / "test_pid1_signal_transitions.py"
        result = subprocess.run(
            [sys.executable, str(harness)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for signal_name in ("TERM", "INT", "USR1", "USR2"):
            self.assertIn(f" {signal_name} ->", result.stdout)

    def test_health_confirm_restart_record_is_persistent(self) -> None:
        # Issue #41: the OTA health-confirm worker must leave persistent
        # evidence before forcing a reboot, so a worker restart is
        # distinguishable from a hardware watchdog reset.
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        # The record is written atomically to the persistent userdata
        # filesystem (not tmpfs) and synced before the reboot.
        self.assertIn("/data/libreecho/update/restart-record", init)
        self.assertIn("restart-record.tmp", init)
        self.assertIn("reason=ota-health-confirm-failed", init)
        # The failing check, attempt count, and slot state are recorded so the
        # restart can be triaged after the fact.
        self.assertIn("last_check=", init)
        self.assertIn("attempts=$attempt", init)
        self.assertIn("pending_slot=$pending_slot", init)
        self.assertIn("selected_slot=$selected_slot", init)
        # The state file reflects the restart so OTA status is truthful.
        self.assertIn("state=restarting", init)
        self.assertIn("detail=health-confirm-failed:$last_check", init)
        # The record must be written BEFORE the worker's reboot, not after.
        # Scope to the worker function: earlier unrelated reboot paths must
        # not satisfy the ordering check.
        worker_start = init.index("ota_health_confirm_worker()")
        # Slice to the function's own closing brace rather than a fixed byte
        # count: a fixed window silently falls out of scope as soon as the
        # worker grows, which turns an ordering assertion into a length test.
        worker_end = init.index("\n}", worker_start) + 2
        worker = init[worker_start:worker_end]
        restart_idx = worker.index("$BB reboot -f")
        record_idx = worker.index("/data/libreecho/update/restart-record")
        self.assertLess(record_idx, restart_idx)
        # libreecho-update status surfaces the persistent record.
        self.assertIn("restart-record", updater)
        self.assertIn("restart_record=1", updater)

    def test_ota_bundle_signs_redistributable_policy(self) -> None:
        from nacl.signing import SigningKey
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "production",
                "feature_policy": "redistributable",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
            }))
            output = root / "update.ota.tar"
            subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1",
                "--signing-key", str(private), "--public-key", str(public),
                "--service-profile", "production", "--feature-policy",
                "redistributable", "--update-channel", "dev", "--output", str(output),
            ], check=True, capture_output=True, text=True)
            with tarfile.open(output, "r:") as archive:
                manifest = archive.extractfile("manifest").read().decode()
            self.assertIn("feature_policy=redistributable\n", manifest)

    def test_ota_bundle_signs_community_noncommercial_policy(self) -> None:
        from nacl.signing import SigningKey
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "production",
                "feature_policy": "community-noncommercial",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
            }))
            output = root / "update.ota.tar"
            subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1",
                "--signing-key", str(private), "--public-key", str(public),
                "--service-profile", "production", "--feature-policy",
                "community-noncommercial", "--update-channel", "dev", "--output", str(output),
            ], check=True, capture_output=True, text=True)
            with tarfile.open(output, "r:") as archive:
                manifest = archive.extractfile("manifest").read().decode()
            self.assertIn("feature_policy=community-noncommercial\n", manifest)

    def test_ota_bundle_rejects_excluded_features_with_production_services(self) -> None:
        from nacl.signing import SigningKey
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "diagnostic",
                "feature_policy": "exclude",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
            }))
            result = subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1", "--signing-key", str(private),
                "--public-key", str(public), "--service-profile", "production",
                "--feature-policy", "exclude", "--update-channel", "dev", "--output", str(root / "update.ota.tar"),
            ], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("feature exclusion requires the diagnostic service profile", result.stderr)

    def test_ota_bundle_rejects_policy_not_bound_to_boot_manifest(self) -> None:
        from nacl.signing import SigningKey
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "production",
                "feature_policy": "preserve",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
            }))
            result = subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1", "--signing-key", str(private),
                "--public-key", str(public), "--service-profile", "production",
                "--feature-policy", "redistributable", "--update-channel", "dev",
                "--output", str(root / "update.ota.tar"),
            ], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("feature policy does not match build manifest", result.stderr)

    def test_stock_userspace_is_replaced_by_source_built_adbd(self) -> None:
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        for dead_name in (
            "sepolicy", "file_contexts.bin", "property_contexts",
            "service_contexts", "seapp_contexts", "selinux_version",
            "ueventd.rc", "ueventd.mt8163.rc",
        ):
            self.assertNotIn(dead_name, builder_source)
            self.assertNotIn(dead_name, verifier_source)
        self.assertNotIn("STOCK_FILES", builder_source)
        self.assertIn("copy_adbd", builder_source)
        self.assertIn('"source_license"', builder_source)
        self.assertIn("stock_userspace", verifier_source)

    def test_adbd_metadata_is_bound_to_update_channel(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "adbd"
            binary.write_bytes(b"test-adbd")
            metadata = root / "adbd-source.json"
            base = {
                "source": "AOSP platform/system/core", "source_url": "https://android.googlesource.com/platform/system/core",
                "source_commit": "a" * 40, "source_license": "Apache-2.0",
                "patch_sha256": "b" * 64, "compiler": "test", "kernel_headers": "exported-linux-uapi",
                "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "binary_size": binary.stat().st_size,
            }
            for channel, transport, tcp_port, listener in (
                ("dev", "usb-functionfs-and-tcp", 5555, True),
                ("stable", "usb-functionfs-only", 0, False),
            ):
                record = {**base, "transport": transport, "tcp_listener": listener, "tcp_port": tcp_port}
                metadata.write_text(json.dumps(record))
                builder.copy_adbd(binary, metadata, root / channel, {}, channel)
                with self.assertRaises(SystemExit):
                    builder.copy_adbd(binary, metadata, root / (channel + "-wrong"), {},
                                      "stable" if channel == "dev" else "dev")
            record["tcp_port"] = 2222
            metadata.write_text(json.dumps(record))
            with self.assertRaises(SystemExit):
                builder.copy_adbd(binary, metadata, root / "invalid", {}, "stable")

    def test_adbd_is_source_built_and_notice_bound(self) -> None:
        adbd_dir = TOOLS_DIR / "adbd"
        builder = adbd_dir / "build_adbd.sh"
        notice = adbd_dir / "NOTICE"
        source_lock = adbd_dir / "SOURCE.lock"
        self.assertTrue(builder.is_file())
        self.assertTrue(notice.is_file())
        self.assertTrue(source_lock.is_file())
        builder_text = builder.read_text()
        self.assertIn("ADBD_SOURCE", builder_text)
        self.assertIn("ADBD_SOURCE_COMMIT", builder_text)
        self.assertIn("-DADB_HOST=0", builder_text)
        self.assertIn("-DALLOW_ADBD_ROOT=1", builder_text)
        self.assertIn("-static", builder_text)
        self.assertIn("-ffile-prefix-map=", builder_text)
        self.assertIn("-fdebug-prefix-map=", builder_text)
        self.assertIn("--kernel-headers", builder_text)
        self.assertIn("--test-ffs-root", builder_text)
        self.assertIn('"kernel_headers": "exported-linux-uapi"', builder_text)
        self.assertNotIn('"kernel_headers": kernel_headers', builder_text)
        self.assertIn("libreecho-adbd-compat.h", builder_text)
        self.assertTrue((adbd_dir / "compat/libreecho-adbd-compat.h").is_file())
        self.assertNotIn("stock-root", builder_text)
        self.assertIn("Apache License", notice.read_text())
        self.assertIn("source_commit=", source_lock.read_text())

    def test_adbd_compat_header_coexists_with_kernel_uapi_prctl(self) -> None:
        # musl's <sys/prctl.h> re-declares struct prctl_mm_map and PR_*
        # macros that the exported kernel UAPI <linux/prctl.h> also defines,
        # and adb.c includes the UAPI header directly. The compat header is
        # force-included into every translation unit, so it must not pull in
        # musl's sys/prctl.h; it declares prctl() directly instead. A
        # reintroduction of that include breaks every musl-based adbd build
        # with a hard redefinition error (regression from the hosted public
        # build lane).
        adbd_dir = TOOLS_DIR / "adbd"
        compat = adbd_dir / "compat/libreecho-adbd-compat.h"
        compat_text = compat.read_text()
        self.assertNotIn("#include <sys/prctl.h>", compat_text)
        self.assertIn("int prctl(", compat_text)

    def test_pipeline_builds_adbd_without_stock_root(self) -> None:
        pipeline_root = pipeline_file("build.sh").parent
        source = (pipeline_root / "build.sh").read_text()
        self.assertIn("ADBD_BUILDER", source)
        self.assertIn("--adbd", source)
        self.assertIn("LIBREECHO_ADBD_KERNEL_HEADERS", source)
        self.assertIn("LIBREECHO_KERNEL_ZIMAGE_OVERRIDE", source)
        self.assertIn("LIBREECHO_AIRPLAY_PAYLOAD_OVERRIDE", source)
        self.assertIn("adopt_feature_payload", source)
        self.assertNotIn('"$INPUTS/stock-root-v184"', source)
        self.assertNotIn("--stock-root", source)

    def test_boot_envelope_is_generated_without_stock_input(self) -> None:
        generator = TOOLS_DIR / "generate_boot_envelope.py"
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        pipeline = pipeline_text("build.sh")
        self.assertTrue(generator.is_file())
        self.assertIn("--boot-envelope", builder)
        self.assertIn("--boot-envelope", verifier)
        self.assertIn("generate_boot_envelope.py", pipeline)
        self.assertNotIn("stock-boot-v184.img", pipeline)
        self.assertNotIn("--source-boot", builder)
        self.assertNotIn("--source-boot", verifier)

    def test_connectivity_image_contains_requirements_not_vendor_bytes(self) -> None:
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        init_source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        for source in (builder_source, verifier_source):
            self.assertNotIn("CONNECTIVITY_STOCK_FILES", source)
            self.assertNotIn("connectivity-stock-root", source)
            self.assertNotIn("system/vendor/bin/wmt_loader", source)
            self.assertNotIn("system/vendor/bin/wmt_launcher", source)
        self.assertNotIn("system/bin/linker", builder_source)
        self.assertIn("stock Android connectivity userspace remains embedded", verifier_source)
        self.assertIn('"vendor_delivery": "owner-device-local-extraction"', builder_source)
        self.assertIn("embedded_vendor_file_count", builder_source)
        self.assertIn("libreecho-vendor-import", init_source)
        self.assertIn("VENDOR_ASSETS_OK", init_source)
        self.assertLess(
            init_source.index("libreecho-vendor-import"),
            init_source.index("start_wifi_network_sequence"),
        )

    def test_audio_tools_are_source_built_and_gpu_input_wait_is_interruptible(self) -> None:
        tools = TOOLS_DIR / "audio-tools"
        self.assertTrue((tools / "build_audio_tools.sh").is_file())
        self.assertTrue((tools / "SOURCE.lock").is_file())
        self.assertTrue((tools / "tinyalsa-mt8163.patch").is_file())
        self.assertFalse(any((tools / name).exists() for name in ("tinyplay", "tinycap", "tinymix")))
        pipeline_build = pipeline_text("build.sh")
        self.assertIn("--tinyplay", pipeline_build)
        self.assertIn("--tinymix", pipeline_build)
        gpufreq = (
            TOOLS_DIR.parent.parent
            / "drivers/misc/mediatek/base/power/mt8163/mt_gpufreq.c"
        ).read_text()
        self.assertIn("wait_event_interruptible(mt_gpufreq_input_boost_wq", gpufreq)
        self.assertNotIn("set_current_state(TASK_INTERRUPTIBLE)", gpufreq)
        self.assertIn("wake_up_process(mt_gpufreq_up_task)", gpufreq)

        spi_pcm = (
            TOOLS_DIR.parent.parent
            / "sound/soc/mediatek/mt_soc_audio_8163_amzn/amzn-spi-pcm"
            / "amzn-mt-spi-pcm.c"
        ).read_text()
        self.assertIn("struct device *dma_dev = rtd->platform->dev", spi_pcm)
        self.assertIn("dma_dev->coherent_dma_mask = DMA_BIT_MASK(64)", spi_pcm)
        self.assertIn("SNDRV_DMA_TYPE_DEV, dma_dev", spi_pcm)

    def test_shared_audio_engine_starts_dma_before_releasing_amp(self) -> None:
        engine = TOOLS_DIR / "airplay/audio_engine.c"
        source = engine.read_text()
        self.assertIn("#define PERIOD_SIZE 2048U", source)
        self.assertIn(".start_threshold = 1U", source)
        # DMA starts after amp power-up and before unmute on every path. A
        # start for local audio queues a silent lead-in first (Platform#325),
        # so its unmute follows the lead-in write; AirPlay and Sendspin starts
        # queue the first period before the later, non-lead unmute.
        power_amp = source.index("power_output_controls(card)")
        lead_write = source.index("pcm_writei(pcm, output_lead_silence,")
        lead_unmute = source.index("unmute_output_controls(card)")
        self.assertLess(power_amp, lead_write)
        self.assertLess(lead_write, lead_unmute)
        unmute = source.rindex("unmute_output_controls(card)")
        for first_write_call in ("started = write_period(pcm, output, &reference,",
                                 "started = sendspin_write_and_account("):
            first_write = source.index(first_write_call)
            self.assertLess(power_amp, first_write)
            self.assertLess(first_write, unmute)
        self.assertIn(
            "ready = prepare_initial_period(sources, root, output, &dynamics,",
            source,
        )
        self.assertIn(
            "const size_t bytes = PERIOD_SIZE * OUTPUT_CHANNELS * sizeof(int16_t);",
            source,
        )
        self.assertIn("pcm_writei(pcm, samples, PERIOD_SIZE)", source)
        self.assertIn(
            "le_aec_reference_publish(reference, samples, PERIOD_SIZE",
            source,
        )
        self.assertIn("(void)disable_output_controls(card);", source)

    def test_shared_audio_engine_builds_puffin_priority_bus(self) -> None:
        engine = (TOOLS_DIR / "airplay/audio_engine.c").read_text()
        producer = (TOOLS_DIR / "airplay/airplay_audio.c").read_text()
        downmix = (TOOLS_DIR / "airplay/puffin_downmix.h").read_text()

        self.assertIn('"media", "system", "announcement", "alarm", "airplay-media"', engine)
        self.assertIn("#define MEDIA_DUCK_Q15 8231", engine)
        subprocess.run([sys.executable, str(TOOLS_DIR / "airplay/test_airplay_session_dsp.py")],
                       check=True, timeout=90)
        self.assertIn("puffin_render_mono(dynamics, mixed)", engine)
        self.assertIn('#define LED_SOCKET "/run/libreecho/led.sock"', engine)
        self.assertIn('\\"owner\\":\\"announcement\\"', engine)
        self.assertIn("sync_announcement_led(sources", engine)
        self.assertIn("errno != EINPROGRESS && errno != EAGAIN", engine)
        self.assertIn("poll(&pollfd, 1, 0)", engine)
        self.assertIn("getsockopt(fd, SOL_SOCKET, SO_ERROR", engine)
        self.assertIn("#define VISUALIZER_FRAME_PERIODS 1U", engine)
        self.assertIn('\\"cmd\\":\\"visualizer\\"', engine)
        # The visualizer frame is emitted by the shared music-features
        # formatter (the mandatory visualizer-producer contract); the engine
        # delegates to it rather than hand-rolling the frame JSON.
        self.assertIn("music_features_format_frame(", engine)
        self.assertIn(
            '\\"action\\":\\"frame\\"',
            (TOOLS_DIR / "airplay/music_features.h").read_text(),
        )
        self.assertIn('\\"action\\":\\"stop\\"', engine)
        self.assertIn('\\"owner\\":\\"music\\"', engine)
        self.assertIn("process_music_visualizer(&visualizer, sources", engine)
        self.assertIn("higher_priority_active(sources)", engine)
        self.assertIn("sources[SOURCE_MEDIA].received == 0", engine)
        analyzer = (TOOLS_DIR / "airplay/audio_visualizer.c").read_text()
        analyzer_header = (
            TOOLS_DIR / "airplay/audio_visualizer.h"
        ).read_text()
        self.assertIn("#define AUDIO_VISUALIZER_BANDS 12U", analyzer_header)
        self.assertIn("static const struct band_coefficients", analyzer)
        self.assertIn("FILTER_INPUT_SHIFT 8", analyzer)
        self.assertNotIn("sin(", analyzer)
        status = (TOOLS_DIR / "airplay/playback_status.c").read_text()
        self.assertIn('"%s/status.json"', status)
        self.assertIn("rename(status->temporary_path, status->path)", status)
        self.assertIn("status->last_mask == bus_mask", status)
        self.assertIn("fchmod(fd, 0644)", status)
        self.assertNotIn("metadata", status.lower())
        airplay_builder = (
            TOOLS_DIR / "airplay/build_airplay.sh"
        ).read_text()
        self.assertIn('"$AUDIO_VISUALIZER_SOURCE"', airplay_builder)
        self.assertIn('"$PLAYBACK_STATUS_SOURCE"', airplay_builder)
        runtime_check = (
            TOOLS_DIR / "airplay/runtime_check_root.sh"
        ).read_text()
        self.assertIn("AIRPLAY_RUNTIME_AUDIO_STATUS_MISSING", runtime_check)
        self.assertIn("AIRPLAY_RUNTIME_LED_SOCKET_NOT_BOUND", runtime_check)
        self.assertIn('DEFAULT_MEDIA_FIFO "/run/libreecho-audio/airplay-media.pcm"', producer)
        self.assertNotIn("pcm_open(", producer)
        self.assertIn("#define PUFFIN_OUTPUT_TRIM_Q15 46341", downmix)
        self.assertIn("#define PUFFIN_OUTPUT_CEILING 32767", downmix)
        self.assertIn("struct puffin_dynamics", downmix)
        self.assertIn("(int32_t)samples[frame * 2]", downmix)
        self.assertIn("(int32_t)samples[frame * 2 + 1]", downmix)
        self.assertIn("mixed /= 2", downmix)
        self.assertIn("PUFFIN_OUTPUT_CEILING << 15", downmix)
        self.assertIn("samples[frame * 2] = mono", downmix)
        self.assertIn("samples[frame * 2 + 1] = mono", downmix)

    def test_airplay_media_waits_for_master_ack_and_uses_unity_gain(self) -> None:
        subprocess.run([sys.executable, str(TOOLS_DIR / "airplay/test_airplay_volume_contract.py")],
                       check=True, timeout=90)

    def test_airplay_shairport_hooks_reject_stale_sessions(self) -> None:
        for name in ("test_airplay_hook_identity.py", "test_airplay_hook_lock_priority.py",
                     "test_shairport_hook_patch.py"):
            subprocess.run([sys.executable, str(TOOLS_DIR / "airplay" / name)],
                           check=True, timeout=90)

    def test_puffin_speaker_profile_matches_stock_dump(self) -> None:
        kernel = TOOLS_DIR.parent.parent
        codec = (kernel / "sound/soc/codecs/tlv320aic32x4.c").read_text()
        match = re.search(
            r"static const u8 puffin_ext_speaker_biquad\[\] = \{(.*?)\};",
            codec,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        profile = bytes(int(value) for value in re.findall(r"\d+", match.group(1)))
        self.assertEqual(len(profile), 117)
        self.assertEqual(
            hashlib.sha256(profile).hexdigest(),
            "cd2d86f0ab713efa842420d08bf92149e4d610ce2090847e2308eb088ba84610",
        )
        self.assertIn("pConfigRegs = biquad_settings_regs", codec)

        platform = (
            kernel
            / "sound/soc/mediatek/mt_soc_audio_8163_amzn"
            / "mt_soc_pcm_dl1_i2s0Dl1.c"
        ).read_text()
        prepare = platform.split(
            "static void mtk_I2S0dl1_board_prepare(void)", 1
        )[1].split("static void mtk_I2S0dl1_board_start(void)", 1)[0]
        self.assertIn("AudDrv_GPIO_DACMUX_Select(0)", prepare)
        self.assertNotIn("AudDrv_GPIO_DACMUX_Select(1)", prepare)

    def test_relink_builders_remap_temporary_source_paths(self) -> None:
        airplay_builder = (TOOLS_DIR / "airplay/build_airplay.sh").read_text()
        self.assertIn(
            "-ffile-prefix-map=$work=/usr/src/libreecho-airplay",
            airplay_builder,
        )
        self.assertIn(
            "-fdebug-prefix-map=$work=/usr/src/libreecho-airplay",
            airplay_builder,
        )
        self.assertIn('"$ffmpeg_source/config.h" "$work"', airplay_builder)
        self.assertIn(
            "--disable-avdevice --disable-avfilter --disable-postproc --disable-swscale",
            airplay_builder,
        )
        self.assertIn(
            '"install-lib${library}-static"',
            airplay_builder,
        )
        self.assertIn(
            '"install-lib${library}-headers"',
            airplay_builder,
        )
        self.assertIn(
            '"install-lib${library}-pkgconfig"',
            airplay_builder,
        )
        self.assertNotIn(
            'make DESTDIR="$SYSROOT" install-libs install-headers',
            airplay_builder,
        )
        # The pinned dependency sysroot is immutable on the runner.  FFmpeg's
        # static install writes DESTDIR into the sysroot, so the builder must
        # stage a writable build-local copy and never write into the pinned input.
        self.assertIn('work_sysroot="$work/sysroot"', airplay_builder)
        self.assertIn('cp -a -- "$SYSROOT" "$work_sysroot"', airplay_builder)
        self.assertIn('chmod -R u+w -- "$work_sysroot"', airplay_builder)
        self.assertIn('SYSROOT="$work_sysroot"', airplay_builder)
        # A symlinked sysroot argument must be rejected: cp -a would preserve
        # the link and the recursive chmod would make the pinned tree writable.
        self.assertIn(
            '[[ -d "$SYSROOT" && ! -L "$SYSROOT" ]]', airplay_builder
        )
        self.assertIn(
            '[[ -d "$work_sysroot" && ! -L "$work_sysroot" ]]', airplay_builder
        )
        self.assertIn(
            'before.replace(work, "/usr/src/libreecho-airplay")',
            airplay_builder,
        )
        assistant_builder = (TOOLS_DIR / "assistant/build_curl.sh").read_text()
        self.assertIn(
            "-ffile-prefix-map=$work=/usr/src/libreecho-curl",
            assistant_builder,
        )
        self.assertIn(
            "-fdebug-prefix-map=$work=/usr/src/libreecho-curl",
            assistant_builder,
        )

    def test_connectivity_helper_pins_match_source_built_outputs(self) -> None:
        expected = {
            "sbin/wmt_configure": (
                25744,
                "e0ff85f0ac2cb2b98718556470444cafd1fcd8865cdba27aa67e2c7d7a3303e0",
            ),
            "sbin/wmt_responder": (
                21648,
                "46170ddc1d1ddf21a85ec16df129aac47a258a439bc9e6ed061d1e5942aa48eb",
            ),
            "sbin/wmt_bt_on": (
                21648,
                "985320b270149cd27bc59d7f34d0da829817f225a4e712037633517c843cc745",
            ),
            "sbin/wmt_stock_compat": (
                21648,
                "7e3afe31b706029ebf6e271f5cda6e3880cfc5b184abb052a190662759708c87",
            ),
            "sbin/wmt_launcher": (
                21648,
                "65cb5c0c49bb61aec657c114cf67269e398bf41ff7b70a4abb8eb0ec36ff2c99",
            ),
        }
        builder_pins = {
            target: (specification[1], specification[2])
            for target, specification in builder.CONNECTIVITY_HELPERS.items()
        }
        self.assertEqual(builder_pins, expected)
        self.assertEqual(verifier.CONNECTIVITY_HELPERS, expected)
        self.assertEqual(
            sum(int(item["size"]) for item in builder.CONNECTIVITY_ASSET_REQUIREMENTS.values()),
            552507,
        )
        self.assertEqual(
            sum(int(item["size"]) for item in verifier.CONNECTIVITY_ASSET_REQUIREMENTS.values()),
            552507,
        )

    def test_network_tools_are_pinned_and_manual_only(self) -> None:
        builder_script = TOOLS_DIR / "network-tools/build_wireless_tools.sh"
        self.assertTrue(builder_script.is_file())
        self.assertTrue(os.access(builder_script, os.X_OK))
        lock = json.loads((TOOLS_DIR / "network-tools/SOURCE.lock").read_text())
        self.assertEqual(lock["version"], "30~pre9")
        self.assertEqual(
            lock["source_sha256"],
            "abd9c5c98abf1fdd11892ac2f8a56737544fe101e1be27c6241a564948f34c63",
        )
        builder_source = builder_script.read_text()
        self.assertIn("--archive FILE", builder_source)
        self.assertIn("--kernel-headers DIR", builder_source)
        self.assertIn("--native-root DIR", builder_source)
        self.assertIn("wireless-tools-source.json", builder_source)
        self.assertIn("wireless-tools-COPYING", builder_source)
        self.assertIn("-static -no-pie", builder_source)
        self.assertIn("Type:[[:space:]]+EXEC", builder_source)
        self.assertIn(
            "/home/buildozer/aports/main/musl/src/musl-1.2.5",
            builder_source,
        )
        self.assertIn("grep -Fvx", builder_source)
        self.assertIn("'/home/'", builder_source)
        self.assertIn("'libreecho-wireless-tools-build'", builder_source)
        self.assertNotIn("curl --fail", builder_source)
        regdb_builder = TOOLS_DIR / "network-tools/wireless-regdb/build_wireless_regdb.sh"
        self.assertTrue(regdb_builder.is_file())
        self.assertTrue(os.access(regdb_builder, os.X_OK))
        regdb_lock = json.loads((regdb_builder.parent / "SOURCE.lock").read_text())
        self.assertEqual(regdb_lock["version"], "2025.10.07")
        self.assertEqual(
            regdb_lock["source_sha256"],
            "d4c872a44154604c869f5851f7d21d818d492835d370af7f58de8847973801c3",
        )
        self.assertIn("regulatory.db.p7s", regdb_builder.read_text())
        sodium_builder = TOOLS_DIR / "ota/build_libsodium.sh"
        self.assertTrue(sodium_builder.is_file())
        self.assertTrue(os.access(sodium_builder, os.X_OK))
        sodium_lock = json.loads((TOOLS_DIR / "ota/SOURCE.lock").read_text())
        self.assertEqual(sodium_lock["version"], "1.0.18")
        self.assertEqual(
            sodium_lock["source_sha256"],
            "d59323c6b712a1519a5daf710b68f5e7fde57040845ffec53850911f10a5d4f4",
        )
        pipeline_build = pipeline_text("build.sh")
        pipeline_status = pipeline_text("status.sh")
        pipeline_flash = pipeline_text("flash.sh")
        self.assertIn("build_wireless_tools.sh", pipeline_build)
        self.assertIn("--iwconfig", pipeline_build)
        self.assertIn("--iwconfig-source-metadata", pipeline_build)
        self.assertIn("--expected-iwconfig-sha256", pipeline_status)
        self.assertIn("--expected-iwconfig-sha256", pipeline_flash)
        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("--iwconfig-source-metadata", image_builder)
        self.assertIn("wireless-tools-COPYING", image_builder)
        self.assertIn("wireless-tools-COPYING", verifier)

    def test_ssh_uses_deferred_webui_auth_and_packages_scp_server(self) -> None:
        dropbear_builder = TOOLS_DIR / "ssh/build_dropbear.sh"
        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        image_verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        supervisor = (TOOLS_DIR / "ssh/libreecho-ssh.init").read_text()
        recovery_init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        auth_source = (TOOLS_DIR / "ssh/libreecho-auth.c").read_text()
        localoptions = (TOOLS_DIR / "ssh/localoptions.h").read_text()
        patch_source = (TOOLS_DIR / "ssh/patches/0002-webui-users-password-auth.patch").read_text()
        self.assertIn('PROGRAMS="dropbear dropbearkey scp"', dropbear_builder.read_text())
        self.assertIn("dbutil.o", patch_source)
        self.assertIn("scp_sha256", dropbear_builder.read_text())
        self.assertIn('"usr/bin/scp"', image_builder)
        self.assertIn('"usr/bin/scp"', image_verifier)
        self.assertIn("--expected-scp-sha256", image_verifier)
        self.assertNotIn("--ssh-root-password-hash", image_builder)
        self.assertNotIn("/etc/shadow", image_builder)
        self.assertNotIn('"root_login": True', image_builder)
        self.assertIn('"authentication": "webui-users-sha256"', image_builder)
        self.assertIn('"privilege_policy": "non-root-ephemeral-users"', image_builder)
        self.assertIn("/data/libreecho/config/users", supervisor)
        self.assertIn("waiting-for-valid-webui-users", supervisor)
        self.assertIn("stop_dropbear", supervisor)
        self.assertIn("-t ed25519", supervisor)
        self.assertIn('name == "root"', supervisor)
        self.assertIn('name == "."', supervisor)
        self.assertIn('name == ".."', supervisor)
        self.assertIn('STATE_ROOT=/run/libreecho-ssh', supervisor)
        self.assertIn('chmod 0700 "$STATE_ROOT"', supervisor)
        self.assertIn('uid_map="$STATE_ROOT/uids"', supervisor)
        self.assertIn('known[tolower($1)] = $2', supervisor)
        self.assertIn('printf "%s:%d\\n", tolower($1), known[tolower($1)] >> map', supervisor)
        self.assertIn('>/run/libreecho-ssh/keygen.log 2>&1', supervisor)
        self.assertIn('>/run/libreecho-ssh/dropbear.log 2>&1', supervisor)
        self.assertIn('/run/libreecho-control/runme', recovery_init)
        self.assertNotIn('/tmp/runme.active', recovery_init)
        self.assertNotIn('/tmp/result', recovery_init)
        self.assertIn('chmod 0700 /run/libreecho-control', recovery_init)
        self.assertIn('strcmp(folded, "root") == 0', auth_source)
        self.assertIn('strcmp(folded, ".") == 0', auth_source)
        self.assertIn('memset(&users[users_count]', auth_source)
        self.assertIn("digest[i] =", auth_source)
        self.assertIn("web_users_file_ready()", recovery_init)
        self.assertIn("web_listen=0.0.0.0:8080", recovery_init)
        self.assertNotIn("[ ! -x /etc/init.d/libreecho-ssh.init ] ||", recovery_init)
        sync_accounts = supervisor.split("sync_accounts()", 1)[1].split("dropbear_running()", 1)[0]
        self.assertIn('chmod 0711 "$HOME_ROOT"', sync_accounts)
        self.assertIn('cmp -s "$account_tmp" "$account_list"', sync_accounts)
        self.assertIn("old_username", sync_accounts)
        self.assertNotIn('$BB rm -rf "$HOME_ROOT"', sync_accounts)
        self.assertIn("scp", image_verifier)
        self.assertIn("DROPBEAR_SVR_PUBKEY_AUTH 0", localoptions)


class VendorAssetContractTests(unittest.TestCase):
    def test_local_asset_contract_is_shared_and_contains_no_payload(self) -> None:
        expected = {
            "ROMv2_lm_patch_1_0_hdr.bin": {
                "source": "etc/firmware/ROMv2_lm_patch_1_0_hdr.bin",
                "mode": 0o644, "size": 127596,
                "sha256": "36d7edc7095f4cdfdaaa9c67061cf079199a55be85ab76ce82c9e9bcb34824a2",
            },
            "ROMv2_lm_patch_1_1_hdr.bin": {
                "source": "etc/firmware/ROMv2_lm_patch_1_1_hdr.bin",
                "mode": 0o644, "size": 50952,
                "sha256": "cabdb842d354dd123d2d3d939f06304c1cfb045f407b5880444be326ded16d8d",
            },
            "WIFI_RAM_CODE_8163": {
                "source": "etc/firmware/WIFI_RAM_CODE_8163",
                "mode": 0o644, "size": 373840,
                "sha256": "9669cc9b03cfdc5e8fd4fd6e14c4c4050e8c196738ca4707eea12f14a6a8e64c",
            },
            "WMT_SOC.cfg": {
                "source": "etc/firmware/WMT_SOC.cfg",
                "mode": 0o644, "size": 119,
                "sha256": "302bd4462de99c028c04092e561c1500d65582ce42a93c4c72ccae6e2c99013d",
            },
        }
        verifier_expected = {
            name: {key: value for key, value in record.items() if key != "mode"}
            for name, record in expected.items()
        }
        self.assertEqual(builder.CONNECTIVITY_ASSET_REQUIREMENTS, expected)
        self.assertEqual(verifier.CONNECTIVITY_ASSET_REQUIREMENTS, verifier_expected)
        specification = TOOLS_DIR / "initramfs/vendor-assets/mt8163-v181-stock-v1.tsv"
        expected_text = "".join(
            f"{record['sha256']}|{record['size']}|{record['source']}|{name}\n"
            for name, record in expected.items()
        )
        self.assertEqual(specification.read_text(), expected_text)

    def test_vendor_importer_is_externally_pinned(self) -> None:
        importer = TOOLS_DIR / "initramfs/libreecho-vendor-import"
        actual = hashlib.sha256(importer.read_bytes()).hexdigest()
        self.assertEqual(builder.CONNECTIVITY_IMPORTER_SHA256, actual)
        self.assertEqual(verifier.CONNECTIVITY_IMPORTER_SHA256, actual)

    def test_every_shipped_vendor_spec_is_wired_into_every_owner(self) -> None:
        """A spec present in the repository but absent from an owner's inventory
        never reaches a device: the builder stages only what its map lists, and
        the verifier rejects a member it does not expect. v3 shipped that way,
        and a device carrying that stock revision kept failing the import with
        UNKNOWN_COMPATIBLE_SET even though the fix was merged.

        The builder's staging map is function-local, so its source is checked
        textually; the verifier's two maps are module-level and checked directly.
        """
        shipped = sorted(
            path.name
            for path in (TOOLS_DIR / "initramfs/vendor-assets").glob(
                "mt8163-v181-stock-v*.tsv"
            )
        )
        self.assertTrue(shipped, "no shipped vendor specifications found")
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        for name in shipped:
            member = f"vendor-assets/{name}"
            self.assertIn(
                member, builder_source, f"{member} is not staged by the image builder"
            )
            self.assertIn(
                member, verifier.OVERLAY_FILES, f"{member} missing from OVERLAY_FILES"
            )
            self.assertIn(
                member, verifier.OVERLAY_TARGETS, f"{member} missing from OVERLAY_TARGETS"
            )
            self.assertEqual(
                verifier.OVERLAY_TARGETS[member],
                f"etc/libreecho/vendor-assets/{name}",
                f"{member} overlay target disagrees with its member path",
            )

    def test_vendor_firmware_policy_documents_no_redistribution(self) -> None:
        policy = TOOLS_DIR / "initramfs/vendor-assets/README.md"
        text = policy.read_text()
        self.assertIn("not distributed", text)
        self.assertIn("does not grant redistribution rights", text)
        self.assertIn("read-only system_a", text)

    def test_data_contract_file_allowlist_rejects_directories(self) -> None:
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        file_only = (
            "https-cert.pem", "https-key.pem", "users.sessions",
            "radio-stations.json",
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "data"
            config = data_root / "libreecho/config"
            config.mkdir(parents=True)
            environment = {
                **os.environ,
                "LIBREECHO_DATA_TEST_MODE": "1",
                "DATA_ROOT": str(data_root),
            }
            for name in file_only:
                path = config / name
                path.mkdir()
                result = subprocess.run(
                    ["/bin/sh", str(cleanup)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(result.returncode, 2, name)
                path.rmdir()
                path.write_text("file")
                result = subprocess.run(
                    ["/bin/sh", str(cleanup)], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(result.returncode, 0, name)

    def test_data_contract_knows_the_news_cache(self) -> None:
        """#121: the web UI's news cache files are known, not merely tolerated."""
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "data"
            update = data_root / "libreecho/update"
            update.mkdir(parents=True)
            names = ("news-cache.json", "news-cache.json.tmp", "news-cache.json.bak", "news-status",
                     "news-status.tmp", "news-status.bak", "news-download.tmp")
            for name in names:
                (update / name).write_text("x")
            result = subprocess.run(["/bin/sh", str(cleanup)],
                                    env={**os.environ, "LIBREECHO_DATA_TEST_MODE": "1", "DATA_ROOT": str(data_root)},
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("DATA_CLEANUP_TOLERATED", result.stderr)
            for name in names:
                self.assertTrue((update / name).exists(), name)

    def test_data_cleanup_keeps_failure_logs_for_the_rollback(self) -> None:
        """#394: the logs reconcile preserves must outlive the next boot."""
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "data"
            logs = data_root / "libreecho/logs"
            logs.mkdir(parents=True)
            (logs / "reconcile-failure.log").write_text("evidence\n")
            result = subprocess.run(
                ["/bin/sh", str(cleanup)],
                env={**os.environ, "LIBREECHO_DATA_TEST_MODE": "1",
                     "DATA_ROOT": str(data_root)},
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("DATA_CLEANUP_REMOVED=libreecho/logs", result.stdout)
            self.assertNotIn("DATA_CLEANUP_TOLERATED=libreecho/logs", result.stderr)
            self.assertEqual((logs / "reconcile-failure.log").read_text(), "evidence\n")

    def test_data_cleanup_still_removes_a_non_directory_logs_path(self) -> None:
        """#394: only a plain logs directory is kept; a link or file goes."""
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        for shape in ("symlink", "file"):
            with self.subTest(shape=shape), tempfile.TemporaryDirectory() as temporary:
                data_root = Path(temporary) / "data"
                outside = Path(temporary) / "outside"
                outside.mkdir()
                (outside / "keep").write_text("not userdata\n")
                (data_root / "libreecho").mkdir(parents=True)
                logs = data_root / "libreecho/logs"
                if shape == "symlink":
                    logs.symlink_to(outside)
                else:
                    logs.write_text("stray\n")
                result = subprocess.run(
                    ["/bin/sh", str(cleanup)],
                    env={**os.environ, "LIBREECHO_DATA_TEST_MODE": "1",
                         "DATA_ROOT": str(data_root)},
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("DATA_CLEANUP_REMOVED=libreecho/logs", result.stdout)
                self.assertIn("DATA_CLEANUP_OK", result.stdout)
                self.assertFalse(logs.exists() or logs.is_symlink())
                self.assertEqual((outside / "keep").read_text(), "not userdata\n")

    def test_data_contract_keeps_owner_local_services(self) -> None:
        """#170: /data/libreecho/local is the owner's; never cleaned or fatal."""
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "data"
            local = data_root / "libreecho/local"
            (local / "services/dropbear").mkdir(parents=True)
            (local / "bin").mkdir()
            (local / "enabled").write_text("")
            run = local / "services/dropbear/run"
            run.write_text("#!/bin/sh\nexec /data/libreecho/local/bin/dropbear -F\n")
            run.chmod(0o755)
            (local / "bin/dropbear").write_bytes(b"\x7fELF-fake")
            (local / "etc").mkdir()
            os.symlink("../bin/dropbear", local / "etc/dropbear-link")
            (local / ".boot-guard").write_text("1\n")
            environment = {**os.environ, "LIBREECHO_DATA_TEST_MODE": "1", "DATA_ROOT": str(data_root)}

            def snapshot(root: Path) -> dict[str, bytes]:
                out = {}
                for path in sorted(root.rglob("*")):
                    key = str(path.relative_to(root))
                    out[key] = (b"link:" + os.readlink(path).encode()) if path.is_symlink() else (
                        path.read_bytes() if path.is_file() else b"dir")
                return out

            before = snapshot(local)
            result = subprocess.run(["/bin/sh", str(cleanup)], env=environment,
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("DATA_CLEANUP_UNKNOWN", result.stderr)
            self.assertEqual(snapshot(local), before, "local/ contents must be untouched")

            # A mistaken shape is reported but must not fail the contract.
            shutil.rmtree(local)
            os.symlink("/tmp", local)
            result = subprocess.run(["/bin/sh", str(cleanup)], env=environment,
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DATA_CLEANUP_TOLERATED=libreecho/local", result.stderr)
            local.unlink()
            local.write_text("not a directory")
            result = subprocess.run(["/bin/sh", str(cleanup)], env=environment,
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DATA_CLEANUP_TOLERATED=libreecho/local", result.stderr)

            # The cleanup never creates local/; an unknown sibling directory is
            # reported and preserved like any other unrecognised userdata.
            local.unlink()
            result = subprocess.run(["/bin/sh", str(cleanup)], env=environment,
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(local.exists())
            (data_root / "libreecho/localx").mkdir()
            result = subprocess.run(["/bin/sh", str(cleanup)], env=environment,
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DATA_CLEANUP_TOLERATED=libreecho/localx", result.stderr)

    def test_ui_startup_services_are_built_packaged_and_verified(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        for binary, script, service in (
            ("libreecho-buttond", "libreecho-buttond.init", "buttond"),
            ("libreecho-radiod", "libreecho-radiod.init", "radiod"),
        ):
            for source in (bundle, builder, verifier_source):
                self.assertIn(binary, source)
                self.assertIn(script, source)
            self.assertIn(f" {service} ", init)

    def test_missing_local_voice_stack_cannot_confirm_ota(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        health = init[init.index("    voice_stack_absent()"):init.index(
            "    ota_health_services_ready()"
        )]
        self.assertIn("custom|home-assistant)", health)
        self.assertIn(
            'log "ota-health-voice-stack-absent-remote:$vp_mode"', health
        )
        self.assertIn("local|'')", health)
        self.assertIn(
            'log "ota-health-voice-stack-missing-local:${vp_mode:-unknown}"',
            health,
        )
        self.assertIn("ota-health-voice-stack-mode-invalid", health)

    def test_verifier_requires_wlan_firmware_compatibility_path(self) -> None:
        expected = {"etc/firmware": "../lib/firmware"}
        entries = {
            "etc": verifier.Entry("etc", stat.S_IFDIR | 0o755, 0, 0, 0, b""),
            "etc/firmware": verifier.Entry(
                "etc/firmware", stat.S_IFLNK | 0o777, 0, 0, 0, b"../lib/firmware"
            ),
            "lib": verifier.Entry("lib", stat.S_IFDIR | 0o755, 0, 0, 0, b""),
            "lib/firmware": verifier.Entry(
                "lib/firmware", stat.S_IFDIR | 0o755, 0, 0, 0, b""
            ),
        }
        verifier.validate_connectivity_runtime_symlinks(entries, {"symlinks": expected})

        with self.assertRaises(SystemExit):
            verifier.validate_connectivity_runtime_symlinks(
                {name: entry for name, entry in entries.items() if name != "etc/firmware"},
                {"symlinks": expected},
            )
        with self.assertRaises(SystemExit):
            verifier.validate_connectivity_runtime_symlinks(
                {**entries, "etc/firmware": verifier.Entry(
                    "etc/firmware", stat.S_IFLNK | 0o777, 0, 0, 0, b"../tmp"
                )},
                {"symlinks": expected},
            )
        with self.assertRaises(SystemExit):
            verifier.validate_connectivity_runtime_symlinks(
                {**entries, "etc/firmware": verifier.Entry(
                    "etc/firmware", stat.S_IFLNK | 0o755, 0, 0, 0,
                    b"../lib/firmware"
                )},
                {"symlinks": expected},
            )
        with self.assertRaises(SystemExit):
            verifier.validate_connectivity_runtime_symlinks(
                {name: entry for name, entry in entries.items() if name != "lib/firmware"},
                {"symlinks": expected},
            )

    def test_manifest_comparison_rejects_boolean_for_integer(self) -> None:
        expected = {
            "patch": {
                "header": "8a00",
                "route": "21000ef0",
                "patch_count": 2,
                "download_seq": 1,
                "address": "00000ef0",
            }
        }
        changed = {"patch": {**expected["patch"], "download_seq": True}}
        self.assertFalse(verifier.strictly_equal(changed, expected))
        self.assertTrue(verifier.strictly_equal(expected, expected))


class PolicyTests(unittest.TestCase):
    @staticmethod
    def control(name: str, payload: bytes):
        return verifier.Entry(name, stat.S_IFREG | 0o644, 0, 0, 0, payload)

    def test_android_init_wifi_activation_is_rejected(self) -> None:
        entries = {"rogue.rc": self.control("rogue.rc", b"write\t/dev/wmtWifi 1\n")}
        with self.assertRaises(SystemExit):
            verifier.validate_no_connectivity_autostart(entries)

    def test_interactive_profile_sets_path_and_identifies_libreecho(self) -> None:
        profile = (TOOLS_DIR / "initramfs/profile").read_text()
        self.assertIn("export PATH=/bin:/sbin:/system/bin:/usr/bin:/usr/sbin", profile)
        self.assertIn("LibreEcho Development OS", profile)
        self.assertIn("PS1='libreecho# '", profile)

    def test_service_profile_is_immutable_and_selects_graph(self) -> None:
        init_source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        pipeline_build = pipeline_text("build.sh")
        pipeline_readme = pipeline_text("README.md")

        self.assertIn("/etc/libreecho/service-profile", init_source)
        self.assertIn("case \"$SERVICE_PROFILE_VALUE\" in", init_source)
        self.assertIn("diagnostic)", init_source)
        self.assertIn("production)", init_source)
        self.assertIn('services="logd timed web"', init_source)
        self.assertIn(
            'services="logd networkd timed audiod micd waked sttd ledd buttond btd airplayd ttsd agentd web"',
            init_source,
        )
        self.assertIn("--service-profile", builder_source)
        self.assertIn('"service_profile"] = service_profile', builder_source)
        self.assertIn('"etc/libreecho/image-profile", "etc/libreecho/service-profile"', builder_source)
        self.assertIn("--expected-service-profile", verifier_source)
        self.assertIn("etc/libreecho/service-profile", verifier_source)
        self.assertIn("LIBREECHO_SERVICE_PROFILE", pipeline_build)
        self.assertIn("--service-profile", pipeline_build)
        self.assertIn("--expected-service-profile", pipeline_build)
        self.assertIn("service_profile=$SERVICE_PROFILE", pipeline_build)
        self.assertIn("--profile ota --service-profile production", pipeline_readme)

    def test_startup_audio_is_disabled_by_default(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertNotIn("startup_audio_worker", init_script)
        self.assertNotIn("--startup-audio", init_script)
        self.assertIn("log audio-startup-disabled", init_script)

    def test_ui_bundle_ships_buttond_and_action_sounds(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        image_verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("libreecho-buttond", bundle)
        self.assertIn("libreecho-buttond.init", bundle)
        self.assertIn('"share/libreecho/sounds/"', image_builder)
        self.assertIn("libreecho-buttond", image_builder)
        self.assertIn("libreecho-buttond", image_verifier)
        for sound in ("action-1.raw", "action-2.raw", "action-3.raw"):
            self.assertIn(sound, bundle)
            self.assertIn(f"usr/local/share/libreecho/sounds/{sound}", image_verifier)

    def test_ui_verifier_rejects_missing_button_members(self) -> None:
        required = (
            "usr/local/sbin/libreecho-buttond",
            "etc/init.d/libreecho-buttond.init",
            "usr/local/share/libreecho/sounds/action-1.raw",
            "usr/local/share/libreecho/sounds/action-2.raw",
            "usr/local/share/libreecho/sounds/action-3.raw",
        )
        for missing in required:
            with self.subTest(missing=missing):
                names = (verifier.UI_FIXED_NAMES | {"usr/local/share/libreecho/web/index.html"}) - {missing}
                entries = {name: verifier.Entry(name, stat.S_IFREG | 0o644, 0, 0, 0, b"fixture") for name in names}
                ui = {
                    "enabled": True, "activation": "automatic-after-loopback",
                    "autostart": True, "hardware_ownership": "existing-control-plane",
                    "commit": "a" * 40, "diff_sha256": "b" * 64,
                    "manifest_sha256": "c" * 64, "files": {name: {} for name in names},
                }
                with self.assertRaisesRegex(SystemExit, "UI file set changed"):
                    verifier.validate_ui(entries, {"board": "radar_puffin", "ui": ui},
                                         "c" * 64, "a" * 40, "b" * 64)

    def test_ui_bundle_startup_contract_is_fail_closed(self) -> None:
        valid_led = "\n".join((
            "DAEMON=/usr/local/sbin/libreecho-ledd",
            "PIDFILE=/var/run/libreecho-ledd.pid",
            "STARTUP_READY=${STARTUP_READY:-/run/libreecho/startup-ready}",
            "ARGS=${ARGS:---foreground --socket $SOCKET --startup-animation --startup-ready $STARTUP_READY}",
            "start_service() {",
            '    start-stop-daemon -S -b -m -p "$PIDFILE" -x "$DAEMON" -- $ARGS',
            "}",
            "case \"${1:-}\" in",
            "    start) start_service ;;",
            "esac",
        )) + "\n"
        valid_buttond = "\n".join((
            "DAEMON=${DAEMON:-/usr/local/sbin/libreecho-buttond}",
            "PIDFILE=${PIDFILE:-/var/run/libreecho-buttond.pid}",
            "ARGS=${ARGS:---foreground}",
            "start_service() {",
            '    start-stop-daemon -S -b -m -p "$PIDFILE" -x "$DAEMON" -- $ARGS',
            "}",
            "case \"${1:-}\" in",
            "    start) start_service ;;",
            "esac",
        )) + "\n"
        valid_web = "\n".join((
            "STARTUP_READY=${STARTUP_READY:-/run/libreecho/startup-ready}",
            "STARTUP_READY_TIMEOUT_TICKS=${STARTUP_READY_TIMEOUT_TICKS:-600}",
            "STARTUP_READY_SLOW_DELAY=${STARTUP_READY_SLOW_DELAY:-1}",
            "BT_READY_PATH=${BT_READY_PATH:-/run/libreecho/bluetooth-ready}",
            "ESPHOMED_PIDFILE=${LIBREECHO_ESPHOMED_PIDFILE:-/var/run/libreecho-esphomed.pid}",
            "ESPHOME_STATUS_FILE=${LIBREECHO_ESPHOME_STATUS_FILE:-/run/libreecho/esphome-status.json}",
            "ESPHOMED_DAEMON=${LIBREECHO_ESPHOMED_DAEMON:-/usr/local/sbin/libreecho-esphomed}",
            "ESPHOME_PORT=${LIBREECHO_ESPHOME_PORT:-6053}",
            "SOCKET_DIR=${SOCKET_DIR:-/run/libreecho}",
            "integration_state() {",
            "    bit=$1",
            "    default=$2",
            "    integrations=",
            "    case \"$integrations\" in",
            "        ''|*[!0-9]*) printf '%s\\n' \"$default\" ;;",
            "        *) printf 'disabled\\n' ;;",
            "    esac",
            "}",
            "bluetooth_integration_state() {",
            "    printf 'disabled\\n'",
            "}",
            "bluetooth_ready() {",
            "    case \"$(bluetooth_integration_state)\" in",
            "        disabled) return 0 ;;",
            "        enabled) [ -f \"$BT_READY_PATH\" ] ;;",
            "        *) return 1 ;;",
            "    esac",
            "}",
            "feature_policy() {",
            "    :",
            "}",
            "service_alive() {",
            "    pidfile=\"/var/run/libreecho-$1.pid\"",
            "    [ -s \"$pidfile\" ] || return 1",
            "    pid=$(sed -n '1p' \"$pidfile\")",
            "    case \"$pid\" in *[!0-9]*|'') return 1 ;; esac",
            "    kill -0 \"$pid\" 2>/dev/null",
            "}",
            "esphome_service_ready() {",
            "    \"$ESPHOMED_DAEMON\" --health-check \"$ESPHOMED_PIDFILE\" \"$ESPHOME_STATUS_FILE\" \\",
            "        \"$ESPHOME_PORT\" \"$ESPHOMED_DAEMON\" ready",
            "}",
            "startup_services_ready() {",
            "    for socket in network audio mic led; do",
            '        [ -S "$SOCKET_DIR/$socket.sock" ] || return 1',
            "    done",
            "    case \"$(integration_state 16 enabled)\" in",
            "        disabled) ;;",
            "        enabled)",
            "            service_alive airplayd || return 1",
            '            [ -S "$SOCKET_DIR/airplay.sock" ] || return 1',
            "            ;;",
            "        *) return 1 ;;",
            "    esac",
            "    if [ \"$(feature_policy)\" = community-noncommercial ]; then",
            "        service_alive waked || return 1",
            '        [ -S "$SOCKET_DIR/wakeword.sock" ] || return 1',
            "    fi",
            "    case \"$(bluetooth_integration_state)\" in",
            "        disabled) ;;",
            "        enabled)",
            "            service_alive btd || return 1",
            '            [ -S "$SOCKET_DIR/bluetooth.sock" ] || return 1',
            "            bluetooth_ready || return 1",
            "            ;;",
            "        *) return 1 ;;",
            "    esac",
            "    if [ \"$(integration_state 1 disabled)\" = enabled ]; then",
            "        esphome_service_ready",
            "    else",
            "        for service in sttd ttsd agentd; do",
            '            service_alive "$service" || return 1',
            "        done",
            "        for socket in stt tts agent; do",
            '            [ -S "$SOCKET_DIR/$socket.sock" ] || return 1',
            "        done",
            "    fi",
            "}",
            "mark_startup_ready() {",
            "    count=0",
            "    while :; do",
            "        if startup_services_ready; then",
            '            tmp="$STARTUP_READY.tmp"',
            "            printf 'schema=1\\n' >\"$tmp\"",
            '            mv -f "$tmp" "$STARTUP_READY"',
            "            return 0",
            "        fi",
            '        if [ "$count" -lt "$STARTUP_READY_TIMEOUT_TICKS" ]; then',
            "            count=$((count + 1))",
            "            sleep 0.1",
            "        else",
            '            sleep "$STARTUP_READY_SLOW_DELAY"',
            "        fi",
            "    done",
            "}",
            "start_service() { :; }",
            "case \"${1:-}\" in",
            "    start) start_service\n        mark_startup_ready >/dev/null 2>&1 & ;;",
            "esac",
        )) + "\n"
        valid_agentd = "\n".join((
            "AGENT_DEPENDENCY_TIMEOUT_SECONDS=${AGENT_DEPENDENCY_TIMEOUT_SECONDS:-90}",
            "AGENT_DEPENDENCY_POLL_SECONDS=${AGENT_DEPENDENCY_POLL_SECONDS:-1}",
            "RUNTIME_ROOT=/run/libreecho/features/assistant/root",
            "mount_runtime() {",
            "    awk -v p=\"$RUNTIME_ROOT\" '$5==p {n++} END {exit n!=1}' /proc/self/mountinfo || return 1",
            "}",
            "unmount_runtime() { :; }",
            "dependency_sockets_ready() {",
            "    [ -S \"$WAKE_SOCKET\" ] &&",
            "        [ -S \"$STT_SOCKET\" ] &&",
            "        [ -S \"$AUDIO_SOCKET\" ] &&",
            "        [ -S \"$TTS_SOCKET\" ]",
            "}",
            "missing_dependency_sockets() {",
            "    printf 'wakeword,stt,audio,tts\\n'",
            "}",
            "wait_for_dependency_sockets() {",
            "    elapsed=0",
            "    while ! dependency_sockets_ready; do",
            '        if [ "$elapsed" -ge "$AGENT_DEPENDENCY_TIMEOUT_SECONDS" ]; then',
            '            echo "dependencies not ready after ${AGENT_DEPENDENCY_TIMEOUT_SECONDS}s: $(missing_dependency_sockets)" >&2',
            "            return 1",
            "        fi",
            "        remaining=$((AGENT_DEPENDENCY_TIMEOUT_SECONDS - elapsed))",
            "        poll_seconds=$AGENT_DEPENDENCY_POLL_SECONDS",
            '        if [ "$poll_seconds" -gt "$remaining" ]; then',
            "            poll_seconds=$remaining",
            "        fi",
            '        sleep "$poll_seconds"',
            "        elapsed=$((elapsed + poll_seconds))",
            "    done",
            "}",
            "start_service() {",
            "    mount_runtime || return 1",
            "    wait_for_dependency_sockets || {",
            "        unmount_runtime",
            "        return 1",
            "    }",
            "}",
            "case \"${1:-}\" in",
            "    start) start_service ;;",
            "esac",
        )) + "\n"

        with tempfile.TemporaryDirectory() as temporary:
            bundle = Path(temporary)
            led = bundle / "etc/init.d/libreecho-ledd.init"
            buttond = bundle / "etc/init.d/libreecho-buttond.init"
            web = bundle / "etc/init.d/libreecho-web.init"
            agentd = bundle / "etc/init.d/libreecho-agentd.init"
            led.parent.mkdir(parents=True)
            led.write_text(valid_led)
            buttond.write_text(valid_buttond)
            web.write_text(valid_web)
            agentd.write_text(valid_agentd)
            feature_script = "\n".join((
                "RUNTIME_ROOT=/run/libreecho/features/feature/root",
                "mount_runtime() {",
                "    awk -v p=\"$RUNTIME_ROOT\" '$5==p {n++} END {exit n!=1}' /proc/self/mountinfo || return 1",
                "}",
                "unmount_runtime() { :; }",
                "start_service() {",
                "    mount_runtime || return 1",
                "}",
                "case \"${1:-}\" in",
                "    start) start_service ;;",
                "esac",
            )) + "\n"
            for name in (
                "libreecho-airplayd.init",
                "libreecho-sttd.init",
                "libreecho-ttsd.init",
                "libreecho-waked.init",
            ):
                path = bundle / "etc/init.d" / name
                path.write_text(feature_script)
            (bundle / "etc/init.d/libreecho-airplayd.init").write_text(
                feature_script
                + "airplay_enabled_at_boot=1\\n"
                + "integrations=$((integrations & 16))\\n"
                + "# persistent AirPlay disable is read from the user config\\n"
            )

            builder.validate_ui_startup_contract(bundle)

            poll_block = (
                '        if [ "$count" -lt "$STARTUP_READY_TIMEOUT_TICKS" ]; then\n'
                "            count=$((count + 1))\n"
                "            sleep 0.1\n"
                "        else\n"
                '            sleep "$STARTUP_READY_SLOW_DELAY"\n'
                "        fi\n"
            )
            self.assertIn(poll_block, valid_web)
            one_shot_web = valid_web
            for marker in (
                "STARTUP_READY_TIMEOUT_TICKS=${STARTUP_READY_TIMEOUT_TICKS:-600}\n",
                "STARTUP_READY_SLOW_DELAY=${STARTUP_READY_SLOW_DELAY:-1}\n",
                "    while :; do\n",
                poll_block,
            ):
                one_shot_web = one_shot_web.replace(marker, "")
            loop_done = one_shot_web.rfind("    done\n")
            self.assertGreater(loop_done, -1)
            one_shot_web = one_shot_web[:loop_done] + one_shot_web[loop_done + len("    done\n"):]
            web.write_text(one_shot_web)
            with self.assertRaisesRegex(SystemExit, "STARTUP_READY_TIMEOUT_TICKS"):
                builder.validate_ui_startup_contract(bundle)
            web.write_text(valid_web)

            # Earlier gate shapes are refused: the 5 s exponential backoff
            # (late startup marker), ten probes a second forever (no slow
            # phase), and an integrations-mask fallback that reads AirPlay
            # as disabled (gate opens without airplayd).
            backoff_web = valid_web.replace(
                "STARTUP_READY_TIMEOUT_TICKS=${STARTUP_READY_TIMEOUT_TICKS:-600}\n"
                "STARTUP_READY_SLOW_DELAY=${STARTUP_READY_SLOW_DELAY:-1}\n",
                "STARTUP_READY_MAX_DELAY=${STARTUP_READY_MAX_DELAY:-5}\n",
            ).replace("    count=0\n", "    delay=1\n").replace(
                poll_block,
                '        sleep "$delay"\n'
                "        delay=$((delay * 2))\n"
                '        [ "$delay" -le "$STARTUP_READY_MAX_DELAY" ] || delay=$STARTUP_READY_MAX_DELAY\n',
            )
            self.assertNotEqual(backoff_web, valid_web)
            web.write_text(backoff_web)
            with self.assertRaisesRegex(SystemExit, "STARTUP_READY_TIMEOUT_TICKS"):
                builder.validate_ui_startup_contract(bundle)
            forever_web = valid_web.replace(
                "STARTUP_READY_SLOW_DELAY=${STARTUP_READY_SLOW_DELAY:-1}\n", ""
            ).replace(
                poll_block,
                "        sleep 0.1\n"
                "        count=$((count + 1))\n"
                '        [ "$count" -lt "$STARTUP_READY_TIMEOUT_TICKS" ] || count=0\n',
            )
            self.assertNotEqual(forever_web, valid_web)
            web.write_text(forever_web)
            with self.assertRaisesRegex(SystemExit, "STARTUP_READY_SLOW_DELAY"):
                builder.validate_ui_startup_contract(bundle)
            for old, new in (
                ('case "$(integration_state 16 enabled)" in',
                 'case "$(integration_state 16)" in'),
                ("printf '%s\\n' \"$default\" ;;", "printf '%s\\n' disabled ;;"),
            ):
                self.assertIn(old, valid_web)
                web.write_text(valid_web.replace(old, new))
                with self.assertRaisesRegex(SystemExit, "startup contract missing"):
                    builder.validate_ui_startup_contract(bundle)
            web.write_text(valid_web)

            noncanonical_led = valid_led.replace(
                "/run/libreecho/startup-ready", "/tmp/startup-ready"
            )
            noncanonical_web = valid_web.replace(
                "/run/libreecho/startup-ready", "/tmp/startup-ready"
            )
            led.write_text(noncanonical_led)
            web.write_text(noncanonical_web)
            with self.assertRaisesRegex(SystemExit, "canonical readiness path"):
                builder.validate_ui_startup_contract(bundle)
            led.write_text(valid_led)
            web.write_text(valid_web)

            malformed_web = valid_web.replace(
                '            sleep "$STARTUP_READY_SLOW_DELAY"\n'
                "        fi\n"
                "    done\n",
                '            sleep "$STARTUP_READY_SLOW_DELAY"\n'
                "        fi\n",
            )
            web.write_text(malformed_web)
            with self.assertRaisesRegex(SystemExit, "invalid shell syntax"):
                builder.validate_ui_startup_contract(bundle)
            web.write_text(valid_web)

            web.write_text(valid_web.replace(
                "            bluetooth_ready || return 1\n",
                "            :\n",
            ))
            with self.assertRaisesRegex(SystemExit, "startup contract missing"):
                builder.validate_ui_startup_contract(bundle)
            web.write_text(valid_web)

            web.write_text(valid_web.replace(
                '            printf \'schema=1\\n\' >"$tmp"\n'
                '            mv -f "$tmp" "$STARTUP_READY"\n',
                '            mv -f "$tmp" "$STARTUP_READY"\n'
                '            printf \'schema=1\\n\' >"$tmp"\n',
            ))
            with self.assertRaisesRegex(SystemExit, "ordering is invalid"):
                builder.validate_ui_startup_contract(bundle)
            web.write_text(valid_web)

            led.write_text(valid_led.replace(
                "/run/libreecho/startup-ready",
                "/run/libreecho/other-ready",
            ))
            with self.assertRaisesRegex(SystemExit, "different readiness paths"):
                builder.validate_ui_startup_contract(bundle)
            led.write_text(valid_led)

            led.write_text(valid_led.replace("--startup-animation ", ""))
            with self.assertRaisesRegex(SystemExit, "startup-animation"):
                builder.validate_ui_startup_contract(bundle)
            led.write_text(valid_led)

            sttd = bundle / "etc/init.d/libreecho-sttd.init"
            sttd.write_text(feature_script.replace(
                "mount_runtime() {\n",
                "mount_runtime() {\n    mount -t squashfs -o loop,ro /data/libreecho/features/stt/payload.squashfs \"$RUNTIME_ROOT\"\n",
            ))
            with self.assertRaisesRegex(SystemExit, "legacy payload bytes"):
                builder.validate_ui_startup_contract(bundle)
            sttd.write_text(feature_script.replace("/proc/self/mountinfo", "/dev/null"))
            with self.assertRaisesRegex(SystemExit, "does not verify the generation mount"):
                builder.validate_ui_startup_contract(bundle)

    def test_production_boot_defers_payload_backed_services(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn(
            'services="logd networkd timed audiod micd ledd buttond btd web"',
            init_script,
        )
        self.assertIn(
            'services="logd networkd timed audiod micd ledd buttond btd esphomed web"',
            init_script,
        )
        self.assertIn("feature-services-deferred-until-staged", init_script)
        for service in ("airplayd", "sttd", "ttsd", "agentd"):
            self.assertNotIn(f"services=\"logd networkd timed audiod micd waked {service}", init_script)

    def test_post_staging_reconcile_is_shared_boot_and_final_setup_contract(self) -> None:
        helper = TOOLS_DIR / "initramfs/libreecho-reconcile-features"
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()

        self.assertTrue(helper.is_file())
        self.assertTrue(helper.stat().st_mode & stat.S_IXUSR)
        source = helper.read_text()
        self.assertIn("FEATURE_RECONCILE_ETC_ROOT:-/etc", source)
        self.assertIn("$ETC_ROOT/libreecho/service-profile", source)
        self.assertIn("$ETC_ROOT/libreecho/feature-policy", source)
        self.assertIn('"integrations"', source)
        self.assertIn("integrations & 1", source)
        self.assertIn("integrations & 16", source)
        self.assertIn("airplay_explicitly_disabled", source)
        # Disabling the AirPlay protocol must retain the shared controller.
        # Keep the packaging/startup checks below, and reject the old stop path.
        self.assertIn("feature-reconcile-airplay-protocol-disabled", source)
        self.assertNotIn("feature-reconcile-airplay-disabled", source)
        self.assertNotIn("stop_disabled_airplay", source)
        self.assertNotIn("stop_service airplayd", source)
        self.assertIn('feature_service_ready "$service" "$socket"', source)
        # V3: the payload gate is the authenticated generation mount, never
        # the legacy per-feature tree on /data.
        self.assertIn('feature_runtime_mounted "$RUN_ROOT/libreecho/features/$feature/root"', source)
        self.assertIn("FEATURE_RECONCILE_MOUNTINFO:-/proc/self/mountinfo", source)
        self.assertNotIn("libreecho/features/$feature/payload.squashfs", source)
        self.assertIn('"$script" start', source)
        self.assertIn("feature-services-reconcile-failed", source)
        self.assertIn('return "$failed"', source)

        order = (
            'persisted_features="wakeword airplay2 tts assistant"',
            'persisted_features="airplay2 tts assistant"',
            'persisted_features="wakeword stt airplay2 tts assistant"',
            'persisted_features="stt airplay2 tts assistant"',
        )
        positions = [source.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(
            "/usr/local/sbin/libreecho-reconcile-features",
            init_script,
        )
        self.assertIn("libreecho-reconcile-features", builder_source)
        self.assertIn("libreecho-reconcile-features", verifier_source)
        # The image verifier's required markers must exist in the shipped
        # helper, or every signed build fails after the helper changes.
        import ast
        tree = ast.parse(verifier_source)
        required: list[bytes] = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple)
                    and "feature reconciliation helper lacks" in ast.unparse(ast.Module(body=node.body, type_ignores=[]))):
                required = [ast.literal_eval(e) for e in node.iter.elts]
        self.assertTrue(required, "verifier reconcile marker loop not found")
        helper_bytes = helper.read_bytes()
        for marker in required:
            self.assertIn(marker, helper_bytes, marker)
        self.assertIn(b"legacy v2 payload tree", verifier_source.encode())
        self.assertIn(
            'if init_script != read(stage / "libreecho-init"):',
            builder_source,
        )
        self.assertNotIn(
            'if init_script != read(stage / "init"):',
            builder_source,
        )

    def test_post_staging_reconcile_executes_topology_and_failures(self) -> None:
        helper = TOOLS_DIR / "initramfs/libreecho-reconcile-features"
        busybox = shutil.which("busybox")
        if busybox is None:
            self.skipTest("busybox is required for the reconciliation fixture")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            etc = root / "etc"
            data = root / "data"
            run = root / "run"
            var_run = root / "var-run"
            init = root / "init.d"
            states = root / "states"
            actions = root / "actions"
            sockets: list[socket.socket] = []
            for path in (etc / "libreecho", data / "libreecho/config", run / "libreecho", var_run, init, states):
                path.mkdir(parents=True, exist_ok=True)
            (etc / "libreecho/service-profile").write_text("production\n")
            (etc / "libreecho/feature-policy").write_text("community-noncommercial\n")
            (data / "libreecho/config/web-config.json").write_text('{"integrations":20}\n')

            services = {
                "waked": ("wakeword", "wakeword.sock"),
                "sttd": ("stt", "stt.sock"),
                "airplayd": ("airplay2", "airplay.sock"),
                "ttsd": ("tts", "tts.sock"),
                "agentd": ("assistant", "agent.sock"),
                "wyomingd": (None, None),
                "esphomed": (None, None),
            }
            proc_lines = []
            socket_paths = {}
            mountinfo = root / "mountinfo"
            mounted: set[str] = set()

            def set_mounted(feature: str, present: bool) -> None:
                (mounted.add if present else mounted.discard)(feature)
                mountinfo.write_text("".join(
                    f"{30 + i} 20 7:{i} / {run}/libreecho/features/{name}/root "
                    "ro,nosuid,nodev,relatime - squashfs /dev/loop{i} ro\n"
                    .replace("{i}", str(i))
                    for i, name in enumerate(sorted(mounted))
                ))

            for service, (feature, socket_name) in services.items():
                if feature is not None:
                    set_mounted(feature, True)
                socket_path = run / "libreecho" / socket_name if socket_name else None
                socket_paths[service] = socket_path
                if socket_path is not None:
                    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    listener.bind(str(socket_path))
                    listener.listen(1)
                    sockets.append(listener)
                    self.addCleanup(listener.close)
                    proc_lines.append(f"00000000: 00000002 00000000 00010000 0001 01 1 {socket_path}\n")
                pidfile = var_run / f"libreecho-{service}.pid"
                pidfile.write_text(f"{os.getpid()}\n")
                start_line = f"printf '%s\\n' '{os.getpid()}' >'{pidfile}'"
                stop_line = f"rm -f '{pidfile}'"
                if socket_path is not None:
                    # A unix listener cannot be re-bound from the shell, so a
                    # stop parks its path and a start restores it: a daemon
                    # restarted by the same reconcile answers on its socket
                    # again, as the real init scripts do.
                    start_line = (
                        f"if [ -e '{socket_path}.stopped' ]; then "
                        f"mv -f '{socket_path}.stopped' '{socket_path}'; fi; "
                    ) + start_line
                    stop_line = (
                        f"if [ -e '{socket_path}' ]; then "
                        f"mv -f '{socket_path}' '{socket_path}.stopped'; fi; "
                    ) + stop_line
                script = init / f"libreecho-{service}.init"
                script.write_text(
                    "#!/bin/sh\nset -eu\n"
                    '[ -z "${ARGS+x}" ] || exit 9\n'
                    f"state='{states / service}'\nactions='{actions}'\n"
                    'case "${1:-}" in\n'
                    '  start) printf "%s:start\\n" "${0##*/}" >>"$actions"; : >"$state"; '
                    f"{start_line} ;;\n"
                    '  stop) printf "%s:stop\\n" "${0##*/}" >>"$actions"; rm -f "$state"; '
                    f"{stop_line} ;;\n"
                    '  status) test -f "$state" ;;\n'
                    '  *) exit 2 ;;\nesac\n'
                )
                script.chmod(0o755)
            proc_root = root / "proc"
            fd_root = proc_root / str(os.getpid()) / "fd"
            fd_root.mkdir(parents=True)
            (fd_root.parent / "exe").symlink_to("/usr/local/sbin/libreecho-esphomed")
            (fd_root / "3").symlink_to("socket:[12345]")
            (proc_root / "net").mkdir()
            (proc_root / "net/tcp").write_text(
                "0: 00000000:17A5 00000000:0000 0A 0 0 0 0 0 12345\n")
            proc_unix = root / "proc-net-unix"
            proc_unix.write_text("".join(proc_lines))
            env = {
                **os.environ,
                "BB": busybox,
                "FEATURE_RECONCILE_ETC_ROOT": str(etc),
                "FEATURE_RECONCILE_DATA_ROOT": str(data),
                "FEATURE_RECONCILE_RUN_ROOT": str(run),
                "FEATURE_RECONCILE_VAR_RUN_ROOT": str(var_run),
                "FEATURE_RECONCILE_INIT_ROOT": str(init),
                "FEATURE_RECONCILE_PROC_NET_UNIX": str(proc_unix),
                "FEATURE_RECONCILE_PROC_ROOT": str(proc_root),
                "FEATURE_RECONCILE_MOUNTINFO": str(mountinfo),
                "FEATURE_RECONCILE_LOG_FILE": str(root / "reconcile.log"),
                "FEATURE_RECONCILE_KMSG": "/dev/null",
                "FEATURE_RECONCILE_CONSOLE": "/dev/null",
                "FEATURE_RECONCILE_READY_TIMEOUT_SECONDS": "1",
                "ARGS": "--foreground --document-root /usr/local/share/libreecho/web",
            }

            subprocess.run(["sh", str(helper)], env=env, check=True)
            self.assertEqual(
                actions.read_text().splitlines(),
                [
                    "libreecho-wyomingd.init:stop",
                    "libreecho-esphomed.init:stop",
                    "libreecho-waked.init:start", "libreecho-sttd.init:start",
                    "libreecho-airplayd.init:start", "libreecho-ttsd.init:start",
                    "libreecho-agentd.init:start",
                ],
            )
            # The fresh-v3 case measured on the Biscuit Dot: generation mounts
            # present and no legacy $DATA_ROOT/libreecho/features tree at all.
            self.assertFalse((data / "libreecho/features").exists())

            # A stale v2 tree must never stand in for an unmounted generation.
            stale = data / "libreecho/features/wakeword"
            stale.mkdir(parents=True)
            (stale / "payload.squashfs").write_bytes(b"legacy-v2")
            set_mounted("wakeword", False)
            stale_run = subprocess.run(["sh", str(helper)], env=env, check=False, timeout=10)
            self.assertNotEqual(stale_run.returncode, 0)
            self.assertIn("feature-reconcile-payload-missing:wakeword", (root / "reconcile.log").read_text())
            shutil.rmtree(data / "libreecho/features")

            # A writable or non-squashfs mount at the runtime root is rejected,
            # matching the predicate every feature init applies.
            mountinfo.write_text(mountinfo.read_text() + (
                f"99 20 0:99 / {run}/libreecho/features/wakeword/root rw,relatime - tmpfs tmpfs rw\n"))
            rw_run = subprocess.run(["sh", str(helper)], env=env, check=False, timeout=10)
            self.assertNotEqual(rw_run.returncode, 0)
            set_mounted("wakeword", True)

            actions.write_text("")
            subprocess.run(["sh", str(helper)], env=env, check=True)

            actions.write_text("")
            saved_config = '{"integrations":4,"voice_pipeline_mode":"custom"}\n'
            (data / "libreecho/config/web-config.json").write_text(saved_config)
            for feature in ("stt", "tts"):
                set_mounted(feature, False)
            custom = subprocess.run(["sh", str(helper)], env=env, timeout=10)
            self.assertEqual(custom.returncode, 0)
            self.assertEqual((data / "libreecho/config/web-config.json").read_text(), saved_config)
            for feature in ("stt", "tts"):
                set_mounted(feature, True)
            actions.write_text("")
            (data / "libreecho/config/web-config.json").write_text('{"integrations":4}\n')
            subprocess.run(["sh", str(helper)], env=env, check=True)
            disabled_actions = actions.read_text().splitlines()
            # AirPlay-off still needs local playback: require the complete
            # selected graph, not merely the absence of a stop operation.
            self.assertEqual(
                disabled_actions,
                [
                    "libreecho-wyomingd.init:stop",
                    "libreecho-esphomed.init:stop",
                    "libreecho-waked.init:start", "libreecho-sttd.init:start",
                    "libreecho-airplayd.init:start", "libreecho-ttsd.init:start",
                    "libreecho-agentd.init:start",
                ],
            )
            self.assertNotIn("libreecho-airplayd.init:stop", disabled_actions)
            self.assertTrue((states / "airplayd").is_file())
            self.assertTrue(socket_paths["airplayd"].is_socket())
            self.assertEqual(
                (var_run / "libreecho-airplayd.pid").read_text(),
                f"{os.getpid()}\n",
            )

            # Disabled protocol is not permission to skip payload or liveness
            # validation. These failures must still prevent successful setup.
            set_mounted("airplay2", False)
            missing_audio = subprocess.run(
                ["sh", str(helper)], env=env, check=False, timeout=10
            )
            self.assertNotEqual(missing_audio.returncode, 0)
            self.assertIn(
                "feature-reconcile-payload-missing:airplay2",
                (root / "reconcile.log").read_text(),
            )
            set_mounted("airplay2", True)
            proc_unix.write_text("".join(
                line for line in proc_lines
                if not line.rstrip().endswith(str(socket_paths["airplayd"]))
            ))
            unready_audio = subprocess.run(
                ["sh", str(helper)], env=env, check=False, timeout=10
            )
            self.assertNotEqual(unready_audio.returncode, 0)
            self.assertIn(
                "feature-reconcile-service-not-ready:airplayd",
                (root / "reconcile.log").read_text(),
            )
            proc_unix.write_text("".join(proc_lines))

            set_mounted("assistant", False)
            failed = subprocess.run(["sh", str(helper)], env=env, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn(
                "feature-reconcile-payload-missing:assistant",
                (root / "reconcile.log").read_text(),
            )

            set_mounted("assistant", True)
            airplay_socket = socket_paths["airplayd"]
            self.assertIsNotNone(airplay_socket)
            if not airplay_socket.exists():
                airplay_listener = socket.socket(
                    socket.AF_UNIX, socket.SOCK_STREAM
                )
                airplay_listener.bind(str(airplay_socket))
                airplay_listener.listen(1)
                sockets.append(airplay_listener)
            (var_run / "libreecho-airplayd.pid").write_text(f"{os.getpid()}\n")
            actions.write_text("")
            (data / "libreecho/config/web-config.json").write_text(
                '{"integrations":5}\n'
            )
            # New images never require the obsolete satellite executable/init.
            (init / "libreecho-wyomingd.init").unlink()
            (var_run / "libreecho-wyomingd.pid").unlink(missing_ok=True)
            subprocess.run(["sh", str(helper)], env=env, check=True)
            home_assistant_only_actions = actions.read_text().splitlines()
            # HA changes the voice topology, not shared playback ownership.
            # agentd is still started: it owns the voice log, so it runs there
            # as a voice-log-only daemon after esphomed.
            self.assertEqual(
                home_assistant_only_actions,
                [
                    "libreecho-agentd.init:stop",
                    "libreecho-sttd.init:stop",
                    "libreecho-esphomed.init:start",
                    "libreecho-waked.init:start",
                    "libreecho-airplayd.init:start",
                    "libreecho-ttsd.init:start",
                    "libreecho-agentd.init:start",
                ],
            )
            self.assertNotIn(
                "libreecho-airplayd.init:stop", home_assistant_only_actions
            )
            self.assertTrue((states / "airplayd").is_file())
            self.assertTrue(airplay_socket.is_socket())
            self.assertEqual(
                (var_run / "libreecho-airplayd.pid").read_text(),
                f"{os.getpid()}\n",
            )

            actions.write_text("")
            (data / "libreecho/config/web-config.json").write_text(
                '{"integrations":21}\n'
            )
            (var_run / "libreecho-airplayd.pid").write_text(f"{os.getpid()}\n")
            if not airplay_socket.exists():
                airplay_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                airplay_listener.bind(str(airplay_socket))
                airplay_listener.listen(1)
                sockets.append(airplay_listener)
            subprocess.run(["sh", str(helper)], env=env, check=True)
            self.assertEqual(
                actions.read_text().splitlines(),
                [
                    "libreecho-agentd.init:stop",
                    "libreecho-sttd.init:stop",
                    "libreecho-esphomed.init:start",
                    "libreecho-waked.init:start",
                    "libreecho-airplayd.init:start",
                    "libreecho-ttsd.init:start",
                    "libreecho-agentd.init:start",
                ],
            )
            # Home Assistant mode keeps ttsd (reminders and announce speak
            # through it) but never starts it without its feature payload.
            set_mounted("tts", False)
            actions.write_text("")
            (var_run / "libreecho-airplayd.pid").write_text(f"{os.getpid()}\n")
            no_tts = subprocess.run(["sh", str(helper)], env=env, check=False, timeout=10)
            self.assertNotEqual(no_tts.returncode, 0)
            self.assertIn(
                "feature-reconcile-payload-missing:tts",
                (root / "reconcile.log").read_text(),
            )
            self.assertNotIn("libreecho-ttsd.init:start", actions.read_text().splitlines())
            self.assertNotIn("libreecho-sttd.init:start", actions.read_text().splitlines())
            # The assistant payload is independent of TTS: agentd still starts
            # for the voice log while the feature that failed is reported.
            self.assertIn("libreecho-agentd.init:start", actions.read_text().splitlines())
            set_mounted("tts", True)
            # HA-off restores the saved Custom graph and never rewrites the
            # owner's selection; remote clients need no local STT/TTS model.
            actions.write_text("")
            saved_custom = '{"integrations":4,"voice_pipeline_mode":"custom"}\n'
            (data / "libreecho/config/web-config.json").write_text(saved_custom)
            for service in ("sttd", "ttsd", "agentd"):
                if socket_paths[service].exists():
                    continue  # ttsd stays up (and bound) in Home Assistant mode
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(socket_paths[service]))
                listener.listen(1)
                self.addCleanup(listener.close)
                sockets.append(listener)
            subprocess.run(["sh", str(helper)], env=env, check=True, timeout=10)
            self.assertEqual(actions.read_text().splitlines(), [
                "libreecho-esphomed.init:stop", "libreecho-waked.init:start",
                "libreecho-sttd.init:start", "libreecho-airplayd.init:start",
                "libreecho-ttsd.init:start", "libreecho-agentd.init:start"])
            self.assertEqual((data / "libreecho/config/web-config.json").read_text(), saved_custom)
            self.assertFalse((states / "esphomed").exists())
            (data / "libreecho/config/web-config.json").write_text('{"integrations":21}\n')
            (etc / "libreecho/feature-policy").write_text("redistributable\n")
            unsupported_ha = subprocess.run(["sh", str(helper)], env=env)
            self.assertNotEqual(unsupported_ha.returncode, 0)
            self.assertIn(
                "feature-reconcile-home-assistant-requires-wakeword",
                (root / "reconcile.log").read_text(),
            )

            invalid_env = env.copy()
            invalid_env["FEATURE_RECONCILE_READY_TIMEOUT_SECONDS"] = "0"
            invalid = subprocess.run(["sh", str(helper)], env=invalid_env)
            self.assertNotEqual(invalid.returncode, 0)

            ownerless_lock = run / "libreecho/reconcile-features.lock"
            ownerless_lock.mkdir(parents=True, exist_ok=True)
            lock_env = env.copy()
            lock_env["FEATURE_RECONCILE_LOCK_TIMEOUT_SECONDS"] = "1"
            started = time.monotonic()
            blocked = subprocess.run(["sh", str(helper)], env=lock_env)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertLess(time.monotonic() - started, 3)
            self.assertTrue(ownerless_lock.is_dir())

            for listener in sockets:
                listener.close()

    def test_health_and_reconcile_bounds_follow_persisted_topology(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        helper = (TOOLS_DIR / "initramfs/libreecho-reconcile-features").read_text()
        self.assertIn("health_airplay_enabled=0", init)
        self.assertIn(
            "[ $((health_integrations & 16)) -ne 0 ] && health_airplay_enabled=1",
            init,
        )
        self.assertIn(
            "[ $((health_integrations & 16)) -ne 0 ] && health_airplay_enabled=1",
            init,
        )
        # Home Assistant discovery is independently supervised; it must not
        # make the AirPlay payload/consumer a health prerequisite.
        self.assertIn(
            "[ $((health_integrations & 1)) -ne 0 ] && health_discovery_enabled=1",
            init,
        )
        self.assertNotIn(
            "[ $((health_integrations & 1)) -ne 0 ] && health_airplay_enabled=1",
            init,
        )
        self.assertNotIn("wyomingd /run/libreecho/wyoming.sock", init)
        self.assertIn("$BB awk -v port=17A5", init)
        self.assertIn("LOCK_TIMEOUT_MAX_SECONDS=300", helper)
        self.assertIn("READY_TIMEOUT_MAX_SECONDS=120", helper)
        self.assertIn("feature-reconcile-invalid-timeout", helper)
        self.assertIn("feature-reconcile-lock-ownership-lost", helper)
        self.assertIn("feature-reconcile-lock-owner-missing\n                    return 1", helper)
        self.assertIn("release_lock || rc=1", helper)

        busybox = shutil.which("busybox")
        if busybox:
            with tempfile.TemporaryDirectory() as td:
                lock = Path(td) / "reconcile.lock"
                lock.mkdir()
                (lock / "pid").write_text("999999\n")
                start = helper.index("release_lock()\n")
                end = helper.index("\n}\n", start) + 3
                function = helper[start:end]
                ownership_lost = subprocess.run(
                    [
                        "sh",
                        "-c",
                        f"""BB={busybox}
LOCK={lock}
LOCK_OWNER_PID=$$
log() {{ :; }}
{function}
release_lock
""",
                    ]
                )
                self.assertNotEqual(ownership_lost.returncode, 0)
                self.assertTrue(lock.is_dir())

    def test_ota_health_requires_selected_esphome_listener(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("home_assistant_integration_enabled()", init)
        self.assertIn("esphome_service_ready()", init)

        def shell_function(name: str) -> str:
            start = init.index(f"{name}()\n")
            end = init.index("\n    }\n", start) + 7
            return init[start:end]

        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "web-config.json"
            pidfile = Path(td) / "esphomed.pid"
            proc_tcp = Path(td) / "tcp"
            config.write_text('{"integrations":1}\n')
            pidfile.write_text(f"{os.getpid()}\n")
            proc_tcp.write_text("")
            proc_root = Path(td) / "proc"
            fd_root = proc_root / str(os.getpid()) / "fd"
            fd_root.mkdir(parents=True)
            executable = fd_root.parent / "exe"
            executable.symlink_to("/usr/local/sbin/libreecho-esphomed")
            (fd_root / "3").symlink_to("socket:[12345]")
            functions = "\n".join(
                shell_function(name)
                for name in (
                    "home_assistant_integration_enabled",
                    "esphome_service_ready",
                    "shared_discovery_ready",
                    "ota_health_services_ready",
                )
            )
            mdns_init = Path(td) / "mdnsd.init"
            mdns_init.write_text("#!/bin/sh\n[ \"${1:-}\" = status ]\n")
            mdns_init.chmod(0o755)
            mdns_socket = Path(td) / "system_bus_socket"
            mdns_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            mdns_listener.bind(str(mdns_socket))
            mdns_listener.listen(1)
            self.addCleanup(mdns_listener.close)
            busybox = shutil.which("busybox")
            functions = functions.replace(
                "/data/libreecho/config/web-config.json", str(config)
            ).replace(
                "/var/run/libreecho-esphomed.pid", str(pidfile)
            ).replace("/proc/net/tcp", str(proc_tcp)).replace(
                "/etc/init.d/libreecho-mdnsd.init", str(mdns_init)
            ).replace(
                "$MDNS_RUNTIME_ROOT/run/dbus/system_bus_socket", str(mdns_socket)
            )
            functions = functions.replace("/proc/$esp_pid", f"{proc_root}/$esp_pid")
            esp_init = Path(td) / "esphomed.init"
            esp_init.write_text('#!/bin/sh\n[ "${1:-}" = status ]\n')
            esp_init.chmod(0o755)
            functions = functions.replace("/etc/init.d/libreecho-esphomed.init", str(esp_init))
            if busybox is None:
                self.skipTest("busybox is required for the OTA health fixture")
            harness = f"""
BB={busybox}
SERVICE_PROFILE=production
{functions}
log() {{ :; }}
startup_ready_marker_valid() {{ return 0; }}
service_process_ready() {{ return 0; }}
led_handoff_ready() {{ return 0; }}
voice_stack_absent() {{ return 0; }}
ota_health_services_ready
"""
            missing = subprocess.run(["sh", "-c", harness])
            self.assertNotEqual(missing.returncode, 0)
            proc_tcp.write_text(
                "  0: 00000000:17A5 00000000:0000 0A 00000000:00000000 "
                "00:00000000 00000000 0 0 12345 1 0000000000000000 100 0 0 10 0\n"
            )
            ready = subprocess.run(["sh", "-c", harness])
            self.assertEqual(ready.returncode, 0)
            # A stale pidfile, another executable or another process's socket
            # must never satisfy the HA health gate.
            good_tcp = proc_tcp.read_text()
            for bad_tcp in (good_tcp.replace(":17A5", ":29CC"),
                            good_tcp.replace(" 0A ", " 01 "),
                            good_tcp.replace("12345", "67890")):
                proc_tcp.write_text(bad_tcp)
                self.assertNotEqual(subprocess.run(["sh", "-c", harness]).returncode, 0)
            proc_tcp.write_text(good_tcp)
            executable.unlink()
            executable.symlink_to("/usr/local/sbin/libreecho-wyomingd")
            self.assertNotEqual(subprocess.run(["sh", "-c", harness]).returncode, 0)
            executable.unlink()
            executable.symlink_to("/usr/local/sbin/libreecho-esphomed")
            pidfile.write_text("999999999\n")
            self.assertNotEqual(subprocess.run(["sh", "-c", harness]).returncode, 0)
            pidfile.write_text(f"{os.getpid()}\n")

            airplay_harness = f"""
BB={busybox}
SERVICE_PROFILE=production
{functions}
log() {{ :; }}
startup_ready_marker_valid() {{ return 0; }}
service_process_ready() {{ [ "$1" != airplayd ]; }}
led_handoff_ready() {{ return 0; }}
voice_stack_absent() {{ return 0; }}
ota_health_services_ready
"""
            config.write_text('{"integrations":4}\n')
            disabled = subprocess.run(["sh", "-c", airplay_harness])
            self.assertEqual(disabled.returncode, 0)
            config.write_text('{"integrations":20}\n')
            enabled = subprocess.run(["sh", "-c", airplay_harness])
            self.assertNotEqual(enabled.returncode, 0)
            # Home Assistant discovery uses the independent shared responder;
            # with its listener and mDNS socket ready, HA-only configurations
            # pass without requiring the AirPlay consumer.
            config.write_text('{"integrations":1}\n')
            pidfile.write_text(f"{os.getpid()}\n")
            proc_tcp.write_text(
                "  0: 00000000:17A5 00000000:0000 0A 00000000:00000000 "
                "00:00000000 00000000 0 0 12345 1 0000000000000000 100 0 0 10 0\n"
            )
            subprocess.run(["sh", "-c", harness])
            self.assertEqual(subprocess.run(["sh", "-c", harness]).returncode, 0)
            config.write_text('{"integrations":"invalid"}\n')
            malformed = subprocess.run(["sh", "-c", airplay_harness])
            self.assertNotEqual(malformed.returncode, 0)

    def test_v3_updater_gates_complete_generation_before_boot_io(self) -> None:
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        install = updater[updater.index("install_package()"):updater.index("confirm_pending()")]
        self.assertLess(install.index('verify "$generation"'), install.index('dd if="$STAGING/boot.img"'))
        self.assertNotIn('feature_daemon_required()', updater)


    def test_feature_staging_requires_verified_service_liveness(self) -> None:
        stager = (TOOLS_DIR / "stage_feature_root.sh").read_text()
        for marker in (
            "feature_service_ready()",
            'FEATURE_SOCKET=/run/libreecho/airplay.sock',
            'FEATURE_SOCKET=/run/libreecho/stt.sock',
            'FEATURE_SOCKET=/run/libreecho/tts.sock',
            'FEATURE_SOCKET=/run/libreecho/agent.sock',
            'FEATURE_SERVICE_READY_TIMEOUT_SECONDS=${FEATURE_SERVICE_READY_TIMEOUT_SECONDS:-30}',
            '"$FEATURE_SERVICE_SCRIPT" status >/dev/null 2>&1',
            '[ -S "$FEATURE_SOCKET" ]',
            '$BB awk -v socket="$FEATURE_SOCKET"',
            "/proc/net/unix >/dev/null 2>&1 || return 1",
            "feature_service_ready || {",
        ):
            self.assertIn(marker, stager)

    def test_feature_staging_removes_completed_staging_marker(self) -> None:
        stager = (TOOLS_DIR / "stage_feature_root.sh").read_text()
        move = stager.index('$BB mv "$DEST/staging/payload.squashfs.new" "$DEST/payload.squashfs"')
        manifest = stager.index('$BB cp "$MANIFEST_FILE" "$DEST/manifest.json"', move)
        cleanup = stager.index('rmdir "$DEST/staging"', manifest)
        first_sync = stager.index('$BB sync', manifest)
        second_sync = stager.index('$BB sync', cleanup)
        self.assertLess(move, manifest)
        self.assertLess(manifest, first_sync)
        self.assertLess(first_sync, cleanup)
        self.assertLess(cleanup, second_sync)
        self.assertIn('|| { echo FEATURE_STAGE_STAGING_CLEANUP_FAILED; exit 1; }', stager[cleanup:cleanup + 100])

    def test_post_staging_reboot_starts_persisted_feature_services(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("start_persisted_feature_services()", init_script)
        start = init_script.index("start_persisted_feature_services()")
        body = init_script[start:init_script.index("\n}\n", start) + 3]
        self.assertIn(
            "script=/usr/local/sbin/libreecho-reconcile-features", body
        )
        self.assertIn('"$script"', body)
        self.assertIn('return "$rc"', body)
        self.assertIn(
            "    [ \"$feature_degraded\" = 1 ] || start_persisted_feature_services", init_script[init_script.index("start_ui_services()"):]
        )
        service_start = init_script[
            init_script.index("start_ui_services()"):
            init_script.index("start_ui_services &")
        ]
        self.assertIn('services="$services airplayd radiod ttsd lived web"', service_start)
        self.assertNotIn('services="$services airplayd radiod ttsd agentd web"', service_start)
        # Home Assistant mode keeps ttsd: reminders and the announce action
        # speak through it. Only agentd and sttd are local-voice-only.
        self.assertIn('services="$services airplayd radiod ttsd esphomed lived web"', service_start)
        self.assertNotIn('services="$services airplayd radiod esphomed web"', service_start)
        self.assertIn('stop_owners="$stop_owners agentd sttd"\n', init_script)
        self.assertNotIn('stop_owners="$stop_owners agentd sttd ttsd"', init_script)

    def test_airplay_controller_staging_follows_discovery_and_audio_toggles(self) -> None:
        stager = (TOOLS_DIR / "stage_feature_root.sh").read_text()
        self.assertIn("airplay_explicitly_disabled()", stager)
        self.assertIn("integrations & 16", stager)
        self.assertIn("FEATURE_STAGE_AIRPLAY_PROTOCOL_DISABLED", stager)
        self.assertNotIn("FEATURE_STAGE_AIRPLAY_DISABLED", stager)
        self.assertIn("start_feature_service_if_enabled()", stager)

        busybox = shutil.which("busybox")
        if busybox is None:
            self.skipTest("busybox is required for the feature staging fixture")
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "web-config.json"
            functions = []
            for name in (
                "airplay_explicitly_disabled",
                "start_feature_service_if_enabled",
            ):
                start = stager.index(f"{name}()\n")
                end = stager.index("\n}\n", start) + 3
                functions.append(stager[start:end])
            source = "\n".join(functions).replace(
                "/data/libreecho/config/web-config.json", str(config)
            )

            # HA must not gate restoration of the shared playback owner.
            self.assertNotIn("home_assistant_enabled", functions[-1])

            def stage(integrations: int, feature: str = "airplay2",
                      start_status: int = 0) -> list[str]:
                config.write_text(f'{{"integrations":{integrations}}}\n')
                harness = f"""
BB={busybox}
FEATURE_ID={feature}
{source}
start_feature_service() {{ echo FEATURE_STAGE_SERVICE_STARTED; return {start_status}; }}
start_feature_service_if_enabled
"""
                result = subprocess.run(
                    ["sh", "-c", harness],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                return result.stdout.splitlines()

            # Both AirPlay-off masks report protocol disablement AND start
            # the controller; neither local voice nor HA may skip shared audio.
            for integrations in (4, 5):
                with self.subTest(integrations=integrations):
                    self.assertEqual(stage(integrations), [
                        "FEATURE_STAGE_AIRPLAY_PROTOCOL_DISABLED",
                        "FEATURE_STAGE_SERVICE_STARTED",
                    ])
            for integrations in (20, 21):
                self.assertEqual(
                    stage(integrations), ["FEATURE_STAGE_SERVICE_STARTED"]
                )
            for integrations in (4, 5, 20, 21):
                with self.subTest(integrations=integrations, start_status=23):
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        stage(integrations, start_status=23)
                    self.assertEqual(error.exception.returncode, 23)
            self.assertEqual(
                stage(4, feature="tts"), ["FEATURE_STAGE_SERVICE_STARTED"]
            )

    def test_home_assistant_discovery_service_is_packaged_with_ui(self) -> None:
        ui_builder = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        image_builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        image_verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        service = "etc/libreecho/avahi-services/esphome.service"
        self.assertIn("config/esphome.service", ui_builder)
        self.assertIn(service, ui_builder)
        self.assertIn(service, image_builder)
        self.assertIn(service, image_verifier)
        self.assertIn("<type>_esphomelib._tcp</type>", ui_builder)
        self.assertIn("<port>6053</port>", ui_builder)

    def test_first_install_confirmation_does_not_require_optional_services(self) -> None:
        # Platform #60 / LibreEcho#240: a fresh install has no previously
        # confirmed slot to fall back to, so a failed optional application
        # service -- or the startup-ready marker it then never publishes -- must
        # not be able to expire the only recoverable slot.  The boot/recovery
        # plane gates the first-boot confirmation; the complete service graph,
        # startup-ready and LED hand-off included, stays the OTA gate.
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn(
            'STARTUP_READY=${STARTUP_READY:-/run/libreecho/startup-ready}',
            init_script,
        )
        self.assertIn("startup_ready_marker_valid()", init_script)
        self.assertIn("startup-ready-marker-missing", init_script)
        self.assertIn("led-handoff-not-ready", init_script)
        self.assertIn("startup_ready_marker_valid || {", init_script)
        # The strict graph still contains the startup-ready requirement.
        services = init_script[init_script.index("ota_health_services_ready()"):]
        services = services[: services.index("\n    }\n")]
        self.assertIn("startup_ready_marker_valid || {", services)
        # A startup-ready timeout ends the probes only under the opt-in strict gate;
        # by default the user's service choices never roll an update back.
        self.assertIn(
            'if ! startup_ready_marker_valid && [ "${HEALTH_STRICT_SERVICES:-0}" = 1 ]; then',
            init_script,
        )
        self.assertIn("first-boot-startup-ready-timeout-degraded", init_script)
        gated = init_script.index('elif [ "${HEALTH_STRICT_SERVICES:-0}" != 1 ]; then')
        first_boot_branch = init_script[gated:]
        first_boot_branch = first_boot_branch[: first_boot_branch.index("            else")]
        self.assertIn("services-degraded", first_boot_branch)
        self.assertNotIn("probe_ok=0", first_boot_branch)
        ota_branch = init_script[gated:]
        ota_branch = ota_branch[ota_branch.index("            else") :]
        ota_branch = ota_branch[: ota_branch.index("            fi")]
        self.assertIn("last_check=services-ready", ota_branch)
        self.assertIn("probe_ok=0", ota_branch)
        # The boot/recovery plane checks still fail the probe in every mode.
        probes = init_script[init_script.index("            probe_ok=1"):gated]
        for check in ("data-mount", "adb-tcp-ready", "ffs-ready", "web-status"):
            block = probes[probes.index(f"last_check={check}"):]
            self.assertTrue(block.startswith(f"last_check={check}\n                probe_ok=0"), check)
        self.assertIn("strict_graph=1", init_script)
        self.assertIn("first-boot-probe-passed-degraded", init_script)

    def test_ui_startup_contract_covers_payload_services_and_airplay_default(self) -> None:
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        for script in (
            "libreecho-airplayd.init",
            "libreecho-sttd.init",
            "libreecho-ttsd.init",
            "libreecho-agentd.init",
        ):
            self.assertIn(f'"etc/init.d/{script}"', builder_source)
        self.assertIn("mount_runtime || return 1", builder_source)
        self.assertIn("airplay_enabled_at_boot=1", builder_source)
        self.assertIn("integrations & 16", builder_source)
        self.assertIn("persistent AirPlay disable", builder_source)

    def test_streaming_voice_services_defer_until_feature_staging(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        service_line = 'services="logd networkd timed audiod micd ledd buttond btd web"'
        self.assertIn(service_line, init_script)
        self.assertLess(service_line.index("audiod"), service_line.index("buttond"))
        self.assertLess(service_line.index("ledd"), service_line.index("buttond"))
        self.assertIn("feature-services-deferred-until-staged", init_script)
        for service in ("airplayd", "sttd", "ttsd", "agentd"):
            self.assertNotIn(
                f'services="logd networkd timed audiod micd {service}',
                init_script,
            )

    def test_hostname_is_derived_from_audited_idme_serial(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("/data/libreecho/config/web-config.json", init_script)
        self.assertIn('"hostname_persisted"', init_script)
        self.assertIn("hostname_source=persisted", init_script)
        self.assertIn("if=/proc/idme/serial", init_script)
        self.assertIn("serial_suffix=${serial#\"$serial_prefix\"}", init_script)
        self.assertIn('hostname="LibreEcho-$serial_suffix"', init_script)
        # An unreadable serial must not leave the kernel default "(none)".
        self.assertIn("hostname=libreecho", init_script)
        self.assertIn("hostname_source=fallback", init_script)
        self.assertIn("/proc/sys/kernel/hostname", init_script)
        self.assertIn('log "hostname-set:$hostname:$hostname_source"', init_script)

    def test_boot_hostname_runs_every_source_as_shipped(self) -> None:
        """#394: run set_boot_hostname itself; an unreadable serial names it libreecho."""
        busybox = shutil.which("busybox")
        if busybox is None:
            self.skipTest("busybox is required to run the init hostname function")
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        start = init_script.index("\nset_boot_hostname()\n{\n") + 1
        end = init_script.index("\n}\n", start) + len("\n}\n")
        function = init_script[start:end]
        paths = ("/data/libreecho/config/web-config.json", "/proc/idme/serial",
                 "/proc/sys/kernel/hostname")
        for path in paths:
            self.assertEqual(function.count(path), 1, path)
        cases = (
            # name, serial file content (None: unreadable), persisted config,
            # expected hostname, expected source
            ("serial", "G0X0AB12CD34WXYZ\n", None, "LibreEcho-WXYZ", "default"),
            ("unreadable", None, None, "libreecho", "fallback"),
            ("short", "ab\n", None, "libreecho", "fallback"),
            ("persisted", None,
             '{\n  "hostname": "Kitchen",\n  "hostname_persisted": true\n}\n',
             "Kitchen", "persisted"),
        )
        for name, serial, config, expected, source in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config_path, serial_path, hostname_path = (
                    root / "web-config.json", root / "serial", root / "hostname")
                if serial is not None:
                    serial_path.write_text(serial)
                if config is not None:
                    config_path.write_text(config)
                body = function
                for path, replacement in zip(paths, (config_path, serial_path, hostname_path)):
                    body = body.replace(path, str(replacement))
                log_path = root / "log"
                script = (f"BB={busybox}\n"
                          f"log() {{ printf '%s\\n' \"$*\" >> {log_path}; }}\n"
                          f"{body}set_boot_hostname\n")
                result = subprocess.run([busybox, "sh", "-c", script], text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(hostname_path.read_text(), expected + "\n")
                log = log_path.read_text()
                self.assertIn(f"hostname-set:{expected}:{source}\n", log)
                self.assertEqual("hostname-idme-serial-unavailable" in log,
                                 source == "fallback")

    def test_wifi_configuration_uses_persistent_secret_store(self) -> None:
        init_script = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn(
            "/data/libreecho/config/wpa_supplicant.conf", init_script
        )
        self.assertIn("update_config=1", init_script)
        self.assertIn('WIFI_CONF="$wifi_profile"', init_script)

    def test_wifi_regulatory_database_is_packaged_and_verified(self) -> None:
        expected = {
            "regulatory.db": "5560f4f0fdac7d1bb2adf8d4d083f39e3bee5ba55192feadadc091df55a813eb",
            "regulatory.db.p7s": "5dd27969661bed1e021ce435f535a53f201705bda14c2dba0db6353d1cdc6fff",
        }
        for name, digest in expected.items():
            path = TOOLS_DIR / "initramfs" / name
            self.assertTrue(path.is_file(), name)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        for name in expected:
            self.assertIn(f'"{name}": ("lib/firmware/{name}", 0o644)', builder)
            self.assertIn(f'"{name}": 0o644', verifier_source)
            self.assertIn(f'"{name}": "lib/firmware/{name}"', verifier_source)

    def test_device_node_setup_is_not_activation(self) -> None:
        entries = {
            "libreecho-init": self.control(
                "libreecho-init", b"mknod /dev/wmtWifi c 190 0\nchmod 0660 /dev/wmtWifi\n"
            )
        }
        verifier.validate_no_connectivity_autostart(entries)

    def test_linux61_adb_uses_configfs_functionfs_before_binding_udc(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertNotIn("/sys/class/android_usb/android0", source)
        self.assertIn("/sys/kernel/config/usb_gadget/libreecho", source)
        self.assertIn("mount -t configfs configfs /sys/kernel/config", source)
        self.assertIn("functions/ffs.adb", source)
        self.assertIn("configs/c.1/ffs.adb", source)
        self.assertIn(
            "mount -t functionfs -o uid=2000,gid=2000,no_disconnect=1 "
            "adb /dev/usb-ffs/adb",
            source,
        )
        self.assertIn("configfs-mounted", source)
        self.assertIn("functionfs-mounted", source)
        self.assertIn("adbd-started:", source)
        self.assertNotIn("--root_seclabel", source)
        self.assertIn("export ADB_TRACE=all", source)
        self.assertIn("adbd-diagnostic-begin", source)
        self.assertIn("adbd-task:", source)
        self.assertIn("adbd-fd:", source)
        self.assertIn("adbd-log:", source)
        self.assertIn("adbd-exit-status:", source)
        self.assertIn("configfs-udc-bound:", source)
        self.assertIn("functionfs-ready", source)
        create = source.index('G=/sys/kernel/config/usb_gadget/libreecho')
        ffs_mount = source.index("mount -t functionfs", create)
        adbd = source.index("start_adbd\n", ffs_mount)
        self.assertEqual(source.count("/sbin/adbd --device_banner=device"), 1)
        self.assertLess(source.index("/sbin/adbd --device_banner=device"), create)
        endpoints = source.index("/dev/usb-ffs/adb/ep1", adbd)
        bind = source.index('> "$G/UDC"', endpoints)
        self.assertLess(create, ffs_mount)
        self.assertLess(ffs_mount, adbd)
        self.assertLess(adbd, endpoints)
        self.assertLess(endpoints, bind)

    def test_adb_transport_survives_ffs_close_with_detached_udc_rebind(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("ensure_chr /dev/kmsg 1 11", source)
        self.assertLess(
            source.index("ensure_chr /dev/kmsg 1 11"), source.index("\nlog()\n")
        )
        # f_fs clears the UDC when adbd closes it unless no_disconnect is set;
        # its fsparam_bool rejects the bare flag, so the value is required.
        self.assertIn(",no_disconnect=1 adb /dev/usb-ffs/adb", source)
        bind = source.index('> "$G/UDC"', source.index("/dev/usb-ffs/adb/ep1"))
        supervisor = source.index('while $BB kill -0 "$adbd_pid"', bind)
        self.assertLess(bind, supervisor)
        opener = source.rindex("(", 0, supervisor)
        self.assertEqual(source[opener:opener + 1], "(")
        self.assertIn(") &", source[opener:])
        block = source[opener:source.index(") &", opener)]
        self.assertIn('echo "$udc" > "$G/UDC"', block)
        self.assertIn('[ -e /dev/usb-ffs/adb/ep1 ]', block)
        self.assertIn('[ -e /dev/usb-ffs/adb/ep2 ]', block)

    def run_udc_rebind_poller(self, *, polls: int, role: str = "device",
                              udc_refuses: bool = False) -> tuple[str, list[str], str]:
        """Run the init's detached UDC poller body for `polls` adbd liveness checks.

        BB is a stub: `kill -0` reports adbd alive `polls` times, `sleep`
        records its interval instead of sleeping.  FunctionFS and the USB role
        class are rewritten to a scratch tree.
        """
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        supervisor = source.index('while $BB kill -0 "$adbd_pid"',
                                  source.index("no_disconnect should keep"))
        opener = source.rindex("(\n", 0, supervisor)
        body = source[opener + 2:source.index("\n                ) &", opener)]
        busybox = shutil.which("busybox") or "/bin/busybox"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ffs = root / "ffs"
            ffs.mkdir()
            (ffs / "ep1").write_text("")
            (ffs / "ep2").write_text("")
            role_dir = root / "usb_role" / "musb-role"
            role_dir.mkdir(parents=True)
            (role_dir / "role").write_text(role + "\n")
            gadget = root / "gadget"
            gadget.mkdir()
            if udc_refuses:
                (gadget / "UDC").mkdir()
            else:
                (gadget / "UDC").write_text("\n")
            (root / "alive").write_text(f"{polls}\n")
            stub = root / "bb"
            stub.write_text(
                "#!" + busybox + " sh\n"
                f"state={shlex.quote(str(root))}\n"
                'case "$1" in\n'
                '  sleep) printf "%s\\n" "$2" >> "$state/sleeps"; exit 0 ;;\n'
                '  kill) n=$(' + busybox + ' cat "$state/alive"); [ "$n" -gt 0 ] || exit 1\n'
                '        echo $((n - 1)) > "$state/alive"; exit 0 ;;\n'
                'esac\n'
                'exec ' + busybox + ' "$@"\n'
            )
            stub.chmod(0o755)
            body = body.replace("/dev/usb-ffs/adb", str(ffs))
            body = body.replace("/sys/class/usb_role", str(root / "usb_role"))
            script = (
                f"BB={shlex.quote(str(stub))}\n"
                f"G={shlex.quote(str(gadget))}\n"
                "udc=musb-hdrc.0.auto\n"
                "adbd_pid=4242\n"
                f"log() {{ printf '%s\\n' \"$*\" >> {shlex.quote(str(root / 'log'))}; }}\n"
                + body + "\n"
            )
            result = subprocess.run([busybox, "sh", "-c", script], text=True,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            log = (root / "log").read_text() if (root / "log").exists() else ""
            sleeps = ((root / "sleeps").read_text().split()
                      if (root / "sleeps").exists() else [])
            bound = "" if udc_refuses else (gadget / "UDC").read_text()
            return log, sleeps, bound

    def test_udc_rebind_poller_is_bounded_and_rebinds_once(self) -> None:
        log, sleeps, bound = self.run_udc_rebind_poller(polls=70)
        self.assertEqual(bound.strip(), "musb-hdrc.0.auto")
        self.assertEqual(log.splitlines(),
                         ["udc-rebound:musb-hdrc.0.auto", "udc-rebind-supervisor-exit"])
        # One-second polls only while the boot transport settles, then 15 s:
        # it never polls every second for adbd's lifetime.
        self.assertEqual(sleeps, ["1"] * 60 + ["15"] * 10)

    def test_udc_rebind_poller_leaves_a_host_role_alone(self) -> None:
        log, sleeps, bound = self.run_udc_rebind_poller(polls=5, role="host")
        self.assertEqual(bound.strip(), "")
        self.assertEqual(log.splitlines(), ["udc-rebind-supervisor-exit"])

    def test_udc_rebind_poller_gives_up_on_a_refusing_udc(self) -> None:
        log, sleeps, _ = self.run_udc_rebind_poller(polls=200, udc_refuses=True)
        self.assertEqual(log.splitlines(), [
            "udc-rebind-failed:musb-hdrc.0.auto:1",
            "udc-rebind-failed:musb-hdrc.0.auto:2",
            "udc-rebind-failed:musb-hdrc.0.auto:3",
            "udc-rebind-gave-up",
            "udc-rebind-supervisor-exit",
        ])
        self.assertEqual(sleeps, ["1", "1"])

    def test_production_pipeline_requires_full_mt8163_hardware_closure(self) -> None:
        """Regression: a generic FunctionFS kernel must not pass as MT8163-ready."""
        pipeline_build = pipeline_text("build.sh")
        required_lines = (
            "require_config USB_MUSB_MEDIATEK y",
            "require_config USB_CONFIGFS y",
            "require_config USB_CONFIGFS_F_FS y",
            "require_config USB_CONFIGFS_RNDIS y",
            "require_config PINCTRL_MT8163 y",
            "require_config MTK_MT8163_CONSYS y",
            "require_config MTK_COMBO_WIFI y",
            "require_config LEDS_CLASS_MULTICOLOR y",
            "require_config LEDS_IS31FL32XX y",
            "require_config MTK_MT8163_BLUEZ_HCI y",
            "require_config MFD_MT6397 y",
            "require_config REGULATOR_MT6323 y",
            "require_config POWER_RESET_MT6323 y",
            "require_config RTC_DRV_MT6397 y",
            "require_config KEYBOARD_MTK_PMIC y",
            "require_config PWM_MEDIATEK y",
            "require_config NVMEM_MTK_EFUSE y",
            "require_config IIO_ST_LSM6DSX y",
            "require_config AMZ_PRIVACY y",
            "require_config SND_SOC_TLV320AIC32X4 y",
            "require_config SND_SOC_TLV320AIC32X4_I2C y",
            "require_config SND_SOC_AMZN_MT8163_SPI_AUDIO y",
            "require_config SND_SOC_MT8163_RADAR_PUFFIN y",
            "require_config LEDS_MT6323 y",
            "require_config FILE_LOCKING y",
            "require_config INOTIFY_USER y",
            "require_config IP_MULTICAST y",
            "require_config BLK_DEV_LOOP y",
            "require_config SQUASHFS_LZ4 y",
        )
        for required in required_lines:
            with self.subTest(required=required):
                self.assertIn(required, pipeline_build)
        self.assertNotIn("require_config USB_FUNCTIONFS y", pipeline_build)
        self.assertIn(
            'KERNEL_DTB="$KERNEL_OUT/arch/arm/boot/dts/libreecho-radar-puffin.dtb"',
            pipeline_build,
        )
        self.assertIn('cp -- "$KERNEL_DTB" "$RUN/libreecho-radar-puffin.dtb"', pipeline_build)
        self.assertIn('DTB_VERIFIER="$TOOLS_DIR/verify_radar_puffin_dtb.py"', pipeline_build)
        self.assertIn('python3 -B "$DTB_VERIFIER" --dtb "$KERNEL_DTB"', pipeline_build)
        self.assertIn("RADAR_PUFFIN_DAC_PROCESSING_BLOCK", pipeline_build)
        self.assertIn("AFE_APLL2_DIV0_SEL_4", pipeline_build)
        self.assertIn("AFE_I05_TO_O03", pipeline_build)
        self.assertIn('cp -- "$KERNEL_OUT/.config" "$RUN/kernel.config"', pipeline_build)
        self.assertIn('kernel_config_sha="$(sha256sum "$RUN/kernel.config"', pipeline_build)
        self.assertIn("kernel_config=$RUN/kernel.config", pipeline_build)
        self.assertIn("kernel_config_sha256=$kernel_config_sha", pipeline_build)
        self.assertNotIn("WIFI_DTB_SHA256=", pipeline_build)
        self.assertEqual(
            pipeline_build.count('ui_diff_sha="$(source_state_sha256 "$UI_SOURCE")"'),
            1,
        )
        ui_builder = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        stable_untracked_hash = (
            'sha256sum "$repository/$relative" | awk \'{print $1}\''
        )
        self.assertIn(stable_untracked_hash, pipeline_build)
        self.assertIn(stable_untracked_hash, ui_builder)

    def test_usb_diagnostic_boot_keeps_connectivity_manual(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        defconfig = (TOOLS_DIR.parent.parent / "arch/arm/configs/mt8163_arm32_defconfig").read_text()
        self.assertIn("CONFIG_KEYBOARD_GPIO=y", defconfig)
        self.assertIn("create_input_nodes()", source)
        self.assertIn("/dev/input/$name", source)
        self.assertIn("input-devnodes-created", source)
        self.assertIn("log init-ready-pid1-managed", source)
        self.assertIn("start_wifi_network >>/tmp/wifi-boot.log 2>&1 &", source)
        self.assertIn("wifi-network-worker-started-after-adb", source)
        self.assertIn("/tmp/wifi.activation.claim", source)
        self.assertIn('$BB mkdir /tmp/wifi.activation.claim', source)
        self.assertIn("wifi_request_loop()", source)
        self.assertIn("/tmp/wifi.request", source)
        self.assertIn("wifi_request_loop &", source)
        self.assertIn("wifi-request-supervisor-started", source)
        self.assertIn("wifi-request-start-accepted", source)
        self.assertIn("wifi-request-duplicate-rejected", source)
        self.assertIn("LIBREECHO_WIFI_RC=", source)
        self.assertLess(
            source.index("log init-ready-pid1-managed"),
            source.index("wifi_request_loop &"),
        )
        self.assertIn("SERVICE_PROFILE=diagnostic", source)
        self.assertIn('SERVICE_PROFILE_VALUE=$($BB cat /etc/libreecho/service-profile', source)
        self.assertIn("service-profile-invalid-fallback-diagnostic", source)
        policy = source.index('if [ "$SERVICE_PROFILE" = diagnostic ]; then')
        manual = source.index("log wifi-network-policy-manual-single-shot", policy)
        automatic = source.index(
            "start_wifi_network >>/tmp/wifi-boot.log 2>&1 &", policy
        )
        automatic_log = source.index("log wifi-network-worker-started-after-adb", automatic)
        self.assertLess(manual, automatic)
        self.assertLess(automatic, automatic_log)
        self.assertIn('services="logd timed web"', source)
        self.assertIn("ui-connectivity-services-disabled-for-diagnostic-profile", source)
        self.assertNotIn("USB_DIAGNOSTIC_MODE=1", source)
        self.assertNotIn("--allow-insecure-lan", source)
        self.assertNotIn("ui-web-production-loopback-fallback", source)
        self.assertIn("ui-web-production-lan", source)
        self.assertIn("web_listen=0.0.0.0:8080", source)
        self.assertNotIn("if [ -r /data/libreecho/config/users ]; then", source)
        self.assertNotIn("libreecho-update-fetch watch", source)
        # The health worker is started for every OTA image, not only a
        # production one: its rollback half must run on the boot after the
        # bootloader fell back whatever the service profile is, or the failed
        # candidate's records strand the update flow.  Candidate confirmation
        # stays production-only, gated inside the worker.
        self.assertIn('if [ "$IMAGE_PROFILE" = ota ]; then', source)
        self.assertIn("ota-background-worker-started", source)
        self.assertIn("ota-background-workers-disabled-for-non-ota-profile", source)
        self.assertIn(
            "ota-health-confirmation-skipped-non-production-profile", source
        )
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn('"activation": "manual-single-shot-after-adb"', builder)
        self.assertIn(
            'network.get("activation") != "manual-single-shot-after-adb"',
            verifier_source,
        )
        self.assertIn("reboot-supervisor-started", source)
        self.assertIn("/tmp/reboot.request", source)
        self.assertIn("runme-timeout", source)
        self.assertIn("/run/libreecho-control/runme.cancel", source)
        self.assertNotIn("/tmp/runme.cancel", source)
        self.assertIn("wmt_stock_compat", source)
        self.assertIn("--no-function-on", source)
        self.assertIn("--ok --once", source)
        self.assertIn("pidof wmt_launcher", source)
        self.assertIn("timeout 30", source)
        self.assertIn("/sbin/libreecho-wifi", source)
        self.assertIn("/etc/udhcpc.script", (TOOLS_DIR / "initramfs/libreecho-wifi").read_text())
        self.assertNotIn("/system/vendor/bin/wmt_loader >/tmp/wifi-wmt-loader.log", source)

    def test_production_ota_health_worker_checks_full_service_graph(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        # The worker is launched in the background and, unless it reboots,
        # publishes ota-health-settled for the local services gate (#170).
        self.assertIn('( ota_health_confirm_worker; : > "$OTA_HEALTH_SETTLED" ) &', source)
        self.assertIn('[ "$SERVICE_PROFILE" = production ]', source)
        for socket_path in (
            "/run/libreecho/network.sock",
            "/run/libreecho/audio.sock",
            "/run/libreecho/mic.sock",
            "/run/libreecho/led.sock",
            "/run/libreecho/bluetooth.sock",
            "/run/libreecho/stt.sock",
            "/run/libreecho/tts.sock",
            "/run/libreecho/agent.sock",
            "/run/libreecho/airplay.sock",
        ):
            self.assertIn(socket_path, source)
        self.assertIn("ota-health-services-not-ready", source)
        # Confirmation is production-only; the worker is not.
        self.assertIn("ota-background-worker-started", source)
        self.assertIn(
            "ota-health-confirmation-skipped-non-production-profile", source
        )

    def test_userdata_mount_is_identity_checked_and_non_destructive(self) -> None:
        source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("USERDATA=/dev/mmcblk0p16", source)
        self.assertIn("PARTNAME=userdata", source)
        self.assertIn("USERDATA_MIN_SECTORS=2137088", source)
        self.assertIn("USERDATA_LABEL=LIBREECHO_DATA", source)
        self.assertIn('userdata_identity "$USERDATA" "$USERDATA_SYS"', source)
        self.assertIn("mount -t ext4 -o rw,nosuid,nodev,noatime", source)
        self.assertIn("userdata-mount-failed", source)
        self.assertNotIn("mkfs", source)
        self.assertLess(source.index("userdata-mounted"), source.index("start_ui_services"))

    def test_time_service_is_packaged_and_started(self) -> None:
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        bundle_source = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        init_source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        for expected in (
            "libreecho-timed", "libreecho-timed.init", "etc/libreecho/ntp.conf",
        ):
            self.assertIn(expected, builder_source)
            self.assertIn(expected, bundle_source)
        self.assertIn(
            'services="logd networkd timed audiod', init_source
        )

    def test_timer_daemon_is_packaged_in_every_layer(self) -> None:
        """Issue #162: the timer daemon must survive every packaging layer.

        LibreEcho-UI builds libreecho-timerd and installs
        etc/init.d/libreecho-timerd.init, but Platform dropped both: the bundle
        builder neither verified nor staged them, and the image stage copies an
        explicit whitelist that never named them either.  The published image
        therefore had neither file.  The independent verifier requires the
        exact UI file set, so every layer has to be checked, not just one.
        """
        bundle_source = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()

        binary_blocks = shell_for_blocks(bundle_source, "for binary in \\\n")
        verify_block = next(
            block for block in binary_blocks if "statically linked" in block
        )
        install_block = next(
            block for block in binary_blocks if "install -m 0755" in block
        )
        script_blocks = shell_for_blocks(bundle_source, "for script in \\\n")
        self.assertEqual(len(script_blocks), 1)

        # The static ARM32 loop rejects a dynamic or non-ARM binary, so a
        # daemon that is installed but never verified would ship unvalidated.
        self.assertIn("libreecho-timerd", shell_for_items(verify_block))
        self.assertIn("libreecho-timerd", shell_for_items(install_block))
        self.assertIn("libreecho-timerd.init", shell_for_items(script_blocks[0]))

        builder_binaries = python_string_list(builder_source, "    for binary in (\n")
        builder_scripts = python_string_list(builder_source, "    for script in (\n")
        self.assertIn("libreecho-timerd", builder_binaries)
        self.assertIn("libreecho-timerd.init", builder_scripts)

        self.assertIn("usr/local/sbin/libreecho-timerd", verifier.UI_BINARY_NAMES)
        self.assertIn("etc/init.d/libreecho-timerd.init", verifier.UI_INIT_NAMES)

        # Deriving the expectation from the verifier catches a layer that is
        # edited without the others: the image manifest has to contain exactly
        # the files the bundle stages and the builder copies.
        verified_binaries = {Path(name).name for name in verifier.UI_BINARY_NAMES}
        verified_scripts = {Path(name).name for name in verifier.UI_INIT_NAMES}
        self.assertEqual(set(shell_for_items(install_block)), verified_binaries)
        self.assertEqual(set(builder_binaries), verified_binaries)
        self.assertEqual(set(shell_for_items(script_blocks[0])), verified_scripts)
        self.assertEqual(set(builder_scripts), verified_scripts)

    def test_discovery_supervisor_is_packaged_in_every_layer(self) -> None:
        """The 0.14 mDNS re-arch moved responder ownership to libreecho-mdnsd.

        LibreEcho-UI builds it and its init script shipped, but the binary was
        absent from all three Platform layers: the bundle builder's static
        verify loop and its install loop, the image stage's binary list, and the
        verifier's expectation set. That is Issue #162's failure mode for a
        different daemon. Its consequence is visible on hardware: with no
        supervisor the init falls back to a bare Avahi, so a unit published its
        RAOP record while publishing no _airplay._tcp record at all and stayed
        invisible to AirPlay pickers.
        """
        bundle_source = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()

        binary_blocks = shell_for_blocks(bundle_source, "for binary in \\\n")
        verify_block = next(block for block in binary_blocks if "statically linked" in block)
        install_block = next(block for block in binary_blocks if "install -m 0755" in block)
        self.assertIn("libreecho-mdnsd", shell_for_items(verify_block))
        self.assertIn("libreecho-mdnsd", shell_for_items(install_block))

        builder_binaries = python_string_list(builder_source, "    for binary in (\n")
        self.assertIn("libreecho-mdnsd", builder_binaries)
        self.assertIn("usr/local/sbin/libreecho-mdnsd", verifier.UI_BINARY_NAMES)

    def test_shared_discovery_runtime_stages_its_contract_directories(self) -> None:
        """A contract directory carries no inventory record, so stage it explicitly.

        Measured on hardware: the shipped runtime had no
        usr/local/lib/libreecho-mdns/root/etc/avahi/services although
        runtime-contract.json declares it, because staging walked the runtime
        manifest's files and an empty directory is not one. That directory is
        where the shared responder looks for a service definition to announce.
        """
        contract = json.loads((TOOLS_DIR / "mdns/runtime-contract.json").read_text())
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            builder.stage_mdns_runtime_dirs(stage, contract)
            services = stage / "usr/local/lib/libreecho-mdns/root/etc/avahi/services"
            self.assertTrue(services.is_dir(), sorted(p.as_posix() for p in stage.rglob("*")))
            self.assertEqual(stat.S_IMODE(services.stat().st_mode), 0o755)
            # The control socket and pidfile live outside the runtime root and
            # are created at runtime, so staging must not invent them.
            self.assertFalse((stage / "run/libreecho").exists())
            self.assertFalse((stage / "var/run").exists())

    def test_discovery_runtime_directory_staging_fails_closed(self) -> None:
        contract = json.loads((TOOLS_DIR / "mdns/runtime-contract.json").read_text())
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            # An intermediate symlink must be refused, not followed: the rest of
            # the path would be created outside the stage.
            etc = stage / "usr/local/lib/libreecho-mdns/root/etc"
            etc.mkdir(parents=True)
            (etc / "avahi").symlink_to(stage.parent)
            with self.assertRaises(SystemExit):
                builder.stage_mdns_runtime_dirs(stage, contract)
            self.assertFalse((stage.parent / "services").exists())

        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            target = stage / "usr/local/lib/libreecho-mdns/root/etc/avahi"
            target.mkdir(parents=True)
            (target / "services").write_text("not a directory\n")
            with self.assertRaises(SystemExit):
                builder.stage_mdns_runtime_dirs(stage, contract)

        for malformed in ({}, {"state_root": ""}, "not-a-dict"):
            with tempfile.TemporaryDirectory() as work:
                with self.assertRaises(SystemExit):
                    builder.stage_mdns_runtime_dirs(Path(work), {"runtime_dirs": malformed})

        # A contract that names only its state root has no directory to stage:
        # that is a no-op, not a failure.
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            builder.stage_mdns_runtime_dirs(stage, {"runtime_dirs": {"state_root": "/only/root"}})
            self.assertEqual(sorted(p.as_posix() for p in stage.rglob("*")), [])

    def test_timer_daemon_is_in_every_production_service_graph(self) -> None:
        """Issue #162: packaging the daemon is useless unless it is started."""
        init_source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        graphs = production_service_graphs(init_source)
        self.assertEqual(len(graphs), 5, graphs)

        # The diagnostic/payload-excluded graph stays deliberately scoped: a
        # diagnostic slot carries no timer state and must not start timerd.
        self.assertEqual(graphs[0], ["logd", "timed", "web"])
        self.assertIn(
            '[ "$SERVICE_PROFILE" = diagnostic ] || [ "$FEATURE_POLICY" = exclude ]',
            init_source,
        )

        for graph in graphs[1:]:
            self.assertIn("timerd", graph)
            # The Web UI/API plane reads /run/libreecho/timer.sock, so the
            # daemon has to be running before the web daemon starts.
            self.assertLess(graph.index("timerd"), graph.index("web"))
            # timerd rings through audiod, so it starts after the audio daemon.
            self.assertLess(graph.index("audiod"), graph.index("timerd"))

    def test_timer_socket_becomes_ready_through_the_boot_service_graph(self) -> None:
        """Issue #162: the shipped graph must reach the timer readiness socket.

        ``start_ui_services`` and ``apply_timezone`` are extracted verbatim from
        the image's PID 1 script and executed with only their filesystem roots
        redirected into a temporary sandbox, so the graph selection, the
        init-script dispatch and the artifact-presence decision under test are
        the shipped ones.  The daemons are stubs: this proves the Platform
        startup contract (the graph reaches libreecho-timerd and the readiness
        socket the Web/API plane connects to appears before web), not the timer
        logic inside the LibreEcho-UI daemon.
        """
        init_source = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        extracted = {}
        for name in ("apply_timezone", "stop_ui_voice_owners", "start_ui_services"):
            match = re.search(rf"(?ms)^{name}\(\)\n.*?^}}\n", init_source)
            if match is None:
                self.fail(f"{name}() is not extractable from libreecho-init")
            extracted[name] = match.group(0)

        roots = (
            "/usr/local/sbin", "/etc/init.d", "/var/run", "/var/log",
            "/run/libreecho", "/data/libreecho", "/tmp/",
        )
        function_text = "".join(extracted.values())
        for root in roots:
            self.assertIn(root, function_text, root)

        with tempfile.TemporaryDirectory() as temporary:
            sandbox = Path(temporary)
            # One pass: a replacement must never be rescanned, or the sandbox
            # prefix itself would be rewritten a second time.
            redirected = re.sub(
                "|".join(re.escape(root) for root in roots),
                lambda found: f"{sandbox}{found.group(0)}",
                function_text,
            )
            for root in roots:
                self.assertIn(f"{sandbox}{root}", redirected, root)
            self.assertNotIn('"/etc/init.d', redirected)

            busybox_shim = sandbox / "bb"
            busybox_shim.write_text('#!/bin/sh\nexec "$@"\n')
            busybox_shim.chmod(0o755)
            web_binary = sandbox / "usr/local/sbin/libreecho-web"
            web_binary.parent.mkdir(parents=True)
            web_binary.write_text("#!/bin/sh\nexit 0\n")
            web_binary.chmod(0o755)

            run_dir = sandbox / "run/libreecho"
            run_dir.mkdir(parents=True)
            # start_ui_services writes its per-service log there.
            (sandbox / "tmp").mkdir()
            started_dir = sandbox / "started"
            started_dir.mkdir()
            timer_socket = run_dir / "timer.sock"
            services = {
                service
                for graph in production_service_graphs(init_source)
                for service in graph
            }
            for service in sorted(services):
                stub = sandbox / "etc/init.d" / f"libreecho-{service}.init"
                stub.parent.mkdir(parents=True, exist_ok=True)
                lines = [
                    "#!/bin/sh",
                    f"# Stub for libreecho-{service}: the real init script in the",
                    "# LibreEcho-UI bundle starts the daemon it packages.",
                    f'marker="{started_dir}/{service}"',
                    f'timer_socket="{timer_socket}"',
                    'case "${1:-}" in',
                    "    start)",
                    '        : >"$marker"',
                ]
                if service == "timerd":
                    # The timer daemon publishes the readiness socket the
                    # Web/API plane connects to; the stub publishes the same
                    # path so the startup contract can be observed.
                    lines.append(
                        f"        {sys.executable} -c \"import socket, sys; "
                        "s = socket.socket(socket.AF_UNIX); "
                        's.bind(sys.argv[1]); s.close()" "$timer_socket"'
                    )
                lines += ["        ;;", "    stop) rm -f \"$marker\" ;;",
                          "    status) test -f \"$marker\"; exit $? ;;",
                          "esac", "exit 0", ""]
                stub.write_text("\n".join(lines))
                stub.chmod(0o755)

            harness = sandbox / "harness.sh"
            harness.write_text(
                "#!/bin/sh\n"
                "set -u\n"
                f'BB="{busybox_shim}"\n'
                "SERVICE_PROFILE=$1\n"
                "FEATURE_POLICY=$2\n"
                "DATA_CLEANUP_OK=1\n"
                "DATA_MOUNTED=1\n"
                f'INIT_TEST_LOG="{sandbox}/log"\n'
                ': >"$INIT_TEST_LOG"\n'
                "log() { printf '%s\\n' \"$*\" >>\"$INIT_TEST_LOG\"; }\n"
                "pmsg_marker() { :; }\n"
                "# Hooks PID 1 defines elsewhere; start_ui_services only has to\n"
                "# observe their success here.\n"
                "activate_feature_transaction() { return 0; }\n"
                "start_shared_discovery_runtime() { :; }\n"
                "start_persisted_feature_services() { :; }\n"
                + redirected
                + "\nstart_ui_services\nexit $?\n"
            )
            harness.chmod(0o755)

            config = sandbox / "data/libreecho/config/web-config.json"
            config.parent.mkdir(parents=True)
            cases = (
                ("production", "preserve", None, True),
                ("production", "preserve", 1, True),
                ("production", "redistributable", None, True),
                ("diagnostic", "preserve", None, False),
                ("production", "exclude", None, False),
            )
            for profile, policy, integrations, expect_timerd in cases:
                label = f"{profile}/{policy}/integrations={integrations}"
                if integrations is None:
                    config.unlink(missing_ok=True)
                else:
                    config.write_text(f'{{"integrations": {integrations}}}\n')
                shutil.rmtree(started_dir)
                started_dir.mkdir()
                timer_socket.unlink(missing_ok=True)

                result = subprocess.run(
                    ["/bin/sh", str(harness), profile, policy],
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertEqual(result.returncode, 0, f"{label}: {result.stderr}")
                started = sorted(entry.name for entry in started_dir.iterdir())
                log_lines = (sandbox / "log").read_text().splitlines()
                if expect_timerd:
                    self.assertIn("timerd", started, label)
                    self.assertTrue(timer_socket.exists(), label)
                    self.assertTrue(
                        stat.S_ISSOCK(timer_socket.lstat().st_mode), label
                    )
                    self.assertIn("ui-service-start:timerd:0", log_lines, label)
                    self.assertLess(
                        log_lines.index("ui-service-start:timerd:0"),
                        log_lines.index("ui-service-start:web:0"),
                        label,
                    )
                    # Every service the graph starts must be one the image
                    # verifier requires, otherwise the graph names an
                    # unpackaged daemon.
                    for service in started:
                        self.assertIn(
                            f"etc/init.d/libreecho-{service}.init",
                            verifier.UI_INIT_NAMES,
                            label,
                        )
                    self.assertNotIn("ui-service-missing", "\n".join(log_lines), label)
                else:
                    self.assertNotIn("timerd", started, label)
                    self.assertFalse(timer_socket.exists(), label)
                    self.assertEqual(started, ["logd", "timed", "web"], label)
                    expected_log = (
                        "feature-services-excluded"
                        if policy == "exclude"
                        else "ui-connectivity-services-disabled-for-diagnostic-profile"
                    )
                    self.assertIn(expected_log, log_lines, label)

    def test_remote_wyoming_clients_use_pinned_musl_runtime(self) -> None:
        bundle_source = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        builder_source = (TOOLS_DIR / "build_recovery_image.py").read_text()
        verifier_source = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        for source in (bundle_source, builder_source, verifier_source):
            self.assertIn("libreecho-sttd-wyoming", source)
            self.assertIn("libreecho-ttsd-wyoming", source)
            self.assertIn("/lib/ld-musl-armhf.so.1", source)
            self.assertIn("libc.musl-armv7.so.1", source)

    def test_fresh_install_confirms_its_own_boot_slot(self) -> None:
        # A clean install (BROM/Amonet or factory) writes no update record.
        # The bootloader still decrements the slot try counter every boot and
        # refuses the slot once it reaches zero while success is 0, so the
        # health worker must confirm the running slot rather than returning
        # early when there is no pending OTA.
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertNotIn(
            "[ -r /data/libreecho/update/pending ] || return 0", init
        )
        self.assertIn("CONFIRM_MODE=first-boot", init)
        self.assertIn("CONFIRM_MODE=ota", init)
        self.assertIn(
            'libreecho-bootctl confirm "$selected_slot"', init
        )
        self.assertIn("first-boot-slot-confirmed", init)
        self.assertIn("first-boot-slot-already-confirmed", init)
        # The confirmation must sit behind its own health gate, never in front of
        # it: the pending record is created before the probes run, and the confirm
        # call follows them.
        self.assertLess(
            init.index('log "first-boot-confirm-pending:$selected_slot"'),
            init.index('while [ "$attempt" -lt 6 ] && [ "$passed" -lt 3 ]; do'),
        )
        self.assertLess(
            init.index('while [ "$attempt" -lt 6 ] && [ "$passed" -lt 3 ]; do'),
            init.index('[ "$passed" -eq 3 ] &&\n           /usr/local/sbin/libreecho-bootctl confirm'),
        )
        # A first boot must never reboot: there is no previously confirmed
        # slot to fall back to.
        self.assertLess(
            init.index('log "first-boot-confirm-failed:$last_check"'),
            init.index("ota-health-confirm-failed-rebooting"),
        )
        self.assertIn(
            'if [ "$CONFIRM_MODE" = ota ]; then', init
        )

    def test_fresh_install_requires_marker_and_persistent_hash_transaction(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        cleanup = (TOOLS_DIR / "initramfs/libreecho-data-cleanup").read_text()
        self.assertIn("first-install-confirm", builder)
        self.assertIn("first-install-marker-absent-or-invalid", init)
        self.assertIn("first-install.pending", init)
        self.assertIn("boot_sha256=", init)
        self.assertIn("first-install.confirmed", init)
        self.assertIn("$BB sync", init)
        self.assertIn("first-install.pending", cleanup)
        self.assertIn("first-install.confirmed", cleanup)
        self.assertNotIn("no pending OTA", init)

    def test_fresh_install_finalization_preserves_pending_on_commit_failure(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        finalization = init[init.index("first_install_confirmed="):init.index("fi\n        # Never restart", init.index("first_install_confirmed="))]
        self.assertIn("if $BB sed", finalization)
        self.assertIn("$BB mv", finalization)
        self.assertIn("$BB rm -f \"$first_install_confirmed\"", finalization)
        self.assertIn("first-install-confirmation-record-finalization-failed", finalization)
        self.assertLess(finalization.index("$BB mv"), finalization.index("$BB rm -f /data/libreecho/update/first-install.pending"))

    def test_boot_slot_diagnostics_are_recorded_on_persistent_userdata(self) -> None:
        # A device that stops booting can report nothing about itself, so the
        # retry countdown the preloader enforces, the confirmation verdict, and
        # the reason no confirmation happened are recorded on userdata while the
        # device still boots.
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        cleanup = (TOOLS_DIR / "initramfs/libreecho-data-cleanup").read_text()
        for marker in (
            "BOOT_HEALTH=/data/libreecho/update/boot-health",
            "BOOT_COUNT=/data/libreecho/update/boot-count",
            "BOOT_HISTORY=/data/libreecho/update/boot-history",
            "bh_write()",
            "bh_history()",
            "bh_bump_count()",
            "bh_skipped()",
            "strict_graph=%s",
        ):
            self.assertIn(marker, init)
        # Every boot is counted and recorded before the worker is launched.
        self.assertLess(
            init.index("bh_boot_count=$(bh_bump_count)"),
            init.index("( ota_health_confirm_worker;"),
        )
        self.assertLess(
            init.index("boot-diagnostics-unavailable"),
            init.index("( ota_health_confirm_worker;"),
        )
        # The record is only taken once the userdata cleanup contract passed.
        self.assertLess(
            init.index("log userdata-cleanup-ok"),
            init.index("bh_boot_count=$(bh_bump_count)"),
        )
        self.assertIn("BOOT_HISTORY_MAX=8", init)
        for marker in (
            "bh_skipped feature-policy-exclude",
            "bh_skipped non-production-profile",
            "bh_skipped first-install-marker-absent-or-invalid",
            "bh_skipped first-boot-slot-unknown",
            "bh_skipped first-install-payload-hash-unavailable",
            "bh_skipped first-install-transaction-invalid",
            "bh_skipped first-install-transaction-write-failed",
            "bh_state=confirmed",
            "bh_state=failed",
            "bh_state=restarting",
        ):
            self.assertIn(marker, init)
        self.assertLess(
            init.index('log "first-boot-confirm-failed:$last_check"'),
            init.index("bh_state=failed"),
        )
        # The cleanup contract must allow the new records on userdata.
        self.assertIn("boot-health boot-count boot-history", cleanup)

    def test_boot_slot_records_are_written_by_the_shipped_helpers(self) -> None:
        # Execute the real bh_* helpers from the shipped init against a scratch
        # update directory and a stub libreecho-bootctl.

        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        start = init.index("\nbh_status=\n")
        end = init.index("\nbh_skipped()\n{")
        end = init.index("\n}\n", end) + 3
        helpers = init[start:end]
        shell = shutil.which("busybox")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            update = root / "update"
            update.mkdir()
            bootctl = root / "bootctl"
            bootctl.write_text(
                "#!/bin/sh\n"
                "printf 'selected_slot=a\\nslot_a_priority=15\\nslot_a_tries=2\\n"
                "slot_a_success=0\\nslot_b_priority=14\\nslot_b_tries=0\\nslot_b_success=1\\n'\n"
            )
            bootctl.chmod(0o755)
            helpers_local = helpers.replace("/usr/local/sbin/libreecho-bootctl", str(bootctl))
            helpers_local = helpers_local.replace("/data/libreecho/update/pending", str(update / "pending"))
            script = root / "run.sh"
            script.write_text(
                ("BB=busybox\n" if shell else "BB=\n")
                + f"BOOT_HEALTH={update}/boot-health\nBOOT_COUNT={update}/boot-count\n"
                + f"BOOT_HISTORY={update}/boot-history\nBOOT_HISTORY_MAX=8\n"
                + f"FIRST_INSTALL_MARKER={root}/marker\n"
                + helpers_local
                + "\nfor i in 1 2 3 4 5 6 7 8 9 10; do\n"
                + "  bh_boot_count=$(bh_bump_count)\n"
                + "  bh_mode_value=$(bh_classify_mode)\n"
                + "  bh_selected=a\n"
                + "  bh_history\n"
                + "  bh_state=pending; bh_last_check=services-degraded; bh_write\n"
                + "done\n"
                + "bh_skipped first-boot-slot-unknown\n"
            )
            (root / "marker").write_text("schema=1\n")
            run = subprocess.run(
                [shell or "sh", *(["sh"] if shell else []), str(script)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual((update / "boot-count").read_text(), "10\n")
            health = (update / "boot-health").read_text()
            self.assertIn("state=skipped\n", health)
            self.assertIn("last_check=first-boot-slot-unknown\n", health)
            self.assertIn("mode=first-boot\n", health)
            self.assertIn("slot_a_tries=2\n", health)
            self.assertIn("slot_b_success=1\n", health)
            history = (update / "boot-history").read_text().splitlines()
            # Bounded, newest last, each line carrying the previous verdict.
            self.assertEqual(len(history), 8)
            self.assertIn("boot=10 ", history[-1])
            self.assertIn("a=15/2/0", history[-1])
            self.assertIn("prev=pending:services-degraded", history[-1])
            self.assertEqual(sorted(p.name for p in update.iterdir()),
                             ["boot-count", "boot-health", "boot-history"])

    def test_ota_vm_asserts_each_phase_and_resets_bcb(self) -> None:
        vm = TOOLS_DIR / "ota-test-vm"
        init = (vm / "build-initramfs.sh").read_text()
        boot = (vm / "boot-test.sh").read_text()
        self.assertIn("R=/work/initramfs", init)
        self.assertIn("data,tmp,tools", init)
        self.assertIn("reset_bcb()", init)
        self.assertGreaterEqual(init.count("reset_bcb"), 3)
        self.assertIn("assert_rc", init)
        self.assertIn("assert_output", init)
        self.assertNotIn("| $B head", init)
        self.assertNotIn("| $B tail", init)
        self.assertIn("qemu_rc=$?", boot)
        self.assertIn("wait $QPID", boot)
        self.assertNotIn('echo "qemu exited rc=$?"', boot)

    def test_bootctl_can_report_running_slot_from_bootloader_hint(self) -> None:
        bootctl = (TOOLS_DIR / "ota/libreecho_bootctl.c").read_text()
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertIn("running_slot", bootctl)
        self.assertIn("status [a|b]", bootctl)
        self.assertIn("androidboot.slot_suffix", init)
        self.assertIn('libreecho-bootctl status "$running_slot"', init)
        self.assertIn("running-slot", init)

    def test_emulation_defaults_to_loopback_published_authenticated_web(self) -> None:
        emulation = TOOLS_DIR / "emulation"
        for name in ("entrypoint.sh", "entrypoint-mock.sh"):
            source = (emulation / name).read_text()
            self.assertIn("--listen 0.0.0.0:8080", source)
            self.assertNotIn("--allow-insecure-lan", source)
        for name in ("README.md", "build.sh"):
            source = (emulation / name).read_text()
            self.assertIn("127.0.0.1:8080:8080", source)
            self.assertNotIn("-p 8080:8080", source)

    def test_ota_target_slots_are_identity_checked_before_block_io(self) -> None:
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        self.assertIn("target_device_for_slot()", updater)
        self.assertIn("target_partname=boot_a_x", updater)
        self.assertIn("target_partname=boot_b_x", updater)
        self.assertIn('grep -qx "PARTNAME=$target_partname"', updater)
        self.assertIn('cat "$target_sys/size"', updater)
        self.assertIn('= "$BOOT_SECTORS"', updater)
        self.assertLess(
            updater.index("target_device_for_slot \"$target\""),
            updater.index('dd if="$STAGING/boot.img" of="$write_device"'),
        )
        # Issue #231: every store the write can reach is identity-checked first.
        status = updater[updater.index("bootctl_status()"):updater.index("backup_running_boot()")]
        self.assertIn("write_device=$target_device", status)
        self.assertNotIn("of=", status)
        confirm = updater[updater.index('confirm_pending()'):]
        self.assertLess(confirm.index('target_device_for_slot "$slot"'),
                        confirm.index('"$FEATURE_TRANSACTION" verify-running'))

    def test_ota_manual_installer_seeds_persistent_channel(self) -> None:
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        self.assertIn("CHANNEL_FILE=$UPDATE_ROOT/automatic-updates", updater)
        self.assertIn("channel_value()", updater)
        self.assertIn("write_channel()", updater)
        setup = updater[updater.index("require_userdata()"):updater.index("target_device_for_slot()")]
        self.assertIn('seed_channel', setup)
        self.assertIn('channel_value()', updater)
        self.assertIn('write_channel()', updater)

        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        parser = (TOOLS_DIR / "initramfs/libreecho-target-manifest").read_text()
        self.assertIn('service_profile', parser)
        self.assertIn('production', parser)
        self.assertIn("update_channel", updater)
        self.assertIn("dev|stable", parser)
        self.assertIn("UPDATE_CHANNEL=$(manifest_value update_channel)", updater)
        self.assertIn("channel_value()", updater)
        self.assertIn("write_channel()", updater)
        self.assertIn('die update_channel_mismatch', updater)
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        self.assertIn("installed_channel", fetcher)
        # A rolled-back signed transaction is held regardless of selected channel;
        # the unique target identity replaces the old version/channel comparison.
        self.assertIn('check_value_from_file "$ROOT/rolled-back" transaction_id', fetcher)
        self.assertIn('check_value_from_file "$ROOT/rolled-back" schema', fetcher)
        self.assertIn("INSTALL_LOCK=$ROOT/install.lock", fetcher)
        self.assertIn("userdata_not_mounted", fetcher)
        self.assertNotIn("pending_channel_race", fetcher)
        self.assertNotIn("migrate_pending_channel", fetcher)
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn("args.expected_update_channel, args.expected_busybox_sha256", verifier)
        self.assertIn("die update_channel_mismatch", updater)

    def test_ota_status_reports_effective_feature_payload_identity(self) -> None:
        """Status must expose preserved payload and running-daemon identities."""
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        for feature, daemon in (
            ("airplay2", "libreecho-audio-engine"),
            ("tts", "libreecho-ttsd"),
            ("wakeword", "libreecho-waked"),
            ("stt", "libreecho-sttd"),
            ("assistant", "libreecho-agentd"),
        ):
            self.assertIn(f"{feature}) daemon={daemon}", updater)
        # The shipped updater keeps the production data root immutable and
        # derives the feature path only from that local constant.  The host
        # fixture rewrites this literal in its generated copy; production does
        # not accept a caller-selected feature root.
        self.assertIn("DATA_ROOT=/data", updater)
        self.assertIn("FEATURE_ROOT=$GENERATIONS/$current/features", updater)
        self.assertIn("feature_root=$FEATURE_ROOT/$feature", updater)
        self.assertIn("payload=$feature_root/payload.squashfs", updater)
        self.assertIn("manifest=$feature_root/manifest.json", updater)
        for field in (
            "payload_sha256", "payload_size", "manifest_sha256",
            "running_daemon_sha256", "effective",
        ):
            self.assertIn(f"feature_${{feature}}_{field}", updater)
        self.assertIn("feature_status()", updater)
        self.assertIn("printf '%s\\n' \"$digest\"", updater)
        self.assertNotIn("printf '%s\\\\n' \"$digest\"", updater)
        self.assertIn('"/proc/$pid/exe"', updater)
        status_block = updater[updater.index("    status)"):]
        self.assertIn("feature_status", status_block)

    def test_preserve_ota_manifest_binds_payload_and_daemon_identities(self) -> None:
        """A preserve OTA must carry every identity that the device retains."""
        from nacl.signing import SigningKey

        daemon_paths = {
            "airplay2": ("airplay", "usr/local/sbin/libreecho-audio-engine"),
            "tts": ("tts", "usr/local/sbin/libreecho-ttsd"),
            "wakeword": ("wakeword", "usr/local/sbin/libreecho-waked"),
            "stt": ("stt", "usr/local/sbin/libreecho-sttd"),
            "assistant": ("assistant", "usr/local/sbin/libreecho-agentd"),
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            features = {}
            for feature, (manifest_feature, daemon) in daemon_paths.items():
                features[manifest_feature] = {
                    "payload": {
                        "sha256": "a" * 64,
                        "size": 123,
                        "manifest_sha256": "b" * 64,
                        "files": {daemon: {"sha256": "c" * 64}},
                    },
                }
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "production",
                "feature_policy": "preserve",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
                **features,
            }))
            output = root / "update.ota.tar"
            subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1", "--signing-key", str(private),
                "--public-key", str(public), "--service-profile", "production",
                "--feature-policy", "preserve", "--update-channel", "dev",
                "--output", str(output),
            ], check=True, capture_output=True, text=True)
            with tarfile.open(output, "r:") as archive:
                manifest = archive.extractfile("manifest").read().decode()
            self.assertIn("manifest_version=2\n", manifest)
            for feature in daemon_paths:
                self.assertIn(f"feature_{feature}_payload_sha256={'a' * 64}\n", manifest)
                self.assertIn(f"feature_{feature}_payload_size=123\n", manifest)
                self.assertIn(f"feature_{feature}_manifest_sha256={'b' * 64}\n", manifest)
                self.assertIn(f"feature_{feature}_daemon_sha256={'c' * 64}\n", manifest)

    def test_preserve_ota_bundle_rejects_missing_retained_identity(self) -> None:
        """A preserve OTA without candidate daemon identities must fail closed."""
        from nacl.signing import SigningKey

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            boot = root / "boot.img"
            boot_bytes = b"ANDROID!" + bytes((16 * 1024 * 1024) - 8)
            boot.write_bytes(boot_bytes)
            key = SigningKey.generate()
            private = root / "private.hex"
            public = root / "public.hex"
            build_manifest = root / "build-manifest.json"
            private.write_text(key.encode().hex() + "\n")
            public.write_text(key.verify_key.encode().hex() + "\n")
            build_manifest.write_text(json.dumps({
                "image_profile": "ota",
                "service_profile": "production",
                "feature_policy": "preserve",
                "update_channel": "dev",
                "output": {
                    "sha256": hashlib.sha256(boot_bytes).hexdigest(),
                    "size": len(boot_bytes),
                },
            }))
            result = subprocess.run([
                sys.executable, str(TOOLS_DIR / "ota/make_ota_bundle.py"),
                "--boot-image", str(boot), "--build-manifest", str(build_manifest),
                "--version", "test-v1", "--signing-key", str(private),
                "--public-key", str(public), "--service-profile", "production",
                "--feature-policy", "preserve", "--update-channel", "dev",
                "--output", str(root / "update.ota.tar"),
            ], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preserve policy requires candidate feature identities", result.stderr)




    def test_boot_control_accepts_both_supported_boot_layouts(self) -> None:
        """The pinned upstream chain names the slot stores boot_a/boot_b, while the
        legacy Amonet layout exposes the same device nodes as boot_a_x/boot_b_x with
        separate wrapper partitions. Both must validate, the Amonet set must be tried
        first so a unit already on that layout keeps its existing path, and a unit
        matching neither must still fail closed rather than accept either set loosely.

        The product (Lidar) layout is a separate compile-time set tested beside the
        MT8167 builder, not in this shared image.
        """
        source = (TOOLS_DIR / "ota/libreecho_bootctl.c").read_text()
        updater = (TOOLS_DIR / "initramfs/libreecho-update").read_text()
        inspector = (TOOLS_DIR / "inspect_boot_control_root.sh").read_text()

        # Both shared contract sets exist, and the legacy set is selected first.
        self.assertIn("partitions_amonet[]", source)
        self.assertIn("partitions_pinned[]", source)
        self.assertLess(
            source.index('boot_layout = "amonet"'),
            source.index('boot_layout = "pinned"'),
        )

        # The pinned set pins the same nodes and sizes and has no wrappers.
        pinned_start = source.index("partitions_pinned[]")
        pinned = source[pinned_start : source.index("};", pinned_start)]
        for expected in ("mmcblk0p8", "mmcblk0p9", "mmcblk0p10", "mmcblk0p11", "mmcblk0p16"):
            self.assertIn(expected, pinned)
        self.assertIn('"boot_a", 32768', pinned)
        self.assertIn('"boot_b", 32768', pinned)
        self.assertNotIn("mmcblk0p17", pinned)
        self.assertNotIn("mmcblk0p18", pinned)

        # Probing the unused layout stays quiet; the failing set still reports, and
        # the selected layout is reported so an operator can see which one matched.
        self.assertIn("contract_reporting", source)
        self.assertIn('printf("boot_layout=%s\\n", boot_layout)', source)

        # The updater accepts either store name for the slot's device node and keeps
        # the sector pin that rejects a 225280-sector Amonet wrapper partition.
        for slot in ("a", "b"):
            self.assertIn(f"target_partname=boot_{slot}_x", updater)
            self.assertIn(f"target_partname_pinned=boot_{slot}", updater)
        self.assertIn('= "$BOOT_SECTORS"', updater)

        # The inspector reports the layout the unit has instead of demanding one.
        self.assertIn("require_partition_any", inspector)

    def test_host_ota_path_is_explicit_and_uses_guarded_updater(self) -> None:
        host = pipeline_file("ota.sh").read_text()
        preflight = pipeline_file("ota-preflight-root.sh").read_text()
        install = pipeline_file("ota-install-root.sh").read_text()
        self.assertIn("mode=preflight", host)
        self.assertIn("--install", host)
        self.assertIn("--current", host)
        self.assertIn('CURRENT="${LIBREECHO_CURRENT:-$PIPELINE/out/CURRENT}"', host)
        self.assertIn('LIBREECHO_CURRENT="$CURRENT" "$PIPELINE/status.sh"', host)
        status = pipeline_file("status.sh").read_text()
        self.assertIn('CURRENT="${LIBREECHO_CURRENT:-$OUT/CURRENT}"', status)
        self.assertIn("ota_bundle_sha256", host)
        self.assertIn("ota-preflight-root.sh", host)
        self.assertIn("ota-install-root.sh", host)
        self.assertIn("--check-current", host)
        self.assertIn("--confirm-current", host)
        self.assertIn("ota-confirm-current-root.sh", host)
        confirm = pipeline_file("ota-confirm-current-root.sh").read_text()
        self.assertIn("CONFIRM_CURRENT=YES", confirm)
        self.assertIn("OTA_CURRENT_SLOT_CONFIRM_READY", confirm)
        self.assertIn("ALLOW_UNCONFIRMED=1", confirm)
        self.assertIn("libreecho-web.init status", confirm)
        self.assertIn("/dev/usb-ffs/adb/ep0", confirm)
        self.assertIn('confirm "$selected"', confirm)
        self.assertIn("selected_image_sha256", confirm)
        self.assertIn("printf 'reboot\\n' > /tmp/reboot.request", install)
        self.assertNotIn("printf 'ota\\n' > /tmp/reboot.request", install)
        self.assertNotIn("fastboot flash", host)
        for expected in ("mmcblk0p10", "boot_a_x", "mmcblk0p11", "boot_b_x", "32768"):
            self.assertIn(expected, preflight)
        self.assertIn("BOOTCTL=/usr/local/sbin/libreecho-bootctl", preflight)
        self.assertIn("$BOOTCTL status", preflight)
        self.assertIn("ota-preflight-root.sh", install)
        self.assertIn("libreecho-update-host", install)
        self.assertIn("sha256sum", install)

    def test_external_publisher_rejects_packaged_feature_drift(self) -> None:
        """The ramdisk payload identities must match the inherited base CURRENT."""
        publisher = pipeline_text("publish-external-candidate.sh")
        self.assertIn("for feature in ('airplay', 'tts', 'wakeword', 'stt', 'assistant')", publisher)
        self.assertIn("payload.get('sha256')", publisher)
        self.assertIn("payload.get('size')", publisher)
        self.assertIn("payload.get('manifest_sha256')", publisher)
        self.assertIn("check_feature_identity", publisher)
        for feature in ("airplay", "tts", "wakeword", "stt", "assistant"):
            self.assertIn(f"check_feature_identity {feature}", publisher)
        self.assertLess(
            publisher.index("check_feature_identity assistant"),
            publisher.index('mkdir -p "$RUN"'),
        )

    def test_pipeline_requires_distinct_tooling_source_for_legacy_kernel(self) -> None:
        """Canonical image/OTA tooling must be selected explicitly and independently."""
        build = pipeline_text("build.sh")
        self.assertIn(
            'TOOLING_SRC_INPUT="${LIBREECHO_TOOLING_SRC:?ERROR: set LIBREECHO_TOOLING_SRC explicitly}"',
            build,
        )
        self.assertIn('TOOLS_DIR="$TOOLING_SRC/tools/mt8163-arm32"', build)
        self.assertIn('git -C "$TOOLING_SRC" rev-parse --show-toplevel', build)
        self.assertIn('tooling_source=$TOOLING_SRC', build)
        self.assertIn('tooling_git_head=$tooling_head', build)
        self.assertIn('tooling_git_diff_sha256=$tooling_diffsha', build)
        self.assertNotIn('tooling_source=$KERNEL_SRC', build)

    def test_marker_contract_uses_explicit_repository_sources(self) -> None:
        build = pipeline_text("build.sh")
        marker = pipeline_text("check_marker_contract.sh")
        self.assertIn('"$KERNEL_SRC"', build)
        self.assertIn('"$TOOLING_SRC"', build)
        self.assertIn('KERNEL_SRC="${3:-}"', marker)
        self.assertIn('TOOLING_SRC="${4:-}"', marker)
        self.assertIn('if [[ "$PROFILE" == development ]]', marker)
        self.assertNotIn('ROOT/LibreEcho-Kernel', marker)

    def test_pipeline_builds_agent_daemon_from_clean_ui_commit(self) -> None:
        """The UI bundle must not depend on a stale prebuilt agent daemon."""
        build = pipeline_text("build.sh")
        ui_bundle = '"$UI_BUILDER" "$UI_SOURCE" "$RUN/ui-bundle"'
        agent_target = 'build/libreecho-agentd | tee "$RUN/assistant-daemon-build.log"'
        self.assertIn(agent_target, build)
        self.assertLess(build.index(ui_bundle), build.index(agent_target))
        self.assertLess(build.index(agent_target), build.index('AGENT_DAEMON="$UI_SOURCE/build/libreecho-agentd"'))

    def test_pipeline_build_can_preserve_canonical_current(self) -> None:
        """A diagnostic build must emit a local candidate without republishing."""
        build = pipeline_text("build.sh")
        candidate = 'cp -- "$tmp_current" "$RUN/CURRENT.candidate"'
        publish_gate = "if ((publish_current)); then"
        canonical_move = 'mv -f -- "$tmp_current" "$OUT/CURRENT"'
        self.assertIn("--no-publish", build)
        self.assertIn(candidate, build)
        self.assertIn(publish_gate, build)
        self.assertIn(canonical_move, build)
        self.assertLess(build.index(candidate), build.index(publish_gate))
        gated = build.split(publish_gate, 1)[1].split("fi", 1)[0]
        self.assertIn(canonical_move, gated)
        self.assertIn("candidate_record=$RUN/CURRENT.candidate", build)

    def test_host_ota_reboot_waits_for_published_root_result(self) -> None:
        """Do not let the reboot supervisor race /tmp/result publication."""
        host = pipeline_file("ota.sh").read_text()
        install_run = host.rindex(
            'ADB_SERIAL="$ADB_SERIAL" "$ROOT_RUNNER" "$PIPELINE/ota-install-root.sh"'
        )
        install_tail = host[install_run:]
        result_marker = "grep -qx 'OTA_INSTALLED_NOT_REBOOTED'"
        reboot_marker = "printf 'reboot\\\\n' > /tmp/reboot.request"
        self.assertIn(result_marker, install_tail)
        self.assertIn(reboot_marker, install_tail)
        result_gate = host.index(result_marker, install_run)
        reboot_request = host.index(reboot_marker, result_gate)
        self.assertIn("REBOOT_AFTER=0", host)
        self.assertLess(install_run, result_gate)
        self.assertLess(result_gate, reboot_request)
        self.assertIn("OTA_REBOOT_REQUEST_STAGED", host)

    def test_ota_fetch_failure_cannot_become_empty_rollback_hold(self) -> None:
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        self.assertIn("version=$(download_and_inspect) || return 1", fetcher)
        self.assertIn(
            'if [ -n "$candidate_id" ] && [ "$(check_value_from_file "$ROOT/rolled-back" schema)" = 3 ] &&',
            fetcher,
        )
        self.assertLess(fetcher.index('version=$(download_and_inspect) || return 1'), fetcher.index('replay_status=$(automatic_replay_status)'))
        self.assertIn('[ "$candidate_id" = "$(check_value_from_file "$ROOT/rolled-back" transaction_id)" ]', fetcher)
        self.assertIn("check_status_write error", fetcher)
        self.assertIn("404) die asset_missing true", fetcher)
        self.assertNotIn("state_write update-held-after-rollback", fetcher)

    def test_ota_fetch_status_preserves_bounded_sanitized_curl_diagnostics(self) -> None:
        """Host-visible OTA failures identify the curl failure without leaking paths."""
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        for expected in (
            "CURL_STDERR=/run/libreecho/ota-curl.stderr",
            "CURL_DIAGNOSTIC_MAX=160",
            '"$CURL" --fail --location --silent --show-error',
            '--stderr "$CURL_STDERR"',
            "sanitize_status_value()",
            "error_exit=",
            "error_detail=",
            "http_status=",
            "6) die download_dns false",
            "7) die download_connect false",
            "23) die download_write unknown",
            "28) die download_timeout false",
            "35|51|53|54|58|59|60|64|66|77) die download_tls false",
            "47) die download_status true",
            "63) die download_size true",
            "*) die download_transport unknown",
            "4??|5??) die download_http true",
            "*) die download_status true",
            "if ! check_status_write error",
            'echo "ERROR_DETAIL:$error_detail" >&2',
        ):
            self.assertIn(expected, fetcher)
        self.assertIn("tr '\\r\\n' '  '", fetcher)
        self.assertIn("https\\?://", fetcher)
        self.assertIn('cut -c 1-"$CURL_DIAGNOSTIC_MAX"', fetcher)
        self.assertLess(fetcher.index('--stderr "$CURL_STDERR"'), fetcher.index("curl_rc=$?"))
        self.assertLess(fetcher.index('case "$curl_rc" in'), fetcher.index('case "$http_code" in'))
        self.assertLess(fetcher.index("sanitize_status_value()"), fetcher.index("check_status_write()"))
        self.assertNotIn('echo "error=$curl_stderr"', fetcher)

    def test_ota_watcher_checks_and_requires_automatic_update_opt_in(self) -> None:
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        self.assertIn('"$0" check >/tmp/ota-check.log 2>&1', fetcher)
        self.assertIn("automatic_updates_enabled", fetcher)
        self.assertIn('[ "$(check_value status)" = update-available ]', fetcher)
        self.assertIn("set_automatic_updates 1", fetcher)
        self.assertIn("set_automatic_updates 0", fetcher)
        self.assertNotIn('"$0" install >/tmp/ota-fetch.log 2>&1 || true\n        fi', fetcher)

    def test_ota_source_uses_product_release_repository(self) -> None:
        expected = (
            "https://dl.libreecho.org/latest/download/"
            "libreecho-radar-puffin-dev.ota.tar"
        )
        source = (TOOLS_DIR / "initramfs/ota-source.conf").read_text()
        self.assertIn("channel=dev", source)
        self.assertIn("libreecho-radar-puffin-dev.ota.tar", source)
        builder = (TOOLS_DIR / "build_recovery_image.py").read_text()
        self.assertIn('r"libreecho-radar-puffin-(?:dev|stable)\\.ota\\.tar"', builder)
        self.assertIn('overlay_manifest["ota-source.conf"]', builder)
        verifier = (TOOLS_DIR / "verify_recovery_image.py").read_text()
        self.assertIn('f"channel={expected_update_channel}"', verifier)
        self.assertIn('f"libreecho-radar-puffin-{expected_update_channel}.ota.tar"', verifier)
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        self.assertIn(expected, source)
        self.assertIn("RELEASE_MIRROR=https://dl.libreecho.org\n", fetcher)
        self.assertIn(
            "RELEASE_GITHUB=https://github.com/aslater3/LibreEcho/releases\n", fetcher,
        )
        self.assertIn(
            'url="$RELEASE_BASE/latest/download/libreecho-$TARGET_SLUG-$channel.ota.tar"',
            fetcher,
        )
        self.assertNotIn("LibreEcho-Platform/releases", source + fetcher)
        # The fallback names the repository releases are published from today.
        # It used to name the planned organisation home, which 404s until the
        # repository moves (#259). GitHub redirects release URLs after a
        # transfer, so this keeps working then, and the generation tool also
        # accepts the organisation URL so a later fetcher can switch to it.
        generation = (TOOLS_DIR / "initramfs/libreecho-generation").read_text()
        self.assertNotIn("github.com/LibreEcho/LibreEcho/releases\n", fetcher)
        self.assertIn("https://github.com/aslater3/LibreEcho/releases|"
                      "https://github.com/LibreEcho/LibreEcho/releases)", generation)

    def test_ota_channel_persistence_selection_and_cleanup_contract(self) -> None:
        fetcher = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        cleanup = (TOOLS_DIR / "initramfs/libreecho-data-cleanup").read_text()

        self.assertIn("CHANNEL_FILE=$ROOT/automatic-updates", fetcher)
        self.assertNotIn("migrate_pending_channel", fetcher)
        self.assertIn("cleanup_locks\n    trap - EXIT", fetcher)
        self.assertIn("record_channel()", fetcher)
        self.assertIn("record_channel \"$ROOT/installed\"", fetcher)
        self.assertIn(
            "install_lock\n    seed_channel\n    validate_source\n"
            "    prepare_https_client\n    select_release_source\n"
            "    resolve_dev_release || return 1\n    install_unlock",
            fetcher,
        )
        automatic = fetcher[fetcher.index("set_automatic_updates()"):fetcher.index("die()")]
        self.assertIn("fetch_lock\n    install_lock", automatic)

        self.assertLess(fetcher.index("seed_channel"), fetcher.index("check_or_install()"))

        self.assertIn(
            "    validate_source\n    prepare_https_client\n    select_release_source\n",
            fetcher,
        )
        self.assertIn(
            'url="$RELEASE_BASE/latest/download/libreecho-$TARGET_SLUG-$channel.ota.tar"',
            fetcher,
        )
        self.assertNotIn('url=$(config_value url)', fetcher)

        self.assertIn('set-channel)', fetcher)
        self.assertIn('[ "$#" -eq 2 ] || die usage', fetcher)
        self.assertIn('set_channel "$2"', fetcher)
        self.assertIn("channel_value()", fetcher)
        self.assertIn("write_channel \"$channel\"", fetcher)
        self.assertIn(
            'check_children "$DATA_ROOT/libreecho/update" \\\n    channel incoming',
            cleanup,
        )

    def test_fetch_quarantine_survives_current_and_prior_cleanup(self) -> None:
        """Run the real writer, then boot cleanup on its persistent output."""
        fetch = (TOOLS_DIR / "initramfs/libreecho-update-fetch").read_text()
        function = 'quarantine_file()\n' + fetch.split('quarantine_file()\n', 1)[1].split('\ninspect_control_part()', 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / 'data'
            root = data / 'libreecho/update'
            root.mkdir(parents=True)
            package = root / 'github-update.ota.tar'
            package.write_bytes(b'previous verified candidate')
            script = 'BB=busybox\ndie() { exit 1; }\nota_log() { :; }\n' + function + '\nquarantine_file "$ROOT/github-update.ota.tar"\n'
            result = subprocess.run(['/bin/sh', '-c', script], env={**os.environ, 'ROOT': str(root)}, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            retained = list(root.glob('quarantine-*.bad'))
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].read_bytes(), b'previous verified candidate')
            self.assertFalse((root / 'quarantine').exists())
            for _ in range(2):  # candidate boot and fallback share userdata
                result = self._run_cleanup(data)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(retained[0].read_bytes(), b'previous verified candidate')

            # Repeated identical evidence is deduplicated, never overwritten.
            package.write_bytes(b'previous verified candidate')
            result = subprocess.run(['/bin/sh', '-c', script], env={**os.environ, 'ROOT': str(root)}, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(package.exists())
            self.assertEqual(len(list(root.glob('quarantine-*.bad'))), 1)
            # Reject a substituted target while preserving both source and link.
            retained[0].unlink()
            outside = Path(temporary) / 'outside'
            outside.write_bytes(b'untouched')
            retained[0].symlink_to(outside)
            package.write_bytes(b'previous verified candidate')
            result = subprocess.run(['/bin/sh', '-c', script], env={**os.environ, 'ROOT': str(root)}, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(outside.read_bytes(), b'untouched')
            self.assertTrue(package.exists())
            retained[0].unlink()
            # Capacity exhaustion is explicit and does not evict history.
            for i in range(8):
                (root / ('quarantine-' + str(i) * 64 + '.bad')).write_bytes(b'history')
            result = subprocess.run(['/bin/sh', '-c', script], env={**os.environ, 'ROOT': str(root)}, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(package.exists())
            self.assertEqual(len(list(root.glob('quarantine-*.bad'))), 8)

    def test_userdata_cleanup_preserves_persisted_ota_channel(self) -> None:
        cleanup = TOOLS_DIR / "initramfs/libreecho-data-cleanup"
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "data"
            channel = data / "libreecho/update/channel"
            channel.parent.mkdir(parents=True)
            channel.write_text("stable\\n")
            result = subprocess.run(
                ["/bin/sh", str(cleanup)],
                env={
                    **os.environ,
                    "LIBREECHO_DATA_TEST_MODE": "1",
                    "DATA_ROOT": str(data),
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(channel.read_text(), "stable\\n")
            self.assertIn("DATA_CLEANUP_OK", result.stdout)

    def test_data_contract_accepts_real_ping_state(self) -> None:
        # Hardware regression: the first ping build kept its markers in a new
        # /data/libreecho/telemetry/ directory.  The boot data contract rejects
        # unknown directories, so the next boot blocked every service, the OTA
        # health check failed and both boards rolled back.  Run the real sender
        # against the real default state path and the real contract.
        busybox = shutil.which("busybox")
        if not busybox:
            self.skipTest("busybox is not installed")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            (data / "libreecho/update").mkdir(parents=True)
            (root / "target").write_text("target_id=biscuit\n")
            (root / "installed").write_text("schema=3\nversion=0.14.0\nupdate_channel=stable\n")
            (root / "time.status").write_text("synchronized=1\n")
            (root / "ca.pem").write_text("x\n")
            curl = root / "curl"
            curl.write_text("#!/bin/sh\nprintf 204\n")
            curl.chmod(0o755)
            sender = TOOLS_DIR / "initramfs/libreecho-ping"
            default_state = re.search(r"^STATE=\$\{LIBREECHO_PING_STATE:-(/data/[^}]+)\}$",
                                      sender.read_text(), re.M)
            self.assertIsNotNone(default_state)
            assert default_state is not None
            state = data / default_state.group(1).removeprefix("/data/")
            ping = subprocess.run(
                [busybox, "sh", str(sender), "run"],
                env={"PATH": os.environ["PATH"], "BB": busybox,
                     "LIBREECHO_PING_STATE": str(state),
                     "LIBREECHO_PING_TARGET": str(root / "target"),
                     "LIBREECHO_PING_INSTALLED": str(root / "installed"),
                     "LIBREECHO_PING_UPDATE_ROOT": str(root / "none"),
                     "LIBREECHO_PING_GENERATIONS": str(root / "none"),
                     "LIBREECHO_PING_CHANNEL_FILE": str(root / "none"),
                     "LIBREECHO_TIME_STATUS": str(root / "time.status"),
                     "LIBREECHO_PING_CURL": str(curl),
                     "LIBREECHO_PING_CA": str(root / "ca.pem"),
                     "LIBREECHO_PING_NOW": "2026-10-09 12:00:00"},
                text=True, capture_output=True, timeout=30)
            self.assertEqual(ping.returncode, 0, ping.stdout + ping.stderr)
            written = sorted(p.name for p in state.iterdir() if p.name.startswith("ping-"))
            self.assertIn("ping-last-week", written)
            self.assertIn("ping-install-counted", written)
            # Leftover temp files from a power cut must not break boot either.
            for name in written:
                (state / f"{name}.tmp").write_text("x\n")
            result = self._run_cleanup(data)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("DATA_CLEANUP_OK", result.stdout)
            self.assertNotIn("DATA_CLEANUP_UNKNOWN", result.stderr)
            self.assertNotIn("DATA_CLEANUP_TOLERATED", result.stderr)

    def _run_cleanup(self, data: Path):
        return subprocess.run(
            ["/bin/sh", str(TOOLS_DIR / "initramfs/libreecho-data-cleanup")],
            env={
                **os.environ,
                "LIBREECHO_DATA_TEST_MODE": "1",
                "DATA_ROOT": str(data),
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _v3_layout(self, data: Path, *, fresh: bool) -> None:
        """The /data tree a v3 install or OTA really leaves behind.

        Recovery's direct install publishes generations/<tx>, keeps the
        hardlinked uploads in libreecho/incoming and writes update/current.
        A committed OTA adds update/previous, the generation lock, the asset
        cache and the status records.
        """
        root = data / "libreecho"
        for name in ("config", "secrets", "features", "update/staging"):
            (root / name).mkdir(parents=True, exist_ok=True)
        generation = root / "generations/txn-a/features/airplay2"
        generation.mkdir(parents=True)
        (generation / "payload.squashfs").write_text("p")
        (root / "generations/txn-a/COMPLETE").write_text("c")
        (root / "update/current").write_text("txn-a\n")
        if fresh:
            (root / "incoming").mkdir()
            (root / "incoming/upload").write_text("p")
            (root / "update/staging/manifest").write_text("m")
            (root / "update/staging/manifest.sig").write_text("s")
            return
        (root / "generations/txn-b").mkdir()
        (root / "generations/txn-a.pin").write_text("txn-a\n")
        (root / "update/previous").write_text("txn-b\n")
        (root / "update/generation.lock").mkdir()
        (root / "update/generation.lock/owner").write_text("1 boot\n")
        (root / "update/asset-cache").mkdir()
        (root / "update/fetch.lock").mkdir()
        for name in ("config-status", "features-status", "transaction-slot"):
            (root / "update" / name).write_text("x\n")

    def test_userdata_cleanup_accepts_the_v3_generation_layout(self) -> None:
        """A v3 /data tree must pass the contract the v3 image itself enforces.

        The contract gates the production service graph: a failure here is
        ui-services-blocked-by-data-contract on the first boot after a v3
        install, so the device never reaches startup-ready and rolls back.
        """
        for fresh in (True, False):
            with self.subTest(fresh=fresh), tempfile.TemporaryDirectory() as temporary:
                data = Path(temporary) / "data"
                self._v3_layout(data, fresh=fresh)
                result = self._run_cleanup(data)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("DATA_CLEANUP_OK", output)
                self.assertNotIn("DATA_CLEANUP_UNKNOWN", output)
                self.assertNotIn("DATA_CLEANUP_TOLERATED", output)
                # Immutable generations are owned by the transaction tool;
                # the cleanup must never delete or descend into them.
                self.assertTrue((data / "libreecho/generations/txn-a/COMPLETE").is_file())
                self.assertTrue((data / "libreecho/update/current").is_file())

    def test_userdata_cleanup_preserves_unknown_user_data_and_rejects_symlinks(self) -> None:
        """Userdata is the user's: unknown names are kept and never block boot.

        Only a symlink is fatal, because the cleanup and the services after it
        traverse these paths.  Regression: a user-created hidden directory at
        the root of /data (``.kaeru``) failed the contract on every boot and
        took the whole service graph down after an OTA.
        """
        for relative, make_dir in (
            (".kaeru", True),
            (".kaeru-file", False),
            ("my-notes", True),
            ("libreecho/generations-old", True),
            ("libreecho/update/generation.lock.stale", True),
            ("libreecho/config/user-dir", True),
            ("libreecho/secrets/other.json", False),
        ):
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as temporary:
                data = Path(temporary) / "data"
                self._v3_layout(data, fresh=False)
                path = data / relative
                path.mkdir() if make_dir else path.write_text("x")
                (path / "keep").write_text("x") if make_dir else None
                result = self._run_cleanup(data)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("DATA_CLEANUP_OK", result.stdout)
                self.assertNotIn("DATA_CLEANUP_UNKNOWN", result.stderr)
                self.assertIn("DATA_CLEANUP_TOLERATED=" + relative, result.stderr)
                self.assertTrue(path.exists(), "unknown user data must be preserved")
                if make_dir:
                    self.assertTrue((path / "keep").exists())
        # A symlink at the root of /data is never followed.
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "data"
            self._v3_layout(data, fresh=False)
            (data / "elsewhere").mkdir()
            (data / "link").symlink_to(data / "elsewhere")
            result = self._run_cleanup(data)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("DATA_CLEANUP_UNKNOWN=link", result.stderr)
        # A generations root that is a symlink is tampering, not version skew.
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "data"
            self._v3_layout(data, fresh=True)
            real = data / "elsewhere"
            (data / "libreecho/generations").rename(real)
            (data / "libreecho/generations").symlink_to(real)
            result = self._run_cleanup(data)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_feature_failure_keeps_the_platform_running(self) -> None:
        """A feature-activation failure drops only payload-backed daemons.

        Network, audio, buttons, LEDs, Bluetooth and the web UI must still
        start, and a conflicting owner that will not stop is logged, not fatal.
        """
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        body = init[init.index("start_ui_services()"):]
        body = body[: body.index("\nstart_ui_services &")]
        self.assertNotIn('if [ "$feature_degraded" = 1 ] || [ "$SERVICE_PROFILE" = diagnostic ]', body)
        degraded = body[body.index('if [ "$feature_degraded" = 1 ]; then\n        # Feature payloads'):]
        degraded = degraded[: degraded.index("ui-services-platform-only-features-degraded")]
        self.assertIn("waked|ttsd|airplayd|sttd|agentd", degraded)
        for kept in ("networkd", "audiod", "ledd", "buttond", "btd", "web"):
            self.assertNotIn(kept, degraded.split("case")[1].split(")")[0])
        self.assertIn("stop_ui_voice_owners || log ui-conflicting-owner-continuing", body)
        self.assertNotIn("stop_ui_voice_owners || return 1", body)

    def test_init_never_blocks_boot_on_the_advisory_data_cleanup(self) -> None:
        """A cleanup/contract failure must not stop health reporting or services.

        Regression: a user directory at the root of /data failed the helper, and
        init then skipped boot-health bookkeeping and refused to start any
        service, so the OTA never confirmed and rolled back.  Only an
        unavailable userdata partition may block the production service graph.
        """
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        self.assertNotIn("ui-services-blocked-by-data-contract", init)
        self.assertIn("log data-contract-advisory-continuing", init)
        self.assertIn("DATA_MOUNTED=1", init)
        # Boot bookkeeping and vendor import key off the mount, not the helper.
        self.assertRegex(init, r'if \[ "\$\{DATA_MOUNTED:-0\}" -eq 1 \]; then\n    bh_boot_count=')
        self.assertRegex(init, r'if \[ "\$\{DATA_MOUNTED:-0\}" -eq 1 \] &&\n\s+\[ -x /usr/local/sbin/libreecho-vendor-import \]')
        # The services gate no longer reads the cleanup verdict as a blocker.
        gate = init[init.index("ui-services-blocked-userdata-unavailable") - 300:
                    init.index("ui-services-blocked-userdata-unavailable") + 80]
        self.assertIn("DATA_MOUNTED", gate)
        self.assertNotIn('DATA_CLEANUP_OK:-0}" -ne 1', gate)

    def test_userdata_cleanup_accepts_the_timer_schedule(self) -> None:
        """timerd's saved schedule, and the temporary it renames over it.

        The temporary is allowlisted too because a crash between write and
        rename leaves it behind, and an unrecognised file that only appears
        after a crash is the worst kind to discover on a device.
        """
        for name in ("timers", "timers.tmp"):
            with tempfile.TemporaryDirectory() as temporary:
                data = Path(temporary) / "data"
                state = data / "libreecho/config" / name
                state.parent.mkdir(parents=True)
                state.write_text("countdown 1767225600 pasta\n")
                result = self._run_cleanup(data)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("DATA_CLEANUP_OK", output)
                # Allowlisted, not merely tolerated. A tolerated file is
                # reported on every boot, and these lines go to stderr, so
                # checking stdout alone silently asserts nothing.
                self.assertNotIn("DATA_CLEANUP_TOLERATED", output)
                self.assertNotIn("DATA_CLEANUP_UNKNOWN", output)

    def test_userdata_cleanup_accepts_the_capture_mux_bypass_flag(self) -> None:
        """micd's capture-mux bypass flag must not fail the data contract.

        The instruction for using it is "create this file", and mkdir -p is an
        easy thing to type by mistake. An unrecognised directory under config/
        is not tolerated the way an unrecognised file is: it fails the
        contract, which blocks every service on the next boot with no network
        and no UI. Both shapes have to be accepted here.
        """
        for make in (lambda p: p.write_text(""), lambda p: p.mkdir()):
            with tempfile.TemporaryDirectory() as temporary:
                data = Path(temporary) / "data"
                flag = data / "libreecho/config/bypass-capture-mux"
                flag.parent.mkdir(parents=True)
                make(flag)
                result = self._run_cleanup(data)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("DATA_CLEANUP_OK", output)
                # Allowlisted, not merely tolerated -- a tolerated file is
                # reported on every boot, and those lines go to stderr, so
                # checking stdout alone silently asserts nothing.
                self.assertNotIn("DATA_CLEANUP_TOLERATED", output)
                self.assertNotIn("DATA_CLEANUP_UNKNOWN", output)

    def test_schema2_disabled_record_is_exact(self) -> None:
        record = {
            "id": verifier.CONNECTIVITY_BUNDLE_ID,
            "enabled": False,
            "activation": "manual-gates-only",
            "autostart": False,
            "files": {},
            "helpers": {},
            "symlinks": {},
        }
        self.assertFalse(verifier.validate_connectivity({}, {"connectivity": record}, 2))
        changed = {**record, "autostart": True}
        with self.assertRaises(SystemExit):
            verifier.validate_connectivity({}, {"connectivity": changed}, 2)

    def test_disabled_connectivity_rejects_runtime_artifacts(self) -> None:
        record = {
            "id": verifier.CONNECTIVITY_BUNDLE_ID,
            "enabled": False,
            "activation": "manual-gates-only",
            "autostart": False,
            "files": {},
            "helpers": {},
            "symlinks": {},
        }
        cases = (
            verifier.Entry(
                "etc/firmware", stat.S_IFLNK | 0o777, 0, 0, 0,
                b"../lib/firmware"
            ),
            verifier.Entry(
                "lib/firmware/WIFI_RAM_CODE", stat.S_IFREG | 0o600,
                0, 0, 0, b"vendor"
            ),
            verifier.Entry(
                "lib/firmware/WIFI_RAM_CODE_8163", stat.S_IFREG | 0o600,
                0, 0, 0, b"vendor"
            ),
        )
        for entry in cases:
            with self.subTest(name=entry.name), self.assertRaises(SystemExit):
                verifier.validate_connectivity(
                    {entry.name: entry}, {"connectivity": record}, 2
                )

    def test_boolean_manifest_schema_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            verifier.manifest_schema({"schema_version": True})


class LiveShippingTests(unittest.TestCase):
    def test_live_service_inventory(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        tls = bundle.split("TLS_BINARIES=(", 1)[1].split(")", 1)[0].split()
        self.assertIn("libreecho-lived", tls)
        self.assertIn("usr/local/sbin/libreecho-lived", verifier.UI_BINARY_NAMES)
        self.assertIn("etc/init.d/libreecho-lived.init", verifier.UI_INIT_NAMES)
        graphs = production_service_graphs((TOOLS_DIR / "initramfs/libreecho-init").read_text())
        self.assertEqual(len(graphs), 5)
        self.assertNotIn("lived", graphs[0])
        for graph in graphs[1:]:
            self.assertEqual(graph.count("lived"), 1)
            self.assertLess(graph.index("lived"), graph.index("web"))


class EsphomeShippingTests(unittest.TestCase):
    def test_shipping_inventory_and_noise_link_contract(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        image = (TOOLS_DIR / "build_recovery_image.py").read_text()
        for name in ("libreecho-esphomed", "libreecho-watchdogd"):
            self.assertIn(name, bundle)
            self.assertIn(name, image)
            self.assertIn(f"usr/local/sbin/{name}", verifier.UI_BINARY_NAMES)
            self.assertIn(f"etc/init.d/{name}.init", verifier.UI_INIT_NAMES)
        for name in ("libreecho-sttd-wyoming", "libreecho-ttsd-wyoming"):
            self.assertIn(name, bundle)
            self.assertIn(f"usr/local/sbin/{name}", verifier.UI_BINARY_NAMES)
        self.assertNotIn("usr/local/sbin/libreecho-wyomingd", verifier.UI_BINARY_NAMES)
        self.assertIn('ESPHOMED_NOISE=1 ESPHOMED_TLS_LIBS="$TLS_LIBS"', bundle)
        self.assertIn('"$VERIFY_TLS" --noise-prefix "$MBEDTLS_ROOT"', bundle)
        for macro in ("MBEDTLS_ECDH_C", "MBEDTLS_ECP_DP_CURVE25519_ENABLED",
                      "MBEDTLS_CHACHAPOLY_C", "MBEDTLS_SHA256_C", "MBEDTLS_MD_C"):
            self.assertIn(macro, (TOOLS_DIR / "ui/verify_ui_tls.sh").read_text())

    @staticmethod
    def fixture_elf(dynamic: bool = False) -> bytes:
        # Synthetic ARM ELF identity only, never a runnable target executable.
        import struct
        data = bytearray(512)
        data[:7] = b"\x7fELF\x01\x01\x01"
        struct.pack_into("<H", data, 18, 40)
        struct.pack_into("<I", data, 36, 0x05000400)
        if dynamic:
            interpreter = b"/lib/ld-musl-armhf.so.1\0"
            needed = b"libc.musl-armv7.so.1\0"
            data[128:128+len(interpreter)] = interpreter
            data[160:160+len(needed)] = needed
            struct.pack_into("<II", data, 28, 52, 256)
            struct.pack_into("<HHHH", data, 42, 32, 2, 40, 2)
            struct.pack_into("<II", data, 52, 3, 128)
            struct.pack_into("<I", data, 68, len(interpreter))
            struct.pack_into("<II", data, 84, 2, 192)
            struct.pack_into("<II", data, 192, 1, 0)
            struct.pack_into("<I", data, 260, 6)
            struct.pack_into("<III", data, 272, 192, 16, 1)
            struct.pack_into("<I", data, 292, 8)
            struct.pack_into("<I", data, 300, 3)
            struct.pack_into("<III", data, 312, 160, len(needed), 0)
        return bytes(data)

    def test_builder_inventory_roundtrips_independent_verifier(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle, stage, source = (root / name for name in ("bundle", "stage", "source"))
            source.mkdir()
            # Expected set is explicit: neither silently removing the new
            # satellite nor dropping preserved clients may make this test green.
            self.assertIn("usr/local/sbin/libreecho-esphomed", verifier.UI_FIXED_NAMES)
            self.assertIn("usr/local/sbin/libreecho-watchdogd", verifier.UI_FIXED_NAMES)
            names = verifier.UI_FIXED_NAMES | {"usr/local/share/libreecho/web/index.html"}
            # Radar and biscuit bundles carry no target line: today's bundle,
            # byte-identical to release/0.15.0, stages and verifies unchanged.
            lines = ["schema=1", "source_commit=" + "a"*40,
                     "source_diff_sha256=" + "b"*64]
            for name in sorted(names - {"usr/local/share/libreecho/ui-manifest.txt"}):
                relative = name.removeprefix("usr/local/")
                path = bundle / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                content = (self.fixture_elf(name.endswith(("sttd-wyoming", "ttsd-wyoming")))
                           if name in verifier.UI_BINARY_NAMES else b"fixture\n")
                path.write_bytes(content)
                lines.append(f"file={relative} sha256={hashlib.sha256(content).hexdigest()}")
            ui_manifest = bundle / "share/libreecho/ui-manifest.txt"
            ui_manifest.write_text("\n".join(lines) + "\n")
            original_manifest = ui_manifest.read_text()
            # Startup behavior and real ELF ABI checks have their own gates.
            # Here only external readelf/startup are stubbed: the real staging
            # inventory, mode/hash records and independent ELF parser execute.
            manifest = {"board": "radar_puffin"}
            with mock.patch.object(builder, "validate_ui_startup_contract"), \
                 mock.patch.object(builder, "require_elf_contract", return_value={}):
                builder.add_ui_bundle(stage, bundle, source, "a"*40, "b"*64, manifest)
            entries = {path.relative_to(stage).as_posix(): verifier.Entry(
                path.relative_to(stage).as_posix(), path.stat().st_mode, 0, 0, 0, path.read_bytes())
                for path in stage.rglob("*") if path.is_file()}
            self.assertEqual(set(entries), names)
            digest = hashlib.sha256(ui_manifest.read_bytes()).hexdigest()
            self.assertTrue(verifier.validate_ui(entries, manifest, digest, "a"*40, "b"*64))
            self.assertNotIn("target", manifest["ui"])

            # Only the Lidar image binds a UI target. A bundle that names a
            # target must not stage for a Radar image, even when its commit and
            # diff pins match.
            ui_manifest.write_text(original_manifest.replace(
                "schema=1\n", "schema=1\ntarget=lidar\n", 1))
            with mock.patch.object(builder, "validate_ui_startup_contract"), \
                 mock.patch.object(builder, "require_elf_contract", return_value={}):
                with self.assertRaisesRegex(SystemExit, "only the Lidar image binds one"):
                    builder.add_ui_bundle(root / "radar-reject", bundle, source,
                                          "a"*40, "b"*64, {"board": "radar_puffin"})
            with self.assertRaisesRegex(SystemExit, "non-Lidar image"):
                verifier.validate_ui(entries, {"board": "radar_puffin",
                                               "ui": {**manifest["ui"], "target": "lidar"}},
                                     digest, "a"*40, "b"*64)

            # A Lidar image must refuse a bundle built for another target, even
            # when commit and diff match: the target is part of the identity.
            ui_manifest.write_text(original_manifest.replace(
                "schema=1\n", "schema=1\ntarget=radar_puffin\n", 1))
            with mock.patch.object(builder, "validate_ui_startup_contract"), \
                 mock.patch.object(builder, "require_elf_contract", return_value={}):
                with self.assertRaisesRegex(SystemExit, "does not match image target"):
                    builder.add_ui_bundle(root / "cross-stage", bundle, source,
                                          "a"*40, "b"*64, {"board": "lidar"})

            # A bundle built for the Lidar image stages and verifies for it.
            ui_manifest.write_text(original_manifest.replace(
                "schema=1\n", "schema=1\ntarget=lidar\n", 1))
            lidar_manifest = {"board": "lidar"}
            with mock.patch.object(builder, "validate_ui_startup_contract"), \
                 mock.patch.object(builder, "require_elf_contract", return_value={}):
                builder.add_ui_bundle(root / "lidar-stage", bundle, source,
                                      "a"*40, "b"*64, lidar_manifest)
            lidar_stage = root / "lidar-stage"
            lidar_entries = {path.relative_to(lidar_stage).as_posix(): verifier.Entry(
                path.relative_to(lidar_stage).as_posix(), path.stat().st_mode,
                0, 0, 0, path.read_bytes())
                for path in lidar_stage.rglob("*") if path.is_file()}
            lidar_digest = hashlib.sha256(ui_manifest.read_bytes()).hexdigest()
            self.assertTrue(verifier.validate_ui(
                lidar_entries, lidar_manifest, lidar_digest, "a"*40, "b"*64))
            self.assertEqual(lidar_manifest["ui"]["target"], "lidar")

            # The Lidar bundle fails closed on a missing or malformed target.
            for broken, message in (
                    (original_manifest, "does not record its target"),
                    (original_manifest.replace("schema=1\n", "schema=1\ntarget=lidar puffin\n", 1),
                     "malformed UI file manifest target")):
                with self.subTest(bundle_manifest=message):
                    ui_manifest.write_text(broken)
                    with mock.patch.object(builder, "validate_ui_startup_contract"), \
                         mock.patch.object(builder, "require_elf_contract", return_value={}):
                        with self.assertRaisesRegex(SystemExit, message):
                            builder.add_ui_bundle(root / "cross-stage", bundle, source,
                                                  "a"*40, "b"*64, {"board": "lidar"})
            ui_manifest.write_text(original_manifest)

            # The packaged Lidar image must reject a UI recorded for another
            # target, and a UI manifest that carries no target identity at all.
            ui_lidar = {**lidar_manifest["ui"]}
            with self.assertRaisesRegex(SystemExit, "UI target identity is missing"):
                verifier.validate_ui(lidar_entries, {"ui": ui_lidar},
                                     lidar_digest, "a"*40, "b"*64)
            without_target = {
                "board": "lidar",
                "ui": {key: value for key, value in ui_lidar.items() if key != "target"},
            }
            with self.assertRaisesRegex(SystemExit, "UI policy changed for target"):
                verifier.validate_ui(lidar_entries, without_target, lidar_digest, "a"*40, "b"*64)
            for missing in ("usr/local/sbin/libreecho-esphomed",
                            "etc/init.d/libreecho-esphomed.init",
                            "usr/local/sbin/libreecho-watchdogd",
                            "usr/local/sbin/libreecho-sttd-wyoming",
                            "etc/libreecho/avahi-services/esphome.service"):
                with self.subTest(missing=missing), self.assertRaises(SystemExit):
                    verifier.validate_ui({k:v for k,v in entries.items() if k != missing},
                                         manifest, digest, "a"*40, "b"*64)
            wrong = "usr/local/sbin/libreecho-esphomed"
            original = entries[wrong]
            entries[wrong] = verifier.Entry(wrong, stat.S_IFREG | 0o644, 0, 0, 0, original.data)
            with self.assertRaisesRegex(SystemExit, "wrong mode/type"):
                verifier.validate_ui(entries, manifest, digest, "a"*40, "b"*64)
            entries[wrong] = original
            for name in ("usr/local/sbin/libreecho-wyomingd", "etc/init.d/libreecho-wyomingd.init",
                         "etc/libreecho/avahi-services/wyoming.service", "etc/libreecho/esphome-key"):
                with self.subTest(stray=name), self.assertRaises(SystemExit):
                    verifier.validate_ui({**entries, name: verifier.Entry(
                        name, stat.S_IFREG | 0o755, 0, 0, 0, b"forbidden")},
                        manifest, digest, "a"*40, "b"*64)

    def test_reference_discovery_template_rejects_private_identity(self) -> None:
        script = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        start = script.index('esphome_service="$UI_SOURCE/config/esphome.service"')
        end = script.index("for sound in ", start)
        guard = script[start:end]
        reference = ('<service-group><service><type>_esphomelib._tcp</type>'
                     '<port>6053</port><txt-record>version=@VERSION@</txt-record>'
                     '<txt-record>mac=@MAC@</txt-record><txt-record>platform=LibreEcho</txt-record>'
                     '<txt-record>board=radar-puffin</txt-record></service></service-group>')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            (root / "out/etc/libreecho/avahi-services").mkdir(parents=True)
            xml = root / "config/esphome.service"
            for content, accepted in ((reference, True),
                    (reference.replace("@MAC@", "020000000001"), False),
                    (reference.replace("</service>", "<txt-record>noise_psk=fixture-secret</txt-record></service>"), False),
                    (reference.replace("_esphomelib._tcp", "_wyoming._tcp"), False),
                    (reference.replace("6053", "10700"), False)):
                xml.write_text(content)
                result = subprocess.run(["bash", "-c", 'set -euo pipefail\n' + guard],
                    env={**os.environ, "UI_SOURCE": str(root), "OUTPUT": str(root / "out")},
                    text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
            xml.unlink()
            xml.symlink_to(root / "outside.xml")
            (root / "outside.xml").write_text(reference)
            result = subprocess.run(["bash", "-c", 'set -euo pipefail\n' + guard],
                env={**os.environ, "UI_SOURCE": str(root), "OUTPUT": str(root / "out")},
                capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)

    def test_builder_refuses_extra_manifested_satellite_or_secret(self) -> None:
        for extra in ("sbin/libreecho-wyomingd", "etc/init.d/libreecho-wyomingd.init",
                      "etc/libreecho/avahi-services/wyoming.service",
                      "etc/libreecho/esphome-key", "sbin/rogue"):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                bundle = root / "bundle"
                source = root / "source"
                source.mkdir()
                path = bundle / extra
                path.parent.mkdir(parents=True)
                path.write_bytes(b"forbidden fixture")
                manifest = bundle / "share/libreecho/ui-manifest.txt"
                manifest.parent.mkdir(parents=True)
                manifest.write_text("schema=1\nsource_commit=" + "a"*40 +
                    "\nsource_diff_sha256=" + "b"*64 + "\nfile=" + extra +
                    " sha256=" + hashlib.sha256(path.read_bytes()).hexdigest() + "\n")
                with self.assertRaisesRegex(SystemExit, "UI bundle.*(unexpected|forbidden)"):
                    builder.add_ui_bundle(root / "stage", bundle, source,
                                          "a"*40, "b"*64, {"board": "radar_puffin"})

    def test_verifier_rejects_renamed_wyoming_discovery_record(self) -> None:
        name = "usr/local/lib/libreecho-mdns/root/etc/avahi/services/legacy.service"
        entries = {name: verifier.Entry(name, stat.S_IFREG | 0o644, 0, 0, 0,
                                       b"<service><type>_wyoming._tcp</type></service>")}
        with self.assertRaisesRegex(SystemExit, "obsolete satellite"):
            verifier.validate_ui(entries, {"ui": {"enabled": False}}, None, None, None)

    def test_verifier_rejects_stray_satellite_even_with_ui_disabled(self) -> None:
        for name in ("usr/local/sbin/libreecho-wyomingd",
                     "etc/init.d/libreecho-wyomingd.init",
                     "etc/libreecho/avahi-services/wyoming.service",
                     "usr/local/sbin/libreecho-esphomed.old",
                     "etc/libreecho/esphome-key"):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                entries = {name: verifier.Entry(name, stat.S_IFREG | 0o755, 0, 0, 0, b"fixture")}
                verifier.validate_ui(entries, {"ui": {"enabled": False}}, None, None, None)

    def test_boot_stops_conflicting_owners_before_satellite_start(self) -> None:
        init = (TOOLS_DIR / "initramfs/libreecho-init").read_text()
        start = init.index("start_ui_services()\n")
        end = init.index("\nstart_ui_services &", start)
        body = init[start:end]
        self.assertNotIn("radiod wyomingd", body)
        self.assertIn("radiod ttsd esphomed", body)
        self.assertLess(body.index("stop_ui_voice_owners"), body.index("for service in $services"))
        self.assertIn("watchdogd", body)
        mdns = (TOOLS_DIR / "mdns/test_packaged_runtime.sh").read_text()
        self.assertIn("_esphomelib._tcp", mdns)
        self.assertNotIn("_wyoming._tcp", mdns)
        for txt in ("version=", "mac=", "board=", "platform="):
            self.assertIn(txt, mdns)


class MkimgHeaderTests(unittest.TestCase):
    """Regression: LK rejects a KERNEL header whose name lacks a NUL byte."""

    @staticmethod
    def header(name_suffix: bytes = b"\x00\x00") -> bytes:
        hdr = bytearray(512)
        hdr[0:4] = bytes.fromhex("88168858")
        hdr[4:8] = (1024).to_bytes(4, "little")
        hdr[8:14] = b"KERNEL"
        hdr[14:14 + len(name_suffix)] = name_suffix
        return bytes(hdr)

    def test_null_terminated_name_is_accepted(self) -> None:
        verifier.validate_mkimg_header(self.header(b"\x00\x00"))

    def test_ff_filled_name_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            verifier.validate_mkimg_header(self.header(b"\xff\xff"))

    def test_missing_null_terminator_is_rejected(self) -> None:
        hdr = bytearray(self.header(b"\x00\x00"))
        hdr[14] = 0x41  # 'A' instead of NUL
        with self.assertRaises(SystemExit):
            verifier.validate_mkimg_header(bytes(hdr))

    def test_bad_magic_is_rejected(self) -> None:
        hdr = bytearray(self.header())
        hdr[0:4] = b"\x00\x00\x00\x00"
        with self.assertRaises(SystemExit):
            verifier.validate_mkimg_header(bytes(hdr))

    def test_wrong_name_is_rejected(self) -> None:
        hdr = bytearray(self.header())
        hdr[8:14] = b"ROOTFS"
        with self.assertRaises(SystemExit):
            verifier.validate_mkimg_header(bytes(hdr))




class UserdataRegressionIntegrationTests(unittest.TestCase):
    def test_userdata_regression_suite(self):
        import subprocess
        import sys
        from pathlib import Path
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / 'test_userdata_geometry.py'),
             '--require-compiler', "-v"],
            text=True, capture_output=True, timeout=900,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class UiTlsPackagingTests(unittest.TestCase):
    """Issue #250: the production UI bundle must ship real ARM32 TLS."""

    verifier = TOOLS_DIR / "ui/verify_ui_tls.sh"

    def test_ui_bundle_links_pinned_arm32_mbedtls(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        self.assertIn("LIBREECHO_UI_MBEDTLS_ROOT", bundle)
        # No default prefix: a bundle without the pinned dependency is not a
        # production artifact, so the builder must fail closed instead.
        self.assertIn("MBEDTLS_ROOT=${LIBREECHO_UI_MBEDTLS_ROOT:-}", bundle)
        self.assertNotIn("LIBREECHO_UI_MBEDTLS_ROOT:-/", bundle)
        self.assertIn('-I$MBEDTLS_ROOT/include', bundle)
        self.assertIn('-L$MBEDTLS_ROOT/lib', bundle)
        self.assertIn('WEB_TLS_LIBS="$TLS_LIBS"', bundle)
        self.assertIn('RADIOD_TLS_LIBS="$TLS_LIBS"', bundle)
        # The linkage names the archives inside the prefix the verifier just
        # checked, by absolute path: a search path or a caller-supplied archive
        # list could otherwise resolve a different API-compatible mbedTLS.
        self.assertIn(
            'TLS_LIBS="$MBEDTLS_ROOT/lib/libmbedtls.a'
            ' $MBEDTLS_ROOT/lib/libmbedx509.a'
            ' $MBEDTLS_ROOT/lib/libmbedcrypto.a"',
            bundle,
        )
        self.assertNotIn("LIBREECHO_UI_TLS_LIBS", bundle)
        self.assertNotIn("-lmbedtls", bundle)

    def test_ui_bundle_verifies_compiled_and_packaged_tls(self) -> None:
        bundle = (TOOLS_DIR / "ui/build_ui_bundle.sh").read_text()
        self.assertIn("verify_ui_tls.sh", bundle)
        self.assertIn('"$VERIFY_TLS" --prefix "$MBEDTLS_ROOT"', bundle)
        self.assertIn('--binary "$UI_SOURCE/build/$binary"', bundle)
        self.assertIn('--binary "$OUTPUT/sbin/$binary"', bundle)
        self.assertIn("TLS_BINARIES=(libreecho-web libreecho-radiod libreecho-lived)", bundle)

    def test_mbedtls_dependency_is_pinned_and_provenanced(self) -> None:
        lock = json.loads((TOOLS_DIR / "mbedtls/SOURCE.lock").read_text())
        self.assertEqual(lock["name"], "mbedtls")
        self.assertEqual(lock["version"], "3.6.7")
        self.assertEqual(lock["license"], "Apache-2.0")
        self.assertRegex(lock["source_sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(
            lock["source_url"].endswith(f"mbedtls-{lock['version']}.tar.bz2")
        )
        self.assertIn("arm-linux-gnueabihf", lock["target"])
        requirements = lock["build_requirements"]
        for package in ("jinja2", "jsonschema"):
            self.assertRegex(requirements[package], r"^\d+\.\d+\.\d+$")
        # The pinned jsonschema release declares Requires-Python >=3.9 (jinja2
        # 3.1.6 allows 3.7), so a lower advertised floor would name a build host
        # that cannot install the pin the builder then requires.
        floor = requirements["python3"]
        self.assertRegex(floor, r"^>=\d+\.\d+$")
        self.assertGreaterEqual(
            tuple(int(part) for part in floor[2:].split(".")), (3, 9)
        )

        builder = (TOOLS_DIR / "mbedtls/build_mbedtls.sh").read_text()
        self.assertIn("SOURCE.lock", builder)
        self.assertIn("source_sha256", builder)
        self.assertIn("libmbedcrypto.a", builder)
        self.assertIn("libmbedx509.a", builder)
        self.assertIn("libmbedtls.a", builder)
        self.assertIn("static", builder)
        self.assertIn("ELF 32-bit", builder)
        self.assertIn("build_requirements", builder)
        self.assertIn("mbedtls-source.json", builder)
        # Source acquisition stays outside the repository: the builder consumes
        # a pinned archive and never downloads one.
        self.assertNotIn("curl", builder)
        self.assertNotIn("wget", builder)

    def test_ui_tls_verifier_rejects_untrusted_and_stub_artifacts(self) -> None:
        verifier = self.verifier
        self.assertTrue(verifier.is_file(), verifier)
        source = verifier.read_text()
        for required in (
            "tls.o",
            "tls_stub.o",
            "libreecho-tls",
            "MBEDTLS_SYMBOL_PREFIX=mbedtls_",
            "statically linked",
            "mbedtls/ssl.h",
            "libmbedtls.a",
            "SOURCE.lock",
            "mbedtls-source.json",
        ):
            self.assertIn(required, source)

    def run_tls_verifier(
        self,
        tmp: Path,
        binary: Path,
        *,
        description: str,
        objects: Path | None = None,
    ) -> subprocess.CompletedProcess:
        shims = tmp / "shims"
        shims.mkdir(exist_ok=True)
        (shims / "file").write_text('#!/bin/sh\nprintf "%s\\n" "$LE_TEST_FILE_DESCRIPTION"\n')
        (shims / "readelf").write_text("#!/bin/sh\nexit 0\n")
        for shim in ("file", "readelf"):
            (shims / shim).chmod(0o755)
        environment = os.environ.copy()
        environment["PATH"] = f"{shims}:{environment['PATH']}"
        environment["LE_TEST_FILE_DESCRIPTION"] = description
        argv = ["bash", str(self.verifier), "--binary", str(binary)]
        if objects is not None:
            argv += ["--objects", str(objects)]
        return subprocess.run(
            argv, env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_ui_tls_verifier_accepts_real_tls_and_rejects_the_stub(self) -> None:
        static_arm32 = (
            "ELF 32-bit LSB executable, ARM, EABI5 version 1 (GNU/Linux), "
            "statically linked, for GNU/Linux 3.2.0"
        )
        real_payload = (
            "libreecho-tls CN=%s,O=LibreEcho 20200101000000 "
            "-----BEGIN CERTIFICATE-----"
        )
        stub_payload = "LibreEcho listening on http://0.0.0.0:8080 HTTPS disabled"
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            objects = tmp / "objects"
            objects.mkdir()
            (objects / "tls.o").write_bytes(b"\x7fELF")
            real = tmp / "libreecho-web"
            real.write_text(real_payload)

            accepted = self.run_tls_verifier(
                tmp, real, description=static_arm32, objects=objects
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("ui_tls=real", accepted.stdout)

            stub = tmp / "libreecho-web-stub"
            stub.write_text(stub_payload)
            rejected = self.run_tls_verifier(
                tmp, stub, description=static_arm32, objects=objects
            )
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("real TLS implementation", rejected.stderr)

            dynamic = tmp / "libreecho-web-dynamic"
            dynamic.write_text(real_payload)
            rejected = self.run_tls_verifier(
                tmp, dynamic,
                description=(
                    "ELF 32-bit LSB executable, ARM, EABI5 version 1 "
                    "(GNU/Linux), dynamically linked, interpreter "
                    "/lib/ld-linux-armhf.so.3"
                ),
            )
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("not static ARM32", rejected.stderr)

            stub_objects = tmp / "stub-objects"
            stub_objects.mkdir()
            (stub_objects / "tls.o").write_bytes(b"\x7fELF")
            (stub_objects / "tls_stub.o").write_bytes(b"\x7fELF")
            rejected = self.run_tls_verifier(
                tmp, real, description=static_arm32, objects=stub_objects
            )
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("tls_stub.c", rejected.stderr)

    def test_ui_tls_verifier_rejects_incomplete_mbedtls_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            prefix = Path(tmp_name) / "mbedtls"
            (prefix / "include/mbedtls").mkdir(parents=True)
            (prefix / "lib").mkdir()
            for header in ("ssl.h", "x509_crt.h", "pk.h", "entropy.h"):
                (prefix / "include/mbedtls" / header).write_text("/* stub */\n")
            (prefix / "include/mbedtls/build_info.h").write_text(
                '#define MBEDTLS_VERSION_STRING         "3.6.7"\n'
            )
            for archive in ("libmbedcrypto.a", "libmbedx509.a", "libmbedtls.a"):
                (prefix / "lib" / archive).write_text("not an archive\n")
            result = subprocess.run(
                ["bash", str(self.verifier), "--prefix", str(prefix)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("archive", result.stderr)

            complete = subprocess.run(
                ["bash", str(self.verifier), "--prefix", str(prefix / "missing")],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(complete.returncode, 1, complete.stdout)
            self.assertIn("prefix is unavailable", complete.stderr)

    def test_ui_tls_verifier_accepts_the_produced_prefix_and_both_consumers(self) -> None:
        """Issue #250: the positive path must pass for the prefix and both consumers.

        The failure this issue is about is a *false* HTTPS toggle, so the
        verifier is only useful if it accepts a correct production bundle:
        a complete pinned prefix, and both packaged consumers carrying the real
        src/tls.c implementation plus linked mbedTLS.  The stub build must fail
        for both names.
        """
        static_arm32 = (
            "ELF 32-bit LSB executable, ARM, EABI5 version 1 (GNU/Linux), "
            "statically linked, for GNU/Linux 3.2.0"
        )
        # Both shapes are stripped-equivalent: the mbedTLS static archives are
        # only evidenced by retained read-only data, not by symbols.
        consumers = {
            "web": "libreecho-tls CN=%s,O=LibreEcho 20200101000000 -----BEGIN CERTIFICATE-----",
            "radiod": "libreecho-tls -----BEGIN CERTIFICATE-----",
        }
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            if shutil.which("ar") is None:
                self.skipTest("ar is required to synthesise an mbedTLS prefix")
            prefix = tmp / "prefix"
            self.write_mbedtls_prefix(prefix)
            accepted = subprocess.run(
                ["bash", str(self.verifier), "--prefix", str(prefix)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("ui_tls_prefix=ok mbedtls_version=3.6.7", accepted.stdout)

            for name, payload in consumers.items():
                binary = tmp / f"libreecho-{name}"
                binary.write_text(payload)
                result = self.run_tls_verifier(tmp, binary, description=static_arm32)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("ui_tls=real", result.stdout)

                stub = tmp / f"libreecho-{name}-stub"
                stub.write_text("LibreEcho listening on http://0.0.0.0:8080 HTTPS disabled")
                rejected = self.run_tls_verifier(tmp, stub, description=static_arm32)
                self.assertEqual(rejected.returncode, 1, rejected.stdout)
                self.assertIn("real TLS implementation", rejected.stderr)

    def run_tls_prefix(self, prefix: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.verifier), "--prefix", str(prefix)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_ui_tls_verifier_rejects_a_prefix_that_is_not_the_pin(self) -> None:
        """Issue #250: an API-compatible stale prefix must not be linked.

        A different mbedTLS version, a missing provenance record, or an archive
        that does not match its recorded digest would ship a dependency other
        than the one recorded in SOURCE.lock, the license inventory, and the
        release metadata.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            if shutil.which("ar") is None:
                self.skipTest("ar is required to synthesise an mbedTLS prefix")

            stale = tmp / "stale"
            self.write_mbedtls_prefix(stale, version="3.6.3")
            rejected = self.run_tls_prefix(stale)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("does not match the pinned", rejected.stderr)

            unprovenanced = tmp / "unprovenanced"
            self.write_mbedtls_prefix(unprovenanced, provenance=False)
            rejected = self.run_tls_prefix(unprovenanced)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("no provenance record", rejected.stderr)

            tampered = tmp / "tampered"
            self.write_mbedtls_prefix(tampered, tamper_archive_hash="libmbedtls.a")
            rejected = self.run_tls_prefix(tampered)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("does not match its provenance record", rejected.stderr)

    def test_ui_tls_verifier_rejects_a_consumer_that_gc_sections_literals(self) -> None:
        """Issue #250: --gc-sections drops src/tls.c literals a consumer never reaches.

        libreecho-radiod is a TLS client and never enters the self-signed
        certificate path, so its release binary keeps only the TLS layer
        identity string.  That is real TLS and must pass; a binary carrying the
        identity string but no linked mbedTLS evidence must still fail closed.
        """
        static_arm32 = (
            "ELF 32-bit LSB executable, ARM, EABI5 version 1 (GNU/Linux), "
            "statically linked, for GNU/Linux 3.2.0"
        )
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            consumer = tmp / "libreecho-radiod"
            consumer.write_text("libreecho-tls -----BEGIN CERTIFICATE-----")
            accepted = self.run_tls_verifier(
                tmp, consumer, description=static_arm32
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("tls_source_markers=1", accepted.stdout)

            identity_only = tmp / "libreecho-web-identity-only"
            identity_only.write_text("libreecho-tls")
            rejected = self.run_tls_verifier(
                tmp, identity_only, description=static_arm32
            )
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("no linked mbedTLS evidence", rejected.stderr)

    @staticmethod
    def write_ar_fixture(path: Path, member: str) -> None:
        """Write a minimal ar archive so the prefix check sees one member."""
        payload = b"libreecho-mbedtls-prefix-fixture\n"
        header = (
            f"{member + '/':<16}{0:<12}{0:<6}{0:<6}{0o644:<8o}{len(payload):<10}`\n"
        ).encode()
        archive = b"!<arch>\n" + header + payload
        if len(payload) % 2:
            archive += b"\n"
        path.write_bytes(archive)

    @staticmethod
    def include_tree_digest(root: Path) -> str:
        """Digest the include tree exactly as build_mbedtls.sh records it."""
        value = hashlib.sha256()
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            value.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            value.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        return value.hexdigest()

    def write_mbedtls_prefix(
        self,
        prefix: Path,
        *,
        archives: bool = True,
        version: str | None = None,
        provenance: bool = True,
        tamper_archive_hash: str | None = None,
    ) -> None:
        """Synthesise the mbedTLS prefix shape build_ui_bundle.sh requires.

        The version and source hash come from the repository's own SOURCE.lock,
        so the fixture is pinned to the same identity the verifier enforces.
        """
        lock = json.loads((TOOLS_DIR / "mbedtls/SOURCE.lock").read_text())
        (prefix / "include/mbedtls").mkdir(parents=True)
        (prefix / "include/psa").mkdir()
        (prefix / "lib").mkdir()
        for header in ("ssl.h", "x509_crt.h", "pk.h", "entropy.h"):
            (prefix / "include/mbedtls" / header).write_text("/* fixture */\n")
        (prefix / "include/psa/crypto.h").write_text("/* fixture */\n")
        (prefix / "include/mbedtls/build_info.h").write_text(
            '#define MBEDTLS_VERSION_STRING         "%s"\n'
            % (version or lock["version"]) +
            "".join(f"#define {macro}\n" for macro in (
                "MBEDTLS_ECDH_C", "MBEDTLS_ECP_DP_CURVE25519_ENABLED",
                "MBEDTLS_CHACHAPOLY_C", "MBEDTLS_SHA256_C", "MBEDTLS_MD_C"))
        )
        digests = {}
        for archive in ("libmbedcrypto.a", "libmbedx509.a", "libmbedtls.a"):
            target = prefix / "lib" / archive
            if not archives:
                target.write_text("not an archive\n")
                continue
            self.write_ar_fixture(target, archive[:-2] + ".o")
            digests[archive] = hashlib.sha256(target.read_bytes()).hexdigest()
        if not (archives and provenance):
            return
        if tamper_archive_hash:
            digests[tamper_archive_hash] = "0" * 64
        (prefix / "mbedtls-source.json").write_text(
            json.dumps(
                {
                    "name": lock["name"],
                    "version": lock["version"],
                    "license": lock["license"],
                    "source_url": lock["source_url"],
                    "source_archive_sha256": lock["source_sha256"],
                    "target": lock["target"],
                    "build_requirements": lock["build_requirements"],
                    "python": "3.11.0",
                    "compiler": "fixture",
                    "archives": digests,
                    "include_sha256": hashlib.sha256(
                        (prefix / "include/mbedtls/build_info.h").read_bytes()
                    ).hexdigest(),
                    "include_tree_sha256": self.include_tree_digest(
                        prefix / "include"
                    ),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    @staticmethod
    def opus_arm_prefix() -> Path | None:
        """Resolve the verified ARM32 Opus prefix, supplied explicitly by env.

        There is deliberately no default: a tracked test must never depend on a
        developer's private scratch location.  CI builds the pinned prefix with
        `tools/mt8163-arm32/ui/build_opus.sh` and exports
        `LIBREECHO_OPUS_ARM_PREFIX`; the positive contract below then skips -
        rather than silently passing - only when it is unset.
        """
        configured = os.environ.get("LIBREECHO_OPUS_ARM_PREFIX")
        if not configured:
            return None
        return Path(configured)

    def run_ui_bundle(
        self,
        tmp: Path,
        mbedtls_root: str,
        *,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        """Run the bundle builder with a stand-in musl and cross toolchain.

        Every mbedTLS guard runs before the UI checkout is touched, so a
        stand-in toolchain exercises them without a cross build or a real UI
        source tree.
        """
        musl = tmp / "stand-in-musl"
        (musl / "usr/bin").mkdir(parents=True, exist_ok=True)
        (musl / "usr/lib").mkdir(parents=True, exist_ok=True)
        (musl / "sysroot/usr/include").mkdir(parents=True, exist_ok=True)
        (musl / "sysroot/usr/include/errno.h").write_text("\n")
        stand_in_cc = musl / "usr/bin/armv7-alpine-linux-musleabihf-gcc"
        stand_in_cc.write_text("#!/bin/sh\nexit 0\n")
        stand_in_cc.chmod(0o755)
        toolchain = tmp / "stand-in-toolchain"
        toolchain.mkdir(exist_ok=True)
        for tool in ("arm-linux-gnueabihf-gcc", "arm-linux-gnueabihf-strip"):
            (toolchain / tool).write_text("#!/bin/sh\nexit 0\n")
            (toolchain / tool).chmod(0o755)
        environment = os.environ.copy()
        environment.update(
            {
                "LIBREECHO_UI_MUSL_NATIVE_ROOT": str(musl),
                "LIBREECHO_UI_MUSL_SYSROOT": str(musl / "sysroot"),
                "LIBREECHO_UI_MUSL_CC": str(stand_in_cc),
                "LIBREECHO_UI_MUSL_NATIVE_LIB": str(musl / "usr/lib"),
                "LIBREECHO_UI_CROSS_COMPILE": str(toolchain / "arm-linux-gnueabihf-"),
                "LIBREECHO_UI_MBEDTLS_ROOT": mbedtls_root,
            }
        )
        if env_extra:
            environment.update(env_extra)
        return subprocess.run(
            [
                "bash",
                str(TOOLS_DIR / "ui/build_ui_bundle.sh"),
                str(tmp / "ui-source"),
                str(tmp / "ui-bundle-out"),
            ],
            env=environment, text=True, cwd=tmp,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_noise_prefix_requires_all_five_effective_primitives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for missing in (None, "MBEDTLS_ECDH_C", "MBEDTLS_ECP_DP_CURVE25519_ENABLED",
                            "MBEDTLS_CHACHAPOLY_C", "MBEDTLS_SHA256_C", "MBEDTLS_MD_C"):
                prefix = root / (missing or "complete")
                self.write_mbedtls_prefix(prefix)
                if missing:
                    header = prefix / "include/mbedtls/build_info.h"
                    header.write_text(header.read_text().replace(f"#define {missing}\n", ""))
                    provenance = prefix / "mbedtls-source.json"
                    document = json.loads(provenance.read_text())
                    document["include_sha256"] = hashlib.sha256(header.read_bytes()).hexdigest()
                    document["include_tree_sha256"] = self.include_tree_digest(prefix / "include")
                    provenance.write_text(json.dumps(document, indent=2) + "\n")
                result = subprocess.run(["bash", str(self.verifier), "--noise-prefix", str(prefix)],
                                        text=True, capture_output=True, timeout=10)
                if missing:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(missing, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("esphome_noise_prefix=ok", result.stdout)

    def test_ui_bundle_binds_the_link_to_the_verified_prefix(self) -> None:
        """Codex review: the linked archives must be the verified ones.

        `LIBREECHO_UI_TLS_LIBS` let a caller - or an inherited environment -
        replace the archive list after `verify_ui_tls.sh` had checked the
        prefix, so an API-compatible mbedTLS could be linked while the recorded
        provenance described the pinned one.  The linkage must come from the
        verified prefix itself, and the override must not reach the link line.
        """
        decoy = "/opt/decoy-mbedtls/lib/libmbedtls.a"
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            if shutil.which("ar") is None:
                self.skipTest("ar is required to synthesise an mbedTLS prefix")
            if shutil.which("git") is None:
                self.skipTest("git is required to stage a stand-in UI checkout")
            # The builder now fails closed without a verified ARM32 Opus prefix,
            # and that contract arch-checks every archive member, so a host
            # synthetic prefix cannot satisfy it.  Use the real pinned prefix,
            # supplied explicitly through LIBREECHO_OPUS_ARM_PREFIX (CI builds
            # it with ui/build_opus.sh and exports it).
            opus_root = self.opus_arm_prefix()
            if opus_root is None:
                self.skipTest(
                    "set LIBREECHO_OPUS_ARM_PREFIX to the pinned ARM32 Opus "
                    "prefix built by ui/build_opus.sh"
                )
            opus_root = opus_root.resolve()
            if not opus_root.is_dir():
                self.skipTest(
                    "a verified ARM32 Opus prefix is required "
                    "(LIBREECHO_OPUS_ARM_PREFIX); none at %s" % opus_root
                )
            prefix = tmp / "prefix"
            self.write_mbedtls_prefix(prefix)

            # The builder records the UI source identity before it dispatches
            # the build, so the stand-in checkout has to be a real repository.
            source = tmp / "ui-source"
            source.mkdir()
            (source / "Makefile").write_text("release:\n\t@true\n")
            # The v3 packager now adapts a private source snapshot before make.
            # Use the same pinned companion handler/overview as source CI, not
            # an invented stub that can omit the shipped health contract.
            companion = Path(os.environ.get("LIBREECHO_OTA_UI_SOURCE", str(TOOLS_DIR.parents[1] / ".test-ui")))
            # tools/source-provenance.sh supplies the embedded build identity (#257).
            for relative in ("src/api.c", "web/js/app.js", "tools/source-provenance.sh"):
                origin = companion / relative
                self.assertTrue(origin.is_file(), f"pinned companion source missing: {origin}")
                destination = source / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin, destination)
            for command in (
                ("init", "--quiet"),
                ("config", "user.email", "fixture@example.invalid"),
                ("config", "user.name", "Fixture"),
                ("add", "Makefile"),
                ("commit", "--quiet", "-m", "fixture"),
            ):
                subprocess.run(
                    ["git", *command], cwd=source, check=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )

            record = tmp / "make-record.txt"
            shim = tmp / "make-shim"
            shim.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$LE_TEST_MAKE_RECORD"\n'
                "exit 0\n"
            )
            shim.chmod(0o755)

            result = self.run_ui_bundle(
                tmp,
                str(prefix),
                env_extra={
                    "MAKE": str(shim),
                    "LE_TEST_MAKE_RECORD": str(record),
                    "LIBREECHO_UI_TLS_LIBS": decoy,
                    "LIBREECHO_UI_OPUS_ROOT": str(opus_root),
                    # CI built the pinned prefix with ui/build_opus.sh in this
                    # same job; without the declaration the builder refuses a
                    # caller-supplied prefix and builds Opus itself.
                    "LIBREECHO_UI_OPUS_PREFIX_TRUSTED": "1",
                },
            )
            # The stand-in UI checkout produces no binaries, so the builder
            # stops on the compiled-artifact check after the link dispatch.
            self.assertTrue(record.is_file(), result.stdout + result.stderr)
            invocations = record.read_text().splitlines()
            self.assertTrue(invocations, result.stdout + result.stderr)
            for invocation in invocations:
                self.assertNotIn(decoy, invocation)
                self.assertNotIn("-lmbedtls", invocation)
            release = [line for line in invocations if "release" in line]
            self.assertTrue(release, invocations)
            for line in release:
                for archive in ("libmbedtls.a", "libmbedx509.a", "libmbedcrypto.a"):
                    self.assertIn(f"{prefix}/lib/{archive}", line)
                # The mandatory Opus producer contract: Opus is a shipped
                # production capability, so the link line must bind the verified
                # ARM32 Opus archives by absolute path and must not fall back to
                # a bare -lopus/-lopusfile search.
                for archive in ("libopusfile.a", "libopus.a", "libogg.a"):
                    self.assertIn(f"{opus_root}/lib/{archive}", line)
                self.assertNotIn("-lopus", line)

    def test_ui_bundle_fails_closed_without_a_usable_mbedtls_prefix(self) -> None:
        """Issue #250: the builder must never produce a stub TLS bundle.

        These are the builder's own guards, executed rather than grepped: the
        builder used to run `make ... release` with no TLS library at all, so
        the UI Makefile silently selected src/tls_stub.c and the published
        image kept advertising an HTTPS toggle that could not listen.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "ui-source").mkdir()

            unset = self.run_ui_bundle(tmp, "")
            self.assertEqual(unset.returncode, 1, unset.stdout + unset.stderr)
            self.assertIn("mbedTLS prefix", unset.stderr)

            missing = self.run_ui_bundle(tmp, str(tmp / "absent-prefix"))
            self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
            self.assertIn("mbedTLS prefix is unavailable", missing.stderr)

            empty = tmp / "empty-prefix"
            self.write_mbedtls_prefix(empty, archives=False)
            empty_result = self.run_ui_bundle(tmp, str(empty))
            self.assertEqual(
                empty_result.returncode, 1, empty_result.stdout + empty_result.stderr
            )
            self.assertIn("mbedTLS archive is empty", empty_result.stderr)

            if shutil.which("ar") is None:
                self.skipTest("ar is required to synthesise an mbedTLS prefix")
            valid = tmp / "valid-prefix"
            self.write_mbedtls_prefix(valid)
            prefix_ok = subprocess.run(
                ["bash", str(self.verifier), "--prefix", str(valid)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(prefix_ok.returncode, 0, prefix_ok.stderr)
            self.assertIn("ui_tls_prefix=ok mbedtls_version=3.6.7", prefix_ok.stdout)
            # A valid prefix must get past every TLS guard: the build then stops
            # on the stand-in UI checkout, not on a TLS refusal.
            reached = self.run_ui_bundle(tmp, str(valid))
            self.assertNotEqual(reached.returncode, 0, reached.stdout + reached.stderr)
            output = reached.stdout + reached.stderr
            self.assertNotIn("mbedTLS prefix is unavailable", output)
            self.assertNotIn("mbedTLS archive is empty", output)
            self.assertNotIn("mbedTLS prefix (tools/mt8163-arm32/mbedtls)", output)

    def prepare_mbedtls_builder(self, tmp: Path) -> dict[str, Path]:
        """Synthesise the pinned archive and a stand-in cross toolchain.

        build_mbedtls.sh owns the whole dependency contract, so that contract is
        exercised by running the real script.  Only the pinned tar.bz2 (which is
        not carried in this repository) and the external cross toolchain are
        stand-ins; every guard the script performs itself runs for real.
        """
        for tool in ("ar", "tar", "strings"):
            if shutil.which(tool) is None:
                self.skipTest(f"{tool} is required to exercise build_mbedtls.sh")
        lock = json.loads((TOOLS_DIR / "mbedtls/SOURCE.lock").read_text())

        shims = tmp / "shims"
        shims.mkdir()
        # The pinned archive hash cannot be reproduced from a fixture, so the
        # digest check is answered by a stand-in that reports the locked value.
        (shims / "sha256sum").write_text(
            '#!/bin/sh\nprintf "%s  %s\\n" "$LE_TEST_PINNED_ARCHIVE_SHA256" "$1"\n'
        )
        (shims / "file").write_text(
            '#!/bin/sh\nprintf "%s\\n" "$LE_TEST_FILE_DESCRIPTION"\n'
        )
        (shims / "make").write_text(
            textwrap.dedent(
                """\
                #!/bin/sh
                # Stand-in for the mbedTLS library Makefile: emit the three
                # static archives that the builder then validates.
                set -eu
                dir=
                while [ $# -gt 0 ]; do
                  case $1 in
                    -C) dir=$2; shift 2 ;;
                    *) shift ;;
                  esac
                done
                [ -n "$dir" ] || exit 1
                # A concurrent builder that started with the same absent output
                # publishes it while this build is still running, so the target
                # appears after the builder's own existence check has passed.
                if [ -n "${LE_TEST_RACE_OUTPUT:-}" ] && [ ! -e "$LE_TEST_RACE_OUTPUT" ]; then
                  mkdir -p "$LE_TEST_RACE_OUTPUT/lib" "$LE_TEST_RACE_OUTPUT/include/mbedtls"
                  printf '%s\\n' incumbent > "$LE_TEST_RACE_OUTPUT/lib/libmbedtls.a"
                  printf '%s\\n' incumbent > "$LE_TEST_RACE_OUTPUT/include/mbedtls/build_info.h"
                  printf '%s\\n' incumbent > "$LE_TEST_RACE_OUTPUT/mbedtls-source.json"
                fi
                # The builder's private work directory, exactly as the real
                # prefix-map flags would record it in the objects.
                work=$(cd "$dir/../.." && pwd -P)
                objs=$(mktemp -d)
                pad() {
                  i=0
                  while [ "$i" -lt "$1" ]; do
                    printf 'mbedtls_padding_%s_%08d_symbol\\n' "$2" "$i"
                    i=$((i + 1))
                  done
                }
                : > "$objs/leak.o"
                if [ "${LE_TEST_ARCHIVE_LEAK:-0}" = 1 ]; then
                  printf -- '-ffile-prefix-map=%s=/usr/src/mbedtls-3.6.7\\n' "$work" \\
                    >> "$objs/leak.o"
                  printf '%s\\n' "$work" > "$LE_TEST_FIXTURE_DIR/leaked-build-path.txt"
                fi
                pad 2000 leak >> "$objs/leak.o"
                pad 6000 x509 > "$objs/x509.o"
                pad 6000 crypto > "$objs/crypto.o"
                ar rc "$dir/libmbedtls.a" "$objs/leak.o"
                ar rc "$dir/libmbedx509.a" "$objs/x509.o"
                ar rc "$dir/libmbedcrypto.a" "$objs/crypto.o"
                rm -rf "$objs"
                """
            )
        )
        # The builder validates the compiler ABI from a probe object's ARM
        # attributes.  The stand-in reports the hard-float set by default and a
        # soft-float set on request, so both the accept and reject paths are
        # exercised without a second cross toolchain on the host.
        (shims / "readelf").write_text(
            "#!/bin/sh\n"
            'case "${LE_TEST_READELF_ABI:-hard}" in\n'
            "  soft)\n"
            '    printf "%s\\n" "Attribute Section: aeabi" "Tag_CPU_name: \\"7-A\\""\n'
            "    ;;\n"
            "  unreadable) exit 1 ;;\n"
            "  *)\n"
            '    printf "%s\\n" "Attribute Section: aeabi" "Tag_CPU_name: \\"7-A\\"" \\\n'
            '      "Tag_ABI_VFP_args: VFP registers"\n'
            "    ;;\n"
            "esac\n"
            "exit 0\n"
        )
        for shim in ("sha256sum", "file", "make", "readelf"):
            (shims / shim).chmod(0o755)

        toolchain = tmp / "toolchain"
        toolchain.mkdir()
        compiler = toolchain / "arm-linux-gnueabihf-gcc"
        compiler.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = "--version" ]; then\n'
            '  printf "%s\\n" "arm-linux-gnueabihf-gcc (fixture) 13.2.1"\n'
            "  exit 0\n"
            "fi\n"
            "# The builder probes the compiler ABI with a compile; the ABI itself is\n"
            "# reported by the readelf stand-in, so only the output must exist here.\n"
            'if [ "${1:-}" = "-c" ]; then\n'
            "  out=\n"
            "  while [ $# -gt 0 ]; do\n"
            '    case $1 in\n'
            "      -o) out=$2; shift 2 ;;\n"
            "      *) shift ;;\n"
            "    esac\n"
            "  done\n"
            '  [ -n "$out" ] || exit 1\n'
            '  printf "fixture object\\n" > "$out"\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n"
        )
        compiler.chmod(0o755)
        (toolchain / "arm-linux-gnueabihf-ar").write_text("#!/bin/sh\nexit 0\n")
        (toolchain / "arm-linux-gnueabihf-ar").chmod(0o755)

        # The builder's helper steps run with the real interpreter; only the
        # pinned build requirements (jinja2/jsonschema) are stubbed, because the
        # host that runs this test does not install them.
        interpreter = toolchain / "fixture-python"
        interpreter.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = "-c" ] || [ "${2:-}" = "-c" ]; then\n'
            "  # The builder reads the interpreter version to check the locked\n"
            "  # floor and to record the build, so a host older than that floor can\n"
            "  # be exercised from a fixture.\n"
            '  if [ -n "${LE_TEST_PYTHON_VERSION:-}" ]; then\n'
            "    printf '%s\\n' \"$LE_TEST_PYTHON_VERSION\"\n"
            "    exit 0\n"
            "  fi\n"
            f'  exec "{sys.executable}" "$@"\n'
            "fi\n"
            "captured=$(mktemp)\n"
            "trap 'rm -f \"$captured\"' EXIT\n"
            'cat > "$captured"\n'
            'if grep -q PackageNotFoundError "$captured"; then\n'
            "  exit 0\n"
            "fi\n"
            f'"{sys.executable}" "$@" < "$captured"\n'
        )
        interpreter.chmod(0o755)

        source = tmp / "fixture-source" / f"mbedtls-{lock['version']}"
        (source / "library").mkdir(parents=True)
        (source / "include/mbedtls").mkdir(parents=True)
        (source / "LICENSE").write_text("Apache-2.0 fixture\n")
        (source / "library/Makefile").write_text("static:\n\t@true\n")
        (source / "include/mbedtls/build_info.h").write_text(
            '#define MBEDTLS_VERSION_STRING         "%s"\n' % lock["version"]
        )
        for header in ("ssl.h", "x509_crt.h", "pk.h", "entropy.h"):
            (source / "include/mbedtls" / header).write_text("/* fixture */\n")
        archive = tmp / f"mbedtls-{lock['version']}.tar.bz2"
        with tarfile.open(archive, "w:bz2") as handle:
            handle.add(source, arcname=f"mbedtls-{lock['version']}")
        return {
            "workdir": tmp,
            "archive": archive,
            "shims": shims,
            "compiler": compiler,
            "interpreter": interpreter,
        }

    def run_mbedtls_builder(
        self,
        fixture: dict[str, Path],
        *,
        leaked_path: bool,
        name: str,
        output: Path | str | None = None,
        race_output: Path | None = None,
        python_version: str | None = None,
        tmpdir: Path | None = None,
        readelf_abi: str | None = None,
    ) -> tuple[subprocess.CompletedProcess, Path]:
        lock = json.loads((TOOLS_DIR / "mbedtls/SOURCE.lock").read_text())
        environment = os.environ.copy()
        environment["PATH"] = f"{fixture['shims']}:{environment['PATH']}"
        environment["LE_TEST_PINNED_ARCHIVE_SHA256"] = lock["source_sha256"]
        environment["LE_TEST_ARCHIVE_LEAK"] = "1" if leaked_path else "0"
        environment["LE_TEST_FIXTURE_DIR"] = str(fixture["workdir"])
        # Always set, so a value inherited from the host environment cannot
        # inject the race into a build that is not asking for it.
        environment["LE_TEST_RACE_OUTPUT"] = (
            str(race_output) if race_output is not None else ""
        )
        # Empty means "report the real interpreter version"; the fixture shim
        # answers only the version query, so a host below the locked floor can
        # be exercised without changing the interpreter that runs the build.
        environment["LE_TEST_PYTHON_VERSION"] = (
            python_version if python_version is not None else ""
        )
        # The builder's private work directory is named after TMPDIR; a caller
        # that needs a temporary path containing a shell or ERE metacharacter
        # supplies one instead of relying on the host's TMPDIR.
        if tmpdir is not None:
            environment["TMPDIR"] = str(tmpdir)
        environment["LE_TEST_FILE_DESCRIPTION"] = (
            "ELF 32-bit LSB relocatable, ARM, EABI5 version 1 (SYSV)"
        )
        # Always set, so the host environment cannot make an ABI-rejection case
        # look acceptable (or the reverse).
        environment["LE_TEST_READELF_ABI"] = (
            readelf_abi if readelf_abi is not None else "hard"
        )
        output = fixture["workdir"] / name if output is None else output
        # The argument is passed verbatim, so a caller can exercise an output path
        # as it was typed (for example with a trailing separator) while the
        # returned path stays the one to assert against.
        output_argument = str(output)
        completed = subprocess.run(
            [
                "bash",
                str(TOOLS_DIR / "mbedtls/build_mbedtls.sh"),
                "--archive", str(fixture["archive"]),
                "--output", output_argument,
                "--cc", str(fixture["compiler"]),
                "--python", str(fixture["interpreter"]),
                "--jobs", "1",
            ],
            env=environment, text=True, cwd=fixture["workdir"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return completed, Path(output_argument)

    def test_mbedtls_builder_rejects_a_leaked_build_path_when_the_scan_short_circuits(
        self,
    ) -> None:
        """Codex review: `strings | grep -q` under `pipefail` hid this rejection.

        `grep -q` leaves as soon as it matches, so `strings` is still writing
        when the read end closes; `pipefail` then reports the writer's SIGPIPE
        (141) instead of the match, the `if` body is skipped, and an archive
        that carries the private build path is accepted.  The guard must consume
        the whole scan and still reject, without rejecting a clean pinned build.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))

            leaked, leaked_output = self.run_mbedtls_builder(
                fixture, leaked_path=True, name="output-leaked"
            )
            marker = fixture["workdir"] / "leaked-build-path.txt"
            self.assertTrue(marker.is_file(), leaked.stdout + leaked.stderr)
            embedded = marker.read_text().strip()
            self.assertIn("libreecho-mbedtls-build.", embedded)
            self.assertEqual(leaked.returncode, 1, leaked.stdout + leaked.stderr)
            self.assertIn("private build path", leaked.stderr)
            self.assertFalse((leaked_output / "mbedtls-source.json").exists())

            clean, clean_output = self.run_mbedtls_builder(
                fixture, leaked_path=False, name="output-clean"
            )
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertIn("mbedtls_archives=3", clean.stdout)
            self.assertTrue((clean_output / "mbedtls-source.json").is_file())

    def test_mbedtls_builder_matches_a_leaked_path_literally(self) -> None:
        """Codex review: the leak scan must not read the build path as a pattern.

        `$work` was interpolated into a `grep -E` pattern, so an ERE
        metacharacter in TMPDIR changed it: with a `+` in the temporary directory
        the private build path no longer matched itself, the nonzero status was
        read as "no leak", and an archive that carries that path was published.
        The scan matches both patterns literally and fails closed on a status
        that means neither "matched" nor "no match".
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))
            pattern_tmp = fixture["workdir"] / "build+cache"
            pattern_tmp.mkdir()

            leaked, leaked_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=True,
                name="output-pattern",
                tmpdir=pattern_tmp,
            )
            embedded = (fixture["workdir"] / "leaked-build-path.txt").read_text()
            self.assertIn("build+cache", embedded)
            self.assertEqual(leaked.returncode, 1, leaked.stdout + leaked.stderr)
            self.assertIn("private build path", leaked.stderr)
            self.assertFalse(leaked_output.exists(), leaked.stdout + leaked.stderr)

            # A clean build under the same temporary directory still publishes.
            clean, clean_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="output-pattern-clean",
                tmpdir=pattern_tmp,
            )
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertTrue((clean_output / "mbedtls-source.json").is_file())

    def test_mbedtls_builder_refuses_to_erase_an_existing_output(self) -> None:
        """Codex review: an existing output path must never be erased.

        The builder removed the output directory up front, so an accidental
        shared path was destroyed before the build even started and a later
        failure left neither the old contents nor a usable prefix.  An existing
        output path is refused, the prefix is staged next to it, and only a
        successful build replaces it.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))

            occupied = fixture["workdir"] / "occupied-output"
            (occupied / "unrelated-artifacts").mkdir(parents=True)
            sentinel = occupied / "unrelated-artifacts/keep.txt"
            sentinel.write_text("must survive\n")

            refused, _ = self.run_mbedtls_builder(
                fixture, leaked_path=False, name="occupied-output", output=occupied
            )
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("refusing to overwrite", refused.stderr)
            self.assertEqual(sentinel.read_text(), "must survive\n")

            # A build that fails must not leave a partial prefix in its place.
            failed, failed_output = self.run_mbedtls_builder(
                fixture, leaked_path=True, name="failed-output"
            )
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertFalse(failed_output.exists(), failed.stdout + failed.stderr)

    @staticmethod
    def mbedtls_tree_snapshot(root: Path) -> dict[str, bytes | None]:
        """Map every path below root to its bytes; a directory maps to None.

        The race assertions compare the published prefix against this snapshot,
        so a nested staging tree, a partially written prefix, or any extra
        directory is a difference rather than something to remember to check.
        """
        return {
            path.relative_to(root).as_posix(): (
                path.read_bytes() if path.is_file() else None
            )
            for path in sorted(root.rglob("*"))
        }

    def test_mbedtls_builder_refuses_a_concurrent_publication(self) -> None:
        """Codex review: publication must not replace a prefix that arrived.

        Two builders can both pass the initial "output is absent" check and then
        build for minutes.  When the first publishes, a plain `mv STAGE OUTPUT`
        treats the now-existing directory as a container: the second builder's
        staging tree is renamed *inside* the published prefix and the command
        still reports success, so the loser believes it published its validated
        prefix while the incumbent is contaminated.  The publication rename must
        be non-replacing and must fail closed instead, leaving the incumbent
        prefix byte-identical, removing the losing stage, and writing nothing
        partial over the published prefix.

        The race is injected where it happens: the target appears while the
        pinned build is running, after the builder's own existence check on the
        output path has already passed.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))
            workdir = fixture["workdir"]

            raced, raced_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="raced-output",
                race_output=workdir / "raced-output",
            )
            self.assertEqual(raced.returncode, 1, raced.stdout + raced.stderr)
            self.assertIn("appeared during the build", raced.stderr)

            # Exactly what the other builder published, and nothing else.
            self.assertEqual(
                self.mbedtls_tree_snapshot(raced_output),
                {
                    "include": None,
                    "include/mbedtls": None,
                    "include/mbedtls/build_info.h": b"incumbent\n",
                    "lib": None,
                    "lib/libmbedtls.a": b"incumbent\n",
                    "mbedtls-source.json": b"incumbent\n",
                },
                raced.stdout + raced.stderr,
            )
            # The loser's stage is removed with its private work directory
            # instead of being left beside the published prefix.
            self.assertEqual(
                sorted(path.name for path in workdir.glob("raced-output.stage.*")),
                [],
                raced.stdout + raced.stderr,
            )

    def test_mbedtls_builder_requires_no_replace_rename_semantics(self) -> None:
        """The publication guard must not rest on an unchecked `mv`.

        `-T` and `-n` are the whole no-replace contract, and an `mv` that accepts
        those options but ignores them is exactly the implementation that nests a
        stage inside a published prefix.  The builder probes the live `mv` before
        doing any work, so such an `mv` fails closed at startup instead of
        contaminating a prefix later.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))
            shim = fixture["shims"] / "mv"
            shim.write_text(
                "#!/bin/bash\n"
                "args=()\n"
                'for a in "$@"; do\n'
                '  case "$a" in\n'
                "    -T|-n) ;;\n"
                '    *) args+=("$a") ;;\n'
                "  esac\n"
                "done\n"
                'exec /usr/bin/mv "${args[@]}"\n'
            )
            shim.chmod(0o755)

            refused, output = self.run_mbedtls_builder(
                fixture, leaked_path=False, name="unprobeable-output"
            )
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("atomic no-replace publication", refused.stderr)
            self.assertFalse(output.exists(), refused.stdout + refused.stderr)

    def test_mbedtls_builder_accepts_an_output_with_a_trailing_separator(self) -> None:
        """Codex review: a trailing separator must not name the stage as a child.

        `--output /prefix/` derived the staging path `/prefix/.stage.$$`, so
        creating the stage created `OUTPUT` itself; the no-replace publication then
        refused an output that only the stage had created, so a valid build failed
        after the whole compilation and validation had run, and the failed build
        left that empty directory behind.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))

            for index, suffix in enumerate((os.sep, os.sep * 2 + ".", os.sep * 3 + ".")):
                with self.subTest(suffix=suffix):
                    output = fixture["workdir"] / f"trailing-output-{index}"
                    published, published_output = self.run_mbedtls_builder(
                        fixture,
                        leaked_path=False,
                        name=f"trailing-output-{index}",
                        output=f"{output}{suffix}",
                    )
                    self.assertEqual(
                        published.returncode, 0, published.stdout + published.stderr
                    )
                    self.assertEqual(published_output, output)
                    self.assertEqual(
                        sorted(path.name for path in output.iterdir()),
                        ["LICENSE", "include", "lib", "mbedtls-source.json"],
                        published.stdout + published.stderr,
                    )

    def test_mbedtls_builder_enforces_the_locked_python_floor(self) -> None:
        """Codex review: the advertised interpreter floor must be enforced.

        `SOURCE.lock` advertised a floor its own pinned requirement cannot
        support: jsonschema 4.25.1 declares `Requires-Python >=3.9`, so a host the
        lock claimed was supported failed later with an uninstallable pinned
        package instead of a clear refusal.  The floor is raised to the pin's own
        requirement and read from the lock, so the builder refuses an older
        interpreter before it does any work.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))
            floor = json.loads((TOOLS_DIR / "mbedtls/SOURCE.lock").read_text())[
                "build_requirements"
            ]["python3"]

            older, older_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="older-python",
                python_version="3.8.10",
            )
            self.assertEqual(older.returncode, 1, older.stdout + older.stderr)
            self.assertIn("older than the pinned floor", older.stderr)
            self.assertIn(floor, older.stderr)
            self.assertFalse(older_output.exists(), older.stdout + older.stderr)

            # The supported interpreter the fixture reports by default still
            # builds and publishes, so the floor is not enforced over-eagerly.
            supported, supported_output = self.run_mbedtls_builder(
                fixture, leaked_path=False, name="supported-python"
            )
            self.assertEqual(
                supported.returncode, 0, supported.stdout + supported.stderr
            )
            self.assertTrue((supported_output / "mbedtls-source.json").is_file())

    def test_mbedtls_builder_validates_the_compiler_float_abi(self) -> None:
        """Codex review: the pinned hard-float ABI must be verified, not assumed.

        A soft-float `arm-linux-gnueabi-gcc` still emits objects that satisfy the
        generic ARM32 relocatable check, so the prefix could be published while
        `mbedtls-source.json` recorded the locked `arm-linux-gnueabihf-static`
        target: the provenance would misstate the artifact, and the production
        hard-float UI link may reject the cached prefix.  The builder now probes
        the compiler's own output attributes before doing any work.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            fixture = self.prepare_mbedtls_builder(Path(tmp_name))

            # A compiler whose objects carry VFP argument registers satisfies the
            # locked hard-float target, and the build still publishes.
            accepted, accepted_output = self.run_mbedtls_builder(
                fixture, leaked_path=False, name="hard-float-abi"
            )
            self.assertEqual(
                accepted.returncode, 0, accepted.stdout + accepted.stderr
            )
            self.assertTrue((accepted_output / "mbedtls-source.json").is_file())

            # A soft-float compiler is refused before extraction or compilation,
            # and never publishes a prefix.
            rejected, rejected_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="soft-float-abi",
                readelf_abi="soft",
            )
            self.assertEqual(
                rejected.returncode, 1, rejected.stdout + rejected.stderr
            )
            self.assertIn("hard-float ABI", rejected.stderr)
            self.assertFalse(rejected_output.exists(), rejected.stdout + rejected.stderr)
            self.assertNotIn("mbedtls_archives=", rejected.stdout)

            # An unreadable attribute section is an unverifiable compiler, so it
            # fails closed rather than being treated as acceptable.
            unreadable, unreadable_output = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="unreadable-abi",
                readelf_abi="unreadable",
            )
            self.assertEqual(
                unreadable.returncode, 1, unreadable.stdout + unreadable.stderr
            )
            self.assertIn("cannot read the mbedTLS probe object attributes", unreadable.stderr)
            self.assertFalse(
                unreadable_output.exists(), unreadable.stdout + unreadable.stderr
            )

    def test_mbedtls_builder_cleans_up_on_an_early_refusal(self) -> None:
        """Codex review: an early refusal must not leak its work directory.

        The output and staging-path guards run before the cleanup trap used to be
        installed, so every refused retry left a `libreecho-mbedtls-build.*`
        directory behind in TMPDIR even though no build had started.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            fixture = self.prepare_mbedtls_builder(tmp)
            tmpdir = tmp / "builder-tmp"
            tmpdir.mkdir()

            occupied = fixture["workdir"] / "occupied-early-refusal"
            occupied.mkdir()
            (occupied / "keep.txt").write_text("must survive\n")

            refused, _ = self.run_mbedtls_builder(
                fixture,
                leaked_path=False,
                name="occupied-early-refusal",
                output=occupied,
                tmpdir=tmpdir,
            )
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("refusing to overwrite", refused.stderr)
            self.assertEqual((occupied / "keep.txt").read_text(), "must survive\n")
            leftovers = sorted(path.name for path in tmpdir.iterdir())
            self.assertEqual(
                leftovers,
                [],
                f"refused build left work directories behind: {leftovers}",
            )

    def test_ui_tls_verifier_rejects_a_prefix_with_headers_off_the_pin(self) -> None:
        """Codex review: the consumed headers must be bound to the pin.

        A cached prefix can keep the archives and the provenance record while a
        header is stale or hand-edited.  Verifying only that the headers exist
        and that build_info.h still prints the pinned version would link and
        compile the UI against declarations that do not belong to the recorded
        archives, so the recorded include-tree digest is enforced for every
        header in the tree, not only for the version text.
        """
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            if shutil.which("ar") is None:
                self.skipTest("ar is required to synthesise an mbedTLS prefix")

            consumed = tmp / "rewritten-consumed-header"
            self.write_mbedtls_prefix(consumed)
            (consumed / "include/mbedtls/ssl.h").write_text("/* rewritten */\n")
            rejected = self.run_tls_prefix(consumed)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("headers do not match", rejected.stderr)

            linked = tmp / "rewritten-linked-header"
            self.write_mbedtls_prefix(linked)
            (linked / "include/psa/crypto.h").write_text("/* rewritten */\n")
            rejected = self.run_tls_prefix(linked)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("headers do not match", rejected.stderr)

            # The pinned version text is preserved, so only the digest can catch
            # this: the prefix must not be accepted on the version alone.
            version_text = tmp / "rewritten-build-info"
            self.write_mbedtls_prefix(version_text)
            build_info = version_text / "include/mbedtls/build_info.h"
            build_info.write_text(build_info.read_text() + "\n/* rewritten */\n")
            rejected = self.run_tls_prefix(version_text)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("headers do not match", rejected.stderr)

            # A prefix without the recorded include digests fails closed too.
            unrecorded = tmp / "unrecorded-include-digests"
            self.write_mbedtls_prefix(unrecorded)
            record = json.loads((unrecorded / "mbedtls-source.json").read_text())
            del record["include_tree_sha256"]
            (unrecorded / "mbedtls-source.json").write_text(
                json.dumps(record, indent=2, sort_keys=True) + "\n"
            )
            rejected = self.run_tls_prefix(unrecorded)
            self.assertEqual(rejected.returncode, 1, rejected.stdout)
            self.assertIn("include", rejected.stderr)


class RamdiskCompressionTests(unittest.TestCase):
    """The boot ramdisk is xz (CRC32, LZMA2 8 MiB dictionary) so the
    mandatory boot HTTPS closure fits the unchanged 16 MiB boot partition.
    The target kernels set CONFIG_RD_XZ=y; the kernel decoder accepts only
    CRC32/None checks, never CRC64/SHA-256."""

    def test_builder_compression_is_deterministic_kernel_compatible_xz(self):
        import lzma
        payload = newc_archive() + os.urandom(4096)
        first = builder.compress_ramdisk(payload)
        self.assertEqual(first, builder.compress_ramdisk(payload))
        self.assertEqual(first[:6], b"\xfd7zXZ\x00")
        # Stream flags: check type 1 == CRC32 (kernel xz_dec has no CRC64).
        self.assertEqual(first[6:8], b"\x00\x01")
        self.assertEqual(lzma.decompress(first), payload)

    def test_builder_dictionary_fits_kernel_preboot_budget(self):
        stream = builder.compress_ramdisk(newc_archive())
        # Parse the first block header (xz spec 3.1): size, flags, optional
        # compressed/uncompressed sizes, then the single LZMA2 filter flags.
        offset = 12 + 2
        flags = stream[12 + 1]
        self.assertEqual(flags & 0x03, 0, "exactly one filter (LZMA2, no BCJ)")
        def varint(position):
            value = shift = 0
            while True:
                byte = stream[position]
                value |= (byte & 0x7F) << shift
                position += 1
                if not byte & 0x80:
                    return value, position
                shift += 7
        for present in (flags & 0x40, flags & 0x80):
            if present:
                _, offset = varint(offset)
        filter_id, offset = varint(offset)
        size, offset = varint(offset)
        self.assertEqual((filter_id, size), (0x21, 1))
        bits = stream[offset]
        dict_size = (2 | (bits & 1)) << (bits // 2 + 11)
        self.assertLessEqual(dict_size, 8 << 20)

    def test_verifier_accepts_xz_and_rejects_gzip_and_crc64(self):
        import gzip
        import lzma
        archive = newc_archive()
        self.assertEqual(verifier.decompress_ramdisk(builder.compress_ramdisk(archive)), archive)
        with self.assertRaisesRegex(SystemExit, "xz"):
            verifier.decompress_ramdisk(gzip.compress(archive, mtime=0))
        crc64 = lzma.compress(archive, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64)
        with self.assertRaisesRegex(SystemExit, "CRC32"):
            verifier.decompress_ramdisk(crc64)
        corrupt = bytearray(builder.compress_ramdisk(archive))
        corrupt[len(corrupt) // 2] ^= 0xFF
        with self.assertRaises(SystemExit):
            verifier.decompress_ramdisk(bytes(corrupt))


class BootHttpsImageBoundaryTests(unittest.TestCase):
    def test_image_verifier_requires_boot_transport_before_optional_features(self):
        import inspect
        # Exercise the actual image verifier entry point, not source text.
        options = {
            name: None for name, parameter in inspect.signature(verifier.validate_initramfs).parameters.items()
            if parameter.default is inspect.Parameter.empty
        }
        options.update(ramdisk=builder.compress_ramdisk(newc_archive()), manifest={}, schema_version=2)
        with self.assertRaisesRegex(SystemExit, 'mandatory boot HTTPS transport'):
            verifier.validate_initramfs(**options)

    def test_builder_rejects_image_without_any_boot_transport_input(self):
        # Input paths are deliberately unavailable. Missing transport must fail
        # before image output or unverified binary inputs can be consumed.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = [sys.executable, str(TOOLS_DIR / 'build_recovery_image.py')]
            for flag in ('boot-envelope', 'adbd', 'adbd-source-metadata', 'busybox',
                         'musl-loader', 'bootctl', 'update-verifier', 'ota-public-key',
                         'zimage', 'system-map', 'output', 'ramdisk-output', 'manifest'):
                command += ['--' + flag, str(root / flag)]
            command += ['--expected-busybox-sha256', '0' * 64,
                        '--expected-musl-loader-sha256', '0' * 64,
                        '--image-profile', 'ota', '--update-channel', 'stable']
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('mandatory boot HTTPS transport input is missing', result.stderr)
            self.assertFalse((root / 'output').exists())


if __name__ == "__main__":
    unittest.main()
