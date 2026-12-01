#!/usr/bin/env python3
"""Lidar product hooks: the MT8167-only behaviour the shared plane sources.

The shared ARM32 control plane no longer contains the MT7668 radio paths; it
calls named hooks and falls back to its own default when a hook is absent.
These tests stage the real overlay hooks, source them exactly as libreecho-init
does, and drive the shared worker functions in a host sandbox.  Nothing here
runs on hardware.
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import build_recovery_image as builder

HERE = Path(__file__).resolve().parent
PLATFORM = HERE.parent
INIT = PLATFORM / "mt8163-arm32/initramfs/libreecho-init"
WIFI = PLATFORM / "mt8163-arm32/initramfs/libreecho-wifi"
HOOKS = HERE / "initramfs/hooks"

REPLACEMENTS = (
    ("/dev/wmtWifi", "$SB/dev/wmtWifi"),
    ("/sbin/wmt_stock_compat", "$SB/sbin/wmt_stock_compat"),
    ("/sbin/wmt_launcher", "$SB/sbin/wmt_launcher"),
    ("/sbin/libreecho-wifi", "$SB/sbin/libreecho-wifi"),
    ("/sys/class/net/wlan0", "$SB/sys/class/net/wlan0"),
    ("/run/libreecho", "$SB/run"),
    ("/tmp/wifi", "$SB/tmp/wifi"),
    ("/proc/mounts", "$SB/proc-mounts"),
    ("/etc/wifi/wpa_supplicant.conf", "$SB/etc/wifi/wpa_supplicant.conf"),
    ("/data/libreecho/config/wpa_supplicant.conf",
     "$SB/data/wpa_supplicant.conf"),
    ("/bin/busybox sh -c", "sh -c"),
)


def bind(body: str) -> str:
    for old, new in REPLACEMENTS:
        body = body.replace(old, new)
    return body


def function(text: str, name: str) -> str:
    start = text.index(name)
    return text[start:text.index("\n}\n", start) + len("\n}\n")]


def stub(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class LidarWorkerRadioPathTests(unittest.TestCase):
    """Lidar binds MT7668 from the SDIO function, never the WMT choreography."""

    def run_worker(self, *, recovery: bool, packaged_profile: bool,
                   entry: str = "sequence",
                   lidar_firmware: bool = True,
                   hci0: bool = False,
                   bt_bound: bool = True,
                   sdio: bool = True,
                   wlan0: bool = True,
                   bind_fails: bool = False) -> dict:
        init = INIT.read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("bin", "sbin", "dev", "etc/wifi", "run", "tmp",
                              "sys/class/net", "sys/class/bluetooth",
                              "sys/bus/sdio/drivers/mt7668_sdio",
                              "sys/bus/sdio/drivers/btmtksdio",
                              "lib/firmware/mediatek", "hooks"):
                (root / directory).mkdir(parents=True, exist_ok=True)
            names = {"wlan": "mmc2:0001:1", "bt": "mmc2:0001:2"}
            for name, device_id in (("wlan", "0x7608"), ("bt", "0x7668")):
                if not sdio:
                    continue
                device = root / "sys/bus/sdio/devices" / names[name]
                device.mkdir(parents=True, exist_ok=True)
                (device / "device").write_text(device_id + "\n")
            for relative in ("drivers/mt7668_sdio/bind",
                             "drivers/btmtksdio/bind",
                             "drivers/btmtksdio/unbind"):
                (root / "sys/bus/sdio" / relative).touch()
            if bind_fails:
                # A directory makes the bind write fail like a refused probe.
                bind_node = root / "sys/bus/sdio/drivers/mt7668_sdio/bind"
                bind_node.unlink()
                bind_node.mkdir()
            if bt_bound and sdio:
                (root / "sys/bus/sdio/drivers/btmtksdio" / names["bt"]).touch()
            if hci0:
                (root / "sys/class/bluetooth/hci0").touch()
            if lidar_firmware:
                for fw in ("WIFI_RAM_CODE_MT7668.bin",
                           "WIFI_RAM_CODE2_SDIO_MT7668.bin",
                           "mt7668_patch_e2_hdr.bin"):
                    (root / "lib/firmware" / fw).touch()
            (root / "proc-mounts").write_text(
                "rootfs / rootfs rw 0 0\nproc /proc proc rw 0 0\n")
            if packaged_profile:
                (root / "etc/wifi/wpa_supplicant.conf").write_text(
                    "ssid=test\n")
            # The driver registers wlan0 during the WMT/SDIO activation.
            if wlan0:
                (root / "sys/class/net/wlan0").touch()
            if recovery:
                (root / "run/recovery-mode").write_text(
                    "libreecho-recovery-v1\n")

            # The hooks are staged exactly as the builder ships them, with only
            # absolute paths rebound to the sandbox.
            for hook in sorted(HOOKS.iterdir()):
                (root / "hooks" / hook.name).write_text(bind(hook.read_text()))
                (root / "hooks" / hook.name).chmod(0o755)

            stub(root / "bin/busybox",
                 "#!/bin/sh\n"
                 "applet=$1\n"
                 "shift\n"
                 "case \"$applet\" in\n"
                 "    sleep)\n"
                 "        i=0\n"
                 "        while [ -n \"${FAKE_WAIT_PIDFILE:-}\" ] &&\n"
                 "              [ ! -f \"$FAKE_PIDFILE\" ] && [ \"$i\" -lt 200 ]; do\n"
                 "            sleep 0.01\n"
                 "            i=$((i + 1))\n"
                 "        done\n"
                 "        sleep 0.05\n"
                 "        exit 0\n"
                 "        ;;\n"
                 "    pidof)\n"
                 "        [ -f \"$FAKE_PIDFILE\" ] || exit 1\n"
                 "        cat \"$FAKE_PIDFILE\"\n"
                 "        exit 0\n"
                 "        ;;\n"
                 "    kill)\n"
                 "        if [ \"$1\" = \"-0\" ]; then\n"
                 "            [ -f \"$FAKE_PIDFILE\" ] || exit 1\n"
                 "        fi\n"
                 "        exit 0\n"
                 "        ;;\n"
                 "    timeout)\n"
                 "        shift\n"
                 "        exec \"$@\"\n"
                 "        ;;\n"
                 "    *)\n"
                 "        exec \"$(command -v \"$applet\")\" \"$@\"\n"
                 "        ;;\n"
                 "esac\n")
            stub(root / "sbin/wmt_stock_compat",
                 "#!/bin/sh\nprintf 'configure\\n' > \"$WMT_CONFIGURE_LOG\"\nexit 0\n")
            stub(root / "sbin/wmt_launcher",
                 "#!/bin/sh\nprintf '%s' \"$$\" > \"$FAKE_PIDFILE\"\n"
                 "i=0\nwhile [ ! -e \"$FAKE_WMTWIFI\" ] && [ \"$i\" -lt 400 ]; do\n"
                 "    sleep 0.01\n    i=$((i + 1))\ndone\nrm -f \"$FAKE_PIDFILE\"\nexit 0\n")
            stub(root / "sbin/libreecho-wifi",
                 "#!/bin/sh\nprintf 'conf=%s args=%s\\n' \"${WIFI_CONF:-}\" \"$*\""
                 " > \"$WIFI_CLIENT_LOG\"\nexit 0\n")

            functions = function(init, "le_hook()")
            functions += function(init, "recovery_owns_radio()")
            functions += bind(function(init, "start_wifi_network_sequence()"))
            call = "start_wifi_network_sequence"
            if entry == "activation":
                functions += bind(function(init, "wifi_worker_record_failure()"))
                functions += bind(function(init, "start_wifi_network()"))
                call = "start_wifi_network"

            script = (
                "SB=" + shlex.quote(str(root)) + "\n"
                "BB=$SB/bin/busybox\n"
                "export FAKE_PIDFILE=\"$SB/run/responder.pid\"\n"
                "export FAKE_WMTWIFI=\"$SB/dev/wmtWifi\"\n"
                "export FAKE_WAIT_PIDFILE=\n"
                "export WMT_CONFIGURE_LOG=\"$SB/wmt-configure.log\"\n"
                "export WIFI_CLIENT_LOG=\"$SB/client.log\"\n"
                "LE_HOOK_DIR=\"$SB/hooks\"\n"
                "TARGET_ID=lidar\n"
                "LIDAR_SDIO_ROOT=\"$SB/sys/bus/sdio\"\n"
                "LIDAR_BLUETOOTH_ROOT=\"$SB/sys/class/bluetooth\"\n"
                "LIDAR_FIRMWARE_ROOT=\"$SB/lib/firmware\"\n"
                "LIDAR_BT_WAIT=0\n"
                "PHYSICAL_RECOVERY_MARKER=\"$SB/run/recovery-mode\"\n"
                "RECOVERY_WLAN0_MARKER=\"$SB/run/wlan0-ready\"\n"
                "RECOVERY_WIFI_FAILED_MARKER=\"$SB/run/wifi-worker-failed\"\n"
                "VENDOR_ASSETS_OK=1\n"
                "log() { printf 'log:%s\\n' \"$1\"; }\n"
                "persist_failure_log() {\n"
                "    printf 'reason=%s\\n%s\\n' \"$1\" \"$2\" > \"$SB/failure-record\"\n"
                "    echo failure-1-1.log\n"
                "}\n"
                + functions
                + "\n" + call + "\nprintf 'worker_rc=%s\\n' \"$?\"\n")
            result = subprocess.run(["sh", "-c", script], capture_output=True,
                                    text=True, env=dict(os.environ))
            failed_marker = root / "run/wifi-worker-failed"
            wlan_bind = root / "sys/bus/sdio/drivers/mt7668_sdio/bind"
            record = root / "failure-record"
            return {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "rc": (result.stdout.strip().splitlines()[-1]
                       if result.stdout.strip() else ""),
                "wmt_configured": (root / "wmt-configure.log").exists(),
                "client_started": (root / "client.log").exists(),
                "wlan0_marker": (root / "run/wlan0-ready").exists(),
                "failed_marker": (failed_marker.read_text().strip()
                                  if failed_marker.exists() else ""),
                "wlan_bind": (wlan_bind.read_text()
                              if wlan_bind.is_file() else ""),
                "bt_bound": (root / "sys/bus/sdio/drivers/btmtksdio"
                             / names["bt"]).exists(),
                "bt_unbind": (root / "sys/bus/sdio/drivers/btmtksdio"
                              / "unbind").read_text(),
                "bt_rebind": (root / "sys/bus/sdio/drivers/btmtksdio"
                              / "bind").read_text(),
                "failure_record": record.read_text() if record.exists() else "",
            }

    def test_hci0_ready_binds_wlan_without_releasing_bluetooth(self) -> None:
        run = self.run_worker(recovery=False, packaged_profile=True, hci0=True)
        self.assertEqual(run["rc"], "worker_rc=0",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:lidar-bt-ready-before-wlan\n", run["stdout"])
        self.assertIn("log:lidar-wlan-bound:mmc2:0001:1\n", run["stdout"])
        self.assertEqual(run["wlan_bind"], "mmc2:0001:1")
        self.assertTrue(run["bt_bound"])
        self.assertEqual(run["bt_unbind"], "")
        self.assertEqual(run["bt_rebind"], "")
        self.assertFalse(run["wmt_configured"])
        self.assertTrue(run["client_started"])
        self.assertNotIn("lidar-bt-unbound", run["stdout"])

    def test_late_hci0_releases_bt_then_rebinds_after_wlan0(self) -> None:
        run = self.run_worker(recovery=False, packaged_profile=True, hci0=False)
        self.assertEqual(run["rc"], "worker_rc=0",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:lidar-bt-unbound-before-wlan\n", run["stdout"])
        self.assertEqual(run["bt_unbind"], "mmc2:0001:2")
        self.assertEqual(run["wlan_bind"], "mmc2:0001:1")
        self.assertEqual(run["bt_rebind"], "mmc2:0001:2")
        self.assertIn("log:lidar-bt-rebound-after-wlan:mmc2:0001:2\n",
                      run["stdout"])
        self.assertFalse(run["wmt_configured"])

    def test_wlan0_timeout_still_rebinds_bluetooth(self) -> None:
        # The post-activation hook runs from the timeout path too, and it must
        # find the released device in the /run file across the subshell.
        run = self.run_worker(recovery=False, packaged_profile=True,
                              hci0=False, wlan0=False)
        self.assertEqual(run["rc"], "worker_rc=1",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:wlan0-registration-timeout\n", run["stdout"])
        self.assertEqual(run["bt_unbind"], "mmc2:0001:2")
        self.assertEqual(run["bt_rebind"], "mmc2:0001:2")
        self.assertIn("log:lidar-bt-rebound-after-wlan:mmc2:0001:2\n",
                      run["stdout"])
        self.assertFalse(run["client_started"])

    def test_unbound_bluetooth_is_not_released_again(self) -> None:
        run = self.run_worker(recovery=False, packaged_profile=True,
                              hci0=False, bt_bound=False)
        self.assertEqual(run["rc"], "worker_rc=0",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:lidar-bt-not-bound-before-wlan\n", run["stdout"])
        self.assertEqual(run["bt_unbind"], "")
        self.assertEqual(run["bt_rebind"], "")
        self.assertEqual(run["wlan_bind"], "mmc2:0001:1")

    def test_missing_ram_code_is_exit_five(self) -> None:
        run = self.run_worker(recovery=False, packaged_profile=True,
                              entry="activation", lidar_firmware=False)
        self.assertEqual(run["rc"], "worker_rc=5",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:wifi-lidar-firmware-absent:"
                      "WIFI_RAM_CODE_MT7668.bin\n", run["stdout"])
        self.assertEqual(run["failed_marker"], "5")
        self.assertEqual(run["wlan_bind"], "")

    def test_missing_sdio_function_is_exit_six(self) -> None:
        run = self.run_worker(recovery=False, packaged_profile=True,
                              entry="activation", sdio=False)
        self.assertEqual(run["rc"], "worker_rc=6",
                         run["stdout"] + run["stderr"])
        self.assertIn("log:wifi-lidar-sdio-function-absent\n", run["stdout"])
        self.assertEqual(run["failed_marker"], "6")
        self.assertEqual(run["wlan_bind"], "")

    def test_refused_wlan_bind_persists_the_reason(self) -> None:
        # The rollback reboot wipes /tmp and the kernel ring, so the refusal
        # must reach the persistent failure record before the hook returns.
        run = self.run_worker(recovery=False, packaged_profile=True,
                              entry="activation", hci0=True, bind_fails=True)
        self.assertEqual(run["rc"], "worker_rc=7",
                         run["stdout"] + run["stderr"])
        self.assertEqual(run["failed_marker"], "7")
        self.assertTrue(run["failure_record"].startswith(
            "reason=wifi-lidar-bind-failed\n"), run["failure_record"])
        self.assertIn("Is a directory", run["failure_record"])
        self.assertIn("--- dmesg", run["failure_record"])
        self.assertIn("log:wifi-lidar-bind-failure-record:failure-1-1.log\n",
                      run["stdout"])

    def test_absent_hooks_leave_the_shared_default(self) -> None:
        # The same shared sequence with no hook directory must run the MT8163
        # choreography: the isolation contract, not just the Lidar path.
        init = INIT.read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("bin", "sbin", "dev", "etc/wifi", "run", "tmp",
                              "sys/class/net"):
                (root / directory).mkdir(parents=True, exist_ok=True)
            (root / "proc-mounts").write_text("rootfs / rootfs rw 0 0\n")
            (root / "etc/wifi/wpa_supplicant.conf").write_text("ssid=test\n")
            (root / "sys/class/net/wlan0").touch()
            stub(root / "bin/busybox",
                 "#!/bin/sh\napplet=$1\nshift\n"
                 "case \"$applet\" in\n"
                 "    sleep) \"$(command -v sleep)\" 0.05 ;;\n"
                 "    pidof) [ -f \"$FAKE_PIDFILE\" ] || exit 1; cat \"$FAKE_PIDFILE\"; exit 0 ;;\n"
                 "    kill) if [ \"$1\" = \"-0\" ]; then [ -f \"$FAKE_PIDFILE\" ] || exit 1; fi; exit 0 ;;\n"
                 "    timeout) shift; exec \"$@\" ;;\n"
                 "    *) exec \"$(command -v \"$applet\")\" \"$@\" ;;\n"
                 "esac\n")
            stub(root / "sbin/wmt_stock_compat",
                 "#!/bin/sh\nprintf 'configure\\n' > \"$WMT_CONFIGURE_LOG\"\nexit 0\n")
            stub(root / "sbin/wmt_launcher",
                 "#!/bin/sh\nprintf '%s' \"$$\" > \"$FAKE_PIDFILE\"\n"
                 "i=0\nwhile [ ! -e \"$FAKE_WMTWIFI\" ] && [ \"$i\" -lt 400 ]; do\n"
                 "    sleep 0.01\n    i=$((i + 1))\ndone\nrm -f \"$FAKE_PIDFILE\"\nexit 0\n")
            stub(root / "sbin/libreecho-wifi", "#!/bin/sh\nexit 0\n")
            functions = function(init, "le_hook()")
            functions += function(init, "recovery_owns_radio()")
            functions += bind(function(init, "start_wifi_network_sequence()"))
            script = (
                "SB=" + shlex.quote(str(root)) + "\n"
                "BB=$SB/bin/busybox\n"
                "export FAKE_PIDFILE=\"$SB/run/responder.pid\"\n"
                "export FAKE_WMTWIFI=\"$SB/dev/wmtWifi\"\n"
                "export WMT_CONFIGURE_LOG=\"$SB/wmt-configure.log\"\n"
                "LE_HOOK_DIR=\"$SB/no-hooks\"\n"
                "PHYSICAL_RECOVERY_MARKER=\"$SB/run/recovery-mode\"\n"
                "RECOVERY_WLAN0_MARKER=\"$SB/run/wlan0-ready\"\n"
                "RECOVERY_WIFI_FAILED_MARKER=\"$SB/run/wifi-worker-failed\"\n"
                "log() { printf 'log:%s\\n' \"$1\"; }\n"
                + functions
                + "\nstart_wifi_network_sequence\nprintf 'worker_rc=%s\\n' \"$?\"\n")
            result = subprocess.run(["sh", "-c", script], capture_output=True,
                                    text=True, env=dict(os.environ))
            self.assertEqual(result.stdout.strip().splitlines()[-1],
                             "worker_rc=0", result.stdout + result.stderr)
            self.assertTrue((root / "wmt-configure.log").exists())
            self.assertNotIn("lidar", result.stdout.lower())

    def test_radio_health_hook_reports_the_missing_interface(self) -> None:
        init = INIT.read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sys/class/net").mkdir(parents=True)
            hooks = root / "hooks"
            hooks.mkdir()
            (hooks / "radio-health").write_text(
                bind((HOOKS / "radio-health").read_text()))
            script = (
                "SB=" + shlex.quote(str(root)) + "\n"
                "LE_HOOK_DIR=\"$SB/hooks\"\n"
                "log() { :; }\n"
                + function(init, "le_hook()")
                + "\nle_hook radio-health\nprintf 'rc=%s\\n' \"$?\"\n")
            run = lambda: subprocess.run(
                ["sh", "-c", script], capture_output=True, text=True)
            absent = run()
            self.assertEqual(absent.stdout.strip(), "rc=2", absent.stderr)
            (root / "sys/class/net/wlan0").touch()
            present = run()
            self.assertEqual(present.stdout.strip(), "rc=0", present.stderr)
            shutil.rmtree(hooks)
            no_hook = run()
            self.assertEqual(no_hook.stdout.strip(), "rc=1", no_hook.stderr)

    def test_wifi_profile_repair_adds_bgscan(self) -> None:
        wifi = WIFI.read_text()
        hook = HOOKS / "wifi-profile-repair"
        # The hook is staged only into the Lidar image, so it must not gate
        # itself on the target descriptor.
        self.assertNotIn("TARGET_FILE", hook.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.write_text("network={\n    ssid=test\n}\n")
            hooks = root / "hooks"
            hooks.mkdir()
            (hooks / "wifi-profile-repair").write_text(hook.read_text())
            script = (
                "BB=\n"
                "CONF=" + shlex.quote(str(profile)) + "\n"
                "LE_HOOK_DIR=" + shlex.quote(str(hooks)) + "\n"
                "log() { printf 'log:%s\\n' \"$1\"; }\n"
                + function(wifi, "le_hook()")
                + "\nle_hook wifi-profile-repair || :\n")
            result = subprocess.run(["sh", "-c", script],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('bgscan="simple:30:-65:300"', profile.read_text())
            # A second run is a no-op: an existing bgscan line is respected.
            second = subprocess.run(["sh", "-c", script],
                                    capture_output=True, text=True)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(profile.read_text().count("bgscan="), 1)


class HookStagingTests(unittest.TestCase):
    def test_builder_stages_every_hook_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            manifest: dict[str, object] = {}
            builder.add_lidar_hooks(stage, manifest)
            self.assertEqual(set(manifest["hooks"]["files"]),
                             set(builder.LIDAR_HOOK_NAMES))
            for name in builder.LIDAR_HOOK_NAMES:
                staged = stage / builder.LIDAR_HOOK_IMAGE_DIR / name
                self.assertEqual(staged.read_bytes(),
                                 (HOOKS / name).read_bytes())
                self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o755)

    def test_builder_refuses_an_unexpected_hook_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hooks").mkdir()
            for name in builder.LIDAR_HOOK_NAMES:
                (root / "hooks" / name).write_text("return 0\n")
            (root / "hooks" / "stray").write_text("return 0\n")
            original = builder.LIDAR_HOOKS
            builder.LIDAR_HOOKS = root / "hooks"
            try:
                with self.assertRaises(builder.BuildError):
                    builder.add_lidar_hooks(root / "stage", {})
            finally:
                builder.LIDAR_HOOKS = original

    def test_shared_plane_has_no_radio_product_code(self):
        init = INIT.read_text()
        wifi = WIFI.read_text()
        for name in ("wireless-activate", "wireless-post-activate",
                     "radio-health", "radio-devnodes", "radio-service",
                     "wifi-profile-repair"):
            self.assertIn(f"le_hook {name}", init + wifi)
        for text in (init, wifi):
            for token in ("lidar_radio", "LIDAR_SDIO_ROOT", "wifi-lidar-",
                          "mt7668", "= lidar ]", "lidar_node_worker",
                          "start_thread_border_router", "thread-service",
                          "ttyS2"):
                self.assertNotIn(token, text)


class ThreaddRadioChoiceTests(unittest.TestCase):
    """The Thread service implements Thread only; zigbee fails closed visibly.

    The extracted functions are the shipped ones.  `log` and `is_running` are
    stubbed so the test observes what start_service decides without a board.
    """

    SCRIPT = HERE / "thread/libreecho-threadd"

    def run_start(self, config_text: str):
        text = self.SCRIPT.read_text()
        radio_choice = function(text, "radio_choice")
        start_service = function(text, "start_service")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "web-config.json"
            config.write_text(config_text)
            log_path = root / "threadd.log"
            pidfile = root / "threadd.pid"
            script = "\n".join((
                'log() { printf "%s\\n" "$*" >> "$LOG"; }',
                "is_running() { return 1; }",
                radio_choice,
                start_service,
                'choice=$(radio_choice)',
                'printf "choice=%s\\n" "$choice"',
                "start_service",
                'printf "rc=%s\\n" "$?"',
            ))
            env = dict(
                os.environ,
                CONFIG=str(config),
                DAEMON=str(root / "missing-otbr-agent"),
                PIDFILE=str(pidfile),
                STATE=str(root / "thread"),
                LOGFILE=str(root / "unused.log"),
                LOG=str(log_path),
            )
            proc = subprocess.run(("sh", "-c", script), env=env, text=True,
                                  capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            log = log_path.read_text() if log_path.exists() else ""
            return proc.stdout, log, pidfile.exists()

    def test_thread_reaches_the_agent_and_starts_nothing_without_it(self):
        out, log, pidfile = self.run_start('{"radio": "thread"}')
        self.assertIn("choice=thread", out)
        self.assertIn("otbr-agent is not on this image", log)
        self.assertFalse(pidfile)

    def test_none_leaves_the_radio_alone(self):
        out, log, pidfile = self.run_start('{"radio": "none"}')
        self.assertIn("choice=none", out)
        self.assertIn("radio choice is none", log)
        self.assertNotIn("otbr-agent", log)
        self.assertFalse(pidfile)

    def test_stored_zigbee_is_reported_unsupported_and_not_started(self):
        out, log, pidfile = self.run_start('{"radio": "zigbee"}')
        self.assertIn("choice=zigbee", out)
        self.assertIn("zigbee is unsupported", out)
        self.assertIn("zigbee is unsupported", log)
        self.assertNotIn("otbr-agent", log)
        self.assertFalse(pidfile)

    def test_an_unknown_value_fails_closed_to_none(self):
        out, log, pidfile = self.run_start('{"radio": "wibble"}')
        self.assertIn("choice=none", out)
        self.assertIn("radio choice is none", log)
        self.assertNotIn("otbr-agent", log)
        self.assertFalse(pidfile)

    def test_a_missing_config_defaults_to_none(self):
        out, log, pidfile = self.run_start("{}")
        self.assertIn("choice=none", out)
        self.assertIn("radio choice is none", log)
        self.assertFalse(pidfile)


if __name__ == "__main__":
    unittest.main()
