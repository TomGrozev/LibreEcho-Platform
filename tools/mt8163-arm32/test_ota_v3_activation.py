"""Generation switching and actual BusyBox entry-point activation policy."""
import hashlib
from pathlib import Path
import subprocess

from test_ota_v3_convergence import ConvergenceTests, GENERATION
from test_ota_v3_manifest import FEATURES, TOOLS

TRANSACTION = TOOLS / 'initramfs/libreecho-feature-transaction'


class ActivationTests(ConvergenceTests):
    # Convergence tests inherited intentionally also exercise the common builder.
    def setUp(self):
        super().setUp()
        self.boot = self.root / 'boot_b'
        self.boot.write_bytes(b'boot-target')
        self.boot_a = self.root / 'boot_a'
        self.boot_a.write_bytes(b'boot-prior')
        self.text = self.text.replace('boot_sha256=' + 'a' * 64,
                                     'boot_sha256=' + hashlib.sha256(self.boot.read_bytes()).hexdigest())
        self.text = self.text.replace('daemon_sha256=' + 'b' * 64,
                                     'daemon_sha256=' + hashlib.sha256(b'daemon').hexdigest())
        self.p, self.s = self.signed(self.text)
        self.cmdline = self.root / 'cmdline'
        self.cmdline.write_text('androidboot.slot_suffix=_b\n')
        self.bcb = self.root / 'bcb'
        self.set_bcb('b', '0')
        self.mountinfo = self.root / 'mountinfo'
        self.mountinfo.touch()
        self.mount_log = self.root / 'mounts'
        self.runroot = self.root / 'run'
        self.loops = self.root / 'loops'
        bootctl = self.root / 'bootctl'
        bootctl.write_text('#!/bin/sh\ncat "$BCB_SOURCE"\n')
        bootctl.chmod(0o755)
        mount = self.root / 'mount'
        mount.write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
