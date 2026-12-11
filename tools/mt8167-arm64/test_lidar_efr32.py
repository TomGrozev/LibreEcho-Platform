#!/usr/bin/env python3
"""Host tests for the lidar-efr32 tool: gbl-check, probe and bridge.

The tool is compiled with the host gcc; the UART is a pty selected through
LIDAR_EFR32_UART.  No board, no real firmware: GBLs are synthesised here.
"""
from __future__ import annotations

import os
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "efr32" / "lidar-efr32.c"

TAG_HEADER = 0x03A617EB
TAG_PROG = 0xFE0101FE
TAG_END = 0xFC0404FC
TAG_ENC_INIT = 0xFA0606FA
TAG_ENC_DATA = 0xF90707F9


def tag(tag_id: int, payload: bytes) -> bytes:
    return struct.pack("<II", tag_id, len(payload)) + payload


def build_gbl(extra: bytes = b"", crc_delta: int = 0, trailing: bytes = b"") -> bytes:
    """HEADER + PROG (+extra tags) + END with the zlib CRC32 over all prior bytes."""
    body = tag(TAG_HEADER, struct.pack("<III", 0x03000000, 0, 0))
    body += tag(TAG_PROG, struct.pack("<I", 0x1000) + bytes(range(64)))
    body += extra
    body += struct.pack("<II", TAG_END, 4)
    crc = (zlib.crc32(body) + crc_delta) & 0xFFFFFFFF
    return body + struct.pack("<I", crc) + trailing


