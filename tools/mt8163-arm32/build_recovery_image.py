#!/usr/bin/env python3
"""Build the fail-safe MT8163 ARM32 recovery ramdisk and boot image."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import lzma
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_boot_envelope import generate as generate_boot_envelope
from libreecho_platform_targets import add_target_arguments, validate_target_arguments, identity_bytes, get_target, audio_profile_bytes
from verify_target_dtb import verify_target_dtb


def _load_mdns_contract_module():
    """Load the checked-in shared mDNS runtime contract."""
    path = Path(__file__).resolve().parent / "mdns" / "contract.py"
    spec = importlib.util.spec_from_file_location("libreecho_mdns_contract", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"ERROR: mDNS runtime contract loader is missing: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MDNS_RUNTIME_SCHEMA = "libreecho-mdns-runtime/v1"
MDNS_CONTRACT = _load_mdns_contract_module().load()


ANDROID_MAGIC = b"ANDROID!"
BOOT_IMAGE_ID_PATH = "etc/libreecho/boot-image-id"
BOOT_IMAGE_ID_FOOTER_SIZE = 512
BOOT_IMAGE_ID_FOOTER_PREFIX = b"LIBREECHO_BOOT_ID="
MKIMG_MAGIC = bytes.fromhex("88168858")
FDT_MAGIC = bytes.fromhex("d00dfeed")
PAGE_SIZE = 0x800
MKIMG_SIZE = 0x200
RAMDISK_COMPRESSION = "xz-crc32-lzma2-8m"
RAMDISK_XZ_DICT_SIZE = 8 << 20
IMAGE_SIZE = 0x1000000
KERNEL_ADDR = 0x40008000
RAMDISK_ADDR = 0x43478000
RAMDISK_END_LIMIT = 0x44400000
TAGS_ADDR = 0x48000000
ATF_START = 0x43000000
ATF_END = 0x43030000
EVT_SOURCE_OFFSET = 0x585185
EVT_RAW_SIZE = 0xC875
EVT_PADDED_SIZE = 0x10000
ZIMAGE_MAGIC = 0x016F2818

STOCK_EVT_SHA256 = "f44630ba28f503dd7503bc7cffa2ee96a319acf2f58f1456bb6f5ff23d57dee1"
RECOVERY_INIT_SHA256 = "6149b81be9053b593408d04ce9b6cceb33c78fda9eec805f98303eb048066d8e"
BOOT_ENVELOPE_SHA256 = "e83e11b9ef8338cf3262144870790d2b005df16baf4d119849658943e64bbf7a"
PROVEN_ZIMAGE_SHA256 = "4e144959eb0ffaee91b37d05a0f871863a74f4abb1bad0474c2fec358d5176a6"
PROVEN_SYSTEM_MAP_SHA256 = "527292112edd28e8facf2998eefe2224b08a05b193efc73634cd998e9113ba95"
CONNECTIVITY_BUNDLE_ID = "mt8163-v181-stock-v1"
CONNECTIVITY_IMPORTER_SHA256 = "2bf985a61f1a3b1a8cd3e28a4738743894dd6b85b9305e2adb9a3e17d1f07305"
WPA_SUPPLICANT_VERSION = "2.10"
WPA_SOURCE_SHA256 = "20df7ae5154b3830355f8ab4269123a87affdea59fe74fe9292a91d0d7e17b2f"
WPA_SOURCE_URL = "https://w1.fi/releases/wpa_supplicant-2.10.tar.gz"
WPA_CONFIG_PATH = "tools/mt8163-arm32/wpa-supplicant/wpa_supplicant-2.10.config"
WPA_CONFIG_SHA256 = "6125cc857687fcd464531dcce09194f4b10add0eceec489ae58b6d35c8885f2c"
LIBNL_SOURCE_SHA256 = "2a56e1edefa3e68a7c00879496736fdbf62fc94ed3232c0baba127ecfa76874d"
LIBNL_SOURCE_URL = (
    "https://github.com/thom311/libnl/releases/download/"
    "libnl3_11_0/libnl-3.11.0.tar.gz"
)
WIRELESS_TOOLS_VERSION = "30~pre9"
WIRELESS_TOOLS_SOURCE_SHA256 = "abd9c5c98abf1fdd11892ac2f8a56737544fe101e1be27c6241a564948f34c63"
WIRELESS_TOOLS_SOURCE_URL = "https://archive.ubuntu.com/ubuntu/pool/main/w/wireless-tools/wireless-tools_30~pre9.orig.tar.gz"

CONNECTIVITY_ASSET_REQUIREMENTS: dict[str, dict[str, str | int]] = {
    "ROMv2_lm_patch_1_0_hdr.bin": {
        "source": "etc/firmware/ROMv2_lm_patch_1_0_hdr.bin", "mode": 0o644,
        "size": 127596,
        "sha256": "36d7edc7095f4cdfdaaa9c67061cf079199a55be85ab76ce82c9e9bcb34824a2",
    },
    "ROMv2_lm_patch_1_1_hdr.bin": {
        "source": "etc/firmware/ROMv2_lm_patch_1_1_hdr.bin", "mode": 0o644,
        "size": 50952,
        "sha256": "cabdb842d354dd123d2d3d939f06304c1cfb045f407b5880444be326ded16d8d",
    },
    "WIFI_RAM_CODE_8163": {
        "source": "etc/firmware/WIFI_RAM_CODE_8163", "mode": 0o644,
        "size": 373840,
        "sha256": "9669cc9b03cfdc5e8fd4fd6e14c4c4050e8c196738ca4707eea12f14a6a8e64c",
    },
    "WMT_SOC.cfg": {
        "source": "etc/firmware/WMT_SOC.cfg", "mode": 0o644, "size": 119,
        "sha256": "302bd4462de99c028c04092e561c1500d65582ce42a93c4c72ccae6e2c99013d",
    },
}

CONNECTIVITY_HELPERS = {
    "sbin/wmt_configure": (
        "wmt_config_helper", 25744,
        "e0ff85f0ac2cb2b98718556470444cafd1fcd8865cdba27aa67e2c7d7a3303e0",
    ),
    "sbin/wmt_responder": (
        "wmt_responder", 21648,
        "46170ddc1d1ddf21a85ec16df129aac47a258a439bc9e6ed061d1e5942aa48eb",
    ),
    "sbin/wmt_bt_on": (
        "wmt_bt_on", 21648,
        "985320b270149cd27bc59d7f34d0da829817f225a4e712037633517c843cc745",
    ),
    "sbin/wmt_stock_compat": (
        "wmt_stock_compat", 21648,
        "7e3afe31b706029ebf6e271f5cda6e3880cfc5b184abb052a190662759708c87",
    ),
    "sbin/wmt_launcher": (
        "wmt_launcher", 21648,
        "65cb5c0c49bb61aec657c114cf67269e398bf41ff7b70a4abb8eb0ec36ff2c99",
    ),
}

CONNECTIVITY_RUNTIME_SYMLINKS = {
    "etc/firmware": "../lib/firmware",
}

# Pinned static recovery-AP dependencies (issue #96).  The compiled hostapd,
# dnsmasq and iw binaries are staged with their hashes checked against the
# caller's metadata so an unverified artifact can never enter an image; the
# shell probes and detector ship through the overlay below.
RECOVERY_AP_BINARIES = {
    "hostapd": "usr/local/sbin/hostapd",
    "dnsmasq": "usr/local/sbin/dnsmasq",
    "iw": "usr/local/sbin/iw",
    # The physical boot detector is a compiled evdev reader (EVIOCGKEY), built
    # by recovery-ap/build_recovery_ap.sh, not a shell overlay file.
    "libreecho-recovery-button": "usr/local/sbin/libreecho-recovery-button",
}
# The metadata document recovery-ap/build_recovery_ap.sh emits and this builder
# consumes.  It binds the shipped bytes to their SHA-256 and to the licence /
# corresponding-source provenance that ships on-image with them.
RECOVERY_AP_METADATA_SCHEMA = "libreecho-recovery-ap-binaries/v1"
# The checked-in pin document the emitted metadata must agree with.  Metadata is
# self-declared by whichever build produced it, so the builder refuses any
# component whose name/version/source URL/source SHA-256/licence does not match
# this file: a hand-written metadata document cannot smuggle an unlisted or
# altered component into an image.
RECOVERY_AP_LOCK_PATH = Path(__file__).resolve().parent / "recovery-ap" / "SOURCE.lock"
# The staged on-image path of the client Wi-Fi service the recovery handover
# stops and restores.  It ships as an overlay file (see add_overlay) and the
# net-up/net-down RECOVERY_AP_WPA_SERVICE defaults must resolve to exactly this
# path, or the handover would stop/restore a service the image never installed.
RECOVERY_AP_WPA_SERVICE_PATH = "sbin/libreecho-wifi"


def load_recovery_ap_lock(lock_path: Path | None = None) -> dict[str, object]:
    """Read and structurally validate the checked-in recovery-AP SOURCE.lock."""
    path = lock_path or RECOVERY_AP_LOCK_PATH
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"ERROR: recovery-AP SOURCE.lock is unavailable: {path}")
    try:
        lock = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"ERROR: recovery-AP SOURCE.lock is not valid JSON: {exc}") from exc
    if not isinstance(lock, dict):
        raise SystemExit("ERROR: recovery-AP SOURCE.lock is not a JSON object")
    components = lock.get("components")
    first_party = lock.get("first_party")
    if not isinstance(components, dict) or not isinstance(first_party, dict):
        raise SystemExit("ERROR: recovery-AP SOURCE.lock lacks component records")
    if set(components) | set(first_party) != set(RECOVERY_AP_BINARIES):
        raise SystemExit(
            "ERROR: recovery-AP SOURCE.lock does not describe the pinned set"
        )
    return lock


def validate_recovery_ap_source_lock(provenance: dict[str, Any],
                                     source_offer: object,
                                     lock_path: Path | None = None) -> None:
    """Bind the emitted provenance to the checked-in SOURCE.lock.

    The metadata document is produced by the recovery-AP builder, but nothing
    about a JSON file proves its values are the pinned ones: a caller could
    hand-write matching hashes for an arbitrary binary.  This refuses any
    component whose name, version, https source URL, source SHA-256, licence or
    on-image licence copies differ from ``recovery-ap/SOURCE.lock``, so the
    image can only ever ship the components the repository actually pins.
    """
    lock = load_recovery_ap_lock(lock_path)
    components = lock["components"]
    first_party = lock["first_party"]
    on_image = lock.get("on_image")
    on_image_licenses = on_image.get("licenses") if isinstance(on_image, dict) else None
    if not isinstance(on_image_licenses, dict):
        on_image_licenses = {}
    assert isinstance(components, dict) and isinstance(first_party, dict)

    for name, record in components.items():
        entry = provenance.get(name)
        if not isinstance(entry, dict):
            raise SystemExit(f"ERROR: recovery-AP provenance is missing for {name}")
        for field in ("version", "license", "source_url", "source_sha256",
                      "source_license", "artifact"):
            if entry.get(field) != record.get(field):
                raise SystemExit(
                    f"ERROR: recovery-AP metadata {field} does not match "
                    f"SOURCE.lock: {name}"
                )
        if record.get("source_license_secondary") and (
                entry.get("source_license_secondary") != record["source_license_secondary"]):
            raise SystemExit(
                f"ERROR: recovery-AP metadata secondary licence does not match "
                f"SOURCE.lock: {name}"
            )
        if entry.get("image_path") != RECOVERY_AP_BINARIES[name]:
            raise SystemExit(
                f"ERROR: recovery-AP metadata image path does not match the "
                f"pinned target: {name}"
            )
        if list(entry.get("image_license", [])) != list(on_image_licenses.get(name, [])):
            raise SystemExit(
                f"ERROR: recovery-AP metadata on-image licences do not match "
                f"SOURCE.lock: {name}"
            )

    for name, record in first_party.items():
        entry = provenance.get(name)
        if not isinstance(entry, dict):
            raise SystemExit(f"ERROR: recovery-AP provenance is missing for {name}")
        for field in ("license", "source_url", "source_path", "artifact"):
            if entry.get(field) != record.get(field):
                raise SystemExit(
                    f"ERROR: recovery-AP metadata {field} does not match "
                    f"SOURCE.lock: {name}"
                )
        if entry.get("image_path") != RECOVERY_AP_BINARIES[name]:
            raise SystemExit(
                f"ERROR: recovery-AP metadata image path does not match the "
                f"pinned target: {name}"
            )

    lock_offer = lock.get("source_offer")
    if not isinstance(lock_offer, dict) or not isinstance(source_offer, dict):
        raise SystemExit("ERROR: recovery-AP metadata has no source offer to bind to SOURCE.lock")
    if sorted(source_offer.get("components", [])) != sorted(lock_offer.get("components", [])):
        raise SystemExit(
            "ERROR: recovery-AP source-offer components do not match SOURCE.lock"
        )
    if (str(source_offer.get("statement", "")).strip() !=
            str(lock_offer.get("statement", "")).strip()):
        raise SystemExit(
            "ERROR: recovery-AP source-offer statement does not match SOURCE.lock"
        )
    if (str(source_offer.get("description", "")).strip() !=
            str(lock_offer.get("description", "")).strip()):
        raise SystemExit(
            "ERROR: recovery-AP source-offer description does not match SOURCE.lock"
        )


def validate_recovery_ap_provenance(metadata: object) -> dict[str, dict[str, object]]:
    """Validate the licence/source provenance the emitted metadata must carry.

    A hash alone only proves the image got the bytes the caller described; it
    does not prove the image can attribute them or offer their source.  Every
    pinned component must therefore declare its licence and source, and every
    redistributed GPL component must be covered by the corresponding-source
    offer that ships on-image in the same metadata document.
    """
    if not isinstance(metadata, dict):
        raise SystemExit("ERROR: recovery-AP metadata is not a JSON object")
    if metadata.get("schema") != RECOVERY_AP_METADATA_SCHEMA:
        raise SystemExit("ERROR: recovery-AP metadata schema is not the pinned contract")
    provenance = metadata.get("components")
    if not isinstance(provenance, dict) or set(provenance) != set(RECOVERY_AP_BINARIES):
        raise SystemExit(
            "ERROR: recovery-AP metadata does not carry provenance for the pinned set"
        )
    offer = metadata.get("source_offer")
    offer_components = offer.get("components") if isinstance(offer, dict) else None
    offered = set(offer_components) if isinstance(offer_components, list) else set()
    statement = offer.get("statement") if isinstance(offer, dict) else None
    if not isinstance(statement, str) or not statement.strip():
        raise SystemExit("ERROR: recovery-AP metadata has no corresponding-source statement")
    for name, relative in RECOVERY_AP_BINARIES.items():
        record = provenance[name]
        if not isinstance(record, dict):
            raise SystemExit(f"ERROR: recovery-AP provenance for {name} is malformed")
        license_ = record.get("license")
        source_url = record.get("source_url")
        if not isinstance(license_, str) or not license_.strip():
            raise SystemExit(f"ERROR: recovery-AP provenance for {name} declares no licence")
        if not isinstance(source_url, str) or not source_url.startswith("https://"):
            raise SystemExit(f"ERROR: recovery-AP provenance for {name} has no https source URL")
        if record.get("image_path") != relative:
            raise SystemExit(f"ERROR: recovery-AP provenance image path mismatch: {name}")
        source_path = record.get("source_path")
        if isinstance(source_path, str) and source_path:
            # First-party component: its corresponding source is this repository.
            if source_path.startswith("/") or ".." in source_path.split("/"):
                raise SystemExit(f"ERROR: recovery-AP provenance source path is unsafe: {name}")
        else:
            source_sha = record.get("source_sha256")
            source_license = record.get("source_license")
            if (not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha)):
                raise SystemExit(
                    f"ERROR: recovery-AP provenance for {name} has no pinned source SHA-256"
                )
            if not isinstance(source_license, str) or not source_license:
                raise SystemExit(
                    f"ERROR: recovery-AP provenance for {name} names no licence file"
                )
            image_license = record.get("image_license")
            if (not isinstance(image_license, list) or not image_license
                    or not all(isinstance(item, str) and item for item in image_license)):
                raise SystemExit(
                    f"ERROR: recovery-AP provenance for {name} names no on-image licence copy"
                )
            if "GPL" in license_ and name not in offered:
                raise SystemExit(
                    f"ERROR: redistributed GPL component {name} has no corresponding-source offer"
                )
    return provenance


def validate_recovery_ap_prerequisites(recovery_ap_requested: bool,
                                       connectivity_enabled: bool) -> None:
    """Refuse recovery-AP staging without the pinned WMT connectivity bundle.

    The recovery portal only reaches the radio once init's vendor-assets gate
    (``VENDOR_ASSETS_OK``) passes, and that gate requires the pinned WMT helpers
    and the vendor-asset importer that the connectivity bundle stages.  A build
    that staged the AP binaries alone would advertise a portal whose ``wlan0``
    never appears, so the AP inputs are refused unless the connectivity inputs
    are supplied too.
    """
    if recovery_ap_requested and not connectivity_enabled:
        raise SystemExit(
            "ERROR: recovery-AP staging requires the WMT connectivity bundle: "
            "the portal advertises wlan0, which init's vendor-assets gate only "
            "brings up when the pinned WMT helpers and the vendor importer are "
            "staged; supply --wmt-config-helper, --wmt-responder, --wmt-bt-on, "
            "--wmt-stock-compat and --wmt-launcher"
        )


def add_recovery_ap_bundle(stage: Path, binaries: dict[str, Path],
                           metadata_path: Path, manifest: dict[str, object]) -> None:
    """Stage the pinned recovery-AP dependencies, hash-checked against metadata.

    The caller supplies the compiled hostapd/dnsmasq/iw artifacts and the
    compiled evdev button detector plus the JSON metadata file of their expected
    SHA-256 values and licence/source provenance emitted by
    recovery-ap/build_recovery_ap.sh.  Every artifact must be a regular file
    whose bytes match the recorded hash; nothing is staged on a mismatch, so an
    unverified binary can never reach an image.  The metadata must describe
    exactly the pinned set and carry licence/source provenance for every member:
    an incomplete (half-shipped) bundle, or one whose binaries cannot be
    attributed or have their corresponding source offered, is refused rather
    than shipped.
    """
    metadata_data = read(metadata_path)
    try:
        metadata = json.loads(metadata_data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SystemExit(f"ERROR: recovery-AP metadata is not valid JSON: {exc}") from exc
    records = metadata.get("binaries")
    if not isinstance(records, dict):
        raise SystemExit("ERROR: recovery-AP metadata lacks a binaries map")
    if set(records) != set(RECOVERY_AP_BINARIES):
        missing = sorted(set(RECOVERY_AP_BINARIES) - set(records))
        extra = sorted(set(records) - set(RECOVERY_AP_BINARIES))
        raise SystemExit(
            "ERROR: recovery-AP metadata inventory does not match the pinned set "
            f"(missing={missing}, unexpected={extra})"
        )
    provenance = validate_recovery_ap_provenance(metadata)
    validate_recovery_ap_source_lock(provenance, metadata.get("source_offer"))

    staged: dict[str, object] = {}
    for name, target_relative in RECOVERY_AP_BINARIES.items():
        if name not in binaries or name not in records:
            raise SystemExit(f"ERROR: recovery-AP component not supplied: {name}")
        source = binaries[name]
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: recovery-AP component is not a regular file: {source}")
        data = read(source)
        expected = records[name].get("sha256") if isinstance(records[name], dict) else None
        if not isinstance(expected, str) or len(expected) != 64 or sha256(data) != expected:
            actual = sha256(data)
            raise SystemExit(
                f"ERROR: recovery-AP component {name} SHA-256 mismatch\n"
                f"expected={expected}\nactual={actual}"
            )
        target = stage / target_relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: recovery-AP component collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755)
        staged[name] = {
            "path": f"/{target_relative}",
            "sha256": expected,
            "size": len(data),
            "mode": "0755",
            "elf": require_elf_contract(target, 0x05000400, None, (), False),
            "source": provenance[name],
        }

    metadata_target = stage / "etc/libreecho/recovery-ap-binaries.json"
    metadata_target.parent.mkdir(parents=True, exist_ok=True)
    metadata_target.write_bytes(metadata_data)
    metadata_target.chmod(0o644)
    manifest["recovery_ap"] = {
        "enabled": True,
        "ap_probe": "/usr/local/sbin/libreecho-recovery-ap-probe",
        "ready_probe": "/usr/local/sbin/libreecho-recovery-ap-ready",
        "net_up": "/usr/local/sbin/libreecho-recovery-net-up",
        "net_down": "/usr/local/sbin/libreecho-recovery-net-down",
        "button_detector": "/usr/local/sbin/libreecho-recovery-button",
        "marker": "/run/libreecho/recovery-mode",
        "hostapd": "/usr/local/sbin/hostapd",
        "dhcp": "/usr/local/sbin/dnsmasq",
        "iw": "/usr/local/sbin/iw",
        "components": staged,
        "provenance": provenance,
        "source_offer": metadata.get("source_offer"),
        "metadata": {
            "path": "/etc/libreecho/recovery-ap-binaries.json",
            "sha256": sha256(metadata_data),
            "size": len(metadata_data),
            "mode": "0644",
        },
    }


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise SystemExit(f"ERROR: cannot read {path}: {exc}") from exc


def require_hash(label: str, data: bytes, expected: str) -> None:
    actual = sha256(data)
    if actual != expected:
        raise SystemExit(f"ERROR: {label} SHA-256 mismatch\nexpected={expected}\nactual={actual}")


def align(value: int, size: int = PAGE_SIZE) -> int:
    return (value + size - 1) & ~(size - 1)


def parse_int(value: str) -> int:
    return int(value, 0)


def android_id(kernel: bytes, ramdisk: bytes, second: bytes, dt: bytes) -> bytes:
    digest = hashlib.sha1()
    for blob in (kernel, ramdisk, second):
        digest.update(blob)
        digest.update(struct.pack("<I", len(blob)))
    if dt:
        digest.update(dt)
        digest.update(struct.pack("<I", len(dt)))
    return digest.digest().ljust(32, b"\0")


def elf_identity(path: Path) -> tuple[int, int] | None:
    data = read(path)
    if data[:4] != b"\x7fELF":
        return None
    if len(data) < 20:
        raise SystemExit(f"ERROR: truncated ELF file: {path}")
    byte_order = "<" if data[5] == 1 else ">"
    return data[4], struct.unpack_from(byte_order + "H", data, 18)[0]


def readelf_contract(path: Path) -> tuple[int, str | None, tuple[str, ...], bool]:
    try:
        output = subprocess.run(
            ["readelf", "-h", "-l", "-d", str(path)], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"ERROR: cannot inspect ELF contract for {path}: {exc}") from exc
    if "Class:                             ELF32" not in output:
        raise SystemExit(f"ERROR: {path} is not ELF32")
    if "Data:                              2's complement, little endian" not in output:
        raise SystemExit(f"ERROR: {path} is not little-endian ELF")
    if "Machine:                           ARM" not in output:
        raise SystemExit(f"ERROR: {path} is not an ARM ELF")
    flags_match = re.search(r"^\s*Flags:\s+(0x[0-9a-fA-F]+)", output, re.MULTILINE)
    if flags_match is None:
        raise SystemExit(f"ERROR: readelf did not report ARM ABI flags for {path}")
    interpreter_match = re.search(r"\[Requesting program interpreter: ([^]]+)\]", output)
    interpreter = interpreter_match.group(1) if interpreter_match else None
    needed = tuple(re.findall(r"\(NEEDED\).*Shared library: \[([^]]+)\]", output))
    dynamic = re.search(r"^\s*DYNAMIC\s", output, re.MULTILINE) is not None
    return int(flags_match.group(1), 16), interpreter, needed, dynamic


def require_elf_contract(path: Path, flags: int, interpreter: str | None,
                         needed: tuple[str, ...], dynamic: bool) -> dict[str, object]:
    ident = elf_identity(path)
    if ident != (1, 40):
        raise SystemExit(f"ERROR: ELF identity mismatch for {path}: {ident}")
    actual = readelf_contract(path)
    expected = (flags, interpreter, needed, dynamic)
    if actual != expected:
        raise SystemExit(f"ERROR: ELF ABI/dependency mismatch for {path}: expected={expected!r} actual={actual!r}")
    return {
        "class": 1,
        "machine": 40,
        "flags": f"0x{flags:08x}",
        "interpreter": interpreter,
        "needed": list(needed),
        "dynamic": dynamic,
    }


def pinned_source(root: Path, relative: str, label: str) -> Path:
    relative_path = Path(relative)
    components = relative.split("/")
    if (
        not relative
        or relative_path.is_absolute()
        or any(part in ("", ".", "..") for part in components)
        or relative_path.as_posix() != relative
    ):
        raise SystemExit(f"ERROR: unsafe pinned source path for {label}: {relative!r}")
    source = root
    for part in relative_path.parts:
        source /= part
        if source.is_symlink():
            raise SystemExit(f"ERROR: symlink in pinned source path for {label}: {source}")
    if not source.is_file():
        raise SystemExit(f"ERROR: pinned source is not a regular file for {label}: {source}")
    return source


def copy_adbd(adbd: Path, metadata_path: Path, stage: Path,
              manifest: dict[str, object], update_channel: str) -> None:
    if adbd.is_symlink() or not adbd.is_file():
        raise SystemExit(f"ERROR: adbd is not a regular file: {adbd}")
    if metadata_path.is_symlink() or not metadata_path.is_file():
        raise SystemExit(f"ERROR: adbd source metadata is not a regular file: {metadata_path}")
    try:
        metadata = json.loads(metadata_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ERROR: invalid adbd source metadata: {exc}") from exc
    required_metadata = {
        "source", "source_url", "source_commit", "source_license", "patch_sha256",
        "compiler", "kernel_headers", "binary_sha256", "binary_size", "transport", "tcp_listener", "tcp_port",
    }
    if set(metadata) != required_metadata:
        raise SystemExit("ERROR: adbd source metadata schema mismatch")
    data = read(adbd)
    expected = metadata["binary_sha256"]
    if not isinstance(expected, str) or sha256(data) != expected:
        raise SystemExit("ERROR: adbd source metadata binary hash mismatch")
    if metadata["binary_size"] != len(data):
        raise SystemExit("ERROR: adbd source metadata binary size mismatch")
    if metadata["source_license"] != "Apache-2.0":
        raise SystemExit("ERROR: adbd source license is not Apache-2.0")
    if not isinstance(metadata["kernel_headers"], str) or not metadata["kernel_headers"]:
        raise SystemExit("ERROR: adbd kernel-header provenance is missing")
    expected_policy = {
        "dev": ("usb-functionfs-and-tcp", True, 5555),
        "stable": ("usb-functionfs-only", False, 0),
    }.get(update_channel)
    if expected_policy is None or (
        metadata["transport"] != expected_policy[0]
        or metadata["tcp_listener"] is not expected_policy[1]
        or type(metadata["tcp_port"]) is not int
        or metadata["tcp_port"] != expected_policy[2]
    ):
        raise SystemExit("ERROR: adbd transport policy does not match update channel")
    target = stage / "sbin/adbd"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o750)
    # Stage the transport policy the builder just validated. init reads this
    # instead of inferring a transport from the running system. Stable is
    # USB-only; dev carries an explicitly channel-bound TCP listener.
    policy = stage / "etc/libreecho/adb-transport"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(
        f"schema=1\n"
        f"transport={metadata['transport']}\n"
        f"tcp_listener={'true' if metadata['tcp_listener'] else 'false'}\n"
        f"tcp_port={metadata['tcp_port']}\n"
        f"binary_sha256={expected}\n"
    )
    policy.chmod(0o644)
    manifest["adbd"] = {
        "path": "/sbin/adbd",
        "sha256": expected,
        "size": len(data),
        "mode": "0750",
        "source": metadata,
        "transport_policy": {
            "path": "/etc/libreecho/adb-transport",
            "transport": metadata["transport"],
            "tcp_listener": metadata["tcp_listener"],
            "tcp_port": metadata["tcp_port"],
            "binary_sha256": expected,
        },
    }


def add_connectivity_runtime_symlinks(stage: Path) -> dict[str, str]:
    symlinks: dict[str, str] = {}
    for relative, link_target in CONNECTIVITY_RUNTIME_SYMLINKS.items():
        target = stage / relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: connectivity runtime symlink collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(link_target, target)
        try:
            target.resolve(strict=True).relative_to(stage.resolve())
        except (OSError, ValueError) as exc:
            raise SystemExit(
                f"ERROR: connectivity runtime symlink escapes or dangles: "
                f"{relative} -> {link_target}"
            ) from exc
        symlinks[relative] = link_target
    return symlinks


def add_connectivity_bundle(stage: Path, helpers: dict[str, Path],
                            manifest: dict[str, object]) -> None:
    specification_path = stage / f"etc/libreecho/vendor-assets/{CONNECTIVITY_BUNDLE_ID}.tsv"
    importer_path = stage / "usr/local/sbin/libreecho-vendor-import"
    if not specification_path.is_file() or specification_path.is_symlink():
        raise SystemExit("ERROR: local vendor-asset specification is missing")
    if not importer_path.is_file() or importer_path.is_symlink():
        raise SystemExit("ERROR: local vendor-asset importer is missing")
    importer_data = read(importer_path)
    require_hash(
        "local vendor-asset importer", importer_data, CONNECTIVITY_IMPORTER_SHA256
    )

    expected_lines = []
    requirement_records: dict[str, dict[str, object]] = {}
    for target_name, specification in CONNECTIVITY_ASSET_REQUIREMENTS.items():
        expected_hash = str(specification["sha256"])
        expected_size = int(specification["size"])
        source_name = str(specification["source"])
        expected_lines.append(
            f"{expected_hash}|{expected_size}|{source_name}|{target_name}\n"
        )
        requirement_records[target_name] = {
            "source": source_name,
            "sha256": expected_hash,
            "size": expected_size,
            "mode": "0600",
            "persistent_path": f"/data/libreecho/vendor/{CONNECTIVITY_BUNDLE_ID}/{target_name}",
            "runtime_path": f"/lib/firmware/{target_name}",
        }
    specification_data = read(specification_path)
    if specification_data != "".join(expected_lines).encode():
        raise SystemExit("ERROR: local vendor-asset specification changed")

    helper_records: dict[str, object] = {}
    for target_name, (argument_name, expected_size, expected_hash) in CONNECTIVITY_HELPERS.items():
        source = helpers[argument_name]
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: connectivity helper is not a regular file: {source}")
        data = read(source)
        if len(data) != expected_size:
            raise SystemExit(
                f"ERROR: connectivity helper {argument_name} size mismatch: "
                f"expected={expected_size} actual={len(data)}"
            )
        require_hash(f"connectivity helper {argument_name}", data, expected_hash)
        target = stage / target_name
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: connectivity helper collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755)
        helper_records[target_name] = {
            "sha256": expected_hash,
            "size": expected_size,
            "mode": "0755",
            "elf": require_elf_contract(target, 0x05000400, None, (), False),
        }

    runtime_symlinks = add_connectivity_runtime_symlinks(stage)
    manifest["connectivity"] = {
        "id": CONNECTIVITY_BUNDLE_ID,
        "enabled": True,
        "activation": "manual-gates-only",
        "autostart": False,
        "vendor_delivery": "owner-device-local-extraction",
        "source_partition": "system_a-read-only",
        "embedded_vendor_file_count": 0,
        "required_vendor_file_count": len(requirement_records),
        "required_vendor_bytes": sum(
            int(specification["size"])
            for specification in CONNECTIVITY_ASSET_REQUIREMENTS.values()
        ),
        "helper_count": len(helper_records),
        "payload_bytes": sum(int(record["size"]) for record in helper_records.values()),
        "files": {},
        "required_vendor_assets": requirement_records,
        "importer": {
            "path": "/usr/local/sbin/libreecho-vendor-import",
            "sha256": CONNECTIVITY_IMPORTER_SHA256,
            "size": len(importer_data),
            "mode": "0755",
        },
        "requirements_manifest": {
            "path": f"/etc/libreecho/vendor-assets/{CONNECTIVITY_BUNDLE_ID}.tsv",
            "sha256": sha256(specification_data),
            "size": len(specification_data),
            "mode": "0644",
        },
        "helpers": helper_records,
        "symlinks": runtime_symlinks,
    }


def add_overlay(stage: Path, overlay: Path, busybox: Path, loader: Path,
                expected_busybox_sha256: str, expected_loader_sha256: str,
                qemu_arm: str,
                manifest: dict[str, object]) -> None:
    directories = (
        "bin", "dev", "dev/pts", "dev/socket", "dev/usb-ffs", "dev/usb-ffs/adb",
        "etc", "etc/wifi", "lib", "lib/firmware", "proc", "sbin", "sys", "system", "system/bin", "tmp",
    )
    for directory in directories:
        target = stage / directory
        target.mkdir(parents=True, exist_ok=True)
        target.chmod(0o777 if directory == "tmp" else 0o755)

    overlay_files = {
        "default.prop": ("default.prop", 0o644),
        "profile": ("etc/profile", 0o644),
        "init.rc": ("init.rc", 0o644),
        "init.recovery.mt8163.rc": ("init.recovery.mt8163.rc", 0o644),
        "libreecho-init": ("libreecho-init", 0o755),
        "libreecho-recovery-ap-probe": (
            "usr/local/sbin/libreecho-recovery-ap-probe", 0o755,
        ),
        "libreecho-recovery-ap-ready": (
            "usr/local/sbin/libreecho-recovery-ap-ready", 0o755,
        ),
        "libreecho-recovery-net-up": (
            "usr/local/sbin/libreecho-recovery-net-up", 0o755,
        ),
        "libreecho-recovery-net-down": (
            "usr/local/sbin/libreecho-recovery-net-down", 0o755,
        ),
        "libreecho-mdnsd": ("etc/init.d/libreecho-mdnsd.init", 0o755),
        "libreecho-reconcile-features": (
            "usr/local/sbin/libreecho-reconcile-features", 0o755,
        ),
        "libreecho-data-cleanup": (
            "usr/local/sbin/libreecho-data-cleanup", 0o755,
        ),
        "libreecho-local": ("usr/local/sbin/libreecho-local", 0o755),
        "libreecho-vendor-import": (
            "usr/local/sbin/libreecho-vendor-import", 0o755,
        ),
        "vendor-assets/mt8163-v181-stock-v1.tsv": (
            "etc/libreecho/vendor-assets/mt8163-v181-stock-v1.tsv", 0o644,
        ),
        "vendor-assets/mt8163-v181-stock-v2.tsv": (
            "etc/libreecho/vendor-assets/mt8163-v181-stock-v2.tsv", 0o644,
        ),
        "vendor-assets/mt8163-v181-stock-v3.tsv": (
            "etc/libreecho/vendor-assets/mt8163-v181-stock-v3.tsv", 0o644,
        ),
        "libreecho-update": ("usr/local/sbin/libreecho-update", 0o755),
        "libreecho-update-fetch": ("usr/local/sbin/libreecho-update-fetch", 0o755),
        "libreecho-ping": ("usr/local/sbin/libreecho-ping", 0o755),
        "libreecho-feature-transaction": (
            "usr/local/sbin/libreecho-feature-transaction", 0o755,
        ),
        "libreecho-target-manifest": ("usr/local/sbin/libreecho-target-manifest", 0o755),
        "libreecho-generation": ("usr/local/sbin/libreecho-generation", 0o755),
        "libreecho-config-migrate": ("usr/local/sbin/libreecho-config-migrate", 0o755),
        "libreecho-generation-transaction": ("usr/local/sbin/libreecho-generation-transaction", 0o755),
        "ota-source.conf": ("etc/libreecho/ota-source.conf", 0o644),
        "libreecho-wifi": (RECOVERY_AP_WPA_SERVICE_PATH, 0o755),
        "udhcpc.script": ("etc/udhcpc.script", 0o755),
        "wpa_supplicant.conf.example": (
            "etc/wifi/wpa_supplicant.conf.example", 0o600,
        ),
        "regulatory.db": ("lib/firmware/regulatory.db", 0o644),
        "regulatory.db.p7s": ("lib/firmware/regulatory.db.p7s", 0o644),
    }
    overlay_manifest: dict[str, object] = {}
    for relative, (target_relative, mode) in overlay_files.items():
        data = read(overlay / relative)
        target = stage / target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        overlay_manifest[relative] = {"sha256": sha256(data), "size": len(data), "mode": f"{mode:04o}"}

    core_license_root = overlay / "usr/local/share/licenses/libreecho-core"
    core_license_files = sorted(path for path in core_license_root.rglob("*") if path.is_file())
    if not core_license_files:
        raise SystemExit("ERROR: LibreEcho core license bundle is empty")
    for source in core_license_files:
        if source.is_symlink():
            raise SystemExit(f"ERROR: core license input is a symlink: {source}")
        relative = source.relative_to(overlay).as_posix()
        data = read(source)
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o644)
        overlay_manifest[relative] = {
            "sha256": sha256(data), "size": len(data), "mode": "0644",
        }

    # The stock ramdisk's /init is an Android ELF that is incompatible with
    # this ARM32 recovery kernel.  PID 1 must be the audited LibreEcho shell
    # control script, installed at the real runtime path (not merely staged
    # as /libreecho-init).
    init_script = read(overlay / "libreecho-init")
    require_hash("LibreEcho recovery /init", init_script, RECOVERY_INIT_SHA256)
    init_target = stage / "init"
    init_target.write_bytes(init_script)
    init_target.chmod(0o755)
    overlay_manifest["init"] = {
        "sha256": RECOVERY_INIT_SHA256,
        "size": len(init_script),
        "mode": "0755",
        "source": "libreecho-init",
    }

    busybox_data = read(busybox)
    loader_data = read(loader)
    require_hash("ARM32 BusyBox", busybox_data, expected_busybox_sha256)
    require_hash("ARM32 musl loader", loader_data, expected_loader_sha256)
    (stage / "bin/busybox").write_bytes(busybox_data)
    (stage / "bin/busybox").chmod(0o755)
    (stage / "lib/ld-musl-armhf.so.1").write_bytes(loader_data)
    (stage / "lib/ld-musl-armhf.so.1").chmod(0o755)

    fixed_links = {
        "lib/libc.musl-armv7.so.1": "ld-musl-armhf.so.1",
        "sbin/sh": "../bin/busybox",
        "sbin/ueventd": "../init",
        "sbin/watchdogd": "../init",
        "system/bin/sh": "../../bin/busybox",
    }
    for relative, target in fixed_links.items():
        os.symlink(target, stage / relative)

    applet_output = subprocess.run(
        [qemu_arm, "-L", str(stage), str(stage / "bin/busybox"), "--list"],
        check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    applets = sorted(set(applet_output.splitlines()))
    if len(applets) < 250:
        raise SystemExit(f"ERROR: BusyBox applet inventory is unexpectedly short: {len(applets)}")
    for applet in applets:
        if not applet or "/" in applet or applet in {".", "..", "busybox"}:
            raise SystemExit(f"ERROR: unsafe BusyBox applet name {applet!r}")
        target = stage / "bin" / applet
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: BusyBox applet collides with {target}")
        os.symlink("busybox", target)

    manifest["overlay"] = overlay_manifest
    manifest["busybox"] = {"sha256": expected_busybox_sha256, "size": len(busybox_data)}
    manifest["musl_loader"] = {"sha256": expected_loader_sha256, "size": len(loader_data)}
    manifest["symlinks"] = fixed_links
    manifest["busybox_applets"] = {"count": len(applets), "names": applets}


def add_target_identity(stage: Path, manifest: dict[str, object],
                        target: str = "radar_puffin", digest: str | None = None) -> None:
    data = identity_bytes(target, digest)
    identity = stage / "etc/libreecho/target"
    identity.parent.mkdir(parents=True, exist_ok=True)
    identity.write_bytes(data)
    identity.chmod(0o644)
    # Per-target speaker policy from the Platform target table; the audio
    # engine follows it, so new hardware needs a table entry, not code.
    profile = stage / "etc/libreecho/audio-profile"
    profile_data = audio_profile_bytes(target)
    profile.write_bytes(profile_data)
    profile.chmod(0o644)
    manifest["audio_profile"] = {"sha256": sha256(profile_data), "size": len(profile_data)}
    manifest["board"] = target
    if digest is not None:
        manifest["target_descriptor_sha256"] = digest
    props = stage / "default.prop"
    if target != "radar_puffin" and props.is_file():
        data = props.read_bytes().replace(b"=radar_puffin\n", b"=" + target.encode("ascii") + b"\n")
        props.write_bytes(data)
        overlay = manifest.get("overlay")
        if isinstance(overlay, dict):
            overlay["default.prop"] = {"sha256": sha256(data), "size": len(data), "mode": "0644"}


def add_ota_tools(stage: Path, bootctl: Path, verifier: Path, public_key: Path,
                  image_profile: str, service_profile: str, feature_policy: str,
                  update_channel: str, manifest: dict[str, object],
                  target: str = "radar_puffin", descriptor_sha256: str | None = None) -> None:
    add_target_identity(stage, manifest, target, descriptor_sha256)
    sources = (
        ("bootctl", bootctl, "usr/local/sbin/libreecho-bootctl",
         "/lib/ld-musl-armhf.so.1", ("libc.musl-armv7.so.1",), True),
        ("verifier", verifier, "usr/local/libexec/libreecho-update-verify",
         None, (), False),
    )
    records: dict[str, object] = {}
    for name, source, relative, interpreter, needed, dynamic in sources:
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: OTA {name} is not a regular file: {source}")
        data = read(source)
        destination = stage / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        destination.chmod(0o755)
        records[name] = {
            "sha256": sha256(data),
            "size": len(data),
            "path": "/" + relative,
            "elf": require_elf_contract(
                destination, 0x05000400, interpreter, needed, dynamic,
            ),
        }

    key_data = read(public_key)
    if not re.fullmatch(rb"[0-9a-f]{64}\n", key_data):
        raise SystemExit("ERROR: OTA Ed25519 public key must be 32-byte lowercase hex")
    key_target = stage / "etc/libreecho/ota-public-key.hex"
    key_target.parent.mkdir(parents=True, exist_ok=True)
    key_target.write_bytes(key_data)
    key_target.chmod(0o644)

    profile_target = stage / "etc/libreecho/image-profile"
    profile_target.write_text(image_profile + "\n")
    profile_target.chmod(0o644)
    service_profile_target = stage / "etc/libreecho/service-profile"
    service_profile_target.write_text(service_profile + "\n")
    service_profile_target.chmod(0o644)
    feature_policy_target = stage / "etc/libreecho/feature-policy"
    feature_policy_target.write_text(feature_policy + "\n")
    feature_policy_target.chmod(0o644)
    update_channel_target = stage / "etc/libreecho/update-channel"
    update_channel_target.write_text(update_channel + "\n")
    update_channel_target.chmod(0o644)
    first_install_target = stage / "etc/libreecho/first-install-confirm"
    first_install_target.write_text(
        f"schema=1\nmode=first-install\nboard={target}\n"
    )
    first_install_target.chmod(0o644)
    ota_source = stage / "etc/libreecho/ota-source.conf"
    if ota_source.is_file() and not ota_source.is_symlink():
        source_text = ota_source.read_text()
        source_text = re.sub(
            r"^channel=.*$", f"channel={update_channel}", source_text,
            count=1, flags=re.MULTILINE,
        )
        source_text = re.sub(
            r"libreecho-radar-puffin-(?:dev|stable)\.ota\.tar",
            f"libreecho-radar-puffin-{update_channel}.ota.tar", source_text,
        )
        ota_source.write_text(source_text)
        overlay_manifest = manifest.get("overlay")
        if not isinstance(overlay_manifest, dict):
            raise SystemExit("ERROR: OTA source rewrite requires overlay manifest")
        source_data = source_text.encode()
        overlay_manifest["ota-source.conf"] = {
            "sha256": sha256(source_data), "size": len(source_data), "mode": "0644",
        }
    manifest["image_profile"] = image_profile
    manifest["service_profile"] = service_profile
    manifest["feature_policy"] = feature_policy
    manifest["update_channel"] = update_channel
    manifest["ota"] = {
        "enabled": True,
        "format": "libreecho-ota-v1",
        "board": target,
        "payload_slots": {"a": "mmcblk0p10", "b": "mmcblk0p11"},
        "wrapper_partitions": ["mmcblk0p17", "mmcblk0p18"],
        "bcb": {"partition": "mmcblk0p8", "offset": 0x360, "record_size": 7},
        "persistent_configuration": "/data/libreecho/config",
        "public_key_sha256": sha256(key_data),
        "tools": records,
    }


def add_audio_probe(stage: Path, audio_probe: Path,
                    manifest: dict[str, object]) -> None:
    """Install the dependency-free ARM32 ALSA capability probe."""
    if audio_probe.is_symlink() or not audio_probe.is_file():
        raise SystemExit(f"ERROR: audio probe is not a regular file: {audio_probe}")
    data = read(audio_probe)
    target = stage / "sbin/audio_probe"
    if target.exists() or target.is_symlink():
        raise SystemExit(f"ERROR: audio probe collides with {target}")
    target.write_bytes(data)
    target.chmod(0o755)
    manifest["audio"] = {
        "enabled": True,
        "activation": "manual-only",
        "probe": {
            "path": str(audio_probe.resolve()),
            "sha256": sha256(data),
            "size": len(data),
            "mode": "0755",
            "elf": require_elf_contract(target, 0x05000400, None, (), False),
        },
    }


def add_audio_tools(stage: Path, tinyplay: Path, tinycap: Path, tinymix: Path,
                    manifest: dict[str, object]) -> None:
    """Install the patched static TinyALSA playback/capture/mixer utilities."""
    audio = manifest.get("audio")
    if not isinstance(audio, dict) or not audio.get("enabled"):
        raise SystemExit("ERROR: audio tools require the audio probe")

    tools: dict[str, object] = {}
    for name, source, target_name in (
        ("tinyplay", tinyplay, "sbin/tinyplay"),
        ("tinycap", tinycap, "sbin/tinycap"),
        ("tinymix", tinymix, "sbin/tinymix"),
    ):
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: {name} is not a regular file: {source}")
        data = read(source)
        target = stage / target_name
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: audio tool collides with {target}")
        target.write_bytes(data)
        target.chmod(0o755)
        tools[name] = {
            "path": str(source.resolve()),
            "sha256": sha256(data),
            "size": len(data),
            "mode": "0755",
            "elf": require_elf_contract(target, 0x05000400, None, (), False),
        }
    audio["tools"] = tools


def add_network_tools(stage: Path, iwconfig: Path, iwconfig_metadata_path: Path,
                      manifest: dict[str, object]) -> None:
    """Install the manual network inspection tools.

    ifconfig is provided by the already-pinned BusyBox applet set.  Expose a
    conventional /sbin path for it and pair it with a separately pinned,
    static wireless-tools iwconfig binary.
    """
    ifconfig = stage / "bin/ifconfig"
    if not ifconfig.is_symlink() or os.readlink(ifconfig) != "busybox":
        raise SystemExit("ERROR: BusyBox ifconfig applet is missing or changed")
    ifconfig_target = stage / "sbin/ifconfig"
    if ifconfig_target.exists() or ifconfig_target.is_symlink():
        raise SystemExit(f"ERROR: network tool collides with {ifconfig_target}")
    os.symlink("../bin/ifconfig", ifconfig_target)

    if iwconfig.is_symlink() or not iwconfig.is_file():
        raise SystemExit(f"ERROR: iwconfig is not a regular file: {iwconfig}")
    if iwconfig_metadata_path.is_symlink() or not iwconfig_metadata_path.is_file():
        raise SystemExit(f"ERROR: wireless-tools source metadata is not a regular file: {iwconfig_metadata_path}")
    iwconfig_data = read(iwconfig)
    try:
        iwconfig_metadata = json.loads(iwconfig_metadata_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ERROR: invalid wireless-tools source metadata: {exc}") from exc
    required_metadata = {
        "binary_sha256", "binary_size", "build_epoch", "compiler",
        "kernel_uapi_sha256", "license", "license_file", "license_sha256",
        "source_sha256", "source_url", "static", "version",
    }
    if not isinstance(iwconfig_metadata, dict) or set(iwconfig_metadata) != required_metadata:
        raise SystemExit("ERROR: wireless-tools source metadata schema mismatch")
    if (iwconfig_metadata["binary_sha256"] != sha256(iwconfig_data) or
            iwconfig_metadata["binary_size"] != len(iwconfig_data)):
        raise SystemExit("ERROR: wireless-tools source metadata binary identity mismatch")
    if iwconfig_metadata["license_file"] != "wireless-tools-COPYING":
        raise SystemExit("ERROR: wireless-tools license file identity is invalid")
    license_data = read(iwconfig_metadata_path.parent / "wireless-tools-COPYING")
    if (iwconfig_metadata["license_sha256"] != sha256(license_data) or
            iwconfig_metadata["source_sha256"] != WIRELESS_TOOLS_SOURCE_SHA256 or
            iwconfig_metadata["source_url"] != WIRELESS_TOOLS_SOURCE_URL or
            iwconfig_metadata["license"] != "GPL-2.0-only AND LGPL-2.1-or-later" or
            iwconfig_metadata["version"] != WIRELESS_TOOLS_VERSION or
            iwconfig_metadata["static"] is not True or
            not isinstance(iwconfig_metadata["kernel_uapi_sha256"], str) or
            not re.fullmatch(r"[0-9a-f]{64}", iwconfig_metadata["kernel_uapi_sha256"])):
        raise SystemExit("ERROR: wireless-tools source metadata provenance is invalid")
    license_target = stage / "usr/local/share/licenses/libreecho-core/wireless-tools-COPYING"
    if license_target.exists() or license_target.is_symlink():
        raise SystemExit(f"ERROR: wireless-tools license collides with {license_target}")
    license_target.write_bytes(license_data)
    license_target.chmod(0o644)
    iwconfig_target = stage / "sbin/iwconfig"
    if iwconfig_target.exists() or iwconfig_target.is_symlink():
        raise SystemExit(f"ERROR: network tool collides with {iwconfig_target}")
    iwconfig_target.write_bytes(iwconfig_data)
    iwconfig_target.chmod(0o755)
    iwconfig_elf = require_elf_contract(iwconfig_target, 0x05000400, None, (), False)

    manifest["network_tools"] = {
        "enabled": True,
        "activation": "manual-only",
        "autostart": False,
        "tools": {
            "ifconfig": {
                "path": "/sbin/ifconfig",
                "provider": "busybox",
                "target": "../bin/ifconfig",
                "mode": "0777",
            },
            "iwconfig": {
                "path": str(iwconfig.resolve()),
                "sha256": sha256(iwconfig_data),
                "size": len(iwconfig_data),
                "mode": "0755",
                "elf": iwconfig_elf,
                "source": iwconfig_metadata,
            },
        },
    }


def validate_ui_startup_contract(bundle: Path) -> None:
    """Reject UI bundles that cannot drive the packaged startup hand-off."""
    contracts = (
        (
            "etc/init.d/libreecho-ledd.init",
            (
                "--startup-animation",
                "--startup-ready $STARTUP_READY",
                'start-stop-daemon -S -b -m -p "$PIDFILE" -x "$DAEMON" -- $ARGS',
                "start) start_service",
            ),
        ),
        (
            "etc/init.d/libreecho-buttond.init",
            (
                "DAEMON=${DAEMON:-/usr/local/sbin/libreecho-buttond}",
                'start-stop-daemon -S -b -m -p "$PIDFILE" -x "$DAEMON" -- $ARGS',
                "start) start_service",
            ),
        ),
        (
            "etc/init.d/libreecho-web.init",
            (
                "STARTUP_READY_TIMEOUT_TICKS=${STARTUP_READY_TIMEOUT_TICKS:-600}",
                "STARTUP_READY_SLOW_DELAY=${STARTUP_READY_SLOW_DELAY:-1}",
                "BT_READY_PATH=${BT_READY_PATH:-/run/libreecho/bluetooth-ready}",
                "ESPHOMED_PIDFILE=${LIBREECHO_ESPHOMED_PIDFILE:-/var/run/libreecho-esphomed.pid}",
                "ESPHOME_STATUS_FILE=${LIBREECHO_ESPHOME_STATUS_FILE:-/run/libreecho/esphome-status.json}",
                "ESPHOMED_DAEMON=${LIBREECHO_ESPHOMED_DAEMON:-/usr/local/sbin/libreecho-esphomed}",
                "ESPHOME_PORT=${LIBREECHO_ESPHOME_PORT:-6053}",
                "integration_state()",
                "default=$2",
                "''|*[!0-9]*) printf '%s\\n' \"$default\" ;;",
                "bluetooth_integration_state()",
                "bluetooth_ready()",
                "feature_policy()",
                "service_alive()",
                "startup_services_ready()",
                "esphome_service_ready()",
                "for socket in network audio mic led; do",
                "case \"$(integration_state 16 enabled)\" in",
                "service_alive airplayd || return 1",
                "if [ \"$(feature_policy)\" = community-noncommercial ]; then",
                "service_alive waked || return 1",
                "case \"$(bluetooth_integration_state)\" in",
                "disabled) ;;",
                "enabled)",
                'bluetooth_ready || return 1',
                "for service in sttd ttsd agentd; do",
                "for socket in stt tts agent; do",
                "if [ \"$(integration_state 1 disabled)\" = enabled ]; then",
                '"$ESPHOMED_DAEMON" --health-check "$ESPHOMED_PIDFILE" "$ESPHOME_STATUS_FILE"',
                "mark_startup_ready()",
                "count=0",
                "while :; do",
                "if startup_services_ready; then",
                'tmp="$STARTUP_READY.tmp"',
                "printf 'schema=1\\n' >\"$tmp\"",
                'mv -f "$tmp" "$STARTUP_READY"',
                'if [ "$count" -lt "$STARTUP_READY_TIMEOUT_TICKS" ]; then',
                "count=$((count + 1))",
                "sleep 0.1",
                'sleep "$STARTUP_READY_SLOW_DELAY"',
                "mark_startup_ready >/dev/null 2>&1 &",
            ),
        ),
        (
            "etc/init.d/libreecho-agentd.init",
            (
                "AGENT_DEPENDENCY_TIMEOUT_SECONDS=${AGENT_DEPENDENCY_TIMEOUT_SECONDS:-90}",
                "AGENT_DEPENDENCY_POLL_SECONDS=${AGENT_DEPENDENCY_POLL_SECONDS:-1}",
                "RUNTIME_ROOT=",
                "mount_runtime()",
                "unmount_runtime()",
                "mount_runtime || return 1",
                "dependency_sockets_ready()",
                "missing_dependency_sockets()",
                "wait_for_dependency_sockets()",
                "remaining=$((AGENT_DEPENDENCY_TIMEOUT_SECONDS - elapsed))",
                "poll_seconds=$AGENT_DEPENDENCY_POLL_SECONDS",
                'sleep "$poll_seconds"',
                "wait_for_dependency_sockets || {",
            ),
        ),
    )
    payload_contracts = {
        "etc/init.d/libreecho-airplayd.init": (
            "RUNTIME_ROOT=",
            "mount_runtime()",
            "unmount_runtime()",
            "mount_runtime || return 1",
            "start) start_service",
            # AirPlay is enabled by default; the persisted integration bit is
            # the explicit, user-controlled disable (not a boot-time default).
            "airplay_enabled_at_boot=1",
            "integrations & 16",
            "persistent AirPlay disable",
        ),
        "etc/init.d/libreecho-sttd.init": (
            "RUNTIME_ROOT=",
            "mount_runtime()",
            "unmount_runtime()",
            "mount_runtime || return 1",
            "start) start_service",
        ),
        "etc/init.d/libreecho-ttsd.init": (
            "RUNTIME_ROOT=",
            "mount_runtime()",
            "unmount_runtime()",
            "mount_runtime || return 1",
            "start) start_service",
        ),
        "etc/init.d/libreecho-waked.init": (
            "RUNTIME_ROOT=",
            "mount_runtime()",
            "unmount_runtime()",
            "mount_runtime || return 1",
            "start) start_service",
        ),
    }
    contracts += tuple(payload_contracts.items())
    contract_paths = {}
    for relative, required in contracts:
        source = pinned_source(bundle, relative, f"UI startup contract {relative}")
        try:
            text = read(source).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SystemExit(
                f"ERROR: UI startup contract is not UTF-8: {relative}"
            ) from exc
        syntax = subprocess.run(
            ["sh", "-n", str(source)], capture_output=True, text=True,
        )
        if syntax.returncode != 0:
            raise SystemExit(
                f"ERROR: UI startup contract has invalid shell syntax: {relative}"
            )
        contract_paths[relative] = text
        for marker in required:
            if marker not in text:
                raise SystemExit(
                    f"ERROR: UI startup contract missing {marker!r} in {relative}"
                )
        if relative.endswith("libreecho-web.init"):
            if (
                "for socket in network audio mic led airplay; do" in text
                or "for socket in network audio mic led bluetooth airplay; do" in text
            ):
                raise SystemExit(
                    "ERROR: UI startup optional-integration readiness must be conditional"
                )
            readiness_start = text.index("mark_startup_ready()")
            startup_start = text.index("startup_services_ready()")
            startup_body = text[startup_start:readiness_start]
            for marker in (
                'case "$(bluetooth_integration_state)" in',
                "disabled) ;;",
                "enabled)",
                'bluetooth_ready || return 1',
            ):
                if marker not in startup_body:
                    raise SystemExit(
                        f"ERROR: UI startup Bluetooth contract missing {marker!r}"
                    )
            ordered_startup = (
                'case "$(integration_state 16 enabled)" in',
                "service_alive airplayd || return 1",
                'if [ "$(feature_policy)" = community-noncommercial ]; then',
                "service_alive waked || return 1",
                'case "$(bluetooth_integration_state)" in',
                'if [ "$(integration_state 1 disabled)" = enabled ]; then',
                "esphome_service_ready",
                "for service in sttd ttsd agentd; do",
            )
            startup_positions = [startup_body.index(marker) for marker in ordered_startup]
            if startup_positions != sorted(startup_positions):
                raise SystemExit(
                    "ERROR: UI startup optional-integration ordering is invalid"
                )
            dispatch_start = text.index('case "${1:-}" in')
            readiness_body = text[readiness_start:dispatch_start]
            ordered = (
                "mark_startup_ready()",
                "count=0",
                "while :; do",
                "if startup_services_ready; then",
                'tmp="$STARTUP_READY.tmp"',
                "printf 'schema=1\\n' >\"$tmp\"",
                'mv -f "$tmp" "$STARTUP_READY"',
                'if [ "$count" -lt "$STARTUP_READY_TIMEOUT_TICKS" ]; then',
                "count=$((count + 1))",
                "sleep 0.1",
                'sleep "$STARTUP_READY_SLOW_DELAY"',
            )
            positions = [readiness_body.index(marker) for marker in ordered]
            if positions != sorted(positions):
                raise SystemExit(
                    "ERROR: UI startup readiness polling/write ordering is invalid"
                )
            start_case = re.search(
                r"(?ms)^\s*start\)\s*(.*?)\s*;;", text[dispatch_start:]
            )
            if not start_case:
                raise SystemExit("ERROR: UI startup start case is not executable")
            start_body = start_case.group(1)
            if "start_service" not in start_body or "mark_startup_ready" not in start_body:
                raise SystemExit("ERROR: UI startup start case does not run readiness")
            if "&" not in start_body:
                raise SystemExit("ERROR: UI startup readiness polling must run in background")
        if relative.endswith("libreecho-agentd.init"):
            start_service_start = text.index("start_service()")
            dispatch_start = text.index('case "${1:-}" in')
            start_body = text[start_service_start:dispatch_start]
            if "mount_runtime || return 1" not in start_body:
                raise SystemExit(
                    "ERROR: assistant start case does not fail closed before mounting"
                )
            if "wait_for_dependency_sockets || {" not in start_body:
                raise SystemExit(
                    "ERROR: agentd start case does not wait for dependencies"
                )
        if relative in payload_contracts or relative.endswith("libreecho-agentd.init"):
            # OTA v3: Platform mounts the authenticated generation; a feature
            # service only verifies that read-only squashfs mount and must never
            # mount bytes itself or name the legacy feature tree.
            mount_body = re.search(r"(?ms)^mount_runtime\(\) \{\n(.*?)^\}", text)
            if not mount_body:
                raise SystemExit(f"ERROR: feature service has no mount_runtime: {relative}")
            if ("mount -t" in mount_body.group(1) or "$PAYLOAD" in text
                    or "/data/libreecho/features" in text):
                raise SystemExit(
                    f"ERROR: feature service mounts legacy payload bytes: {relative}")
            if "/proc/self/mountinfo" not in mount_body.group(1):
                raise SystemExit(
                    f"ERROR: feature service does not verify the generation mount: {relative}")
        if relative in payload_contracts:
            start_service_start = text.index("start_service()")
            dispatch_start = text.index('case "${1:-}" in')
            start_body = text[start_service_start:dispatch_start]
            if "mount_runtime || return 1" not in start_body:
                raise SystemExit(
                    f"ERROR: payload service does not fail closed before starting: {relative}"
                )

    led_text = contract_paths["etc/init.d/libreecho-ledd.init"]
    web_text = contract_paths["etc/init.d/libreecho-web.init"]
    path_pattern = re.compile(r"STARTUP_READY=\$\{STARTUP_READY:-([^}]+)\}")
    led_path = path_pattern.search(led_text)
    web_path = path_pattern.search(web_text)
    canonical_path = "/run/libreecho/startup-ready"
    if not led_path or not web_path or led_path.group(1) != web_path.group(1):
        raise SystemExit("ERROR: UI startup scripts use different readiness paths")
    if led_path.group(1) != canonical_path:
        raise SystemExit(
            f"ERROR: UI startup scripts must use canonical readiness path {canonical_path}"
        )


def add_ui_bundle(stage: Path, bundle: Path, source: Path,
                  expected_commit: str, expected_diff_sha256: str,
                  manifest: dict[str, object]) -> None:
    """Install the separately-built UI as a manual image entry point."""
    if bundle.is_symlink() or not bundle.is_dir():
        raise SystemExit(f"ERROR: UI bundle is not a directory: {bundle}")
    if source.is_symlink() or not source.is_dir():
        raise SystemExit(f"ERROR: UI source is not a directory: {source}")

    manifest_source = pinned_source(
        bundle, "share/libreecho/ui-manifest.txt", "UI file manifest",
    )
    manifest_data = read(manifest_source)
    try:
        manifest_lines = manifest_data.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise SystemExit("ERROR: UI file manifest is not ASCII") from exc
    if f"source_commit={expected_commit}" not in manifest_lines:
        raise SystemExit("ERROR: UI source commit does not match the requested pin")
    if f"source_diff_sha256={expected_diff_sha256}" not in manifest_lines:
        raise SystemExit("ERROR: UI source diff identity does not match the requested pin")

    # A matching source pin is not enough: the UI compiles per-target adapters,
    # so a bundle for another board would ship the wrong ones.
    image_target = manifest.get("board")
    if not isinstance(image_target, str) or not image_target:
        raise SystemExit("ERROR: UI bundle target is unknown: image board is unset")
    target_lines = [line for line in manifest_lines if line.startswith("target=")]
    # Only the Lidar UI is built from per-target sources, so only its bundle
    # binds a target. Radar and biscuit bundles carry no target line and are
    # byte-identical to the release/0.15.0 bundle.
    if image_target == "lidar":
        if not target_lines:
            raise SystemExit("ERROR: UI file manifest does not record its target")
        if len(target_lines) != 1 or not re.fullmatch(r"target=[A-Za-z0-9_.-]+", target_lines[0]):
            raise SystemExit(f"ERROR: malformed UI file manifest target: {target_lines!r}")
        bundle_target = target_lines[0][len("target="):]
        if bundle_target != image_target:
            raise SystemExit(
                f"ERROR: UI bundle target {bundle_target!r} does not match image target "
                f"{image_target!r}"
            )
    elif target_lines:
        raise SystemExit("ERROR: UI bundle records a target; only the Lidar image binds one")

    bundled_files: dict[str, str] = {}
    for line in manifest_lines:
        if not line.startswith("file="):
            continue
        fields = line.split()
        if len(fields) != 2 or not fields[0].startswith("file=") or not fields[1].startswith("sha256="):
            raise SystemExit(f"ERROR: malformed UI file manifest line: {line!r}")
        relative = fields[0][len("file="):]
        digest = fields[1][len("sha256="):]
        if not relative or relative in bundled_files or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise SystemExit(f"ERROR: invalid UI file manifest entry: {line!r}")
        source_file = pinned_source(bundle, relative, f"UI bundle file {relative}")
        actual = sha256(read(source_file))
        if actual != digest:
            raise SystemExit(f"ERROR: UI bundle file hash mismatch: {relative}")
        bundled_files[relative] = digest

    actual_bundle_files = sorted(
        path.relative_to(bundle).as_posix()
        for path in bundle.rglob("*")
        if path.is_file() and path != manifest_source
    )
    if actual_bundle_files != sorted(bundled_files):
        raise SystemExit("ERROR: UI file manifest does not cover the complete bundle")
    allowed_binaries = {
        "libreecho-web", "libreecho-logd", "libreecho-networkd",
        "libreecho-timed", "libreecho-timerd", "libreecho-watchdogd",
        "libreecho-audiod", "libreecho-micd", "libreecho-ledd", "libreecho-buttond",
        "libreecho-radiod", "libreecho-btd", "libreecho-airplayd",
        "libreecho-esphomed", "libreecho-mdnsd", "libreecho-lived",
        "libreecho-sttd-wyoming", "libreecho-ttsd-wyoming",
    }
    allowed_inits = (allowed_binaries - {"libreecho-mdnsd", "libreecho-sttd-wyoming",
                                       "libreecho-ttsd-wyoming"}) | {
        "libreecho-sttd", "libreecho-ttsd", "libreecho-agentd", "libreecho-waked",
    }
    allowed_fixed = {f"sbin/{name}" for name in allowed_binaries} | {
        f"etc/init.d/{name}.init" for name in allowed_inits
    } | {
        "etc/libreecho/web-config.json", "etc/libreecho/airplay2.conf",
        "etc/libreecho/ntp.conf", "etc/libreecho/users",
        "etc/libreecho/avahi-services/esphome.service",
        "share/libreecho/sounds/action-1.raw", "share/libreecho/sounds/action-2.raw",
        "share/libreecho/sounds/action-3.raw",
    }
    for relative in bundled_files:
        if relative not in allowed_fixed and not relative.startswith("share/libreecho/web/"):
            raise SystemExit(f"ERROR: UI bundle has unexpected/forbidden file: {relative}")
    validate_ui_startup_contract(bundle)

    files: dict[str, object] = {}

    def copy_file(relative: str, target_name: str, mode: int,
                  elf: bool = False) -> None:
        source_file = pinned_source(bundle, relative, f"UI file {relative}")
        target = stage / target_name
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: UI file collides with {target}")
        data = read(source_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        record: dict[str, object] = {
            "source": relative,
            "sha256": sha256(data),
            "size": len(data),
            "mode": f"{mode:04o}",
        }
        if elf:
            if target.name in {
                    "libreecho-sttd-wyoming", "libreecho-ttsd-wyoming"}:
                record["elf"] = require_elf_contract(
                    target, 0x05000400, "/lib/ld-musl-armhf.so.1",
                    ("libc.musl-armv7.so.1",), True,
                )
            else:
                record["elf"] = require_elf_contract(
                    target, 0x05000400, None, (), False,
                )
        files[target_name] = record

    for binary in (
        "libreecho-web", "libreecho-logd", "libreecho-networkd",
        "libreecho-timed", "libreecho-timerd", "libreecho-watchdogd",
        "libreecho-audiod", "libreecho-micd",
        "libreecho-ledd", "libreecho-buttond", "libreecho-radiod", "libreecho-btd",
        "libreecho-airplayd", "libreecho-esphomed", "libreecho-lived",
        "libreecho-sttd-wyoming", "libreecho-ttsd-wyoming",
        # The shared discovery supervisor: the 0.14 mDNS re-arch moved
        # responder ownership here, and without the binary the init falls back
        # to a bare Avahi that publishes nothing the image's own contract
        # promises (no AirPlay service definition, no name from the device
        # configuration). Its init script has always been staged - the binary
        # was simply never added.
        "libreecho-mdnsd",
    ):
        copy_file(f"sbin/{binary}", f"usr/local/sbin/{binary}", 0o755, True)
    for script in (
        "libreecho-web.init", "libreecho-logd.init", "libreecho-networkd.init",
        "libreecho-timed.init", "libreecho-timerd.init", "libreecho-watchdogd.init", "libreecho-audiod.init",
        "libreecho-micd.init", "libreecho-ledd.init", "libreecho-buttond.init",
        "libreecho-radiod.init", "libreecho-btd.init",
        "libreecho-airplayd.init", "libreecho-ttsd.init", "libreecho-waked.init",
        "libreecho-sttd.init", "libreecho-agentd.init", "libreecho-esphomed.init", "libreecho-lived.init",
    ):
        copy_file(f"etc/init.d/{script}", f"etc/init.d/{script}", 0o755)
    copy_file("etc/libreecho/web-config.json", "etc/libreecho/web-config.json", 0o600)
    copy_file("etc/libreecho/airplay2.conf", "etc/libreecho/airplay2.conf", 0o644)
    copy_file("etc/libreecho/ntp.conf", "etc/libreecho/ntp.conf", 0o644)
    copy_file(
        "etc/libreecho/avahi-services/esphome.service",
        "etc/libreecho/avahi-services/esphome.service", 0o644,
    )
    if "etc/libreecho/users" in bundled_files:
        users_file = pinned_source(bundle, "etc/libreecho/users", "UI users file")
        if users_file.stat().st_mode & 0o077 or not read(users_file).strip():
            raise SystemExit("ERROR: UI users file must be private and non-empty")
        copy_file("etc/libreecho/users", "etc/libreecho/users", 0o600)
    for relative in sorted(bundled_files):
        if not relative.startswith("share/libreecho/web/") and not relative.startswith(
                "share/libreecho/sounds/"):
            continue
        target_name = "usr/local/" + relative
        copy_file(relative, target_name, 0o644)
    copy_file(
        "share/libreecho/ui-manifest.txt",
        "usr/local/share/libreecho/ui-manifest.txt", 0o644,
    )

    manifest["ui"] = {
        "enabled": True,
        "activation": "automatic-after-loopback",
        "autostart": True,
        "hardware_ownership": "existing-control-plane",
        "source": str(source.resolve()),
        **({"target": image_target} if image_target == "lidar" else {}),
        "commit": expected_commit,
        "diff_sha256": expected_diff_sha256,
        "manifest_sha256": sha256(manifest_data),
        "files": files,
    }


def stage_mdns_runtime_dirs(stage: Path, contract: dict[str, object]) -> None:
    """Create the mDNS runtime directories the contract names.

    A directory carries no inventory record, so a staging step that walks the
    runtime manifest's files silently drops every empty directory. The contract
    publishes one - ``etc/avahi/services``, where the shared responder looks for
    a service definition to announce - so it has to be created explicitly or the
    shipped runtime does not match the contract it is verified against.

    Only directories inside the image runtime root are staged; the control
    socket and pidfile live outside it and are created at runtime.
    """
    runtime_dirs = contract["runtime_dirs"]
    if not isinstance(runtime_dirs, dict) or not runtime_dirs.get("state_root"):
        raise SystemExit("ERROR: mDNS runtime directory contract is malformed")
    state_root = str(runtime_dirs["state_root"]).rstrip("/")
    resolved_stage = stage.resolve()
    for name in sorted(set(str(value).rstrip("/") for value in runtime_dirs.values())):
        if not name.startswith(state_root + "/"):
            continue
        directory = stage
        for part in (component for component in name.split("/") if component):
            directory = directory / part
            # Every component, not just the leaf: an intermediate symlink would
            # carry the remainder of the path outside the stage.
            if directory.is_symlink():
                raise SystemExit(f"ERROR: mDNS runtime directory path is a symlink: {directory}")
        if directory.exists() and not directory.is_dir():
            raise SystemExit(f"ERROR: mDNS runtime directory collides with {name}")
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.resolve().is_relative_to(resolved_stage):
            raise SystemExit(f"ERROR: mDNS runtime directory escapes the stage: {name}")
        directory.chmod(0o755)


def add_mdns_runtime(stage: Path, runtime: Path, manifest: dict[str, object]) -> None:
    """Install the boot-contained shared Avahi/D-Bus discovery runtime.

    This runtime is deliberately independent of feature policy and of the
    AirPlay payload: a production image with no AirPlay squashfs still carries
    it, and the shared responder never executes the Avahi/D-Bus bytes retained
    inside legacy AirPlay payloads.
    """
    contract = MDNS_CONTRACT
    if runtime.is_symlink() or not runtime.is_dir():
        raise SystemExit(f"ERROR: mDNS runtime is not a directory: {runtime}")
    runtime_manifest = runtime / "manifest.json"
    if runtime_manifest.is_symlink() or not runtime_manifest.is_file():
        raise SystemExit("ERROR: mDNS runtime manifest is missing")
    try:
        document = json.loads(runtime_manifest.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit("ERROR: mDNS runtime manifest is invalid") from exc
    if document.get("schema") != MDNS_RUNTIME_SCHEMA:
        raise SystemExit("ERROR: mDNS runtime manifest contract changed")
    files = document.get("files")
    if not isinstance(files, dict) or not files:
        raise SystemExit("ERROR: mDNS runtime manifest carries no inventory")
    root = runtime / "root"
    if root.is_symlink() or not root.is_dir():
        raise SystemExit("ERROR: mDNS runtime root is not a directory")

    required = {contract["loader"]}
    for category in ("executables", "libraries", "config", "accounts", "licenses"):
        required |= set(contract[category])
    missing = sorted(required - set(files))
    if missing:
        # Fail closed on a missing loader, library, executable, config or
        # license record rather than shipping an unusable responder.
        raise SystemExit(f"ERROR: mDNS runtime contract is missing {missing[0]}")
    packages_path = runtime / "packages.json"
    if packages_path.is_symlink() or not packages_path.is_file():
        raise SystemExit("ERROR: mDNS runtime package lock is missing")
    try:
        packages = json.loads(packages_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit("ERROR: mDNS runtime package lock is invalid") from exc
    if (packages.get("schema") != "libreecho-mdns-packages/v1" or
            not set(contract["packages"]).issubset(
                {record.get("package") for record in packages.get("packages", [])
                 if isinstance(record, dict)})):
        raise SystemExit("ERROR: mDNS runtime package lock lost a required package")

    prefix = contract["image_runtime_root"]
    runtime_records: dict[str, object] = {}
    for relative in sorted(files):
        source = pinned_source(root, relative, f"mDNS runtime {relative}")
        data = read(source)
        record = files[relative]
        if (not isinstance(record, dict) or record.get("sha256") != sha256(data) or
                record.get("size") != len(data) or record.get("mode") not in (0o644, 0o755)):
            raise SystemExit(
                f"ERROR: mDNS runtime record mismatch: {relative} "
                f"manifest_sha256={record.get('sha256')!r} actual_sha256={sha256(data)!r} "
                f"manifest_size={record.get('size')!r} actual_size={len(data)} "
                f"manifest_mode={record.get('mode')!r} actual_mode={source.stat().st_mode & 0o777!r}"
            )
        target = stage / prefix / relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: mDNS runtime collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(int(record["mode"]))
        entry: dict[str, object] = {
            "sha256": sha256(data), "size": len(data), "mode": f"{int(record['mode']):04o}",
        }
        if elf_identity(target) is not None:
            info = readelf_contract(target)
            if info[0] != 0x05000400:
                raise SystemExit(f"ERROR: mDNS runtime is not ARMHF: {relative}")
            if relative == contract["loader"]:
                if info[1] is not None:
                    raise SystemExit(f"ERROR: mDNS runtime loader has an interpreter: {relative}")
            elif relative in set(contract["executables"]):
                if info[1] != contract["abi"]["interpreter"] or not info[3]:
                    raise SystemExit(f"ERROR: mDNS runtime ELF contract changed: {relative}")
            entry["elf"] = {
                "flags": f"0x{info[0]:08x}",
                "interpreter": info[1],
                "needed": list(info[2]),
                "dynamic": info[3],
            }
        runtime_records[relative] = entry

    # The contract names runtime *directories* as well as files, and a directory
    # carries no inventory record, so staging only the manifest's files silently
    # drops them: the shipped runtime then does not match the contract it is
    # verified against. That is how usr/local/lib/libreecho-mdns/root/etc/avahi/
    # services went missing, which is where the shared responder expects a
    # service definition to be published - so AirPlay discovery had nowhere to
    # put one and a unit advertised no AirPlay service at all.
    stage_mdns_runtime_dirs(stage, contract)

    marker = stage / contract["image_marker"]
    if marker.exists() or marker.is_symlink():
        raise SystemExit(f"ERROR: mDNS runtime marker collides with {marker}")
    marker.parent.mkdir(parents=True, exist_ok=True)
    runtime_manifest_sha = sha256(read(runtime_manifest))
    marker_document = {
        "schema": "libreecho-mdns-runtime-marker/v1",
        "component": "libreecho-mdns",
        "contract": contract["schema"],
        "runtime_root": "/" + prefix,
        "init": "/" + contract["init_wrapper"],
        "abi": contract["abi"],
        "runtime_dirs": contract["runtime_dirs"],
        "manifest_sha256": runtime_manifest_sha,
        "packages_sha256": document.get("packages_sha256"),
        "files": len(runtime_records),
        "readiness": "presence-is-not-readiness",
        "source_offer_verified": document.get("source_offer_verified") is True,
    }
    marker_data = (json.dumps(marker_document, indent=2, sort_keys=True) + "\n").encode()
    marker.write_bytes(marker_data)
    marker.chmod(0o644)

    manifest["mdns"] = {
        "enabled": True,
        "component": "libreecho-mdns",
        "activation": "automatic-after-writable-runtime",
        "autostart": True,
        "ownership": "platform-boot-contained",
        "discovery": "shared-avahi-dbus",
        "protocol": "mdns",
        "feature_payload_dependency": False,
        "airplay_payload_dependency": False,
        "single_responder": True,
        "contract": contract["schema"],
        "manifest_sha256": runtime_manifest_sha,
        "runtime_root": "/" + prefix,
        "marker": "/" + contract["image_marker"],
        "marker_sha256": sha256(marker_data),
        "init": "/" + contract["init_wrapper"],
        "runtime_dirs": contract["runtime_dirs"],
        "files": runtime_records,
    }


def add_airplay_bundle(stage: Path, nqptp: Path, shairport_sync: Path,
                       avahi_daemon: Path, dbus_daemon: Path,
                       runtime: Path, manifest: dict[str, object]) -> None:
    """Install the packaged AirPlay 2 payload and its glibc runtime closure."""
    for source, target_name in (
        (nqptp, "usr/local/sbin/nqptp"),
        (shairport_sync, "usr/local/sbin/shairport-sync"),
        (avahi_daemon, "usr/local/sbin/avahi-daemon"),
        (dbus_daemon, "usr/local/sbin/dbus-daemon"),
    ):
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: AirPlay binary is not a regular file: {source}")
        target = stage / target_name
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: AirPlay binary collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(read(source))
        target.chmod(0o755)

    nqptp_elf = require_elf_contract(
        stage / "usr/local/sbin/nqptp", 0x05000400, None, (), False,
    )
    dynamic_elf: dict[str, tuple[int, str | None, tuple[str, ...], bool]] = {}
    for target_name in (
        "usr/local/sbin/shairport-sync",
        "usr/local/sbin/avahi-daemon",
        "usr/local/sbin/dbus-daemon",
    ):
        info = readelf_contract(stage / target_name)
        if info[0] != 0x05000400 or info[1] != "/lib/ld-linux-armhf.so.3":
            raise SystemExit(f"ERROR: AirPlay ELF contract is not ARMHF glibc: {target_name} {info}")
        if not info[2] or not info[3]:
            raise SystemExit(f"ERROR: AirPlay daemon must be dynamically linked: {target_name}")
        dynamic_elf[target_name] = info
    shairport_elf = dynamic_elf["usr/local/sbin/shairport-sync"]

    if runtime.is_symlink() or not runtime.is_dir():
        raise SystemExit(f"ERROR: AirPlay runtime closure is not a directory: {runtime}")
    runtime_files = sorted(
        path.relative_to(runtime).as_posix()
        for path in runtime.rglob("*")
        if path.is_file()
    )
    required_loader = "lib/ld-linux-armhf.so.3"
    if required_loader not in runtime_files:
        raise SystemExit("ERROR: AirPlay runtime closure lacks lib/ld-linux-armhf.so.3")
    if any(
        name != required_loader and
        name not in {
            "etc/avahi/avahi-daemon.conf", "etc/dbus-1/system.conf",
            "etc/dbus-1/system.d/avahi-dbus.conf",
        } and
        (not name.startswith("usr/lib/") or ".so." not in name)
        for name in runtime_files
    ):
        raise SystemExit("ERROR: AirPlay runtime closure contains an unexpected file")

    runtime_records: dict[str, object] = {}
    for relative in runtime_files:
        source = pinned_source(runtime, relative, f"AirPlay runtime {relative}")
        target = stage / relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: AirPlay runtime collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(read(source))
        mode = 0o644 if relative.startswith("etc/") else 0o755
        target.chmod(mode)
        if relative.startswith("etc/"):
            runtime_records[relative] = {
                "sha256": sha256(read(source)),
                "size": source.stat().st_size,
                "mode": "0644",
            }
            continue
        info = readelf_contract(target)
        if info[0] != 0x05000400:
            raise SystemExit(f"ERROR: AirPlay runtime is not ARMHF: {relative}")
        runtime_records[relative] = {
            "sha256": sha256(read(source)),
            "size": source.stat().st_size,
            "mode": "0755",
            "elf": {
                "flags": f"0x{info[0]:08x}",
                "interpreter": info[1],
                "needed": list(info[2]),
                "dynamic": info[3],
            },
        }

    manifest["airplay"] = {
        "enabled": True,
        "activation": "manual-ui-toggle",
        "autostart": False,
        "protocol": "airplay2",
        "mdns": "avahi",
        "audio_transport": "shairport-pipe-to-shared-priority-engine",
        "tinyalsa_pcm": "hw:0,23",
        "nqptp": {
            "path": str(nqptp.resolve()),
            "sha256": sha256(read(nqptp)),
            "size": nqptp.stat().st_size,
            "mode": "0755",
            "elf": nqptp_elf,
        },
        "shairport_sync": {
            "path": str(shairport_sync.resolve()),
            "sha256": sha256(read(shairport_sync)),
            "size": shairport_sync.stat().st_size,
            "mode": "0755",
            "elf": {
                "flags": f"0x{shairport_elf[0]:08x}",
                "interpreter": shairport_elf[1],
                "needed": list(shairport_elf[2]),
                "dynamic": shairport_elf[3],
            },
        },
        "avahi_daemon": {
            "path": str(avahi_daemon.resolve()),
            "sha256": sha256(read(avahi_daemon)),
            "size": avahi_daemon.stat().st_size,
            "mode": "0755",
            "elf": {
                "flags": f"0x{dynamic_elf['usr/local/sbin/avahi-daemon'][0]:08x}",
                "interpreter": dynamic_elf["usr/local/sbin/avahi-daemon"][1],
                "needed": list(dynamic_elf["usr/local/sbin/avahi-daemon"][2]),
                "dynamic": dynamic_elf["usr/local/sbin/avahi-daemon"][3],
            },
        },
        "dbus_daemon": {
            "path": str(dbus_daemon.resolve()),
            "sha256": sha256(read(dbus_daemon)),
            "size": dbus_daemon.stat().st_size,
            "mode": "0755",
            "elf": {
                "flags": f"0x{dynamic_elf['usr/local/sbin/dbus-daemon'][0]:08x}",
                "interpreter": dynamic_elf["usr/local/sbin/dbus-daemon"][1],
                "needed": list(dynamic_elf["usr/local/sbin/dbus-daemon"][2]),
                "dynamic": dynamic_elf["usr/local/sbin/dbus-daemon"][3],
            },
        },
        "runtime": runtime_records,
    }


def add_airplay_external_payload(payload: Path, payload_manifest: Path,
                                 manifest: dict[str, object]) -> None:
    """Record an AirPlay feature payload without putting its runtime in boot.img."""
    if payload.is_symlink() or not payload.is_file():
        raise SystemExit(f"ERROR: AirPlay feature payload is not a regular file: {payload}")
    if payload_manifest.is_symlink() or not payload_manifest.is_file():
        raise SystemExit(f"ERROR: AirPlay feature manifest is not a regular file: {payload_manifest}")
    try:
        feature = json.loads(payload_manifest.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ERROR: AirPlay feature manifest is invalid: {payload_manifest}") from exc
    if (not isinstance(feature, dict) or feature.get("schema_version") != 1 or
            feature.get("feature_id") != "airplay2" or
            feature.get("format") != "squashfs-lz4"):
        raise SystemExit("ERROR: AirPlay feature manifest contract changed")
    feature_payload = feature.get("payload")
    feature_files = feature.get("files")
    if not isinstance(feature_payload, dict) or not isinstance(feature_files, dict):
        raise SystemExit("ERROR: AirPlay feature manifest lacks payload/files records")
    for required in (
            "usr/local/sbin/libreecho-airplay-audio",
            "usr/local/sbin/libreecho-audio-engine",
            "usr/local/sbin/shairport-sync",
            "etc/libreecho/airplay2.conf",
            "usr/local/share/licenses/libreecho-airplay/COMPONENTS.tsv"):
        if required not in feature_files:
            raise SystemExit(f"ERROR: AirPlay feature member missing: {required}")
    if not any(str(relative).startswith(
            "usr/local/share/licenses/libreecho-airplay/debian/") and
            str(relative).endswith("/copyright") for relative in feature_files):
        raise SystemExit("ERROR: AirPlay Debian copyright closure is missing")
    for component in ("nqptp", "shairport-sync", "ffmpeg", "tinyalsa"):
        prefix = f"usr/local/share/licenses/libreecho-airplay/source/{component}/"
        if not any(str(relative).startswith(prefix) for relative in feature_files):
            raise SystemExit(f"ERROR: AirPlay source license closure missing: {component}")
    payload_hash = sha256(read(payload))
    payload_size = payload.stat().st_size
    if (feature_payload.get("filename") != payload.name or
            feature_payload.get("sha256") != payload_hash or
            feature_payload.get("size") != payload_size):
        raise SystemExit("ERROR: AirPlay feature payload does not match its manifest")
    for relative, record in feature_files.items():
        if (not isinstance(relative, str) or not relative or relative.startswith("/") or
                "//" in relative or "/../" in f"/{relative}/" or
                not isinstance(record, dict) or
                not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256", "")))):
            raise SystemExit(f"ERROR: unsafe AirPlay feature file record: {relative!r}")
    manifest["airplay"] = {
        "enabled": True,
        "activation": "manual-ui-toggle",
        "autostart": False,
        "protocol": "airplay2",
        "mdns": "avahi",
        "audio_transport": "shairport-pipe-to-shared-priority-engine",
        "tinyalsa_pcm": "hw:0,23",
        "external_payload": True,
        "payload": {
            "filename": payload.name,
            "sha256": payload_hash,
            "size": payload_size,
            "format": "squashfs-lz4",
            "manifest_sha256": sha256(read(payload_manifest)),
            "files": feature_files,
        },
        "runtime": {},
    }


def add_tts_external_payload(payload: Path, payload_manifest: Path,
                             manifest: dict[str, object]) -> None:
    """Record the persistent two-voice TTS payload without bloating boot.img."""
    if payload.is_symlink() or not payload.is_file():
        raise SystemExit(f"ERROR: TTS feature payload is not a regular file: {payload}")
    if payload_manifest.is_symlink() or not payload_manifest.is_file():
        raise SystemExit(f"ERROR: TTS feature manifest is not a regular file: {payload_manifest}")
    try:
        feature = json.loads(payload_manifest.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ERROR: TTS feature manifest is invalid: {payload_manifest}") from exc
    if (not isinstance(feature, dict) or feature.get("schema_version") != 1 or
            feature.get("feature_id") != "tts" or
            feature.get("format") != "squashfs-lz4"):
        raise SystemExit("ERROR: TTS feature manifest contract changed")
    feature_payload = feature.get("payload")
    feature_files = feature.get("files")
    if not isinstance(feature_payload, dict) or not isinstance(feature_files, dict):
        raise SystemExit("ERROR: TTS feature manifest lacks payload/files records")
    required_files = (
        "usr/local/sbin/libreecho-ttsd",
        "usr/local/share/libreecho/tts/models/northern-male/model.onnx",
        "usr/local/share/libreecho/tts/models/northern-male/tokens.txt",
        "usr/local/share/libreecho/tts/models/southern-female/model.onnx",
        "usr/local/share/libreecho/tts/models/southern-female/tokens.txt",
    )
    for required in required_files:
        if required not in feature_files:
            raise SystemExit(f"ERROR: TTS feature member missing: {required}")
    for voice in ("northern-male", "southern-female"):
        prefix = f"usr/local/share/libreecho/tts/models/{voice}/espeak-ng-data/"
        if not any(str(relative).startswith(prefix) for relative in feature_files):
            raise SystemExit(f"ERROR: TTS feature lacks eSpeak English data for {voice}")
    for required_notice in (
        "usr/local/share/licenses/libreecho-tts/THIRD_PARTY_NOTICES.md",
        "usr/local/share/licenses/libreecho-tts/NORTHERN-MALE-MODEL-CARD.md",
        "usr/local/share/licenses/libreecho-tts/SOUTHERN-FEMALE-MODEL-CARD.md",
        "usr/local/share/licenses/libreecho-tts/CC-BY-SA-4.0.txt",
        "usr/local/share/licenses/libreecho-tts/runtime/RUNTIME-NOTICES.txt",
        "usr/local/share/licenses/libreecho-tts/runtime/ONNX-Runtime-MIT.txt",
        "usr/local/share/licenses/libreecho-tts/runtime/sherpa-onnx-Apache-2.0.txt",
        "usr/local/share/licenses/libreecho-tts/runtime/SpeexDSP-COPYING.txt",
    ):
        if required_notice not in feature_files:
            raise SystemExit(f"ERROR: TTS feature notice missing: {required_notice}")
    payload_hash = sha256(read(payload))
    payload_size = payload.stat().st_size
    if (feature_payload.get("filename") != payload.name or
            feature_payload.get("sha256") != payload_hash or
            feature_payload.get("size") != payload_size):
        raise SystemExit("ERROR: TTS feature payload does not match its manifest")
    for relative, record in feature_files.items():
        if (not isinstance(relative, str) or not relative or relative.startswith("/") or
                "//" in relative or "/../" in f"/{relative}/" or
                not isinstance(record, dict) or
                not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256", "")))):
            raise SystemExit(f"ERROR: unsafe TTS feature file record: {relative!r}")
    manifest["tts"] = {
        "enabled": True,
        "activation": "automatic-after-audio-engine",
        "autostart": True,
        "audio_transport": "audiod-to-streamed-announcement-priority-bus",
        "voices": ["southern-female", "northern-male"],
        "default_voice": "southern-female",
        "threads": 4,
        "streaming": True,
        "in_process": True,
        "cpu_boost_during_synthesis": True,
        "external_payload": True,
        "payload": {
            "filename": payload.name,
            "sha256": payload_hash,
            "size": payload_size,
            "format": "squashfs-lz4",
            "manifest_sha256": sha256(read(payload_manifest)),
            "files": feature_files,
        },
    }


def add_wakeword_external_payload(payload: Path, payload_manifest: Path,
                                  manifest: dict[str, object]) -> None:
    """Record the reduced openWakeWord runtime without bloating boot.img."""
    if payload.is_symlink() or not payload.is_file():
        raise SystemExit(
            f"ERROR: wakeword feature payload is not a regular file: {payload}"
        )
    if payload_manifest.is_symlink() or not payload_manifest.is_file():
        raise SystemExit(
            f"ERROR: wakeword feature manifest is not a regular file: {payload_manifest}"
        )
    try:
        feature = json.loads(payload_manifest.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"ERROR: wakeword feature manifest is invalid: {payload_manifest}"
        ) from exc
    if (not isinstance(feature, dict) or feature.get("schema_version") != 1 or
            feature.get("feature_id") != "wakeword" or
            feature.get("format") != "squashfs-lz4"):
        raise SystemExit("ERROR: wakeword feature manifest contract changed")
    feature_payload = feature.get("payload")
    feature_files = feature.get("files")
    if not isinstance(feature_payload, dict) or not isinstance(feature_files, dict):
        raise SystemExit("ERROR: wakeword feature manifest lacks payload/files records")
    required_files = (
        "usr/local/sbin/libreecho-waked",
        "usr/local/share/libreecho/openwakeword/melspectrogram.onnx",
        "usr/local/share/libreecho/openwakeword/embedding_model.onnx",
        "usr/local/share/libreecho/openwakeword/alexa_v0.1.onnx",
        "usr/local/share/licenses/libreecho-openwakeword/MODEL-LICENSE.txt",
        "usr/local/share/licenses/libreecho-openwakeword/CC-BY-NC-SA-4.0.txt",
        "usr/local/share/licenses/libreecho-openwakeword/runtime/RUNTIME-NOTICES.txt",
        "usr/local/share/licenses/libreecho-openwakeword/runtime/ONNX-Runtime-MIT.txt",
        "usr/local/share/licenses/libreecho-openwakeword/runtime/SpeexDSP-COPYING.txt",
    )
    for required in required_files:
        if required not in feature_files:
            raise SystemExit(f"ERROR: wakeword feature member missing: {required}")
    payload_hash = sha256(read(payload))
    payload_size = payload.stat().st_size
    if (feature_payload.get("filename") != payload.name or
            feature_payload.get("sha256") != payload_hash or
            feature_payload.get("size") != payload_size):
        raise SystemExit("ERROR: wakeword feature payload does not match its manifest")
    for relative, record in feature_files.items():
        if (not isinstance(relative, str) or not relative or relative.startswith("/") or
                "//" in relative or "/../" in f"/{relative}/" or
                not isinstance(record, dict) or
                not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256", "")))):
            raise SystemExit(f"ERROR: unsafe wakeword feature file record: {relative!r}")
    manifest["wakeword"] = {
        "enabled": True,
        "activation": "automatic-after-microphone",
        "autostart": True,
        "engine": "openwakeword-onnx",
        "wake_word": "Alexa",
        "development_model": True,
        "model_license": "CC-BY-NC-SA-4.0",
        "threads": 2,
        "sample_rate_hz": 16000,
        "block_samples": 1280,
        "continuous_model_input": True,
        "vad": "native-energy-decision-gate",
        "aec": "speexdsp-fixed-10ms-200ms-tail",
        "microphone_calibration": "idme-q14",
        "external_payload": True,
        "payload": {
            "filename": payload.name,
            "sha256": payload_hash,
            "size": payload_size,
            "format": "squashfs-lz4",
            "manifest_sha256": sha256(read(payload_manifest)),
            "files": feature_files,
        },
    }


def read_external_feature(
        feature_id: str, payload: Path, payload_manifest: Path,
        required_files: tuple[str, ...]) -> tuple[str, int, dict[str, object]]:
    """Validate a generic external feature and return its recorded contents."""
    if payload.is_symlink() or not payload.is_file():
        raise SystemExit(
            f"ERROR: {feature_id} feature payload is not a regular file: {payload}"
        )
    if payload_manifest.is_symlink() or not payload_manifest.is_file():
        raise SystemExit(
            f"ERROR: {feature_id} feature manifest is not a regular file: "
            f"{payload_manifest}"
        )
    try:
        feature = json.loads(payload_manifest.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"ERROR: {feature_id} feature manifest is invalid: {payload_manifest}"
        ) from exc
    if (not isinstance(feature, dict) or feature.get("schema_version") != 1 or
            feature.get("feature_id") != feature_id or
            feature.get("format") != "squashfs-lz4"):
        raise SystemExit(f"ERROR: {feature_id} feature manifest contract changed")
    feature_payload = feature.get("payload")
    feature_files = feature.get("files")
    if not isinstance(feature_payload, dict) or not isinstance(feature_files, dict):
        raise SystemExit(
            f"ERROR: {feature_id} feature manifest lacks payload/files records"
        )
    for required in required_files:
        if required not in feature_files:
            raise SystemExit(
                f"ERROR: {feature_id} feature member missing: {required}"
            )
    payload_hash = sha256(read(payload))
    payload_size = payload.stat().st_size
    if (feature_payload.get("filename") != payload.name or
            feature_payload.get("sha256") != payload_hash or
            feature_payload.get("size") != payload_size):
        raise SystemExit(
            f"ERROR: {feature_id} feature payload does not match its manifest"
        )
    for relative, record in feature_files.items():
        if (not isinstance(relative, str) or not relative or
                relative.startswith("/") or "//" in relative or
                "/../" in f"/{relative}/" or not isinstance(record, dict) or
                not re.fullmatch(r"[0-9a-f]{64}",
                                 str(record.get("sha256", "")))):
            raise SystemExit(
                f"ERROR: unsafe {feature_id} feature file record: {relative!r}"
            )
    return payload_hash, payload_size, feature_files


def add_stt_external_payload(payload: Path, payload_manifest: Path,
                             manifest: dict[str, object]) -> None:
    """Record the persistent English streaming STT runtime."""
    required_files = (
        "usr/local/sbin/libreecho-sttd",
        "usr/local/share/libreecho/stt/encoder-epoch-99-avg-1.int8.onnx",
        "usr/local/share/libreecho/stt/decoder-epoch-99-avg-1.int8.onnx",
        "usr/local/share/libreecho/stt/joiner-epoch-99-avg-1.int8.onnx",
        "usr/local/share/libreecho/stt/tokens.txt",
        "usr/local/share/licenses/libreecho-stt-model/MODEL-LICENSE.md",
        "usr/local/share/licenses/libreecho-stt-runtime/RUNTIME-NOTICES.txt",
        "usr/local/share/licenses/libreecho-stt-runtime/ONNX-Runtime-MIT.txt",
        "usr/local/share/licenses/libreecho-stt-runtime/sherpa-onnx-Apache-2.0.txt",
        "usr/local/share/licenses/libreecho-stt-runtime/SpeexDSP-COPYING.txt",
    )
    payload_hash, payload_size, feature_files = read_external_feature(
        "stt", payload, payload_manifest, required_files
    )
    manifest["stt"] = {
        "enabled": True,
        "activation": "automatic-before-assistant",
        "autostart": True,
        "engine": "sherpa-onnx-streaming-zipformer",
        "language": "en",
        "quantization": "int8",
        "threads": 2,
        "sample_rate_hz": 16000,
        "endpoint_trailing_silence_ms": 500,
        "streaming": True,
        "model_license": "Apache-2.0",
        "external_payload": True,
        "payload": {
            "filename": payload.name,
            "sha256": payload_hash,
            "size": payload_size,
            "format": "squashfs-lz4",
            "manifest_sha256": sha256(read(payload_manifest)),
            "files": feature_files,
        },
    }


def add_boot_https_transport(stage: Path, payload: Path, payload_manifest: Path,
                             manifest: dict[str, object], qemu_arm: str = "qemu-arm") -> None:
    """Ship authenticated repair transport independently of all feature payloads."""
    from boot_https_transport import MEMBERS, stage_transport
    digest, _size, files = read_external_feature(
        "assistant", payload, payload_manifest, tuple(MEMBERS.values()),
    )
    manifest["boot_https_transport"] = stage_transport(
        stage, payload, digest, sha256(read(payload_manifest)), files, qemu_arm,
    )


def add_assistant_external_payload(payload: Path, payload_manifest: Path,
                                   manifest: dict[str, object]) -> None:
    """Record the provider-neutral streamed voice-assistant runtime."""
    required_files = (
        "usr/local/sbin/libreecho-agentd",
        "usr/local/libexec/libreecho-curl",
        "usr/local/share/libreecho/cacert.pem",
        "usr/local/share/licenses/curl/COPYING",
        "usr/local/share/licenses/ca-certificates/copyright",
        "usr/local/share/licenses/libreecho-assistant/THIRD_PARTY_NOTICES.txt",
        "usr/local/share/licenses/libreecho-assistant/OpenSSL-copyright",
        "usr/local/share/licenses/libreecho-assistant/glibc-copyright",
        "usr/local/share/licenses/libreecho-assistant/gcc-runtime-copyright",
    )
    payload_hash, payload_size, feature_files = read_external_feature(
        "assistant", payload, payload_manifest, required_files
    )
    manifest["assistant"] = {
        "enabled": True,
        "activation": "automatic-after-wake-stt-and-tts",
        "autostart": True,
        "provider": "openai-codex",
        "provider_neutral_boundary": True,
        "subscription_device_auth": True,
        "metered_api_key_auth": False,
        "text_streaming": True,
        "sentence_streaming_to_tts": True,
        "default_model": "gpt-5.4",
        "latency_target_ms": 3000,
        "credential_storage": "private-persistent-0600",
        "external_payload": True,
        "payload": {
            "filename": payload.name,
            "sha256": payload_hash,
            "size": payload_size,
            "format": "squashfs-lz4",
            "manifest_sha256": sha256(read(payload_manifest)),
            "files": feature_files,
        },
    }


def add_ssh_bundle(stage: Path, dropbear: Path, dropbearkey: Path, scp: Path,
                   manifest: dict[str, object]) -> None:
    """Install the opt-in deferred WebUI-account SSH bundle."""
    files: dict[str, object] = {}
    ssh_init = Path(__file__).resolve().parent / "ssh/libreecho-ssh.init"
    if ssh_init.is_symlink() or not ssh_init.is_file():
        raise SystemExit(f"ERROR: SSH supervisor is not a regular file: {ssh_init}")

    account_files = {
        "etc/passwd": (b"root:x:0:0:root:/root:/bin/sh\n", 0o644),
        "etc/group": (b"root:x:0:\nlibreecho-ssh:x:1000:\n", 0o644),
        "etc/shells": (b"/bin/sh\n", 0o644),
    }
    for relative, (data, mode) in account_files.items():
        target = stage / relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: SSH account file collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        files[relative] = {
            "path": "/" + relative,
            "sha256": sha256(data),
            "size": len(data),
            "mode": f"{mode:04o}",
        }

    for relative, source in (
        ("sbin/dropbear", dropbear),
        ("sbin/dropbearkey", dropbearkey),
        ("usr/bin/scp", scp),
        ("etc/init.d/libreecho-ssh.init", ssh_init),
    ):
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"ERROR: SSH asset is not a regular file: {source}")
        data = read(source)
        if relative in {"sbin/dropbear", "sbin/dropbearkey", "usr/bin/scp"} and b"authorized_keys" in data:
            raise SystemExit(f"ERROR: public-key authorization marker found in {source}")
        target = stage / relative
        if target.exists() or target.is_symlink():
            raise SystemExit(f"ERROR: SSH asset collides with {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755)
        record: dict[str, object] = {
            "path": str(source.resolve()),
            "sha256": sha256(data),
            "size": len(data),
            "mode": "0755",
        }
        if relative in {"sbin/dropbear", "sbin/dropbearkey", "usr/bin/scp"}:
            record["elf"] = require_elf_contract(target, 0x05000400, None, (), False)
        files[relative] = record

    manifest["ssh"] = {
        "enabled": True,
        "activation": "saved-ssh-setting-and-webui-users",
        "autostart": False,
        "authentication": "webui-users-sha256",
        "account_source": "/data/libreecho/config/users",
        "privilege_policy": "non-root-ephemeral-users",
        "public_key_auth": False,
        "root_login": False,
        "host_keys": "persistent-/data/libreecho/config/ssh-host-ed25519-key",
        "files": files,
    }


def add_network_bundle(stage: Path, wpa_supplicant: Path, wpa_metadata_path: Path,
                       wifi_config: Path,
                       manifest: dict[str, object]) -> None:
    """Add the verified static WPA client and a build-local Wi-Fi profile."""
    if wpa_supplicant.is_symlink() or not wpa_supplicant.is_file():
        raise SystemExit(f"ERROR: wpa_supplicant is not a regular file: {wpa_supplicant}")
    if wpa_metadata_path.is_symlink() or not wpa_metadata_path.is_file():
        raise SystemExit(f"ERROR: wpa source metadata is not a regular file: {wpa_metadata_path}")
    if wifi_config.is_symlink() or not wifi_config.is_file():
        raise SystemExit(f"ERROR: Wi-Fi profile is not a regular file: {wifi_config}")
    wpa_data = read(wpa_supplicant)
    try:
        wpa_metadata = json.loads(wpa_metadata_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ERROR: invalid wpa source metadata: {exc}") from exc
    required_metadata = {
        "binary_sha256", "binary_size", "build_epoch", "compiler", "config_path",
        "config_sha256", "crypto", "drivers", "kernel_uapi_sha256", "license",
        "libnl_license", "libnl_source_sha256", "libnl_source_url", "libnl_version",
        "source_sha256", "source_url", "static", "version",
    }
    if not isinstance(wpa_metadata, dict) or set(wpa_metadata) != required_metadata:
        raise SystemExit("ERROR: wpa source metadata schema mismatch")
    if (wpa_metadata["binary_sha256"] != sha256(wpa_data) or
            wpa_metadata["binary_size"] != len(wpa_data)):
        raise SystemExit("ERROR: wpa source metadata binary identity mismatch")
    if (wpa_metadata["source_sha256"] != WPA_SOURCE_SHA256 or
            wpa_metadata["source_url"] != WPA_SOURCE_URL or
            wpa_metadata["license"] != "BSD-3-Clause" or
            wpa_metadata["version"] != WPA_SUPPLICANT_VERSION or
            wpa_metadata["config_path"] != WPA_CONFIG_PATH or
            wpa_metadata["config_sha256"] != WPA_CONFIG_SHA256 or
            wpa_metadata["crypto"] != "internal" or
            wpa_metadata["drivers"] != ["nl80211", "wext"] or
            wpa_metadata["libnl_version"] != "3.11.0" or
            wpa_metadata["libnl_license"] != "LGPL-2.1-only" or
            wpa_metadata["libnl_source_sha256"] != LIBNL_SOURCE_SHA256 or
            wpa_metadata["libnl_source_url"] != LIBNL_SOURCE_URL or
            wpa_metadata["static"] is not True or
            not isinstance(wpa_metadata["kernel_uapi_sha256"], str) or
            not re.fullmatch(r"[0-9a-f]{64}", wpa_metadata["kernel_uapi_sha256"])):
        raise SystemExit("ERROR: wpa source metadata provenance is invalid")
    config_data = read(wifi_config)
    target = stage / "sbin/wpa_supplicant"
    if target.exists() or target.is_symlink():
        raise SystemExit(f"ERROR: network asset collides with {target}")
    target.write_bytes(wpa_data)
    target.chmod(0o755)
    elf = require_elf_contract(target, 0x05000400, None, (), False)
    if b"wpa_supplicant v2.10" not in wpa_data:
        raise SystemExit("ERROR: static wpa_supplicant does not identify as v2.10")
    if b"CHANGE_ME" in config_data:
        raise SystemExit("ERROR: refusing to package the unconfigured Wi-Fi profile template")
    config_target = stage / "etc/wifi/wpa_supplicant.conf"
    config_target.write_bytes(config_data)
    config_target.chmod(0o600)
    manifest["network"] = {
        "enabled": True,
        "activation": "manual-single-shot-after-adb",
        "wpa_supplicant": {
            "version": WPA_SUPPLICANT_VERSION,
            "sha256": sha256(wpa_data),
            "size": len(wpa_data),
            "mode": "0755",
            "elf": elf,
            "source": wpa_metadata,
        },
        "wifi_profile": {
            "sha256": sha256(config_data),
            "size": len(config_data),
            "mode": "0600",
            "secret_content_not_recorded": True,
        },
        "dhcp": "busybox-udhcpc",
        "dhcp_hook": "/etc/udhcpc.script",
    }


def format_boot_image_id_footer(boot_image_id: str) -> bytes:
    """Last sector of the boot image: names the initramfs the image carries.

    The bootloader never reads past the ramdisk, so the footer is inert at boot.
    The updater compares it with /etc/libreecho/boot-image-id in the running
    initramfs to prove the image that booted is the one it verified (#441).
    """
    if len(boot_image_id) != 64 or any(c not in "0123456789abcdef" for c in boot_image_id):
        raise SystemExit("ERROR: boot image id must be 64 lowercase hex digits")
    footer = BOOT_IMAGE_ID_FOOTER_PREFIX + boot_image_id.encode("ascii") + b"\n"
    return footer.ljust(BOOT_IMAGE_ID_FOOTER_SIZE, b"\0")


def validate_stage(stage: Path, *, boot_id_footer: bool = True) -> None:
    required = (
        "init", "init.rc", "libreecho-init", "bin/busybox",
        "lib/ld-musl-armhf.so.1", "lib/libc.musl-armv7.so.1",
        "sbin/adbd", "sbin/ueventd", "sbin/sh", "system/bin/sh",
        "usr/local/sbin/libreecho-update", "usr/local/sbin/libreecho-bootctl",
        "usr/local/sbin/libreecho-data-cleanup",
        "usr/local/sbin/libreecho-update-fetch",
        "usr/local/libexec/libreecho-update-verify",
        "etc/libreecho/ota-public-key.hex", "etc/libreecho/ota-source.conf",
        "etc/libreecho/image-profile", "etc/libreecho/service-profile",
        "etc/libreecho/feature-policy",
        "etc/libreecho/first-install-confirm",
        *((BOOT_IMAGE_ID_PATH,) if boot_id_footer else ()),
        "etc/init.d/libreecho-mdnsd.init",
        "usr/local/share/licenses/libreecho-core/THIRD_PARTY_NOTICES.md",
        "usr/local/share/licenses/libreecho-core/COMPONENTS.json",
        "usr/local/share/licenses/libreecho-core/GPL-2.0-only.txt",
        "usr/local/share/licenses/libreecho-core/wpa_supplicant-BSD.txt",

    )
    for relative in required:
        if not (stage / relative).exists():
            raise SystemExit(f"ERROR: initramfs is missing {relative}")

    stage_root = stage.resolve()
    for path in sorted(stage.rglob("*")):
        if path.is_symlink():
            target = os.readlink(path)
            components = target.split("/")
            if (
                not target
                or target.startswith("/")
                or "\0" in target
                or any(component in ("", ".") for component in components)
            ):
                raise SystemExit(f"ERROR: unsafe initramfs symlink: {path} -> {target!r}")
            try:
                path.resolve(strict=True).relative_to(stage_root)
            except (OSError, RuntimeError, ValueError) as exc:
                raise SystemExit(f"ERROR: initramfs symlink escapes, dangles, or loops: {path}") from exc
            continue
        if not path.is_file():
            continue
        ident = elf_identity(path)
        if ident is not None and ident != (1, 40):
            raise SystemExit(f"ERROR: non-ARM32 ELF in initramfs: {path} class={ident[0]} machine={ident[1]}")

    # /init is intentionally a script.  Only the native helper is required
    # to be a static ARM32 ELF here; treating the script as an ELF was the
    # stale-builder bug that allowed the stock PID 1 back into the image.
    output = subprocess.run(
        ["readelf", "-l", str(stage / "sbin/adbd")], check=True,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    if "Requesting program interpreter" in output:
        raise SystemExit("ERROR: sbin/adbd is not static")
    init_script = read(stage / "init")
    for relative in ("libreecho-init", "usr/local/sbin/libreecho-reconcile-features",
                     "etc/init.d/libreecho-mdnsd.init"):
        syntax = subprocess.run(
            ["sh", "-n", str(stage / relative)],
            capture_output=True, text=True,
        )
        if syntax.returncode != 0:
            raise SystemExit(
                f"ERROR: recovery control script has invalid shell syntax: {relative}"
            )
    if init_script != read(stage / "libreecho-init"):
        raise SystemExit("ERROR: runtime /init differs from audited libreecho-init")
    if not init_script.startswith(b"#!/bin/busybox sh\n"):
        raise SystemExit("ERROR: runtime /init is not the audited BusyBox shell script")

    busybox_program = subprocess.run(
        ["readelf", "-l", str(stage / "bin/busybox")], check=True,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    busybox_dynamic = subprocess.run(
        ["readelf", "-d", str(stage / "bin/busybox")], check=True,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    if "/lib/ld-musl-armhf.so.1" not in busybox_program:
        raise SystemExit("ERROR: BusyBox interpreter contract changed")
    if "libc.musl-armv7.so.1" not in busybox_dynamic:
        raise SystemExit("ERROR: BusyBox DT_NEEDED contract changed")

    init_script = read(stage / "libreecho-init")
    for marker in (
        b"/run/libreecho-control/runme", b"functionfs", b"/dev/stpwmt", b"/dev/stpbt",
    ):
        if marker not in init_script:
            raise SystemExit(f"ERROR: recovery control script lacks {marker!r}")
    for forbidden in (
        b"FASTBOOT_PLEASE", b"PARTNAME=expdb", b"/sys/class/block/mmcblk0p7",
        b"printf FASTBOOT_PLEASE", b"expdb-sector",
    ):
        if forbidden in init_script:
            raise SystemExit(f"ERROR: recovery control script contains forbidden expdb marker path {forbidden!r}")
    adbd_launches = tuple(
        line.strip() for line in init_script.splitlines()
        if line.lstrip().startswith(b"/sbin/adbd ")
    )
    if adbd_launches != (
        b"/sbin/adbd --device_banner=device </dev/null >/tmp/adbd.log 2>&1 &",
    ):
        raise SystemExit(f"ERROR: unexpected ARM32 adbd launch contract: {adbd_launches!r}")
    for forbidden in (b"/proc/hps/enabled", b"scaling_governor", b"cpuidle"):
        if forbidden in init_script:
            raise SystemExit(f"ERROR: recovery control script contains forbidden policy override {forbidden!r}")
    properties = read(stage / "default.prop")
    for setting in (b"ro.boot.selinux=permissive", b"ro.secure=0", b"ro.debuggable=1", b"ro.adb.secure=0"):
        if setting not in properties.splitlines():
            raise SystemExit(f"ERROR: recovery property contract lacks {setting!r}")

    active_controls = sorted(
        path.relative_to(stage).as_posix()
        for path in stage.rglob("*.rc")
        if path.is_file()
    )
    active_controls.append("libreecho-init")
    forbidden_launches = (
        b"wmt_loader", b"wmt_launcher", b"wmt_configure", b"wmt_responder", b"wmt_bt_on",
    )
    forbidden_wifi_writes = (
        b"> /dev/wmtWifi", b">/dev/wmtWifi", b"tee /dev/wmtWifi", b"of=/dev/wmtWifi",
    )
    for relative in active_controls:
        control = read(stage / relative)
        forbidden = () if relative == "libreecho-init" else forbidden_launches + forbidden_wifi_writes
        for marker in forbidden:
            if marker in control:
                raise SystemExit(f"ERROR: active recovery control {relative} contains {marker!r}")
        for line in control.splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[:2] == [b"write", b"/dev/wmtWifi"]:
                raise SystemExit(
                    f"ERROR: active recovery control {relative} activates Wi-Fi through Android init"
                )
    if (stage / "init.connectivity.rc").exists():
        raise SystemExit("ERROR: auto-starting init.connectivity.rc is forbidden")


def compress_ramdisk(cpio: bytes) -> bytes:
    """Deterministic xz for the kernel's initramfs decoder (CONFIG_RD_XZ).

    The in-kernel xz_dec verifies only CRC32/None checks, and the 8 MiB LZMA2
    dictionary bounds its single-call memory. Plain LZMA2 (no BCJ filter):
    a cpio of mixed text/ELF compresses smaller without the ARM filter.
    """
    return lzma.compress(cpio, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC32, filters=[
        {"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME,
         "dict_size": RAMDISK_XZ_DICT_SIZE},
    ])


def build_cpio(stage: Path, epoch: int) -> bytes:
    for path in [stage, *sorted(stage.rglob("*"))]:
        os.utime(path, (epoch, epoch), follow_symlinks=False)
    paths = sorted(
        (path.relative_to(stage) for path in stage.rglob("*")),
        key=lambda path: (len(path.parts), path.as_posix()),
    )
    names = b"".join(("./" + path.as_posix()).encode() + b"\0" for path in paths)
    result = subprocess.run(
        ["cpio", "--null", "--create", "--format=newc", "--owner=0:0", "--reproducible", "--quiet"],
        cwd=stage, input=names, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "LC_ALL": "C"}, check=True,
    )
    if not result.stdout.startswith(b"070701"):
        raise SystemExit("ERROR: generated initramfs is not a newc archive")
    return result.stdout


def extract_or_read_dtb(source: bytes, supplied: Path | None, expected: str | None) -> tuple[bytes, str]:
    del source
    if supplied is None:
        raise SystemExit("ERROR: generated boot envelope requires an explicit --dtb")
    raw = read(supplied)
    if expected is None:
        raise SystemExit("ERROR: --expected-dtb-sha256 is required with --dtb")
    require_hash("supplied DTB", raw, expected)
    origin = str(supplied.resolve())
    if raw[:4] != FDT_MAGIC or len(raw) < 8:
        raise SystemExit("ERROR: DTB magic missing")
    total = struct.unpack_from(">I", raw, 4)[0]
    if total > len(raw) or total > EVT_PADDED_SIZE:
        raise SystemExit(f"ERROR: invalid DTB totalsize {total:#x} for file size {len(raw):#x}")
    return raw[:total], origin


def padded_dtb(raw: bytes) -> bytes:
    result = bytearray(EVT_PADDED_SIZE)
    result[:len(raw)] = raw
    struct.pack_into(">I", result, 4, EVT_PADDED_SIZE)
    return bytes(result)


def system_map_end(path: Path, kernel_addr: int) -> tuple[int, dict[str, str]]:
    symbols: dict[str, int] = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 3:
            try:
                symbols.setdefault(fields[2], int(fields[0], 16))
            except ValueError:
                pass
    if "_text" not in symbols or "_end" not in symbols:
        raise SystemExit("ERROR: System.map lacks _text or _end")
    physical_end = kernel_addr + symbols["_end"] - symbols["_text"]
    return physical_end, {
        "sha256": sha256(read(path)),
        "_text": f"0x{symbols['_text']:08x}",
        "_end": f"0x{symbols['_end']:08x}",
        "physical_end": f"0x{physical_end:08x}",
    }


def package_boot(envelope: bytes, zimage: bytes, ramdisk: bytes, raw_dtb: bytes,
                 ramdisk_addr: int, system_map: Path | None,
                 boot_image_id: str) -> tuple[bytes, dict[str, object]]:
    if envelope[:8] != ANDROID_MAGIC or len(envelope) != IMAGE_SIZE:
        raise SystemExit("ERROR: generated envelope is not an exact 16 MiB Android boot envelope")
    fields = list(struct.unpack_from("<10I", envelope, 8))
    old_kernel_size, kernel_addr = fields[0], fields[1]
    old_ramdisk_size, old_ramdisk_addr = fields[2], fields[3]
    second_size, _second_addr, tags_addr, page_size, dt_size, _unused = fields[4:]
    if (kernel_addr, tags_addr, page_size, dt_size) != (KERNEL_ADDR, TAGS_ADDR, PAGE_SIZE, 0):
        raise SystemExit("ERROR: source Android address/page contract changed")
    if old_kernel_size or old_ramdisk_size or second_size or dt_size:
        raise SystemExit("ERROR: generated envelope contains nonzero payload sections")
    if not envelope[64:576].startswith(b"bootopt=64S3,32N2,32N2"):
        raise SystemExit("ERROR: generated bootopt no longer selects the proven 32-bit path")

    if len(zimage) < 0x30 or struct.unpack_from("<I", zimage, 0x24)[0] != ZIMAGE_MAGIC:
        raise SystemExit("ERROR: ARM zImage magic missing")
    if struct.unpack_from("<II", zimage, 0x28) != (0, len(zimage)):
        raise SystemExit("ERROR: zImage start/end fields do not match its file size")

    dtb = padded_dtb(raw_dtb)
    payload = zimage + dtb
    mkimg = bytearray(MKIMG_SIZE)
    mkimg[:4] = MKIMG_MAGIC
    mkimg[8:14] = b"KERNEL"
    struct.pack_into("<I", mkimg, 4, len(payload))
    kernel = bytes(mkimg) + payload

    kernel_file_end = kernel_addr + len(payload)
    if kernel_file_end >= ramdisk_addr:
        raise SystemExit("ERROR: loaded zImage/DTB payload overlaps the ramdisk")
    kernel_runtime_end = None
    system_map_record = None
    if system_map is not None:
        kernel_runtime_end, system_map_record = system_map_end(system_map, kernel_addr)
        if kernel_runtime_end > ATF_START:
            raise SystemExit("ERROR: decompressed kernel reaches the ATF reservation")
        if kernel_runtime_end >= ramdisk_addr:
            raise SystemExit("ERROR: decompressed kernel/BSS overlaps the ramdisk")
    ramdisk_end = ramdisk_addr + len(ramdisk)
    if ramdisk_addr < ATF_END or ramdisk_end > RAMDISK_END_LIMIT:
        raise SystemExit(
            f"ERROR: ramdisk physical range {ramdisk_addr:#x}-{ramdisk_end:#x} is outside "
            f"{ATF_END:#x}-{RAMDISK_END_LIMIT:#x}"
        )

    header = bytearray(envelope[:PAGE_SIZE])
    struct.pack_into("<I", header, 8, len(kernel))
    struct.pack_into("<I", header, 16, len(ramdisk))
    struct.pack_into("<I", header, 20, ramdisk_addr)
    second = b""
    outer_dt = b""
    header[576:608] = android_id(kernel, ramdisk, second, outer_dt)

    result = bytearray(header)
    result += kernel
    result += b"\0" * (align(len(result)) - len(result))
    ramdisk_file_offset = len(result)
    result += ramdisk
    result += b"\0" * (align(len(result)) - len(result))
    result += second
    result += b"\0" * (align(len(result)) - len(result))
    result += outer_dt
    footer_offset = IMAGE_SIZE - BOOT_IMAGE_ID_FOOTER_SIZE
    if len(result) > footer_offset:
        raise SystemExit(
            f"ERROR: image exceeds the 16 MiB boot envelope by {len(result) - footer_offset:#x} "
            "bytes (boot image id footer reserved)"
        )
    result += b"\0" * (footer_offset - len(result))
    result += format_boot_image_id_footer(boot_image_id)

    record: dict[str, object] = {
        "android": {
            "image_size": len(result),
            "page_size": PAGE_SIZE,
            "kernel_size": len(kernel),
            "kernel_addr": f"0x{kernel_addr:08x}",
            "ramdisk_size": len(ramdisk),
            "ramdisk_addr": f"0x{ramdisk_addr:08x}",
            "ramdisk_file_offset": f"0x{ramdisk_file_offset:x}",
            "tags_addr": f"0x{tags_addr:08x}",
            "id": bytes(header[576:608]).hex(),
            "boot_image_id_footer_offset": f"0x{footer_offset:x}",
            "source_second_addr_preserved": f"0x{fields[5]:08x}",
        },
        "memory": {
            "loaded_payload": [f"0x{kernel_addr:08x}", f"0x{kernel_file_end:08x}"],
            "decompressed_kernel_end": None if kernel_runtime_end is None else f"0x{kernel_runtime_end:08x}",
            "atf": [f"0x{ATF_START:08x}", f"0x{ATF_END:08x}"],
            "ramdisk": [f"0x{ramdisk_addr:08x}", f"0x{ramdisk_end:08x}"],
            "ramdisk_end_limit": f"0x{RAMDISK_END_LIMIT:08x}",
            "ram_console_start": "0x44400000",
        },
        "mtk": {
            "header_sha256": sha256(bytes(mkimg)),
            "payload_size": len(payload),
            "zimage_size": len(zimage),
            "padded_dtb_size": len(dtb),
            "padded_dtb_sha256": sha256(dtb),
        },
        "system_map": system_map_record,
    }
    return bytes(result), record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--boot-envelope", type=Path, required=True)
    parser.add_argument("--adbd", type=Path, required=True,
                        help="source-built static ARM32 adbd")
    parser.add_argument("--adbd-source-metadata", type=Path, required=True,
                        help="source/license metadata emitted by build_adbd.sh")
    parser.add_argument("--busybox", type=Path, required=True)
    parser.add_argument("--expected-busybox-sha256", required=True)
    parser.add_argument("--musl-loader", type=Path, required=True)
    parser.add_argument("--expected-musl-loader-sha256", required=True)
    parser.add_argument("--image-profile", choices=("development", "ota"), required=True)
    parser.add_argument("--service-profile", choices=("diagnostic", "production"),
                        default="diagnostic")
    parser.add_argument(
        "--feature-policy",
        choices=("exclude", "preserve", "redistributable", "community-noncommercial"),
                        default="preserve")
    parser.add_argument("--update-channel", choices=("dev", "stable"),
                        required=True)
    parser.add_argument("--bootctl", type=Path, required=True)
    parser.add_argument("--update-verifier", type=Path, required=True)
    parser.add_argument("--ota-public-key", type=Path, required=True)
    parser.add_argument("--audio-probe", type=Path,
                        help="static ARM32 ALSA capability probe to add to the initramfs")
    parser.add_argument("--tinyplay", type=Path,
                        help="static ARM32 TinyALSA playback utility to add to the initramfs")
    parser.add_argument("--tinycap", type=Path,
                        help="static ARM32 TinyALSA capture utility to add to the initramfs")
    parser.add_argument("--tinymix", type=Path,
                        help="static ARM32 TinyALSA mixer utility to add to the initramfs")
    parser.add_argument("--iwconfig", type=Path,
                        help="static ARM32 wireless-tools iwconfig utility")
    parser.add_argument("--iwconfig-source-metadata", type=Path,
                        help="source/license metadata emitted by build_wireless_tools.sh")
    parser.add_argument("--ui-bundle", type=Path,
                        help="staged static ARM32 LibreEcho-UI bundle")
    parser.add_argument("--mdns-runtime", type=Path,
                        help="boot-contained shared ARMHF Avahi/D-Bus discovery runtime")
    parser.add_argument("--ui-source", type=Path,
                        help="LibreEcho-UI source checkout used for the bundle")
    parser.add_argument("--expected-ui-commit",
                        help="expected LibreEcho-UI source commit")
    parser.add_argument("--expected-ui-diff-sha256",
                        help="expected LibreEcho-UI source diff identity")
    parser.add_argument("--nqptp", type=Path,
                        help="static ARM32 NQPTP AirPlay 2 timing daemon")
    parser.add_argument("--shairport-sync", type=Path,
                        help="ARM32 AirPlay 2 Shairport Sync receiver")
    parser.add_argument("--avahi-daemon", type=Path,
                        help="ARM32 Avahi mDNS daemon for AirPlay discovery")
    parser.add_argument("--dbus-daemon", type=Path,
                        help="ARM32 D-Bus system daemon for Avahi")
    parser.add_argument("--airplay-runtime", type=Path,
                        help="ARMHF glibc runtime closure for Shairport Sync")
    parser.add_argument("--airplay-payload", type=Path,
                        help="external SquashFS AirPlay 2 feature payload")
    parser.add_argument("--airplay-payload-manifest", type=Path,
                        help="manifest for the external AirPlay 2 feature payload")
    parser.add_argument("--tts-payload", type=Path,
                        help="external SquashFS two-voice TTS feature payload")
    parser.add_argument("--tts-payload-manifest", type=Path,
                        help="manifest for the external two-voice TTS feature payload")
    parser.add_argument("--wakeword-payload", type=Path,
                        help="external SquashFS openWakeWord feature payload")
    parser.add_argument("--wakeword-payload-manifest", type=Path,
                        help="manifest for the external openWakeWord feature payload")
    parser.add_argument("--stt-payload", type=Path,
                        help="external SquashFS English streaming STT feature payload")
    parser.add_argument("--stt-payload-manifest", type=Path,
                        help="manifest for the external English STT feature payload")
    parser.add_argument("--boot-https-payload", type=Path,
                        help="verified assistant transport input for images without an assistant feature")
    parser.add_argument("--boot-https-payload-manifest", type=Path,
                        help="manifest for the build-time boot HTTPS transport input")
    parser.add_argument("--assistant-payload", type=Path,
                        help="external SquashFS streamed assistant feature payload")
    parser.add_argument("--assistant-payload-manifest", type=Path,
                        help="manifest for the external assistant feature payload")

    parser.add_argument("--ssh-enabled", action="store_true",
                        help="explicitly enable deferred WebUI-account SSH")
    parser.add_argument("--dropbear", type=Path,
                        help="static ARM32 Dropbear server with WebUI auth")
    parser.add_argument("--dropbearkey", type=Path,
                        help="static ARM32 Dropbear host-key utility")
    parser.add_argument("--scp", type=Path,
                        help="static ARM32 scp server-side transfer executable")

    parser.add_argument("--wmt-config-helper", type=Path,
                        help="reviewed static ARM32 configure-only WMT helper")
    parser.add_argument("--wmt-responder", type=Path,
                        help="reviewed static ARM32 Gate2 WMT responder")
    parser.add_argument("--wmt-bt-on", type=Path,
                        help="reviewed static ARM32 one-shot BT-only helper")
    parser.add_argument("--wmt-stock-compat", type=Path,
                        help="proven ARM32 stock-compatible configure-only helper")
    parser.add_argument("--wmt-launcher", type=Path,
                        help="proven ARM32 one-shot WMT command responder")
    parser.add_argument("--recovery-ap-binaries", type=Path,
                        help="directory of built static recovery-AP binaries (hostapd/dnsmasq/iw)")
    parser.add_argument("--recovery-ap-metadata", type=Path,
                        help="JSON metadata with the pinned SHA-256 of each recovery-AP binary")
    parser.add_argument("--wpa-supplicant", type=Path,
                        help="static ARM32 wpa_supplicant 2.10 client")
    parser.add_argument("--wpa-source-metadata", type=Path,
                        help="source/license metadata emitted by build_wpa_supplicant.sh")
    parser.add_argument("--wifi-config", type=Path,
                        help="build-local WPA profile; never committed to source")
    parser.add_argument("--qemu-arm", default="qemu-arm-static",
                        help="user-mode ARM emulator used to inventory pinned BusyBox applets")
    parser.add_argument("--zimage", type=Path, required=True)
    parser.add_argument("--expected-zimage-sha256", default=PROVEN_ZIMAGE_SHA256)
    parser.add_argument("--system-map", type=Path, required=True)
    parser.add_argument("--expected-system-map-sha256", default=PROVEN_SYSTEM_MAP_SHA256)
    parser.add_argument("--dtb", type=Path,
                        help="supplied pinned EVT DTB; omit only for the stock-DTB ADB parity stage")
    parser.add_argument("--expected-dtb-sha256")
    parser.add_argument("--ramdisk-address", type=parse_int, default=RAMDISK_ADDR)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ramdisk-output", type=Path)
    parser.add_argument("--manifest", type=Path)
    add_target_arguments(parser)
    args = parser.parse_args()
    validate_target_arguments(parser, args)

    connectivity_options = {
        "wmt_config_helper": args.wmt_config_helper,
        "wmt_responder": args.wmt_responder,
        "wmt_bt_on": args.wmt_bt_on,
        "wmt_stock_compat": args.wmt_stock_compat,
        "wmt_launcher": args.wmt_launcher,
    }
    connectivity_enabled = all(value is not None for value in connectivity_options.values())
    if any(value is not None for value in connectivity_options.values()) and not connectivity_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in connectivity_options.items() if value is None
        )
        raise SystemExit(f"ERROR: connectivity bundle is all-or-nothing; missing {missing}")
    if connectivity_enabled and not CONNECTIVITY_HELPERS:
        raise SystemExit("ERROR: connectivity helper identities have not been pinned")
    if (args.recovery_ap_binaries is None) != (args.recovery_ap_metadata is None):
        raise SystemExit(
            "ERROR: recovery-AP staging is all-or-nothing; supply "
            "--recovery-ap-binaries and --recovery-ap-metadata together"
        )
    # An AP bundle is only reachable once init's vendor-assets gate passes,
    # which requires the connectivity bundle's pinned WMT helpers and vendor
    # importer; staging the AP binaries alone would advertise a portal whose
    # wlan0 never appears.
    validate_recovery_ap_prerequisites(
        args.recovery_ap_binaries is not None, connectivity_enabled,
    )
    network_options = {
        "wpa_supplicant": args.wpa_supplicant,
        "wpa_source_metadata": args.wpa_source_metadata,
        "wifi_config": args.wifi_config,
    }
    network_enabled = all(value is not None for value in network_options.values())
    if any(value is not None for value in network_options.values()) and not network_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in network_options.items() if value is None
        )
        raise SystemExit(f"ERROR: network stack is all-or-nothing; missing {missing}")
    audio_tool_options = {
        "tinyplay": args.tinyplay,
        "tinycap": args.tinycap,
        "tinymix": args.tinymix,
    }
    audio_tools_enabled = all(value is not None for value in audio_tool_options.values())
    if any(value is not None for value in audio_tool_options.values()) and not audio_tools_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in audio_tool_options.items() if value is None
        )
        raise SystemExit(f"ERROR: audio tools are all-or-nothing; missing {missing}")
    if audio_tools_enabled and args.audio_probe is None:
        raise SystemExit("ERROR: audio tools require --audio-probe")

    ssh_options = {
        "dropbear": args.dropbear,
        "dropbearkey": args.dropbearkey,
        "scp": args.scp,
    }
    ssh_enabled = args.ssh_enabled
    if ssh_enabled and not all(value is not None for value in ssh_options.values()):
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in ssh_options.items() if value is None
        )
        raise SystemExit(f"ERROR: SSH bundle is explicitly enabled but missing {missing}")
    if not ssh_enabled and any(value is not None for value in ssh_options.values()):
        raise SystemExit("ERROR: SSH inputs require the explicit --ssh-enabled opt-in")

    ui_options = {
        "ui_bundle": args.ui_bundle,
        "ui_source": args.ui_source,
        "expected_ui_commit": args.expected_ui_commit,
        "expected_ui_diff_sha256": args.expected_ui_diff_sha256,
    }
    ui_enabled = args.ui_bundle is not None
    if ui_enabled and not all(value is not None for value in ui_options.values()):
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in ui_options.items() if value is None
        )
        raise SystemExit(f"ERROR: UI bundle is enabled but missing {missing}")
    if not ui_enabled and any(value is not None for value in ui_options.values()):
        raise SystemExit("ERROR: UI inputs require the explicit --ui-bundle opt-in")

    airplay_legacy_options = {
        "nqptp": args.nqptp,
        "shairport_sync": args.shairport_sync,
        "avahi_daemon": args.avahi_daemon,
        "dbus_daemon": args.dbus_daemon,
        "airplay_runtime": args.airplay_runtime,
    }
    airplay_payload_options = {
        "airplay_payload": args.airplay_payload,
        "airplay_payload_manifest": args.airplay_payload_manifest,
    }
    airplay_legacy_enabled = all(value is not None for value in airplay_legacy_options.values())
    airplay_payload_enabled = all(value is not None for value in airplay_payload_options.values())
    if any(value is not None for value in airplay_legacy_options.values()) and not airplay_legacy_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in airplay_legacy_options.items() if value is None
        )
        raise SystemExit(f"ERROR: AirPlay inputs are all-or-nothing; missing {missing}")
    if any(value is not None for value in airplay_payload_options.values()) and not airplay_payload_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in airplay_payload_options.items() if value is None
        )
        raise SystemExit(f"ERROR: AirPlay payload inputs are all-or-nothing; missing {missing}")
    if airplay_legacy_enabled and airplay_payload_enabled:
        raise SystemExit("ERROR: choose embedded AirPlay assets or an external feature payload, not both")
    tts_payload_options = {
        "tts_payload": args.tts_payload,
        "tts_payload_manifest": args.tts_payload_manifest,
    }
    tts_payload_enabled = all(value is not None for value in tts_payload_options.values())
    if any(value is not None for value in tts_payload_options.values()) and not tts_payload_enabled:
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in tts_payload_options.items() if value is None
        )
        raise SystemExit(f"ERROR: TTS payload inputs are all-or-nothing; missing {missing}")
    wakeword_payload_options = {
        "wakeword_payload": args.wakeword_payload,
        "wakeword_payload_manifest": args.wakeword_payload_manifest,
    }
    wakeword_payload_enabled = all(
        value is not None for value in wakeword_payload_options.values()
    )
    if (any(value is not None for value in wakeword_payload_options.values()) and
            not wakeword_payload_enabled):
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in wakeword_payload_options.items() if value is None
        )
        raise SystemExit(
            f"ERROR: wakeword payload inputs are all-or-nothing; missing {missing}"
        )
    stt_payload_options = {
        "stt_payload": args.stt_payload,
        "stt_payload_manifest": args.stt_payload_manifest,
    }
    stt_payload_enabled = all(
        value is not None for value in stt_payload_options.values()
    )
    if (any(value is not None for value in stt_payload_options.values()) and
            not stt_payload_enabled):
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in stt_payload_options.items() if value is None
        )
        raise SystemExit(
            f"ERROR: STT payload inputs are all-or-nothing; missing {missing}"
        )
    boot_https_payload = args.boot_https_payload or args.assistant_payload
    boot_https_manifest = args.boot_https_payload_manifest or args.assistant_payload_manifest
    if ((args.boot_https_payload is None) != (args.boot_https_payload_manifest is None)):
        raise SystemExit("ERROR: boot HTTPS payload and manifest inputs are all-or-nothing")
    if boot_https_payload is None or boot_https_manifest is None:
        raise SystemExit("ERROR: mandatory boot HTTPS transport input is missing")

    assistant_payload_options = {
        "assistant_payload": args.assistant_payload,
        "assistant_payload_manifest": args.assistant_payload_manifest,
    }
    assistant_payload_enabled = all(
        value is not None for value in assistant_payload_options.values()
    )
    if (any(value is not None for value in assistant_payload_options.values()) and
            not assistant_payload_enabled):
        missing = ", ".join(
            "--" + name.replace("_", "-")
            for name, value in assistant_payload_options.items() if value is None
        )
        raise SystemExit(
            "ERROR: assistant payload inputs are all-or-nothing; "
            f"missing {missing}"
        )

    if args.service_profile == "production" and args.mdns_runtime is None:
        # Shared discovery is boot-contained Platform infrastructure: it must
        # not be an optional feature-payload side effect, or an HA-selected
        # image would silently depend on the AirPlay payload again.
        raise SystemExit(
            "ERROR: the production service profile requires --mdns-runtime "
            "(boot-contained shared discovery runtime)"
        )
    if args.feature_policy == "exclude":
        if args.service_profile != "diagnostic":
            raise SystemExit("ERROR: feature exclusion requires the diagnostic service profile")
        if any((
            airplay_legacy_enabled, airplay_payload_enabled, tts_payload_enabled,
            wakeword_payload_enabled, stt_payload_enabled, assistant_payload_enabled,
        )):
            raise SystemExit("ERROR: feature payload inputs are forbidden by feature_policy=exclude")
    elif args.feature_policy == "redistributable":
        if args.service_profile != "production":
            raise SystemExit("ERROR: redistributable policy requires the production service profile")
        if not all((airplay_payload_enabled, tts_payload_enabled,
                    stt_payload_enabled, assistant_payload_enabled)):
            raise SystemExit(
                "ERROR: redistributable policy requires external AirPlay, TTS, STT, and assistant payloads"
            )
        if airplay_legacy_enabled:
            raise SystemExit("ERROR: embedded AirPlay assets are forbidden by feature_policy=redistributable")
        if wakeword_payload_enabled:
            raise SystemExit(
                "ERROR: wakeword payload inputs are forbidden by feature_policy=redistributable"
            )
    elif args.feature_policy == "community-noncommercial":
        if args.service_profile != "production":
            raise SystemExit(
                "ERROR: community-noncommercial policy requires the production service profile"
            )
        if not all((airplay_payload_enabled, tts_payload_enabled,
                    wakeword_payload_enabled, stt_payload_enabled,
                    assistant_payload_enabled)):
            raise SystemExit("ERROR: community-noncommercial policy requires external AirPlay, TTS, wakeword, STT, and assistant payloads")
        if airplay_legacy_enabled:
            raise SystemExit(
                "ERROR: embedded AirPlay assets are forbidden by "
                "feature_policy=community-noncommercial"
            )

    envelope = read(args.boot_envelope)
    canonical_envelope = generate_boot_envelope()
    if envelope != canonical_envelope:
        raise SystemExit("ERROR: supplied boot envelope is not the canonical generated envelope")
    if sha256(envelope) != BOOT_ENVELOPE_SHA256:
        raise SystemExit("ERROR: canonical boot envelope digest changed")
    zimage = read(args.zimage)
    require_hash("ARM32 zImage", zimage, args.expected_zimage_sha256)
    system_map = read(args.system_map)
    require_hash("ARM32 System.map", system_map, args.expected_system_map_sha256)
    raw_dtb, dtb_origin = extract_or_read_dtb(envelope, args.dtb, args.expected_dtb_sha256)
    verify_target_dtb(args.target, args.dtb)
    qemu_arm = shutil.which(args.qemu_arm)
    if qemu_arm is None:
        raise SystemExit(f"ERROR: ARM user-mode emulator not found: {args.qemu_arm}")

    output = args.output.resolve()
    ramdisk_output = (args.ramdisk_output or output.with_suffix(".ramdisk.cpio.xz")).resolve()
    manifest_output = (args.manifest or output.with_suffix(".manifest.json")).resolve()
    for path in (output, ramdisk_output, manifest_output):
        if path.exists():
            raise SystemExit(f"ERROR: refusing to overwrite {path}")
        path.parent.mkdir(parents=True, exist_ok=True)

    manifest: dict[str, object] = {
        "schema_version": 2,
        "name": "libreecho-mt8163-arm32-v97-recovery",
        "status": "PREPARED_NOT_FLASHED",
        "inputs": {
            "boot_envelope": {"path": str(args.boot_envelope.resolve()), "sha256": sha256(envelope)},
            "zimage": {"path": str(args.zimage.resolve()), "sha256": args.expected_zimage_sha256},
            "system_map": {
                "path": str(args.system_map.resolve()),
                "sha256": args.expected_system_map_sha256,
            },
            "dtb_origin": dtb_origin,
            "dtb_raw_sha256": sha256(raw_dtb),
            "dtb_raw_size": len(raw_dtb),
        },
        "connectivity": {
            "id": CONNECTIVITY_BUNDLE_ID,
            "enabled": False,
            "activation": "manual-gates-only",
            "autostart": False,
            "files": {},
            "helpers": {},
            "symlinks": {},
        },
        "network": {
            "enabled": False,
            "activation": "passive-until-profile-is-supplied",
        },
        "audio": {
            "enabled": False,
            "activation": "manual-only",
            "probe": {},
            "tools": {},
        },
        "network_tools": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
            "tools": {},
        },
        "ssh": {
            "enabled": False,
            "activation": "saved-ssh-setting-and-webui-users",
            "autostart": False,
            "authentication": "webui-users-sha256",
            "account_source": "/data/libreecho/config/users",
            "privilege_policy": "non-root-ephemeral-users",
            "public_key_auth": False,
            "root_login": False,
            "host_keys": "persistent-/data/libreecho/config/ssh-host-ed25519-key",
            "files": {},
        },
        "ui": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
            "hardware_ownership": "existing-control-plane",
            "files": {},
        },
        "mdns": {
            "enabled": False,
            "component": "libreecho-mdns",
            "activation": "manual-only",
            "autostart": False,
            "ownership": "platform-boot-contained",
            "discovery": "shared-avahi-dbus",
            "protocol": "mdns",
            "feature_payload_dependency": False,
            "airplay_payload_dependency": False,
            "single_responder": True,
            "runtime_dirs": {},
            "files": {},
        },
        "airplay": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
            "protocol": "airplay2",
            "audio_transport": "shairport-pipe-to-shared-priority-engine",
            "tinyalsa_pcm": "hw:0,23",
            "runtime": {},
        },
        "tts": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
        },
        "wakeword": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
        },
        "stt": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
        },
        "assistant": {
            "enabled": False,
            "activation": "manual-only",
            "autostart": False,
        },
    }
    overlay = Path(__file__).resolve().parent / "initramfs"
    with tempfile.TemporaryDirectory(prefix="libreecho-arm32-initramfs-") as temporary:
        stage = Path(temporary)
        copy_adbd(args.adbd.resolve(), args.adbd_source_metadata.resolve(), stage, manifest,
                  args.update_channel)
        add_overlay(
            stage, overlay, args.busybox.resolve(), args.musl_loader.resolve(),
            args.expected_busybox_sha256, args.expected_musl_loader_sha256,
            qemu_arm, manifest,
        )
        add_ota_tools(
            stage, args.bootctl.resolve(), args.update_verifier.resolve(),
            args.ota_public_key.resolve(), args.image_profile,
            args.service_profile, args.feature_policy, args.update_channel, manifest,
            args.target, args.target_descriptor_sha256,
        )
        if args.audio_probe is not None:
            add_audio_probe(stage, args.audio_probe.resolve(), manifest)
        if audio_tools_enabled:
            add_audio_tools(
                stage, args.tinyplay.resolve(), args.tinycap.resolve(),
                args.tinymix.resolve(), manifest,
            )
        if args.iwconfig is not None:
            if args.iwconfig_source_metadata is None:
                raise SystemExit("ERROR: iwconfig source metadata is required")
            add_network_tools(
                stage, args.iwconfig.resolve(),
                args.iwconfig_source_metadata.resolve(), manifest,
            )
        if ui_enabled:
            add_ui_bundle(
                stage, args.ui_bundle.resolve(), args.ui_source.resolve(),
                args.expected_ui_commit, args.expected_ui_diff_sha256, manifest,
            )
        if args.mdns_runtime is not None:
            add_mdns_runtime(stage, args.mdns_runtime.resolve(), manifest)
        if airplay_payload_enabled:
            add_airplay_external_payload(
                args.airplay_payload.resolve(), args.airplay_payload_manifest.resolve(), manifest,
            )
        elif airplay_legacy_enabled:
            add_airplay_bundle(
                stage, args.nqptp.resolve(), args.shairport_sync.resolve(),
                args.avahi_daemon.resolve(), args.dbus_daemon.resolve(),
                args.airplay_runtime.resolve(), manifest,
            )
        if tts_payload_enabled:
            add_tts_external_payload(
                args.tts_payload.resolve(), args.tts_payload_manifest.resolve(), manifest,
            )
        if wakeword_payload_enabled:
            add_wakeword_external_payload(
                args.wakeword_payload.resolve(),
                args.wakeword_payload_manifest.resolve(),
                manifest,
            )
        if stt_payload_enabled:
            add_stt_external_payload(
                args.stt_payload.resolve(),
                args.stt_payload_manifest.resolve(),
                manifest,
            )
        if assistant_payload_enabled:
            add_assistant_external_payload(
                args.assistant_payload.resolve(),
                args.assistant_payload_manifest.resolve(),
                manifest,
            )

        if ssh_enabled:
            add_ssh_bundle(
                stage, args.dropbear.resolve(), args.dropbearkey.resolve(),
                args.scp.resolve(), manifest,
            )
        if connectivity_enabled:
            add_connectivity_bundle(
                stage, {
                    "wmt_config_helper": args.wmt_config_helper.absolute(),
                    "wmt_responder": args.wmt_responder.absolute(),
                    "wmt_bt_on": args.wmt_bt_on.absolute(),
                    "wmt_stock_compat": args.wmt_stock_compat.absolute(),
                    "wmt_launcher": args.wmt_launcher.absolute(),
                },
                manifest,
            )
        if args.recovery_ap_binaries is not None and args.recovery_ap_metadata is not None:
            add_recovery_ap_bundle(
                stage,
                {
                    name: (args.recovery_ap_binaries / name).resolve()
                    for name in RECOVERY_AP_BINARIES
                },
                args.recovery_ap_metadata.resolve(),
                manifest,
            )
        if network_enabled:
            add_network_bundle(
                stage, args.wpa_supplicant.resolve(), args.wpa_source_metadata.resolve(),
                args.wifi_config.resolve(), manifest,
            )
        add_boot_https_transport(
            stage, boot_https_payload, boot_https_manifest, manifest, args.qemu_arm,
        )
        # Issue #441: name this exact kernel + DTB + initramfs so the updater can
        # prove the running image is the one it installed.  The id covers the
        # initramfs as built without the id file itself.
        boot_image_id = sha256(zimage + raw_dtb + build_cpio(stage, 0))
        boot_id_file = stage / BOOT_IMAGE_ID_PATH
        boot_id_file.write_text(boot_image_id + "\n")
        boot_id_file.chmod(0o644)
        validate_stage(stage)
        cpio = build_cpio(stage, 0)
    ramdisk = compress_ramdisk(cpio)
    if lzma.decompress(ramdisk, format=lzma.FORMAT_XZ) != cpio:
        raise SystemExit("ERROR: deterministic xz round trip failed")

    boot, package_record = package_boot(
        envelope, zimage, ramdisk, raw_dtb, args.ramdisk_address,
        args.system_map.resolve(), boot_image_id,
    )
    ramdisk_output.write_bytes(ramdisk)
    output.write_bytes(boot)
    manifest["initramfs"] = {
        "cpio_sha256": sha256(cpio),
        "cpio_size": len(cpio),
        "compression": RAMDISK_COMPRESSION,
        "ramdisk_sha256": sha256(ramdisk),
        "ramdisk_size": len(ramdisk),
        "path": str(ramdisk_output),
    }
    manifest["package"] = package_record
    manifest["output"] = {"path": str(output), "sha256": sha256(boot), "size": len(boot),
                          "boot_image_id": boot_image_id}
    manifest_output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    print(f"boot_image={output}")
    print(f"boot_sha256={sha256(boot)}")
    print(f"ramdisk={ramdisk_output}")
    print(f"ramdisk_sha256={sha256(ramdisk)}")
    print(f"manifest={manifest_output}")
    print("status=PREPARED_NOT_FLASHED")


if __name__ == "__main__":
    main()