source, target=sys.argv[-2:]
with Path(os.environ['MOUNT_LOG']).open('a') as file: file.write(' '.join(sys.argv[1:])+'\\n')
info=Path(os.environ['MOUNTINFO_FILE'])
n=len(info.read_text().splitlines())
loop=Path(os.environ['LOOP_SYS_ROOT']) / ('7:'+str(n)) / 'loop'
loop.mkdir(parents=True, exist_ok=True)
(loop/'backing_file').write_text(source+'\\n')
(loop/'offset').write_text('0\\n')
(loop/'sizelimit').write_text('0\\n')
with info.open('a') as file: file.write(f'{n+1} 0 7:{n} / {target} ro,nosuid,nodev - squashfs /dev/loop{n} ro\\n')
for daemon in ('libreecho-audio-engine','libreecho-ttsd','libreecho-waked','libreecho-sttd','libreecho-agentd'):
    p=Path(target)/'usr/local/sbin'/daemon
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_bytes(b'daemon')
''')
        mount.chmod(0o755)
        self.env.update(GENERATION_TRANSACTION=str(TOOLS / 'initramfs/libreecho-generation-transaction'), BOOTCTL=str(bootctl), BCB_SOURCE=str(self.bcb), CMDLINE_FILE=str(self.cmdline),
                        BOOT_A=str(self.boot_a), BOOT_B=str(self.boot), MOUNT=str(mount),
                        MOUNTINFO_FILE=str(self.mountinfo), LOOP_SYS_ROOT=str(self.loops),
                        RUN_ROOT=str(self.runroot), MOUNT_LOG=str(self.mount_log))

    def set_bcb(self, slot, success):
        self.bcb.write_text(f'selected_slot={slot}\nslot_a_success=1\nslot_b_success={success}\n')

    def prepared(self):
        result = self.run_assembly()
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.control / 'current').write_text('prior\n')
        (self.control / 'pending').write_text('schema=3\nslot=b\ntransaction_id=test-target\nmanifest_sha256=' + hashlib.sha256(self.p.read_bytes()).hexdigest() + '\n')

    def verb(self, verb):
        return subprocess.run(['/bin/busybox', 'sh', str(TRANSACTION), verb],
                              env=self.env, capture_output=True, text=True)

    def test_boot_daemon_and_mount_options_mismatch_fail_closed(self):
        self.prepared()
        original = self.boot.read_bytes()
        self.boot.write_bytes(b'wrong boot')
        self.assertNotEqual(self.verb('activate').returncode, 0)
        self.assertFalse(self.mount_log.exists())
        self.boot.write_bytes(original)
        self.assertEqual(self.verb('activate').returncode, 0)
        daemon = self.runroot / 'libreecho/features/assistant/root/usr/local/sbin/libreecho-agentd'
        daemon.write_bytes(b'stale daemon')
        self.assertNotEqual(self.verb('activate').returncode, 0)
        daemon.write_bytes(b'daemon')
        self.mountinfo.write_text(self.mountinfo.read_text().replace('ro,nosuid,nodev', 'rw,nosuid,nodev'))
        self.assertNotEqual(self.verb('activate').returncode, 0)

    def test_ambiguous_bcb_and_selected_running_mismatch_fail_closed(self):
        self.prepared()
        for bcb in ('selected_slot=a\nslot_a_success=0\n',
                    'selected_slot=b\nselected_slot=a\nslot_b_success=0\n',
                    'selected_slot=b\nslot_b_success=2\n'):
            self.bcb.write_text(bcb)
            result = self.verb('activate')
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.mount_log.exists())

    def test_last_try_candidate_activates_despite_fallback_selection(self):
        self.prepared()
        last_try = ('selected_slot=a\n'
                    'slot_a_priority=14\nslot_a_tries=0\nslot_a_success=1\n'
                    'slot_b_priority=15\nslot_b_tries=0\nslot_b_success=0\n')
        self.bcb.write_text(last_try)
        result = self.verb('activate')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.mount_log.read_text().splitlines()), 5)
        # The same shape with a try left is a real mismatch, not the last try:
        # the bootloader would still have loaded b and selected b next boot.
        self.bcb.write_text(last_try.replace('slot_b_tries=0', 'slot_b_tries=2'))
        result = self.verb('activate')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('running-selected-mismatch', result.stderr.replace('\n', ' '))

    def test_activate_exact_pending_readonly_loop_mounts(self):
        self.prepared()
        result = self.verb('activate')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.mount_log.read_text().splitlines()
        self.assertEqual(len(calls), 5)
        for f, call in zip(FEATURES, calls):
            self.assertIn('ro,loop,nosuid,nodev', call)
            self.assertIn(str(self.generations / f'test-target/features/{f}/payload.squashfs'), call)
        self.assertEqual(self.verb('activate').returncode, 0)
        self.assertEqual(len(self.mount_log.read_text().splitlines()), 5)

    def test_empty_or_missing_slot_suffix_uses_validated_bcb(self):
        self.prepared()
        for cmdline in ('androidboot.slot_suffix=_\n', 'console=ttyS0\n'):
            self.cmdline.write_text(cmdline)
            result = self.verb('activate')
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_activate_refuses_wrong_slot(self):
        self.prepared()
        self.cmdline.write_text('androidboot.slot_suffix=_a\n')
        self.assertNotEqual(self.verb('activate').returncode, 0)
        self.assertFalse(self.mount_log.exists())

    def test_commit_refuses_unconfirmed(self):
        self.prepared()
        self.assertNotEqual(self.verb('commit').returncode, 0)
        self.assertEqual((self.control / 'current').read_text(), 'prior\n')

    def test_commit_then_resume_keeps_previous(self):
        self.prepared()
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.control / 'previous').read_text(), 'prior\n')
        self.assertEqual((self.control / 'current').read_text(), 'test-target\n')
        self.assertFalse((self.control / 'pending').exists())
        self.assertEqual(self.verb('commit').returncode, 0)
        self.assertEqual((self.control / 'previous').read_text(), 'prior\n')
        self.assertIn('schema=3', (self.control / 'installed').read_text())
        self.assertIn('transaction_id=test-target', (self.control / 'installed').read_text())

    def test_commit_resume_after_current_rename_keeps_previous(self):
        self.prepared()
        (self.control / 'previous').write_text('prior\n')
        (self.control / 'current').write_text('test-target\n')
        self.set_bcb('b', '1')
        self.assertEqual(self.verb('commit').returncode, 0)
        self.assertEqual((self.control / 'previous').read_text(), 'prior\n')
        self.assertFalse((self.control / 'pending').exists())

    def test_rollback_keeps_current_and_candidate_evidence(self):
        self.prepared()
        self.cmdline.write_text('androidboot.slot_suffix=_a\n')
        self.set_bcb('a', '0')
        result = self.verb('rollback')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.control / 'current').read_text(), 'prior\n')
        self.assertFalse((self.control / 'pending').exists())
        self.assertFalse((self.generations / 'test-target').exists())

    def boot_worker(self):
        from test_issue_157_ota_rollback_finalization import _BootWorkerFixture
        fixture = _BootWorkerFixture(self.root / 'worker')
        source = fixture.harness.read_text().replace(str(fixture.update), str(self.control))
        helper = fixture.root / 'usr/local/sbin/libreecho-feature-transaction'
        helper.write_text('#!/bin/sh\nexec /bin/busybox sh "$TRANSACTION" "$@"\n')
        fixture.harness.write_text(source)
        return fixture

    def test_health_worker_cannot_move_pending_during_generation_verification(self):
        self.foreground_rollback_race('boot-validating')

    def test_foreground_rollback_publishes_restarting_status(self):
        self.foreground_rollback_race('restarting')

    def test_foreground_rollback_publishes_reboot_pending_status(self):
        self.foreground_rollback_race('reboot-pending')

    def test_foreground_rollback_respects_publication_lock(self):
        self.foreground_rollback_race('boot-validating', locked=True)

    def foreground_rollback_race(self, state, locked=False):
        import time
        self.prepared()
        self.cmdline.write_text('androidboot.slot_suffix=_a\n')
        self.set_bcb('a', '0')
        self.p, self.s = self.signed(self.text.replace('transaction_id=test-target', 'transaction_id=prior')
                                    .replace(hashlib.sha256(self.boot.read_bytes()).hexdigest(),
                                             hashlib.sha256(self.boot_a.read_bytes()).hexdigest()))
        self.assertEqual(self.run_assembly().returncode, 0)
        # Real install retains these authenticated inputs even after generation
        # rollback collects the failed generation. Use the packaged helpers.
        staging = self.control / 'staging'
        staging.mkdir()
        (staging / 'manifest').write_text(self.text)
        # self.p now names prior; sign the candidate again for retained staging.
        _, signature = self.signed(self.text)
        (staging / 'manifest.sig').write_bytes(signature.read_bytes())
        (staging / 'boot.img').write_bytes(self.boot.read_bytes())
        pending = (self.control / 'pending').read_bytes()
        fixture = self.boot_worker()
        # Stop the foreground inside verify_generation, before pending's digest
        # binding is read. The background health worker must not rename it.
        verifier = self.root / 'paused-generation'
        verifier.write_text('#!/bin/sh\ntouch "$PAUSED"\n'
                            'i=0; while [ ! -e "$RESUME" ]; do\n'
                            '  i=$((i+1)); [ "$i" -lt 200 ] || exit 1; sleep .05\ndone\n'
                            'exec /bin/busybox sh "$REAL_GENERATION" "$@"\n')
        verifier.chmod(0o755)
        paused, resume = self.root / 'paused', self.root / 'resume'
        env = dict(self.env, GENERATION_TOOL=str(verifier), REAL_GENERATION=str(GENERATION),
                   PAUSED=str(paused), RESUME=str(resume), TRANSACTION=str(TRANSACTION),
                   BOOT_LOG=str(fixture.boot_log))
        init = (TOOLS / 'initramfs/libreecho-init').read_text()
        start = init.index('activate_feature_transaction()')
        body = init[start:init.index('\n}\n', start) + 3]
        body = body.replace('/usr/local/sbin/libreecho-feature-transaction', str(TRANSACTION))
        body = body.replace('/data/libreecho/update', str(self.control))
        foreground = self.root / 'foreground-init'
        # Include the real worker's terminal-only entry, not a publisher stub.
        fixture.shim.write_text(fixture.shim.read_text().replace(str(fixture.update), str(self.control)))
        worker_body_text = fixture._redirected_worker().replace(str(fixture.update), str(self.control))
        detail = 'detail=health-confirm-failed:web-status\n' if state == 'restarting' else ''
        original_state = f'schema=1\nstate={state}\nprogress=0\n{detail}'
        (self.control / 'state').write_text(original_state)
        (self.control / 'check-status').write_text('schema=1\nstatus=reboot-pending\nlatest_version=0.14.0\n')
        foreground.write_text(f'BB="{fixture.shim}"\nIMAGE_PROFILE=ota\nrunning_slot_id() {{ echo a; }}\n'
                              'log() { :; }\nrestore_committed_boot_store() { :; }\n'
                              + worker_body_text + '\n' + body + '\nactivate_feature_transaction\n')
        process = subprocess.Popen(['/bin/busybox', 'sh', str(foreground)],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not paused.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(paused.exists(), 'foreground did not reach verification')
            worker = subprocess.run(['/bin/busybox', 'sh', str(fixture.harness)],
                                    env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 0, worker.stderr)
            self.assertTrue((self.control / 'pending').exists(),
                            'health worker moved v3 pending outside the generation lock')
            self.assertEqual((self.control / 'pending').read_bytes(), pending)
            self.assertFalse((self.control / 'rolled-back').exists())
            self.assertTrue((self.generations / 'test-target.pin').exists())
            self.assertEqual((self.control / 'state').read_text(), original_state)
            if locked:
                (fixture.root / 'run/libreecho/fetch.lock').mkdir()
        finally:
            resume.touch()
            out, err = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, out + err)
        self.assertNotIn('pending-manifest', err)
        self.assertEqual(len(self.mount_log.read_text().splitlines()), 5)
        self.assertTrue(all('/prior/features/' in line for line in self.mount_log.read_text().splitlines()))
        self.assertEqual((self.control / 'current').read_text(), 'prior\n')
        self.assertFalse((self.control / 'pending').exists())
        self.assertIn('transaction_id=test-target', (self.control / 'rolled-back').read_text())
        if locked:
            self.assertEqual((self.control / 'state').read_text(), original_state)
            self.assertIn('status=reboot-pending\n', (self.control / 'check-status').read_text())
            self.assertFalse(fixture.publishes.exists())
            (fixture.root / 'run/libreecho/fetch.lock').rmdir()
            # The normal worker can retry once the concurrent writer releases.
            retry = subprocess.run(['/bin/busybox', 'sh', str(fixture.harness)],
                                   env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn('state=rolled-back\n', (self.control / 'state').read_text())
        self.assertIn('status=update-held-after-rollback\n', (self.control / 'check-status').read_text())
        status_tool = self.root / 'update-status'
        status_source = (TOOLS / 'initramfs/libreecho-update').read_text().replace(
            'DATA_ROOT=/data', 'DATA_ROOT=' + str(self.data.parent)).replace(
            'BOOTCTL=/usr/local/sbin/libreecho-bootctl', 'BOOTCTL=' + self.env['BOOTCTL'])
        # The sandbox data tree is already mounted; never probe host partitions.
        status_tool.write_text(status_source.replace('case "${1:-}" in',
                              'require_userdata() { :; }\ncase "${1:-}" in'))
        status = subprocess.run(['/bin/busybox', 'sh', str(status_tool), 'status'],
                                env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn('state=rolled-back\n', status.stdout)
        publications = fixture.publishes.read_text().splitlines()
        self.assertEqual(publications, ['state locks: install fetch', 'check-status locks: install fetch'])
        self.assertFalse((self.control / 'staging').exists())
        self.assertFalse((self.control / 'generation.lock').exists())
        self.assertFalse((self.control / 'install.lock').exists())
        self.assertFalse((fixture.root / 'run/libreecho/fetch.lock').exists())

    def test_v3_retained_staging_proof_refuses_mismatch_unsafe_and_busy(self):
        import os
        import shutil
        self.prepared()
        staging = self.control / 'staging'
        staging.mkdir()
        (staging / 'manifest').write_bytes(self.p.read_bytes())
        (staging / 'manifest.sig').write_bytes(self.s.read_bytes())
        (staging / 'boot.img').write_bytes(self.boot.read_bytes())
        self.cmdline.write_text('androidboot.slot_suffix=_a\n')
        self.set_bcb('a', '0')
        self.assertEqual(self.verb('rollback').returncode, 0)
        self.assertFalse((self.generations / 'test-target').exists())
        history = self.control / 'rolled-back'
        original_history = history.read_bytes()
        original_manifest = (staging / 'manifest').read_bytes()
        original_signature = (staging / 'manifest.sig').read_bytes()
        fixture = self.boot_worker()
        env = dict(self.env, TRANSACTION=str(TRANSACTION), BOOT_LOG=str(fixture.boot_log))
        original_state = 'schema=1\nstate=boot-validating\nprogress=0\n'
        original_check = 'schema=1\nstatus=reboot-pending\nlatest_version=0.14.0\n'
        cases = ('digest', 'transaction', 'version', 'channel', 'slot', 'grammar',
                 'manifest', 'signature', 'foreign-signed-manifest', 'symlink',
                 'fifo', 'staging-symlink', 'history-symlink', 'pending', 'feature-commit',
                 'generation-lock', 'install-lock', 'fetch-lock', 'unconfirmed', 'candidate-running')
        for case in cases:
            with self.subTest(case=case):
                lock = None
                history.write_bytes(original_history)
                (self.control / 'state').write_text(original_state)
                (self.control / 'check-status').write_text(original_check)
                if case in ('digest', 'transaction', 'version', 'channel', 'slot', 'grammar'):
                    replacements = {'digest': ('manifest_sha256=', 'manifest_sha256=0'),
                                    'transaction': ('transaction_id=test-target', 'transaction_id=foreign'),
                                    'version': ('version=0.14.0', 'version=9.9.9'),
                                    'channel': ('update_channel=dev', 'update_channel=stable'),
                                    'slot': ('slot=b', 'slot=a'),
                                    'grammar': ('schema=3', 'schema=3\nschema=3')}
                    old, new = replacements[case]
                    self.assertIn(old, history.read_text())
                    history.write_text(history.read_text().replace(old, new))
                elif case == 'manifest':
                    (staging / 'manifest').write_bytes(original_manifest + b'foreign=value\n')
                elif case == 'signature':
                    (staging / 'manifest.sig').write_bytes(b'not a signature')
                elif case == 'foreign-signed-manifest':
                    p, s = self.signed(self.text.replace('transaction_id=test-target', 'transaction_id=foreign'))
                    (staging / 'manifest').write_bytes(p.read_bytes())
                    (staging / 'manifest.sig').write_bytes(s.read_bytes())
                elif case == 'symlink':
                    (staging / 'link').symlink_to(self.boot)
                elif case == 'fifo':
                    os.mkfifo(staging / 'fifo')
                elif case == 'staging-symlink':
                    staging.rename(self.control / 'saved-staging')
                    staging.symlink_to(self.control / 'saved-staging', target_is_directory=True)
                elif case == 'history-symlink':
                    history.rename(self.control / 'saved-history')
                    history.symlink_to(self.control / 'saved-history')
                elif case in ('pending', 'feature-commit'):
                    (self.control / case).write_text('schema=3\ntransaction_id=test-target\n')
                elif case.endswith('-lock'):
                    lock = (fixture.root / 'run/libreecho/fetch.lock' if case == 'fetch-lock'
                            else self.control / case.replace('-', '.'))
                    lock.mkdir()
                    if case == 'generation-lock':
                        (lock / 'owner').write_text(f'{os.getpid()} ' + Path('/proc/sys/kernel/random/boot_id').read_text())
                elif case == 'unconfirmed':
                    self.bcb.write_text('selected_slot=a\nslot_a_success=0\nslot_b_success=0\n')
                elif case == 'candidate-running':
                    self.cmdline.write_text('androidboot.slot_suffix=_b\n')
                    self.set_bcb('b', '0')
                before = history.read_bytes()
                result = subprocess.run(['/bin/busybox', 'sh', str(fixture.harness), 'rollback-terminal-only'],
                                        env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.control / 'state').read_text(), original_state)
                self.assertEqual((self.control / 'check-status').read_text(), original_check)
                self.assertEqual(history.read_bytes(), before)
                self.assertTrue(staging.exists())
                self.assertFalse(fixture.publishes.exists())
                if lock is not None:
                    shutil.rmtree(lock)
                if case == 'staging-symlink':
                    staging.unlink()
                    (self.control / 'saved-staging').rename(staging)
                if case == 'history-symlink':
                    history.unlink()
                    (self.control / 'saved-history').rename(history)
                for name in ('link', 'fifo'):
                    (staging / name).unlink(missing_ok=True)
                for name in ('pending', 'feature-commit'):
                    (self.control / name).unlink(missing_ok=True)
                (staging / 'manifest').write_bytes(original_manifest)
                (staging / 'manifest.sig').write_bytes(original_signature)
                self.cmdline.write_text('androidboot.slot_suffix=_a\n')
                self.set_bcb('a', '0')
        history.write_bytes(original_history)
        proof = self.verb('rollback-evidence')
        self.assertEqual(proof.returncode, 0, proof.stderr)
        self.assertEqual(proof.stdout, 'rollback-evidence transaction_id=test-target slot=b\n')
        self.assertEqual(history.read_bytes(), original_history)
        self.assertTrue(staging.exists(), 'proof must not clean staging')

    def test_packaged_rollback_evidence_still_refuses_legacy_history(self):
        (self.control / 'rolled-back').write_text('schema=2\ntransaction_id=legacy\nslot=b\n')
        result = self.verb('rollback-evidence')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('legacy_manifest_unsupported', result.stderr)

    def test_health_worker_v3_rollback_validates_binding_and_retires_pin(self):
        self.prepared()
        self.cmdline.write_text('androidboot.slot_suffix=_a\n')
        self.set_bcb('a', '0')
        fixture = self.boot_worker()
        env = dict(self.env, TRANSACTION=str(TRANSACTION), BOOT_LOG=str(fixture.boot_log))
        pending = self.control / 'pending'
        valid = pending.read_bytes()
        pending.write_text(pending.read_text().replace('manifest_sha256=', 'manifest_sha256=0'))
        rejected = pending.read_bytes()
        for bad in (True, False):
            if not bad:
                pending.write_bytes(valid)
            worker = subprocess.run(['/bin/busybox', 'sh', str(fixture.harness)],
                                    env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 0, worker.stderr)
            self.assertTrue(pending.exists(), 'v3 evidence belongs to foreground activation')
            result = self.verb('rollback')
            self.assertEqual((self.control / 'current').read_text(), 'prior\n')
            if bad:
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(pending.read_bytes(), rejected)
                self.assertIn('pending-manifest', result.stderr)
                self.assertTrue((self.generations / 'test-target.pin').exists())
                self.assertFalse((self.control / 'rolled-back').exists())
            else:
                self.assertFalse(pending.exists())
                self.assertFalse((self.generations / 'test-target.pin').exists())
                self.assertFalse((self.generations / 'test-target').exists())
                self.assertIn('version=0.14.0', (self.control / 'rolled-back').read_text())

    def test_committed_activation_boots_a_user_modified_boot_image(self):
        self.prepared()
        (self.control / 'current').write_text('test-target\n')
        (self.control / 'pending').unlink()
        self.boot.write_bytes(b'other release boot')
        result = self.verb('activate-committed')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARN:boot-image-modified', result.stderr)
        self.assertIn('COMMITTED_ACTIVATED_WITH_WARNINGS', result.stdout)
        self.assertTrue(self.mount_log.exists(), 'features still mount')

    def test_activate_committed_reports_a_modified_payload_and_keeps_booting(self):
        self.prepared()
        (self.control / 'current').write_text('test-target\n')
        (self.control / 'pending').unlink()
        result = self.verb('activate-committed')
        self.assertEqual(result.returncode, 0, result.stderr)
        p = self.generations / 'test-target/features/stt/payload.squashfs'
        p.chmod(0o600)
        p.write_bytes(b'corrupted')
        result = self.verb('activate-committed')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARN:generation-modified', result.stderr)

    def test_https_client_ignores_corrupt_unrelated_feature(self):
        self.prepared()
        (self.control / 'current').write_text('test-target\n')
        (self.control / 'pending').unlink()
        payload = self.generations / 'test-target/features/stt/payload.squashfs'
        payload.chmod(0o600); payload.write_bytes(b'corrupted')
        result = self.verb('https-client')
        self.assertEqual(result.returncode, 0, result.stderr)
        assistant = self.generations / 'test-target/features/assistant/payload.squashfs'
        assistant.chmod(0o600); assistant.write_bytes(b'corrupted')
        result = self.verb('https-client')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('https-transport-corrupt', result.stderr)

    def test_https_client_mount_is_bound_to_signed_current_generation(self):
        self.prepared()
        (self.control / 'current').write_text('test-target\n')
        (self.control / 'pending').unlink()
        result = self.verb('https-client')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.mount_log.read_text().splitlines()), 1)
        self.assertIn(str(self.generations / 'test-target/features/assistant/payload.squashfs'), self.mount_log.read_text())
        (self.loops / '7:0/loop/backing_file').write_text('/wrong.squashfs\n')
        self.assertNotEqual(self.verb('https-client').returncode, 0)

    def test_generation_lock_blocks_gc_and_commit(self):
        self.prepared()
        import os
        lock = self.control / 'generation.lock'
        lock.mkdir()
        (lock / 'owner').write_text(f'{os.getpid()} ' + Path('/proc/sys/kernel/random/boot_id').read_text())
        (lock / 'reclaim').mkdir()
        self.set_bcb('b', '1')
        for verb in ('gc', 'commit'):
            self.assertNotEqual(self.verb(verb).returncode, 0)
        self.assertTrue((lock / 'owner').is_file())
        self.assertTrue((lock / 'reclaim').is_dir())
        self.assertTrue((self.control / 'pending').exists())
        self.assertEqual((self.control / 'current').read_text(), 'prior\n')

    def test_ownerless_lock_publication_crash_recovers(self):
        self.prepared()
        # Legacy publication window plus abandoned prepublication temp directory.
        (self.control / 'generation.lock').mkdir()
        (self.control / 'generation.lock.tmp.999999').mkdir()
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sigkill_before_owner_publication_leaves_no_visible_lock(self):
        for name, args in (('libreecho-generation', ['assemble', str(self.p), str(self.s)]),
                           ('libreecho-generation-transaction', ['gc'])):
            with self.subTest(helper=name):
                wrapper = self.root / 'crash-busybox'
                wrapper.write_text('''#!/bin/sh
