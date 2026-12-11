# MT8167 ARM64 profile

This profile builds LibreEcho images for the Echo Plus 2nd Gen ("Lidar"), which
runs an ARM64 kernel with the shared ARM32 userspace.  It contains the target
table, the ARM64 boot-envelope builder and verifier, the Lidar DTB verifier,
and the tests that pin the envelope.

The userspace sources, overlay and staging code stay in
`tools/mt8163-arm32/`.  The builder imports `copy_adbd`, `add_overlay`,
`validate_stage`, `build_cpio` and `compress_ramdisk` from that directory by
path.  Do not copy those files here.  The runtime userspace probes the
partition layout or reads `/etc/libreecho/target`; it never selects behaviour
with `uname`.

## Target

`libreecho_platform_targets.py` defines one target:

| field | value |
| --- | --- |
| target id | `lidar` |
| release slug | `lidar` |
| hardware profile | `lidar@1` |
| fastboot product | `LIDAR` |
| SoC | `mt8167` |
| userspace architecture | `armv7` |
| audio | Flat codec, `lidar` chain |

The table records all 16 GPT partitions from the live dump, including
`misc` 512 KiB at p8 and the absent recovery partition.

The builder renders `/etc/libreecho/audio-profile` (schema 1) from the target
table: flat codec, zero analogue and digital gain, stereo 48 kHz `s16_le`
playback, the 8-channel 16 kHz `s32_le` capture array
(`mic0..mic6,line-in`), and a separate stereo 48 kHz `s16_le` AEC PCM.  The UI
and the audio engine read the same file, and `wake word`/`agentd` stay enabled
because an audio profile is present.

The shared `init.rc` imports `/init.recovery.${ro.hardware}.rc`, so the overlay
keeps `ro.hardware=mt8163`; this is a userspace file-selection name, not a
board test. The board identity is `/etc/libreecho/target`.

## WLAN client

The MT7668 driver is mac80211/nl80211, so the profile stages a plain static
ARM32 `wpa_supplicant` 2.10 at `/sbin/wpa_supplicant` through
`--wpa-supplicant`. `libreecho-wifi` starts it against the profile selected by
`libreecho-init` (`/data/libreecho/config/wpa_supplicant.conf`, or the packaged
`/etc/wifi/wpa_supplicant.conf`), and `udhcpc` is the BusyBox applet. The
verifier rejects the member unless it is static ARM32 hard-float and matches
`--expected-wpa-supplicant-sha256`. MT8163's WMT connectivity bundle,
`--wifi-dtb` and `--audio-probe` remain refused.

## Boot envelope

The builder emits a generated boot envelope:

- 16 MiB Android v0 image, page size 2048, header version 0.
- kernel address `0x40080000`, ramdisk `0x44000000`, second `0x40F00000`,
  tags `0x4E000000`, os_version `0x0E04119C`.
- a v0 header generated from the published constants, with no stock header
  fields or name.
- MediaTek `KERNEL` header `0x58881688` around the payload, built from
  constants rather than a stock template.
- deterministic gzip of the raw ARM64 `Image`.
- the appended section is our tree alone, the same shape radar_puffin uses.
  LK finds the tree by scanning backwards for the FDT magic, so the builder
  refuses a tree that carries that byte run anywhere but offset 0.
- `/chosen linux,initrd-start` and `linux,initrd-end` from `ramdisk_addr` and
  the real ramdisk size.
- command line `bootopt=64S3,32N2,64N2 buildvariant=user`.  It never contains
  Amazon's `veritykeyid` or `lidar.autoreboot`, and `--cmdline-append` can add
  more text.
- zero trailer.  No stock certificate is carried over.

The build reads no stock bytes.  Whether LK accepts the command line without
`veritykeyid` is unverified on hardware; the host contract only pins the
generated text.

The builder refuses a kernel config with any `CONFIG_LIBREECHO_DEV*` set to
`y` or `m`.  The recovery marker driver resets both BCB slots on every boot,
which breaks A/B confirmation.

The builder also checks the physical layout.  The kernel end is
`0x40080000 + image_size`, where `image_size` is the ARM64 Image header field
at offset `0x10`.  That end must stay below the lowest `reserved-memory`
region in our DTB and below `ramdisk_addr`.  The ramdisk end must stay below
`tags_addr`.  No System.map is needed: an ARM64 `Image` states its loaded
extent in its own header, while the MT8163 `zImage` self-decompresses and had
to be bounded from symbols.  `image_size` normally includes BSS, so it is the
right bound.  A future kernel that lies in that field needs a new contract.

