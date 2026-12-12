"""A failed voice topology must not keep the playback graph down.

The OTA confirm probe needs the persisted feature services (airplay2 above
all). A voice daemon that misses its start window used to abort the whole
reconcile before any of them started, which rolled a healthy candidate back.
A daemon of the other voice graph that could not be stopped, however, may
still answer the wake word, so then only the voice-independent features start.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parent
RECONCILE = Path(os.environ.get(
    'RECONCILE_SCRIPT', TOOLS / 'initramfs/libreecho-reconcile-features'))


def shell_function(text: str, name: str) -> str:
    for header in (f"\n{name}()\n{{\n", f"\n{name}() {{\n"):
        if header in text:
            start = text.index(header) + 1
            break
    else:
        raise ValueError(f"shell function not found: {name}")
    end = text.index("\n}\n", start) + len("\n}\n")
    return text[start:end]


class TopologyFailureTests(unittest.TestCase):
    ALL_FEATURES = 'wakeword stt airplay2 tts assistant'

    def run_script(self, stubs: str, functions: tuple) -> tuple:
        text = RECONCILE.read_text()
        bodies = '\n'.join(shell_function(text, name) for name in functions)
        with tempfile.TemporaryDirectory() as temporary:
            started = Path(temporary) / 'started'
            logs = Path(temporary) / 'log'
            script = (
                f'started="{started}"\n'
                f'logs="{logs}"\n'
                f'log() {{ printf \'%s\\n\' "$*" >>"{logs}"; }}\n'
                'read_policy() { SERVICE_PROFILE=production; FEATURE_POLICY=preserve; }\n'
                f'start_feature() {{ printf \'%s\\n\' "$1" >>"{started}"; '
                f'printf \'feature-start:%s\\n\' "$1" >>"{logs}"; }}\n'
                f'preserve_failure_logs() {{ printf \'preserved:%s\\n\' "$1" >>"{logs}"; }}\n'
                f'{stubs}\n{bodies}\n'
                'reconcile\n'
                'printf \'rc=%s\\n\' "$?"\n'
            )
            result = subprocess.run(['sh', '-c', script], capture_output=True,
                                    text=True, check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            features = started.read_text().split() if started.exists() else []
            log_text = logs.read_text() if logs.exists() else ''
            return features, log_text, result.stdout.strip()

    def run_reconcile(self, topology_rc: int) -> tuple:
        stubs = (
            f'select_topology() {{ persisted_features="{self.ALL_FEATURES}"; return 0; }}\n'
            f'reconcile_topology() {{ return {topology_rc}; }}\n'
        )
        return self.run_script(stubs, ('reconcile',))

    def test_esphomed_start_failure_still_starts_persisted_features(self) -> None:
        features, logs, rc = self.run_reconcile(2)
        self.assertEqual(features, self.ALL_FEATURES.split())
        self.assertEqual(rc, 'rc=1')
        self.assertIn('feature-service-topology-reconcile-failed', logs)
        self.assertIn('feature-services-continued-after-topology-failure', logs)

    def test_stop_failure_holds_the_voice_features(self) -> None:
        # A daemon of the other voice graph may still be alive: starting this
        # graph's wake word, STT or assistant would make two graphs answer.
        features, logs, rc = self.run_reconcile(1)
        self.assertEqual(features, ['airplay2', 'tts'])
        self.assertEqual(rc, 'rc=1')
        self.assertIn('feature-service-topology-reconcile-failed', logs)
        self.assertIn('feature-services-continued-without-voice-after-topology-stop-failure', logs)
        self.assertNotIn('feature-services-continued-after-topology-failure', logs)
        for held in ('wakeword', 'stt', 'assistant'):
            self.assertIn(f'feature-reconcile-voice-feature-held:{held}', logs)

    def test_healthy_topology_starts_features(self) -> None:
        features, logs, rc = self.run_reconcile(0)
        self.assertEqual(features, self.ALL_FEATURES.split())
        self.assertEqual(rc, 'rc=0')
        self.assertIn('feature-services-reconciled', logs)

    def run_real_topology(self, ha_enabled: int, stop_fails: str = '',
                          esphomed_starts: bool = True) -> tuple:
        # The real reconcile_topology, with only the daemon control stubbed.
        features = ('wakeword airplay2 tts assistant' if ha_enabled
                    else 'wakeword stt airplay2 tts assistant')
        start_rc = 0 if esphomed_starts else 1
        stubs = (
            'INIT_ROOT=/nonexistent VAR_RUN_ROOT=/nonexistent RUN_ROOT=/nonexistent\n'
            f'select_topology() {{ ha_enabled={ha_enabled}; '
            f'persisted_features="{features}"; return 0; }}\n'
            f'stop_service() {{ [ "$1" != "{stop_fails}" ]; }}\n'
            f'start_daemon_service() {{ printf \'daemon-start:%s\\n\' "$1" '
            f'>>"$logs"; return {start_rc}; }}\n'
        )
        return self.run_script(stubs, ('reconcile_topology', 'reconcile'))

    def test_local_mode_esphomed_stop_failure_starts_no_second_voice_graph(self) -> None:
        features, logs, rc = self.run_real_topology(0, stop_fails='esphomed')
        self.assertEqual(features, ['airplay2', 'tts'])
        self.assertEqual(rc, 'rc=1')
        self.assertIn('feature-services-continued-without-voice-after-topology-stop-failure', logs)

    def test_home_assistant_agentd_stop_failure_holds_the_wake_word(self) -> None:
        features, logs, rc = self.run_real_topology(1, stop_fails='agentd')
        self.assertEqual(features, ['airplay2', 'tts'])
        self.assertEqual(rc, 'rc=1')
        self.assertIn('feature-reconcile-voice-feature-held:assistant', logs)
        self.assertNotIn('preserved:esphomed', logs)

    def test_home_assistant_starts_agentd_after_esphomed(self) -> None:
        # agentd is wanted in Home Assistant mode too: it owns the voice log
        # and esphomed reports Home Assistant turns to it, so it starts as the
        # assistant feature once esphomed is up.
        features, logs, rc = self.run_real_topology(1)
        self.assertEqual(features, ['wakeword', 'airplay2', 'tts', 'assistant'])
        self.assertEqual(rc, 'rc=0')
        self.assertLess(logs.index('daemon-start:esphomed'),
                        logs.index('feature-start:assistant'))
        self.assertIn('feature-services-reconciled', logs)

    def test_home_assistant_esphomed_start_failure_continues(self) -> None:
        features, logs, rc = self.run_real_topology(1, esphomed_starts=False)
        self.assertEqual(features, ['wakeword', 'airplay2', 'tts', 'assistant'])
        self.assertEqual(rc, 'rc=1')
        self.assertIn('preserved:esphomed', logs)
        self.assertIn('feature-services-continued-after-topology-failure', logs)

    def test_healthy_topologies_start_every_feature(self) -> None:
        for ha_enabled, expected in (
                (1, ['wakeword', 'airplay2', 'tts', 'assistant']),
                (0, self.ALL_FEATURES.split())):
            features, logs, rc = self.run_real_topology(ha_enabled)
            self.assertEqual(features, expected)
            self.assertEqual(rc, 'rc=0')
            self.assertIn('feature-services-reconciled', logs)


class PreserveFailureLogsTests(unittest.TestCase):
    """The /data copies of a failed start are bounded, private and sanitised."""

    def preserve(self, root: Path, service: str, keep: int = 4) -> subprocess.CompletedProcess:
        busybox = shutil.which('busybox') or '/bin/busybox'
        text = RECONCILE.read_text()
        body = '\n'.join(shell_function(text, name) for name in
                         ('sanitize_failure_text', 'failure_log_tail', 'preserve_failure_logs'))
        script = f'''
BB={busybox}
DATA_ROOT="{root / 'data'}"
LOG_FILE="{root / 'init.log'}"
FAILURE_COPY_KEEP={keep}
FAILURE_COPY_TMP_ROOT="{root / 'tmp'}"
FAILURE_COPY_VAR_LOG_ROOT="{root / 'var-log'}"
log() {{ printf '%s\\n' "$*" >>"{root / 'reconcile.log'}"; }}
{body}
preserve_failure_logs {service}
'''
        return subprocess.run([busybox, 'sh', '-c', script], capture_output=True,
                              text=True, check=False, timeout=60)

    def test_copies_are_capped_and_this_boots_copy_survives(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tmp').mkdir()
            (root / 'var-log').mkdir()
            # Large logs: every section is a bounded tail, not a whole copy.
            (root / 'init.log').write_text('i' * 100_000 + '\nINIT-TAIL\n')
            (root / 'tmp/libreecho-esphomed.reconcile.log').write_text('r' * 50_000 + '\nRECONCILE-TAIL\n')
            (root / 'var-log/libreecho-esphomed.log').write_text('d' * 50_000 + '\nDAEMON-TAIL\n')
            logs = root / 'data/libreecho/logs'
            logs.mkdir(parents=True)
            # Copies from earlier boots with newer mtimes than "now": no RTC.
            for index in range(6):
                old = logs / f'libreecho-airplayd-start-old{index}.log'
                old.write_text('old\n')
                os.utime(old, (2_000_000_000 + index, 2_000_000_000 + index))
            result = self.preserve(root, 'esphomed')
            self.assertEqual(result.returncode, 0, result.stderr)
            copies = sorted(p.name for p in logs.glob('libreecho-*-start-*.log'))
            self.assertEqual(len(copies), 4, copies)
            written = [name for name in copies if name.startswith('libreecho-esphomed-start-')]
            self.assertEqual(len(written), 1, copies)
            text = (logs / written[0]).read_text()
            self.assertLessEqual(len(text.encode()), 16384 + 4096 + 8192 + 512)
            for marker in ('service=esphomed', 'INIT-TAIL', 'RECONCILE-TAIL', 'DAEMON-TAIL'):
                self.assertIn(marker, text)
            self.assertEqual(list(logs.glob('*.tmp')), [])
            # A second failure in the same boot replaces its own copy and does
            # not evict another one for it.
            result = self.preserve(root, 'esphomed')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sorted(p.name for p in logs.glob('libreecho-*-start-*.log')), copies)

    def test_copy_is_private_and_sanitised(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'tmp').mkdir()
            (root / 'var-log').mkdir()
            secrets = ('https://example.invalid/token?sig=abc', 'http://192.0.2.1/x',
                       'ssid:HomeNet', 'ssid=HomeNet', 'serialno=G0123456789',
                       'aa:BB:cc:DD:ee:FF', 'AirPlay service name is "Kitchen Echo"')
            (root / 'init.log').write_text('init ' + ' '.join(secrets) + ' INIT-END\n')
            # A tail that cuts through a URL must not keep its scheme-less half.
            # The 4 KiB tail starts at "ttps://...", which the redaction
            # would no longer recognise as a URL.
            cut_line = 'ttps://example.invalid/RECONCILE-CUT-SECRET\n'
            end = '\nRECONCILE-END\n'
            cut = ('start h' + cut_line
                   + 'r' * (4096 - len(cut_line) - len(end)) + end)
            (root / 'tmp/libreecho-airplayd.reconcile.log').write_text(cut)
            (root / 'var-log/libreecho-airplayd.log').write_text(' '.join(secrets) + ' DAEMON-END\n')
            result = self.preserve(root, 'airplayd')
            self.assertEqual(result.returncode, 0, result.stderr)
            [copy] = list((root / 'data/libreecho/logs').glob('libreecho-airplayd-start-*.log'))
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
            text = copy.read_text()
            for marker in ('INIT-END', 'RECONCILE-END', 'DAEMON-END', 'URL', 'ssid:SSID',
                           'ssid=SSID', 'serialno=SERIAL', 'MAC',
                           'AirPlay service name is "REDACTED"'):
                self.assertIn(marker, text)
            for secret in ('example.invalid', '192.0.2.1', 'HomeNet', 'G0123456789',
                           'aa:BB', 'Kitchen Echo', 'RECONCILE-CUT', 'sig=abc'):
                self.assertNotIn(secret, text)


if __name__ == '__main__':
    unittest.main()