last=
for argument do last=$argument; done
if [ "$1" = mkdir ]; then
    case "$last" in *.lock.tmp.*)
        /bin/busybox "$@" || exit 1
        kill -KILL "$PPID"
        exit 1;;
    esac
fi
exec /bin/busybox "$@"
''')
                wrapper.chmod(0o755)
                source = (TOOLS / 'initramfs' / name).read_text().replace('BB=/bin/busybox', 'BB=' + str(wrapper))
                script = self.root / 'crash-lock'; script.write_text(source)
                result = subprocess.run(['/bin/busybox', 'sh', str(script), *args], env=self.env, capture_output=True)
                self.assertEqual(result.returncode, -9)
                self.assertFalse((self.control / 'generation.lock').exists())
                result = self.verb('gc')
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_reclamation_crash_boundaries_recover(self):
        import shutil
        for name in ('libreecho-generation', 'libreecho-generation-transaction'):
            for operation in ('mkdir-reclaim', 'rm-owner', 'rmdir-reclaim', 'rmdir-lock'):
                for phase in ('before', 'after'):
                    with self.subTest(helper=name, operation=operation, phase=phase):
                        lock = self.control / 'generation.lock'
                        if lock.exists(): shutil.rmtree(lock)
                        lock.mkdir()
                        (lock / 'owner').write_text('99999999 ' + Path('/proc/sys/kernel/random/boot_id').read_text())
                        if operation != 'mkdir-reclaim': (lock / 'reclaim').mkdir()
                        wrapper = self.root / 'reclaim-busybox'
                        wrapper.write_text('''#!/bin/sh