## Boot layouts and stores

`libreecho-bootctl` recognises three layouts.  It validates the Amonet contract
set first and unchanged, then the pinned MT8163 set, then the Lidar set, and
reports which one matched as `boot_layout=`.  Probing a layout the unit does not
use stays quiet, and a unit matching none fails closed with the Amonet contract
diagnostics.

The Echo Plus 2nd Gen GPT measured from the live unit has no wrapper partitions
and no `recovery` partition.  The stores are `boot_a` (`/dev/mmcblk0p10`, 32768
sectors) and `boot_b` (`/dev/mmcblk0p11`, 32768 sectors).  `misc`
(`/dev/mmcblk0p8`) is 1024 sectors, not 1025, and p12 is `swdl` at 65536 sectors
where the MT8163 GPT has `recovery`.  `persist` is p9 and `userdata` is p16.  The
Lidar table carries the shared userdata floor, 2137088 sectors, and
`partition_sectors_match` accepts the live GPT size anywhere from that floor to
33554432 sectors: 9647071 on the reviewed unit, 9974751 on the unit whose boot
areas are 4 MiB.

Lidar starts as `boot_store_mode=slotted` because whether its LK loads `boot_b`
for suffix B is not yet measured.  The decision lives in one entry of the
`partitions_lidar` table in `libreecho_bootctl.c`; a hardware result flips that
entry to `fixed-a` without touching the rest of the tool.  Lidar reports
`boot_layout=lidar`, `slot_a_image=/dev/mmcblk0p10`, and
`slot_b_image=/dev/mmcblk0p11`, with `wrapper_a=-` and `wrapper_b=-`.

The Amazon BCB is 7 bytes at offset `0x360` in `misc`: 1025 sectors on the
MT8163 layouts and 1024 on Lidar.

On Lidar, `/tmp/reboot.request` with the bootloader value takes a different
route from the MT8163 layouts.  `libreecho-bootctl reboot-bootloader` opens no
partition: it calls `sync()` and then
`reboot(LINUX_REBOOT_CMD_RESTART2, "bootloader")`.  The kernel exposes bit 2 of
the TOPRGU NONRST2 register through `syscon-reboot-mode` as that mode, and stock
LK enters fastboot when the bit survives the watchdog reset.  If the syscall
returns, the tool reports an error; a successful request never returns.

## Build

Inputs that are not in the repository must be supplied.  Component hashes are
required, not inferred.  Run this from the repository root:

```sh
python3 tools/mt8167-arm64/build_recovery_image.py \
  --kernel-image <obj>/arch/arm64/boot/Image \
  --kernel-config <linux-checkout>/arch/arm64/configs/mt8167_arm64_defconfig \
  --dtb <lidar.dtb> \
  --expected-dtb-sha256 <sha256> \
  --adbd <static-arm32-adbd> \
  --adbd-source-metadata <adbd-source-metadata.json> \
  --busybox <static-arm32-busybox> \
  --expected-busybox-sha256 <sha256> \
  --musl-loader <ld-musl-armhf.so.1> \
  --expected-musl-loader-sha256 <sha256> \
  --image-profile development \
  --service-profile diagnostic \
  --feature-policy preserve \
  --update-channel dev \
  --bootctl <static-arm32-libreecho-bootctl> \
  --update-verifier <static-arm32-libreecho-update-verify> \
  --ota-public-key <ota-public-key.hex> \
  --wifi-patch <mt7668pr2h.bin> \
  --wifi-licence <LICENCE.mediatek> \
  --qemu-arm <qemu-arm-static> \
  --output <out>/boot-lidar-recovery.img
```

The builder has one mode.  It generates the v0 header and the MediaTek
`KERNEL` header from the published constants, and appends our DTB as the only
tree, so the build reads no Amazon bytes.  The mode is recorded in the
manifest and the package DTB record (`constants-single-dtb`).  A one-tree
image is proven only for the PVT board ids until it boots on the unit.

Optional flags:

- `--cmdline-append TEXT` may repeat.  Each value is appended with one space.
- `--ramdisk-output PATH` defaults to the output name with
  `.ramdisk.cpio.xz`.
