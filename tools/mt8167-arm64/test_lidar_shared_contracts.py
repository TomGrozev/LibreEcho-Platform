#!/usr/bin/env python3
"""Lidar identity contracts for the shared MT8163 userspace.

The shared loaders carry no product rows: they read release_slug, soc and
hardware from the image's own /etc/libreecho/target.  These cases prove the
MT8167 builder renders that file and that every shared consumer follows it.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SHARED = HERE.parent / 'mt8163-arm32'
sys.path.insert(0, str(HERE))
sys.path.append(str(SHARED))
sys.path.append(str(SHARED / 'ota'))

import libreecho_platform_targets as targets  # noqa: E402
import build_recovery_image as builder  # noqa: E402
import test_ota_v3_manifest as grammar  # noqa: E402
import test_ota_v3_integration as integration  # noqa: E402

BUSYBOX = '/bin/busybox' if Path('/bin/busybox').is_file() else shutil.which('busybox')
PARSERS = (
    ('initramfs/libreecho-init', 'load_image_target'),
    ('initramfs/libreecho-update', 'load_image_target'),
    ('initramfs/libreecho-target-manifest', 'load_image_target'),
    ('initramfs/libreecho-update-fetch', 'load_fetch_target'),
    ('initramfs/libreecho-ping', 'hardware'),
)


def function(source: str, name: str) -> str:
    start = source.index(name + '()')
    end = source.index('\n}', start) + 2
    return source[start:end] + '\n'


def identity_file() -> bytes:
    return targets.identity_bytes('lidar')


@unittest.skipUnless(BUSYBOX, 'busybox is required')
class LidarManifestTests(grammar.SignedFixture):
    def lidar_target(self) -> None:
        (self.root / 'target').write_bytes(identity_file())

    def test_accepts_lidar_identity_with_mt8167_soc(self):
        self.lidar_target()
        result = self.check(grammar.manifest(board='lidar', soc='mt8167', slug='lidar'))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lidar_refuses_the_mt8163_soc(self):
        self.lidar_target()
        for soc in ('mt8163', 'wrong'):
            with self.subTest(soc=soc):
                result = self.check(grammar.manifest(board='lidar', soc=soc, slug='lidar'))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('manifest-soc', result.stderr)


@unittest.skipUnless(BUSYBOX, 'busybox is required')
class LidarParserTests(unittest.TestCase):
    def test_identity_bytes_map_in_every_shared_parser(self):
        identity = identity_file()
        self.assertEqual(identity,
                         b'target_id=lidar\nrelease_slug=lidar\nhw_profile=lidar@1\n'
                         b'soc=mt8167\nhardware=lidar\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'target'
            target.write_bytes(identity)
            for name, function_name in PARSERS:
                source = (SHARED / name).read_text()
                body = function(source, function_name)
                body = body.replace('/etc/libreecho/target', shlex.quote(str(target)))
                if function_name == 'hardware':
                    invoke = 'hw=$(hardware) || exit 3\nprintf \'%s\\n\' "$hw"'
                    expected = 'lidar'
                elif function_name == 'load_fetch_target':
                    invoke = ('TARGET_SLUG=\nload_fetch_target || exit 3\n'
                              'printf \'%s\\n\' "$TARGET_SLUG"')
                    expected = 'lidar'
                else:
                    invoke = ('TARGET_ID=; TARGET_SLUG=\n'
                              'load_image_target || exit 3\n'
                              'printf \'%s %s\\n\' "$TARGET_ID" "$TARGET_SLUG"')
                    expected = 'lidar lidar'
                script = root / 'parser.sh'
                script.write_text(
                    'BB=' + shlex.quote(BUSYBOX) + '\n'
                    'TARGET_FILE=' + shlex.quote(str(target)) + '\n'
                    'die() { echo "$*" >&2; exit 1; }\nlog() { :; }\n'
                    'value_of() { $BB sed -n "s/^$1=//p" "$2" 2>/dev/null | $BB head -n 1; }\n'
                    + body + '\n' + invoke + '\n')
                result = subprocess.run([BUSYBOX, 'sh', str(script)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0,
                                 f'{name}:{function_name}: {result.stderr}')
                self.assertEqual(result.stdout.strip(), expected,
                                 f'{name}:{function_name}')

    def test_target_id_alone_does_not_select_a_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'target'
            target.write_text('target_id=lidar\n')
            source = (SHARED / 'initramfs/libreecho-init').read_text()
            body = function(source, 'load_image_target')
            body = body.replace('/etc/libreecho/target', shlex.quote(str(target)))
            script = root / 'parser.sh'
            script.write_text('BB=' + shlex.quote(BUSYBOX) + '\nlog() { :; }\n'
                              + body + '\nTARGET_ID=; TARGET_SLUG=\nload_image_target\n')
            result = subprocess.run([BUSYBOX, 'sh', str(script)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)


@unittest.skipUnless(Path('/bin/busybox').is_file(), '/bin/busybox is required')
class LidarV3AcceptanceTests(unittest.TestCase):
    BOOT = b'ANDROID!' + b'\x00' * (16777216 - 8)

    def check(self, raw, consumer):
        fixture = integration.UpdaterTests()
        fixture.setUp()
        try:
            (fixture.root / 'target').write_bytes(identity_file())
            if consumer == 'libreecho-update':
                return fixture.inspect(raw)
            p, sig = fixture.signed(raw)
            return subprocess.run(
                [BUSYBOX, 'sh', str(SHARED / 'initramfs/libreecho-feature-transaction'),
                 'preflight', str(p), str(sig)],
                env=fixture.env, capture_output=True, text=True)
        finally:
            fixture.doCleanups()

    def manifest(self, soc='mt8167'):
        return grammar.manifest(board='lidar', soc=soc, slug='lidar').replace(
            'boot_sha256=' + 'a' * 64,
            'boot_sha256=' + hashlib.sha256(self.BOOT).hexdigest())

    def test_lidar_v3_acceptance_requires_mt8167(self):
        for consumer in ('libreecho-update', 'libreecho-feature-transaction'):
            result = self.check(self.manifest(), consumer)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.check(self.manifest(soc='mt8163'), consumer)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('manifest-soc', result.stderr)


if __name__ == '__main__':
    unittest.main()