last=
for argument do last=$argument; done
match=0
case "$FAULT:$1:$last" in
 mkdir-reclaim:mkdir:*/generation.lock/reclaim|rm-owner:rm:owner|rm-owner:rm:*/generation.lock/owner|rmdir-reclaim:rmdir:reclaim|rmdir-reclaim:rmdir:*/generation.lock/reclaim|rmdir-lock:rmdir:*/generation.lock) match=1;;
esac
if [ "$match" = 1 ] && [ "$PHASE" = before ]; then kill -KILL "$LOCK_PID"; exit 1; fi
/bin/busybox "$@"
rc=$?
if [ "$match" = 1 ] && [ "$PHASE" = after ] && [ "$rc" = 0 ]; then kill -KILL "$LOCK_PID"; exit 1; fi
exit "$rc"
''')
                        wrapper.chmod(0o755)
                        source = (TOOLS / 'initramfs' / name).read_text()
                        # Legacy marker publication is a deployed crash state; recreate
                        # that boundary even once new helpers no longer publish markers.
                        if operation == 'mkdir-reclaim':
                            source = source[:source.index('generation_lock()')] + '\n$BB mkdir "$ROOT/generation.lock/reclaim"\n'
                        else:
                            source = source[:source.rfind('case "${1:-}" in')] if name == 'libreecho-generation' else source.split('# Observation commands')[0]
                            source += '\ngeneration_lock\n'
                        script = self.root / 'reclaim-helper'
                        source = source.replace('BB=/bin/busybox', 'BB=' + str(wrapper))
                        source = source.replace('BB=' + str(wrapper), 'BB=' + str(wrapper) + '\nexport LOCK_PID=$$')
                        script.write_text(source)
                        result = subprocess.run(['/bin/busybox', 'sh', str(script)], env=dict(self.env, FAULT=operation, PHASE=phase), capture_output=True, timeout=10)
                        self.assertEqual(result.returncode, -9)
                        recovered = self.verb('gc')
                        self.assertEqual(recovered.returncode, 0, recovered.stderr)
                        self.assertFalse(lock.exists())

    def test_simultaneous_atomic_lock_publication_has_one_winner(self):
        import time
        wrapper = self.root / 'publish-busybox'
        wrapper.write_text('''#!/bin/sh