- `--manifest PATH` defaults to the output name with `.manifest.json`.
- `--target` defaults to `lidar`; `--target-descriptor-sha256` is recorded when
  Product supplies it.

The builder refuses to overwrite an existing output, ramdisk or manifest.
`--audio-probe`, `--wifi-dtb` and `--connectivity-bundle` are refused with an
explicit error because they are MT8163 payloads.

`--wifi-patch` and `--wifi-licence` are required.  The patch must be the
170990-byte linux-firmware `mt7668pr2h.bin` from tag `20261019`.  The builder
stages the same bytes as
`lib/firmware/mediatek/mt7668pr2h.bin` for the WLAN driver and
`lib/firmware/mt7668_patch_e2_hdr.bin` for `btmtksdio`, plus
`lib/firmware/LICENCE.mediatek` and the shipped
`etc/libreecho/vendor-assets/lidar-mt7668-stock-v1.tsv`, and records them in
`manifest['wifi_firmware']`.  The RAM codes and per-unit calibration come from
the owner's `system_a` at boot; they are never baked into the image.

UI and discovery inputs follow the shared MT8163 contract:

- `--ui-bundle PATH` opts in to the separately built UI.  It also requires
  `--ui-source`, `--expected-ui-commit` and `--expected-ui-diff-sha256`.
  Supplying any of those without `--ui-bundle` is refused.
- `--mdns-runtime PATH` stages the boot-contained shared Avahi/D-Bus runtime.
  `--service-profile production` requires it.

The smart home hub is Lidar-only, because only Lidar has the EFR32 radio:

- `--lidar-efr32 PATH` stages the radio tool and
  `/etc/init.d/libreecho-hubd.init`; that alone is enough for Zigbee mode.
  `--otbr-agent PATH` (optional, needs `--lidar-efr32`) adds the Thread border
  agent. Both are refused outside `--target lidar`.
- `libreecho-hubd` reads `radio` (`off`, `zigbee`, `thread`; the legacy `none`
  means `off`) and `radio_zigbee_port` (1024-65535, default 6638) from
  `/data/libreecho/config/web-config.json`. `off` leaves the radio alone.
  `zigbee` keeps or restores a Zigbee NCP and runs `lidar-efr32 bridge PORT`, a
  raw TCP<->UART relay. `thread` is the OpenThread RCP plus otbr-agent.
- No radio firmware is packaged. Every boot the service backs up the stock
  NCP GBL (`system_a`, then `system_b`, mounted read-only and found by
  `PARTNAME`) to `/data/libreecho/firmware/stock-zigbee.gbl` with a `.sha256`,
  and it never flashes the EFR32 without a valid backup. Owner payloads
  (`zigbee-ncp.gbl`, `lidar-ot-rcp.gbl`) live in the same directory; `*.part`
  files are UI staging and ignored. `lidar-efr32 gbl-check FILE` is the GBL
  validity check.
- State for the UI is written atomically to `/run/libreecho/hub-status.json`.
- `lidar-efr32 run` holds `RESET_N` high while a radio mode is active, because
  the line has no pull-up.
- otbr-agent publishes through the one Avahi/D-Bus responder that
  `/etc/init.d/libreecho-mdnsd.init` supervises. No private `dbus-daemon`,
  `avahi-daemon` or daemon config is staged: a second responder would race
  the shared one. `libreecho-init` starts the service after that responder is
  up, and only when the init entry is present.
- `manifest['hub']` records the payload. The verifier requires the staged
  members it lists, requires otbr-agent only when `thread_runtime` is true,
  and rejects a staged hub on an image whose manifest disables it or any
  `.gbl` file in the image.
- The MT8167-only inputs live here: the EFR32 tool source in `efr32/`, the hub init script in `hub/`, and the
  ot-br-posix source pin plus the static dependency and agent builders in
  `otbr/`.  The shared MT8163 tree carries none of them.

An `--image-profile ota` image must also pass `--ui-bundle`: its OTA health
probe runs `/usr/local/sbin/libreecho-web` and
`/etc/init.d/libreecho-web.init`, and only the UI bundle stages them.  The
builder calls `add_ui_bundle` and `add_mdns_runtime` from
`tools/mt8163-arm32/build_recovery_image.py` and records the same `ui` and
`mdns` manifest records the shared builder records.  With neither flag the
manifest keeps the disabled `ui` and `mdns` records.

