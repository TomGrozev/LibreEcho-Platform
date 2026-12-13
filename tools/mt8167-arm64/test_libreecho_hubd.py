#!/usr/bin/env python3
"""Host tests for the libreecho-hubd init script.

The script runs unmodified under sh with every board-facing path overridden:
the EFR32 tool is a fake script that logs its calls, the stock partitions are
directories found through a fake /sys/class/block, and mount/umount are fakes.
No board, no real firmware.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "hub" / "libreecho-hubd"

STATUS_KEYS = {"mode", "state", "firmware", "message", "stock_backup",
               "stock_sha256", "bridge_port", "updated"}
GOOD = b"GBLOK stock firmware stand-in\n"

FAKE_EFR32 = r"""#!/bin/sh
# Fake lidar-efr32.  Behaviour comes from files in $FAKE:
#   probe_seq: one answer per line, consumed in order, the last one repeats
#   rcp: when present, `version` answers like an OpenThread RCP
cmd=$1
echo "$*" >> "$FAKE/calls.log"
case "$cmd" in
    gbl-check)
        grep -q GBLOK "$2" 2>/dev/null || { echo "bad gbl" >&2; exit 1; }
        exit 0 ;;
    probe)
        n=$(cat "$FAKE/probe_n" 2>/dev/null || echo 0)
        n=$((n + 1)); echo "$n" > "$FAKE/probe_n"
        total=$(wc -l < "$FAKE/probe_seq")
        [ "$n" -gt "$total" ] && n=$total
        sed -n "${n}p" "$FAKE/probe_seq"
        exit 0 ;;
    version)
        [ -e "$FAKE/rcp" ] && echo 7e8106024f50454e544852454144 
        exit 0 ;;
    flash)
        [ -e "$FAKE/flash_fails" ] && exit 1
        exit 0 ;;
    bridge)
        echo "${LIDAR_EFR32_MAP-unset}" > "$FAKE/bridge_map"
        exec sleep 300 ;;
    run)
        exec sleep 300 ;;