if [ "$1" = mv ] && [ "$2" = -T ]; then
 /bin/busybox touch "$BARRIER/$LABEL.ready"
 while [ ! -f "$BARRIER/go" ]; do /bin/busybox sleep .01; done
fi
exec /bin/busybox "$@"
''')
        wrapper.chmod(0o755)
        processes = []
        try:
            for label, name in (('first', 'libreecho-generation'), ('second', 'libreecho-generation-transaction')):
                source = (TOOLS / 'initramfs' / name).read_text()
                source = source[:source.rfind('case "${1:-}" in')] if label == 'first' else source.split('# Observation commands')[0]
                source = source.replace('BB=/bin/busybox', 'BB=' + str(wrapper))
                source += '\ngeneration_lock\n/bin/busybox touch "$BARRIER/$LABEL.entered"\nwhile [ ! -f "$BARRIER/finish" ]; do /bin/busybox sleep .01; done\n'
                script = self.root / (label + '-publish'); script.write_text(source)
                processes.append(subprocess.Popen(['/bin/busybox', 'sh', str(script)], env=dict(self.env, BARRIER=str(self.root), LABEL=label), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            deadline = time.monotonic() + 5
            while len(list(self.root.glob('*.ready'))) != 2 and time.monotonic() < deadline: time.sleep(.01)
            self.assertEqual(len(list(self.root.glob('*.ready'))), 2)
            (self.root / 'go').touch()
            deadline = time.monotonic() + 5
            while not any(p.poll() is not None for p in processes) and time.monotonic() < deadline: time.sleep(.01)
            self.assertEqual(sum(p.poll() is not None for p in processes), 1)
            self.assertEqual(len(list(self.root.glob('*.entered'))), 1)
            (self.root / 'finish').touch()
            results = []
            for process in processes:
                process.communicate(timeout=5); results.append(process.returncode)
            self.assertEqual(sorted(results), [0, 1])
        finally:
            for process in processes:
                if process.poll() is None: process.kill()
                process.communicate(timeout=5)

    def test_concurrent_reclaimer_cannot_remove_new_live_owner(self):
        import time
        lock = self.control / 'generation.lock'
        lock.mkdir()
        (lock / 'owner').write_text('99999999 ' + Path('/proc/sys/kernel/random/boot_id').read_text())
        wrapper = self.root / 'race-busybox'
        wrapper.write_text('''#!/bin/sh