The builder prints and records in the manifest the gzip kernel bytes, DTB
collection bytes, ramdisk bytes, used bytes and the free margin to 16 MiB.

## Verify

The verifier re-derives the envelope from the inputs and the manifest.  It
reads the appended tree, gzip kernel, ramdisk, command line, Android id,
trailer and manifest-driven initramfs.

```sh
python3 tools/mt8167-arm64/verify_recovery_image.py \
  --kernel-image <obj>/arch/arm64/boot/Image \
  --kernel-config <linux-checkout>/arch/arm64/configs/mt8167_arm64_defconfig \
  --dtb <lidar.dtb> \
  --expected-dtb-sha256 <sha256> \
  --ramdisk <out>/boot-lidar-recovery.ramdisk.cpio.xz \
  --manifest <out>/boot-lidar-recovery.manifest.json \
  --boot-image <out>/boot-lidar-recovery.img \
  --expected-boot-sha256 <sha256> \
  --expected-busybox-sha256 <sha256> \
  --expected-musl-loader-sha256 <sha256> \
  --expected-bootctl-sha256 <sha256> \
  --expected-update-verifier-sha256 <sha256> \
  --expected-ota-public-key-sha256 <sha256> \
  --image-profile development \
  --service-profile diagnostic \
  --feature-policy preserve \
  --update-channel dev
```

The verifier rejects an image whose appended tree is not our DTB, whose
manifest mode differs, or whose command line carries `veritykeyid`.  Pass the
same `--cmdline-append` values as the build.  The initramfs checks
reuse `parse_newc`, `decompress_ramdisk`, `elf_info`, `require_member`,
`validate_archive_tree`, `validate_symlinks`, `validate_ui` and `validate_mdns`
from the MT8163 verifier.

Optional verifier pins:

- `--expected-ui-manifest-sha256`, `--expected-ui-commit` and
  `--expected-ui-diff-sha256` require the staged UI bundle and pin its
  identities.  Without them a bundle staged in the image is rejected.
- `--expected-mdns-runtime-manifest-sha256` pins the staged shared mDNS
  runtime manifest.  The verifier still requires that runtime for
  `--service-profile production`.

Because the UI and mDNS member hashes come from the manifest, a one-byte
change to a staged UI or mDNS file fails verification.

## DTB contract

`verify_lidar_dtb.py` reads the flattened tree in Python and checks:

- the first root compatible starts with `amzn,lidar-`;
- the root compatible list contains `amzn,lidar-pvt`;
- the tree is at most `0x80000` bytes, the window LK copies to `tags_addr`;
- `/chosen` carries the 64-bit initrd start and end when the image is packed;
- a `syscon-reboot-mode` node exists with `offset = <0x24>`,
  `mask = <0x4>` and `mode-bootloader = <0x4>`, and its parent `reg` names
  `0x10007000`.

That node is how `reboot(LINUX_REBOOT_CMD_RESTART2, "bootloader")` sets
watchdog NONRST2 bit 2 across a reset, which makes stock LK enter fastboot.
No misc write is involved.

## Tests

The top-level suites run from this directory:

```sh
cd tools/mt8167-arm64
python3 -m unittest -v test_recovery_image_tools test_verify_lidar_dtb test_lidar_hooks test_lidar_shared_contracts test_audio_engine_lidar test_reboot_bootloader
```

The audio suite imports the Mt8163 contract and session harnesses by path
and compiles the shared engine with `-DLIBREECHO_TARGET_LIDAR`, so the Lidar
chain, profile keys and master curve are proven on the variant that ships
them. The Mt8163 suites keep the default engine and reject `speaker_chain=lidar`.

The tests compile synthetic DTBs with `dtc` and skip with a clear reason when
it is absent; set `LIDAR_DTC` to a preserved `dtc` binary to choose which one
they use.  CI installs `device-tree-compiler` and requires the image and DTB
cases to report `ok`.  They prove a builder round trip passes the independent
verifier, and that command-line, kernel, ramdisk, DTB and manifest tampering
fails it.  The firmware fixtures are synthetic and same-size, so the staging
and inventory contracts run without vendor bytes.

The MT8163 tests that provide the imported helpers must keep passing:

```sh
cd tools/mt8163-arm32
python3 -m unittest test_recovery_image_tools -q
```