esac
exit 2
"""

FAKE_MOUNT = r"""#!/bin/sh
# fake mount -o ro <device-dir> <mountpoint>
echo "mount $*" >> "$FAKE/mounts.log"
cp -a "$3"/. "$4"/
"""

FAKE_UMOUNT = r"""#!/bin/sh
echo "umount $*" >> "$FAKE/mounts.log"
rm -rf "$1"/* "$1"/.[!.]* 2>/dev/null
exit 0
"""


class HubdTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        r = self.root
        for name in ("fake", "run", "fw", "sys", "dev", "mnt"):
            (r / name).mkdir()
        self.fake = r / "fake"
        self.write_exec(r / "efr32", FAKE_EFR32)
        self.write_exec(r / "mount", FAKE_MOUNT)
        self.write_exec(r / "umount", FAKE_UMOUNT)
        self.write_exec(r / "otbr-agent", "#!/bin/sh\nexec sleep 300\n")
        self.config = r / "web-config.json"
        self.status = r / "run" / "hub-status.json"
        self.fw = r / "fw"
        self.probe_seq("none")
        self.addCleanup(self.run_script, "stop")

    # ---- helpers ------------------------------------------------------

    def write_exec(self, path: Path, text: str):
        path.write_text(text)
        path.chmod(0o755)

    def probe_seq(self, *answers: str):
        (self.fake / "probe_seq").write_text("\n".join(answers) + "\n")
        (self.fake / "probe_n").unlink(missing_ok=True)

    def settings(self, **values):
        self.config.write_text(json.dumps(values))

    def add_partition(self, partname: str, devname: str, gbl: bytes | None,
                      rel: str = "system/vendor/firmware/silabs/xncp-fw.gbl"):
        block = self.root / "sys" / devname
        block.mkdir()
        (block / "uevent").write_text(
            f"MAJOR=179\nMINOR=5\nDEVNAME={devname}\nPARTN=5\nPARTNAME={partname}\n")
        device = self.root / "dev" / devname
        device.mkdir()
        if gbl is not None:
            target = device / rel
            target.parent.mkdir(parents=True)
            target.write_bytes(gbl)

    def env(self, **extra):
        r = self.root
        env = dict(
            os.environ,
            FAKE=str(self.fake), CONFIG=str(self.config), FW_DIR=str(self.fw),
            STATUS=str(self.status), RUN_DIR=str(r / "run"),
            ZIGBEE_MAP=str(r / "run" / "zigbee-map.json"),
            LOGFILE=str(r / "hubd.log"), STATE=str(r / "thread"),
            EFR32=str(r / "efr32"), DAEMON=str(r / "otbr-agent"),
            SSD="no-such-start-stop-daemon",
            SYS_BLOCK=str(r / "sys"), DEV_DIR=str(r / "dev"),
            MOUNT_CMD=str(r / "mount"), UMOUNT_CMD=str(r / "umount"),
            STOCK_MNT=str(r / "mnt"),
            MDNS_INIT=str(r / "no-mdnsd"),
            MDNS_BUS_SOCKET=str(r / "no-bus"),
            MDNS_START_TIMEOUT="0",
        )
        env.update(extra)
        return env

    def run_script(self, action="start", **extra):
        proc = subprocess.run(["sh", str(SCRIPT), action], env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)
        if action == "stop":
            self.kill_stragglers()
        return proc

    def kill_stragglers(self):
        for pidfile in (self.root / "run").glob("libreecho-hubd*.pid"):
            try:
                os.kill(int(pidfile.read_text().split()[0]), signal.SIGKILL)
            except (OSError, ValueError, IndexError):
                pass

    def calls(self):
        path = self.fake / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def called(self, verb):
        return [c for c in self.calls() if c.split()[0] == verb]

    def read_status(self):
        data = json.loads(self.status.read_text())
        self.assertEqual(set(data), STATUS_KEYS)
        return data

    def seed_backup(self, data=GOOD):
        (self.fw / "stock-zigbee.gbl").write_bytes(data)
        (self.fw / "stock-zigbee.gbl.sha256").write_text(
            hashlib.sha256(data).hexdigest() + "\n")

    # ---- stock backup ---------------------------------------------------

    def test_backup_is_created_from_the_first_valid_stock_partition(self):
        self.add_partition("system_a", "mmcblk0p20", b"corrupt, no marker")
        self.add_partition("system_b", "mmcblk0p21", GOOD)
        self.add_partition("userdata", "mmcblk0p30", GOOD)
        self.settings(radio="off")
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        backup = self.fw / "stock-zigbee.gbl"
        self.assertEqual(backup.read_bytes(), GOOD)
        digest = hashlib.sha256(GOOD).hexdigest()
        self.assertEqual((self.fw / "stock-zigbee.gbl.sha256").read_text().strip(), digest)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.fw / "stock-zigbee.gbl.sha256").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.fw.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in self.fw.iterdir() if ".tmp" in p.name], [])
        mounts = (self.fake / "mounts.log").read_text().splitlines()
        self.assertEqual(sum(m.startswith("mount ") for m in mounts), 2)
        self.assertEqual(sum(m.startswith("umount ") for m in mounts), 2)
        self.assertIn("mmcblk0p20", mounts[0])
        self.assertNotIn("mmcblk0p30", " ".join(mounts))
        self.assertEqual(list((self.root / "mnt").iterdir()), [])
        status = self.read_status()
        self.assertTrue(status["stock_backup"])
        self.assertEqual(status["stock_sha256"], digest)

    def test_existing_valid_backup_is_not_remounted(self):
        self.seed_backup()
        self.add_partition("system_a", "mmcblk0p20", GOOD)
        self.settings(radio="off")
        self.run_script()
        self.assertFalse((self.fake / "mounts.log").exists())
        self.assertTrue(self.read_status()["stock_backup"])

    def test_corrupt_backup_is_replaced(self):
        self.seed_backup()
        (self.fw / "stock-zigbee.gbl.sha256").write_text("0" * 64 + "\n")
        self.add_partition("system_a", "mmcblk0p20", GOOD,
                           rel="vendor/firmware/silabs/xncp-fw.gbl")
        self.settings(radio="off")
        self.run_script()
        self.assertTrue(self.read_status()["stock_backup"])
        self.assertEqual((self.fw / "stock-zigbee.gbl.sha256").read_text().strip(),
                         hashlib.sha256(GOOD).hexdigest())

    def test_unmounts_even_when_the_partition_has_no_firmware(self):
        self.add_partition("system_a", "mmcblk0p20", None)
        self.settings(radio="off")
        self.run_script()
        mounts = (self.fake / "mounts.log").read_text().splitlines()
        self.assertEqual(sum(m.startswith("mount ") for m in mounts),
                         sum(m.startswith("umount ") for m in mounts))
        self.assertFalse((self.fw / "stock-zigbee.gbl").exists())
        self.assertFalse(self.read_status()["stock_backup"])

    # ---- safety rule ----------------------------------------------------

    def test_no_backup_means_no_flash_and_an_error_state(self):
        self.probe_seq("openthread", "ezsp")
        for mode in ("zigbee", "thread"):
            self.settings(radio=mode)
            (self.fake / "calls.log").unlink(missing_ok=True)
            proc = self.run_script()
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(self.called("flash"), [], mode)
            self.assertEqual(self.called("run"), [], mode)
            self.assertEqual(self.called("bridge"), [], mode)
            status = self.read_status()
            self.assertEqual(status["mode"], mode)
            self.assertEqual(status["state"], "error")
            self.assertEqual(status["firmware"], "untouched")
            self.assertEqual(status["message"], "stock firmware not backed up")
            self.assertFalse(status["stock_backup"])
            self.assertEqual(status["stock_sha256"], "")

    # ---- off ------------------------------------------------------------

    def test_off_and_legacy_none_leave_the_radio_alone(self):
        self.seed_backup()
        for value in ("off", "none", "wibble"):
            self.settings(radio=value)
            proc = self.run_script()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for verb in ("run", "flash", "probe", "version", "bridge"):
                self.assertEqual(self.called(verb), [], value)
            status = self.read_status()
            self.assertEqual((status["mode"], status["state"], status["firmware"]),
                             ("off", "off", "untouched"))
            self.assertIsNone(status["bridge_port"])
            self.assertEqual(list((self.root / "run").glob("libreecho-hubd*.pid")), [])

    def test_missing_config_is_off(self):
        self.seed_backup()
        self.run_script()
        self.assertEqual(self.read_status()["mode"], "off")
        self.assertEqual(self.called("flash"), [])

    # ---- zigbee ---------------------------------------------------------

    def test_zigbee_with_ezsp_already_answering_keeps_the_firmware(self):
        self.seed_backup()
        self.probe_seq("ezsp")
        self.settings(radio="zigbee", radio_zigbee_port=7001)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.called("flash"), [])
        self.assertEqual(self.called("run"), ["run"])
        self.assertEqual(self.called("bridge"), ["bridge 7001"])
        status = self.read_status()
        self.assertEqual((status["mode"], status["state"], status["firmware"]),
                         ("zigbee", "running", "zigbee-ncp"))
        self.assertEqual(status["bridge_port"], 7001)
        self.assertTrue(status["stock_backup"])
        self.assertTrue(isinstance(status["updated"], int) and status["updated"] > 0)
        # holder first, then probe, then bridge
        verbs = [c.split()[0] for c in self.calls() if c.split()[0] != "gbl-check"]
        self.assertEqual(verbs, ["run", "probe", "bridge"])

    def test_zigbee_map_is_handed_to_the_bridge_and_cleared(self):
        mapfile = self.root / "run" / "zigbee-map.json"
        mapfile.write_text('{"stale": true}')
        (self.root / "run" / "zigbee-map.json.tmp").write_text("partial")
        self.seed_backup()
        self.probe_seq("ezsp")
        self.settings(radio="zigbee")
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # A map from an earlier run never survives into a new bridge.
        self.assertFalse(mapfile.exists())
        self.assertFalse((self.root / "run" / "zigbee-map.json.tmp").exists())
        deadline = time.time() + 5
        while not (self.fake / "bridge_map").exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual((self.fake / "bridge_map").read_text().strip(), str(mapfile))
        mapfile.write_text('{"format": 1}')
        self.run_script("stop")
        self.assertFalse(mapfile.exists())

    def test_zigbee_with_openthread_flashes_stock_then_bridges(self):
        self.seed_backup()
        self.probe_seq("openthread", "ezsp")
        self.settings(radio="zigbee")
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.called("flash"), [f"flash {self.fw}/stock-zigbee.gbl"])
        verbs = [c.split()[0] for c in self.calls() if c.split()[0] != "gbl-check"]
        self.assertEqual(verbs, ["run", "probe", "flash", "run", "probe", "bridge"])
        status = self.read_status()
        self.assertEqual((status["state"], status["firmware"], status["bridge_port"]),
                         ("running", "zigbee-ncp", 6638))

    def test_owner_zigbee_gbl_is_preferred_when_valid(self):
        self.seed_backup()
        (self.fw / "zigbee-ncp.gbl").write_bytes(b"GBLOK owner ncp\n")
        self.probe_seq("openthread", "ezsp")
        self.settings(radio="zigbee")
        self.run_script()
        self.assertEqual(self.called("flash"), [f"flash {self.fw}/zigbee-ncp.gbl"])

    def test_invalid_owner_zigbee_gbl_is_an_error_without_a_flash(self):
        self.seed_backup()
        (self.fw / "zigbee-ncp.gbl").write_bytes(b"junk")
        self.probe_seq("openthread", "ezsp")
        self.settings(radio="zigbee")
        proc = self.run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.called("flash"), [])
        self.assertEqual(self.read_status()["state"], "error")

    def test_zigbee_that_does_not_answer_after_flashing_is_an_error(self):
        self.seed_backup()
        self.probe_seq("none")
        self.settings(radio="zigbee")
        proc = self.run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(self.called("flash")), 1)
        self.assertEqual(self.called("bridge"), [])
        status = self.read_status()
        self.assertEqual(status["state"], "error")
        self.assertIsNone(status["bridge_port"])

    def test_zigbee_port_validation(self):
        self.seed_backup()
        self.probe_seq("ezsp")
        for raw, expected in ((1024, 1024), (65535, 65535), (80, 6638),
                              (70000, 6638), ('"x"', 6638)):
            (self.fake / "calls.log").unlink(missing_ok=True)
            self.run_script("stop")
            self.config.write_text('{"radio": "zigbee", "radio_zigbee_port": %s}' % raw)
            self.run_script()
            self.assertEqual(self.called("bridge"), [f"bridge {expected}"], raw)

    def test_zigbee_does_not_need_otbr_agent(self):
        self.seed_backup()
        self.probe_seq("ezsp")
        self.settings(radio="zigbee")
        proc = self.run_script(DAEMON=str(self.root / "missing-otbr-agent"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read_status()["state"], "running")

    def test_a_second_start_reports_already_running(self):
        self.seed_backup()
        self.probe_seq("ezsp")
        self.settings(radio="zigbee")
        self.run_script()
        again = self.run_script()
        self.assertIn("already running", again.stdout)
        self.assertEqual(len(self.called("bridge")), 1)
        self.assertEqual(self.run_script("status").returncode, 0)
        self.run_script("stop")
        self.assertEqual(self.run_script("status").returncode, 3)

    # ---- thread ---------------------------------------------------------

    def test_thread_missing_gbl_is_an_error_and_never_flashes(self):
        self.seed_backup()
        self.settings(radio="thread")
        proc = self.run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.called("flash"), [])
        status = self.read_status()
        self.assertEqual((status["mode"], status["state"]), ("thread", "error"))
        self.assertIn("lidar-ot-rcp.gbl", status["message"])
        self.assertEqual(list((self.root / "run").glob("libreecho-hubd-radio.pid")), [])

    def test_thread_with_a_valid_gbl_flashes_then_starts_the_agent(self):
        self.seed_backup()
        (self.fw / "lidar-ot-rcp.gbl").write_bytes(b"GBLOK rcp\n")
        self.settings(radio="thread")
        bus = self.root / "bus.sock"
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(bus))

        # The RCP answers only after the flash: flip the marker from the fake.
        self.write_exec(self.root / "efr32", FAKE_EFR32.replace(
            "    flash)\n", "    flash)\n        touch \"$FAKE/rcp\"\n"))
        self.write_exec(self.root / "mdnsd", "#!/bin/sh\nexit 0\n")
        proc = self.run_script(MDNS_BUS_SOCKET=str(bus), MDNS_INIT=str(self.root / "mdnsd"))
        self.assertEqual(proc.returncode, 0, (proc.stderr, self.status.read_text(), self.calls()))
        self.assertEqual(self.called("flash"), [f"flash {self.fw}/lidar-ot-rcp.gbl"])
        status = self.read_status()
        self.assertEqual((status["mode"], status["state"], status["firmware"]),
                         ("thread", "running", "openthread-rcp"))
        self.assertIsNone(status["bridge_port"])
        self.assertTrue((self.root / "run" / "libreecho-hubd.pid").exists())

    def test_thread_with_an_invalid_gbl_does_not_flash(self):
        self.seed_backup()
        (self.fw / "lidar-ot-rcp.gbl").write_bytes(b"junk")
        self.settings(radio="thread")
        self.run_script()
        self.assertEqual(self.called("flash"), [])
        self.assertEqual(self.read_status()["state"], "error")

    def test_thread_without_the_agent_reports_it(self):
        self.seed_backup()
        self.settings(radio="thread")
        self.run_script(DAEMON=str(self.root / "missing-otbr-agent"))
        status = self.read_status()
        self.assertEqual(status["state"], "error")
        self.assertIn("otbr-agent", status["message"])
        self.assertEqual(self.called("run"), [])

    # ---- status file ----------------------------------------------------

    def test_status_is_world_readable_and_written_atomically(self):
        self.seed_backup()
        self.settings(radio="off")
        self.run_script()
        self.assertEqual(stat.S_IMODE(self.status.stat().st_mode), 0o644)
        self.assertEqual([p.name for p in self.status.parent.iterdir()
                          if "tmp" in p.name], [])
        data = self.read_status()
        self.assertIsInstance(data["message"], str)
        self.assertIsInstance(data["stock_backup"], bool)
        self.assertIn(data["state"], ("off", "starting", "flashing", "running", "error"))
        self.assertIn(data["firmware"], ("zigbee-ncp", "openthread-rcp", "bootloader",
                                         "unknown", "untouched"))

    def test_status_message_is_capped_and_json_safe(self):
        self.seed_backup()
        self.settings(radio="off")
        long_text = 'x"y\\z\t' * 100
        # Drive write_status itself by sourcing the script up to its dispatcher.
        text = SCRIPT.read_text().split('case "${1:-}" in')[0]
        driver = self.root / "driver.sh"
        driver.write_text(text + 'write_status error unknown "$LONG"\n')
        env = self.env(LONG=long_text)
        subprocess.run(["sh", str(driver)], env=env, check=True)
        raw = self.status.read_bytes()
        self.assertLess(len(raw), 2048)
        data = json.loads(raw)
        self.assertLessEqual(len(data["message"]), 200)
        self.assertNotIn('"', data["message"])

    @unittest.skipUnless(shutil.which("busybox"), "busybox is not installed")
    def test_status_message_survives_busybox_applets(self):
        # The device runs hubd under BusyBox, whose tr lacks [:print:].  Run
        # write_status with only BusyBox applets on PATH and require the
        # message text itself to come through, not just to be JSON-safe.
        self.seed_backup()
        self.settings(radio="off")
        bin_dir = self.root / "bb"
        bin_dir.mkdir()
        busybox = shutil.which("busybox")
        for applet in ("tr", "cut", "sed", "date", "dirname", "mkdir", "chmod",
                       "mv", "rm", "cat", "printf", "grep"):
            (bin_dir / applet).symlink_to(busybox)
        text = SCRIPT.read_text().split('case "${1:-}" in')[0]
        driver = self.root / "driver.sh"
        driver.write_text(text + 'write_status off untouched "$MSG"\n')
        env = self.env(MSG='radio is off; the "EFR32" is\tleft alone',
                       PATH=str(bin_dir))
        subprocess.run([busybox, "sh", str(driver)], env=env, check=True)
        data = json.loads(self.status.read_bytes())
        self.assertEqual(data["message"], "radio is off; the EFR32 is left alone")

    def test_part_files_are_ignored_and_dir_is_created_0700(self):
        import shutil
        shutil.rmtree(self.fw)
        self.settings(radio="zigbee")
        self.probe_seq("ezsp")
        self.run_script()
        self.assertEqual(stat.S_IMODE(self.fw.stat().st_mode), 0o700)
        # A staged upload is never used as firmware.
        self.seed_backup()
        (self.fw / "zigbee-ncp.gbl.part").write_bytes(b"GBLOK partial")
        (self.fw / "lidar-ot-rcp.gbl.part").write_bytes(b"GBLOK partial")
        self.run_script("stop")
        self.probe_seq("openthread", "ezsp")
        (self.fake / "calls.log").unlink(missing_ok=True)
        self.run_script()
        self.assertEqual(self.called("flash"), [f"flash {self.fw}/stock-zigbee.gbl"])

    def test_script_has_no_unsupported_zigbee_refusal(self):
        text = SCRIPT.read_text()
        self.assertNotIn("zigbee is unsupported", text)


if __name__ == "__main__":
    unittest.main()
