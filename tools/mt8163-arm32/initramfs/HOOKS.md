# Product hooks

The shared ARM32 control plane is product-neutral: it never tests a target id
to choose product behaviour.  Where a product needs different behaviour, the
image ships a named hook and the shared script calls it.

## Contract

- Hooks live in `/usr/local/lib/libreecho/hooks/<name>` (override the directory
  with `LE_HOOK_DIR` for tests).
- `le_hook NAME` is defined in `libreecho-init` and `libreecho-wifi`.  It
  returns 1 when the file is absent; otherwise it runs the file **in a
  subshell** and returns the file's status.  The subshell keeps a broken hook
  from ending PID 1, and it keeps `BB`, `log`, `CONF` and image policy
  available.  It does not inherit init's variables, so a hook that must pass
  state to a later hook writes a file, for example under `/run/libreecho`.
- Status 1 means "this image has no such hook".  Call sites fall back to the
  shared default on 1, so a present hook must never return 1 for a real
  outcome; pick another non-zero status.
- An absent hook is not a failure.  Hooks that report health return 0 for
  healthy and a distinct non-zero status for unhealthy.

## Shipped hooks

An image stages the hooks its product needs, from its profile's hook
directory.  Images that stage none keep the shared defaults.

| Hook | Called from | Product behaviour |
| --- | --- | --- |
| `wireless-activate` | `start_wifi_network_sequence`, before the client-profile gate | Activate the product wireless stack instead of the shared WMT sequence; a non-1 status replaces it. A product activation lets a boot with no client profile continue (first-boot setup needs wlan0 for its access point and scan); the client supplicant still starts only when a profile exists. |
| `wireless-post-activate` | `start_wifi_network_sequence`, after wlan0 exists | Resume a wireless function the activation hook released. |
| `wifi-profile-repair` | `libreecho-wifi start` | Add a roaming parameter to a client profile written before that parameter existed. |
| `vendor-import-ready` | `libreecho-init` vendor gate | Skip the MT8163 wmt-helper requirement for an importer that stages its own firmware layout. |
| `radio-health` | `ota-health` probe loop | A non-zero, non-1 status means the radio is unusable, so the slot is not confirmed. |
| `radio-devnodes` | boot, beside the audio and input node workers | Materialize product radio character devices the reduced ramdisk does not expose. Runs in the background. |
| `radio-service` | `start_ui_services`, after the shared discovery runtime | Start the staged product radio service (Lidar: `libreecho-hubd`, which handles off/zigbee/thread). |

`radio-health` is wrapped by `radio_health_failed()` so an absent hook leaves
the shared gate skipped.

Adding a hook name also means adding it to the image builder's hook-name
tuple; the builder refuses a hook directory whose names differ, and stages
each file `0755` with its digest recorded in the image manifest under `hooks`.