@unittest.skipUnless(shutil.which("gcc"), "needs a host C compiler")
class Efr32ToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls.tmp.name) / "lidar-efr32"
        subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-o",
                        str(cls.binary), str(SOURCE)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    # ---- gbl-check ----------------------------------------------------

    def check(self, data: bytes):
        path = Path(self.tmp.name) / "candidate.gbl"
        path.write_bytes(data)
        return subprocess.run([str(self.binary), "gbl-check", str(path)],
                              capture_output=True, text=True)

    def test_valid_gbl(self):
        result = self.check(build_gbl())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bad_crc(self):
        result = self.check(build_gbl(crc_delta=1))
        self.assertEqual(result.returncode, 1)
        self.assertIn("CRC32", result.stderr)

    def test_trailing_bytes(self):
        result = self.check(build_gbl(trailing=b"\x00"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("trailing", result.stderr)

    def test_encrypted_tags(self):
        for tag_id in (TAG_ENC_INIT, TAG_ENC_DATA):
            result = self.check(build_gbl(extra=tag(tag_id, b"\x00" * 16)))
            self.assertEqual(result.returncode, 1)
            self.assertIn("encrypted", result.stderr)

    def test_truncated(self):
        good = build_gbl()
        for cut in (len(good) - 1, len(good) - 4, len(good) - 12, 70):
            result = self.check(good[:cut])
            self.assertEqual(result.returncode, 1, cut)
            self.assertTrue(result.stderr, cut)

    def test_first_tag_must_be_header(self):
        body = tag(TAG_PROG, bytes(80)) + struct.pack("<II", TAG_END, 4)
        data = body + struct.pack("<I", zlib.crc32(body))
        result = self.check(data)
        self.assertEqual(result.returncode, 1)
        self.assertIn("HEADER", result.stderr)

    def test_size_limits_and_missing_file(self):
        self.assertEqual(self.check(b"\x00" * 63).returncode, 1)
        big = build_gbl(extra=tag(TAG_PROG, bytes(1024 * 1024)))
        self.assertEqual(self.check(big).returncode, 1)
        result = subprocess.run([str(self.binary), "gbl-check", "/nonexistent.gbl"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)

    def test_tag_length_past_end(self):
        body = tag(TAG_HEADER, bytes(12)) + struct.pack("<II", TAG_PROG, 0xFFFFFFF0) + bytes(64)
        self.assertEqual(self.check(body).returncode, 1)

    # ---- UART subcommands over a pty ----------------------------------

    def start_pty(self, responder):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        stop = threading.Event()

        def loop():
            pending = b""
            while not stop.is_set():
                ready, _, _ = select.select([master], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master, 256)
                except OSError:
                    return
                pending += chunk
                reply = responder(pending)
                if reply:
                    pending = b""
                    os.write(master, reply)
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()

        def finish():
            # Join before the fds close so a reused fd number is never read.
            stop.set()
            thread.join()
        self.addCleanup(finish)
        return master, os.ttyname(slave)

    def probe(self, responder):
        _, device = self.start_pty(responder)
        env = dict(os.environ, LIDAR_EFR32_UART=device)
        result = subprocess.run([str(self.binary), "probe"], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_probe_openthread(self):
        def responder(chunk):
            if b"\x7e\x81" in chunk:
                return b"\x7e\x81\x06\x02" + b"OPENTHREAD/1.3.0\x00" + b"\x7e"
        self.assertEqual(self.probe(responder), "openthread\n")

    def test_probe_ezsp(self):
        def responder(chunk):
            if b"\x1a\xc0\x38\xbc\x7e" in chunk:
                return b"\xc1\x02\x0b\x0a\x52\x7e"
        self.assertEqual(self.probe(responder), "ezsp\n")

    def test_probe_bootloader(self):
        def responder(chunk):
            if b"\r\n" in chunk:
                return b"\r\nGecko Bootloader v1.12\r\n1. upload gbl\r\nBL > "
        self.assertEqual(self.probe(responder), "bootloader\n")

    def test_probe_none(self):
        self.assertEqual(self.probe(lambda chunk: None), "none\n")

    def test_probe_ignores_a_stray_c1_inside_a_frame(self):
        def responder(chunk):
            if b"\x1a\xc0\x38\xbc\x7e" in chunk:
                return b"\x01\xc1\x02"  # C1 not at a frame start, no terminator
        self.assertEqual(self.probe(responder), "none\n")

    def free_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def connect(self, port):
        for _ in range(100):
            try:
                return socket.create_connection(("127.0.0.1", port), timeout=3)
            except OSError:
                time.sleep(0.05)
        self.fail("bridge did not listen")

    def test_bridge_relays_replaces_client_and_reconnects(self):
        # A dedicated pair: no responder thread may eat the relayed bytes.
        master2, slave2 = os.openpty()
        self.addCleanup(os.close, master2)
        self.addCleanup(os.close, slave2)
        port = self.free_port()
        env = dict(os.environ, LIDAR_EFR32_UART=os.ttyname(slave2))
        proc = subprocess.Popen([str(self.binary), "bridge", str(port)], env=env)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

        def uart_read(expect):
            data = b""
            deadline = time.time() + 3
            while len(data) < len(expect) and time.time() < deadline:
                if select.select([master2], [], [], 0.1)[0]:
                    data += os.read(master2, 64)
            return data

        first = self.connect(port)
        self.addCleanup(first.close)
        first.sendall(b"\x1a\xc0\x38\xbc\x7e")
        self.assertEqual(uart_read(b"\x1a\xc0\x38\xbc\x7e"), b"\x1a\xc0\x38\xbc\x7e")
        os.write(master2, b"\xc1\x02\x0b")
        self.assertEqual(first.recv(16), b"\xc1\x02\x0b")

        second = self.connect(port)
        self.addCleanup(second.close)
        # The first client is replaced: its socket is closed by the bridge.
        first.settimeout(3)
        self.assertEqual(first.recv(16), b"")
        second.sendall(b"abc")
        self.assertEqual(uart_read(b"abc"), b"abc")
        os.write(master2, b"xyz")
        self.assertEqual(second.recv(16), b"xyz")

        second.close()
        time.sleep(0.2)
        os.write(master2, b"dropped")  # no client: discarded, bridge stays up
        third = self.connect(port)
        self.addCleanup(third.close)
        third.sendall(b"again")
        self.assertEqual(uart_read(b"again"), b"again")
        third.close()
        self.assertIsNone(proc.poll())

    def test_bridge_rejects_a_bad_port(self):
        _, device = self.start_pty(lambda chunk: None)
        env = dict(os.environ, LIDAR_EFR32_UART=device)
        for bad in ("0", "70000", "abc", ""):
            result = subprocess.run([str(self.binary), "bridge", bad], env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, bad)

    def test_existing_subcommands_still_dispatch(self):
        _, device = self.start_pty(lambda chunk: None)
        result = subprocess.run([str(self.binary), "bogus"], capture_output=True,
                                text=True, env=dict(os.environ, LIDAR_EFR32_UART=device))
        self.assertEqual(result.returncode, 2)
        for name in ("run", "flash", "version", "probe", "bridge", "gbl-check"):
            self.assertIn(name, result.stderr)


if __name__ == "__main__":
    unittest.main()
