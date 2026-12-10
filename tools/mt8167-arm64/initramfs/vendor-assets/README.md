# Lidar vendor assets

The firmware bytes are **not distributed** by LibreEcho. The image contains only
the shared importer, an import profile, expected source paths, byte counts and
SHA-256 identities. The image also ships the redistributable linux-firmware
MT7668 ROM patch under the two names the drivers request; that blob is pinned by
the builder and verifier, not by the vendor spec.

Everything here is product data. The shared importer in `tools/mt8163-arm32`
reads it only when the image ships `etc/libreecho/vendor-assets/import-profile`;
without that file it keeps the MT8163 default contract.

## Import profile

`import-profile` is rendered by `build_recovery_image.py` and staged beside the
spec. It has four `key=value` lines:

```
mode=product-per-unit-v1
bundle_id=lidar-mt7668-stock-v1
status_state=imported
verification=lidar-hash-pinned-ram-per-unit-calibration
```

`bundle_id` must name a spec file in the same directory. `status_state` and
`verification` are the strings the importer publishes in
`/run/libreecho/vendor-import.status` and on stdout. A malformed or unknown key
fails the import closed.

## Spec rows

Each `lidar-mt7668-stock-v*.tsv` file is one complete set (never mixed across
revisions). The importer mounts the owner's read-only `system_a` partition with
`nosuid,nodev,noexec`, reads the bounded `system/vendor/firmware` layout, and
matches against the shipped `lidar-mt7668-stock-v*.tsv` revisions. Every path
component must be a real directory; symlinks are never followed.

The two RAM codes are hash- and size-pinned per stock firmware build:

- **`lidar-mt7668-stock-v1.tsv`**:
  | target | bytes | SHA-256 |
  | --- | --- | --- |
  | `WIFI_RAM_CODE_MT7668.bin` | 459528 | `9240c5182c89bdd98bda2655e01053ef8ea06afd45d61cf6ada3f11d65956e7d` |
  | `WIFI_RAM_CODE2_SDIO_MT7668.bin` | 51816 | `35faff6a613fefcbe33a6f6d8df885be76c546f9e78ba8ab93056a816ad87254` |
- **`lidar-mt7668-stock-v2.tsv`** (`NS6554/4176N`, `NS6554/4156N`):
  | target | bytes | SHA-256 |
  | --- | --- | --- |
  | `WIFI_RAM_CODE_MT7668.bin` | 459400 | `835bb877683489933358866421a53baa0335755489f3b83f47041275f05ef050` |
  | `WIFI_RAM_CODE2_SDIO_MT7668.bin` | 51816 | `35faff6a613fefcbe33a6f6d8df885be76c546f9e78ba8ab93056a816ad87254` |

`EEPROM_MT7668.bin` (1024 bytes), `TxPwrLimit_MT76x8.dat` (1 B to 1 MiB) and
`wifi.cfg` (1 B to 64 KiB) contain per-unit calibration and MAC data, so their
rows start `per-unit|` and carry an exact count or a `MIN-MAX` range in the size
column. They are replaced atomically on every boot, so a repaired or
re-provisioned unit does not keep a stale table.

## No force or enrolment

A spec with any `per-unit|` row cannot be force-imported or enrolled: those rows
have no hash an enrolment could verify on a later boot. A force marker is
refused with `VENDOR_IMPORT_FORCE_PER_UNIT_UNSUPPORTED`, and a stock partition
that does not form the pinned set fails with `VENDOR_IMPORT_PRODUCT_SET_INVALID`.
There is no owner-local enrolment file for this product.

A successful import publishes `state=imported` and the profile's verification
string, then prints `VENDOR_IMPORT_PRODUCT_INSTALLED`.

## Redistribution

A compatibility hash does not grant redistribution rights. Do not add the
firmware, a stock filesystem, or an extracted stock boot image to this
repository, a release archive, CI artifacts, or public evidence. Device owners
and distributors remain responsible for confirming that their use of stock
firmware is permitted in their jurisdiction and under the terms applicable to
their device.
