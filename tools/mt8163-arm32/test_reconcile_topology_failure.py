"""A failed voice topology must not keep the playback graph down.

The OTA confirm probe needs the persisted feature services (airplay2 above
all). A voice daemon that misses its start window used to abort the whole
reconcile before any of them started, which rolled a healthy candidate back.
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
    def run_reconcile(self, topology_rc: int) -> tuple[list[str], str]:
        body = shell_function(RECONCILE.read_text(), 'reconcile')
        with tempfile.TemporaryDirectory() as temporary:
            started = Path(temporary) / 'started'
            logs = Path(temporary) / 'log'
            script = f'''
log() {{ printf '%s\\n' "$*" >>"{logs}"; }}
read_policy() {{ SERVICE_PROFILE=production; FEATURE_POLICY=preserve; }}
select_topology() {{ persisted_features="wakeword airplay2"; return 0; }}
reconcile_topology() {{ return {topology_rc}; }}
start_feature() {{ printf '%s\\n' "$1" >>"{started}"; }}
preserve_failure_logs() {{ :; }}
{body}
reconcile
printf 'rc=%s\\n' "$?"
'''
            result = subprocess.run(['sh', '-c', script], capture_output=True,
                                    text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f'rc={topology_rc}')
            features = started.read_text().split() if started.exists() else []
            return features, logs.read_text()

    def test_topology_failure_still_starts_persisted_features(self) -> None:
        features, logs = self.run_reconcile(1)
        self.assertEqual(features, ['wakeword', 'airplay2'])
        self.assertIn('feature-service-topology-reconcile-failed', logs)
        self.assertIn('feature-services-continued-after-topology-failure', logs)

    def test_healthy_topology_starts_features(self) -> None:
        features, logs = self.run_reconcile(0)
        self.assertEqual(features, ['wakeword', 'airplay2'])
        self.assertIn('feature-services-reconciled', logs)


class PreserveFailureLogsTests(unittest.TestCase):
    """The /data copies of a failed start are bounded in count and size."""

    def preserve(self, root: Path, service: str, keep: int = 4) -> subprocess.CompletedProcess:
        busybox = shutil.which('busybox') or '/bin/busybox'
        body = shell_function(RECONCILE.read_text(), 'preserve_failure_logs')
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
            (root / 'init.log').write_text('i' * 100_000 + 'INIT-TAIL\n')
            (root / 'tmp/libreecho-esphomed.reconcile.log').write_text('r' * 50_000 + 'RECONCILE-TAIL\n')
            (root / 'var-log/libreecho-esphomed.log').write_text('d' * 50_000 + 'DAEMON-TAIL\n')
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


if __name__ == '__main__':
    unittest.main()