if [ "$1" = rm ] && [ "$3" = owner ]; then
 /bin/busybox touch "$BARRIER/$LABEL.ready"
 while [ ! -f "$BARRIER/$LABEL.go" ]; do /bin/busybox sleep .01; done
fi
exec /bin/busybox "$@"
''')
        wrapper.chmod(0o755)
        processes = []
        try:
            for label, name in (('first', 'libreecho-generation'), ('second', 'libreecho-generation-transaction')):
                source = (TOOLS / 'initramfs' / name).read_text()
                source = source[:source.rfind('case "${1:-}" in')] if label == 'first' else source.split('# Observation commands')[0]
                source = source.replace('BB=/bin/busybox', 'BB=' + str(wrapper))
                source += '\ngeneration_lock\n/bin/busybox touch "$BARRIER/$LABEL.entered"\nwhile [ ! -f "$BARRIER/finish" ]; do /bin/busybox sleep .01; done\n'
                script = self.root / (label + '-lock'); script.write_text(source)
                processes.append(subprocess.Popen(['/bin/busybox', 'sh', str(script)], env=dict(self.env, BARRIER=str(self.root), LABEL=label), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            def wait_for(path):
                deadline = time.monotonic() + 5
                while not path.exists() and time.monotonic() < deadline: time.sleep(.01)
                self.assertTrue(path.exists(), str(path))
            for label in ('first', 'second'): wait_for(self.root / (label + '.ready'))
            (self.root / 'first.go').touch()
            wait_for(self.root / 'first.entered')
            live_owner = (lock / 'owner').read_text()
            (self.root / 'second.go').touch()
            _, stderr = processes[1].communicate(timeout=5)
            self.assertNotEqual(processes[1].returncode, 0, stderr)
            self.assertEqual((lock / 'owner').read_text(), live_owner)
            self.assertFalse((self.root / 'second.entered').exists())
            self.assertNotEqual(self.verb('gc').returncode, 0)
            (self.root / 'finish').touch()
            _, stderr = processes[0].communicate(timeout=5)
            self.assertEqual(processes[0].returncode, 0, stderr)
            self.assertFalse(lock.exists())
        finally:
            for process in processes:
                if process.poll() is None: process.kill()
                process.communicate(timeout=5)

    def test_dead_owner_lock_is_recovered(self):
        self.prepared()
        lock = self.control / 'generation.lock'
        lock.mkdir()
        (lock / 'owner').write_text('99999999 ' + Path('/proc/sys/kernel/random/boot_id').read_text().strip() + '\n')
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(lock.exists())

    def test_prior_boot_lock_is_recovered_but_live_owner_is_not(self):
        import os
        self.prepared()
        lock = self.control / 'generation.lock'
        lock.mkdir()
        (lock / 'owner').write_text(str(os.getpid()) + ' previous-boot\n')
        self.assertEqual(self.verb('activate').returncode, 0)
        lock.mkdir()
        (lock / 'owner').write_text(str(os.getpid()) + ' ' + Path('/proc/sys/kernel/random/boot_id').read_text().strip() + '\n')
        result = self.verb('gc')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('generation-busy', result.stderr)

    def test_commit_sigkill_at_each_durable_boundary_resumes(self):
        engine = TOOLS / 'initramfs/libreecho-generation-transaction'
        for boundary in (1, 2, 3, 4):
            with self.subTest(boundary=boundary):
                self.prepared()
                self.set_bcb('b', '1')
                count = self.root / 'sync-count'
                count.write_text('0')
                script = self.root / 'crash-engine'
                source = engine.read_text().replace(
                    'sync_file() { $BB sync 2>/dev/null || fail sync-failed; }',
                    'sync_file() { $BB sync; n=$(( $(cat "$SYNC_COUNT") + 1 )); echo "$n" > "$SYNC_COUNT"; [ "$n" != "$CRASH_BOUNDARY" ] || kill -KILL $$; }')
                script.write_text(source)
                result = subprocess.run(['/bin/busybox', 'sh', str(script), 'commit'],
                    env=dict(self.env, SYNC_COUNT=str(count), CRASH_BOUNDARY=str(boundary)), capture_output=True)
                self.assertEqual(result.returncode, -9)
                result = self.verb('commit')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.control / 'current').read_text(), 'test-target\n')
                self.assertEqual((self.control / 'previous').read_text(), 'prior\n')
                self.assertFalse((self.control / 'pending').exists())

    def test_loop_backing_mismatch_is_rejected(self):
        self.prepared()
        self.assertEqual(self.verb('activate').returncode, 0)
        (self.loops / '7:0/loop/backing_file').write_text('/wrong/payload.squashfs\n')
        self.assertNotEqual(self.verb('activate').returncode, 0)

    def test_gc_retains_assembled_pin_until_pending_publication(self):
        self.assertEqual(self.run_assembly().returncode, 0)
        result = self.verb('gc')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.generations / 'test-target/COMPLETE').exists())
        self.assertTrue((self.generations / 'test-target.pin').is_file())

    def test_commit_collects_obsolete_generations(self):
        self.prepared()
        obsolete = self.generations / 'obsolete'
        obsolete.mkdir(); (obsolete / 'bytes').write_bytes(b'obsolete')
        self.set_bcb('b', '1')
        result = self.verb('commit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(obsolete.exists())
        self.assertFalse((self.generations / 'test-target.pin').exists())

    def test_gc_keeps_control_targets_never_config(self):
        self.prepared()
        for tx in ('prior', 'previous', 'obsolete'):
            d = self.generations / tx
            d.mkdir()
            (d / 'evidence').write_text(tx)
        (self.control / 'previous').write_text('previous\n')
        config = self.data / 'config/web-config.json'
        config.parent.mkdir()
        config.write_text('{"schema":1}')
        result = self.verb('gc')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in self.generations.iterdir()), ['previous', 'prior', 'test-target', 'test-target.pin'])
        self.assertEqual(config.read_text(), '{"schema":1}')

    def test_v3_engine_has_no_overlay_or_history_actions(self):
        source = (TOOLS / 'initramfs/libreecho-generation-transaction').read_text() if (TOOLS / 'initramfs/libreecho-generation-transaction').exists() else TRANSACTION.read_text()
        for forbidden in ('preserve', 'runtime', 'base_payload', 'old_payload', 'mount --bind'):
            self.assertNotIn(forbidden, source)


if __name__ == '__main__':
    import unittest
    unittest.main()
