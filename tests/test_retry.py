"""Daemon contracts: real loop with only cloud, clock and OS lock seams."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def outcome(status="capacity", stop=False, reason="out_of_host_capacity", instance_id=None):
    return dict(status=status, stop=stop, reason=reason, instance_id=instance_id)


class Clock:
    def __init__(self):
        self.now = 0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name)
        self.clock = Clock()
        self.locked = False
        self.starts = []
        self.received_env = []
        self.environ = {"OCI_CLI_KEY_CONTENT": "must-not-be-logged", "GITHUB_OUTPUT": "must-not-be-written"}

    @contextlib.contextmanager
    def lock(self, state_dir):
        self.assertEqual(Path(state_dir), self.state)
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def invoke(self, responses, durations=None, callback=None, **kwargs):
        from scripts import retry
        self.retry = retry
        pending = iter(responses)
        durations = iter(durations or [0] * len(responses))
        def attempt(argv, environ):
            self.assertTrue(self.locked)
            self.assertEqual(argv, [])
            self.starts.append(self.clock.now)
            self.received_env.append(environ)
            if callback:
                callback(environ)
            self.clock.now += next(durations)
            code, body = next(pending)
            print(body if isinstance(body, str) else json.dumps(body))
            return code
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            code = self.retry.run(self.state, attempt=attempt, environ=self.environ,
                                  monotonic=self.clock.monotonic, sleeper=self.clock.sleep,
                                  lock_factory=self.lock, **kwargs)
        self.assertFalse(self.locked)
        self.assertNotIn("must-not", log.getvalue())
        return code, [json.loads(line) for line in log.getvalue().splitlines()]

    @unittest.skipIf(sys.platform == "linux", "non-Linux entrypoint guard")
    def test_real_entrypoint_rejects_non_linux_without_api_or_state(self):
        process = subprocess.run([sys.executable, str(ROOT / "scripts" / "retry.py")],
                                 cwd=self.directory.name, env={}, capture_output=True, text=True)
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertEqual(json.loads(process.stdout)["reason"], "linux_required")
        self.assertEqual(process.stderr, "")

    def test_created_stops_and_atomically_latches(self):
        created = outcome("created", True, "launch_verified", "ocid1.instance.oc1.ap-osaka-1.created")
        code, logs = self.invoke([(0, created)])
        self.assertEqual(code, 0)
        self.assertEqual(self.starts, [0])
        self.assertEqual({k: v for k, v in logs[0].items() if k != "timestamp"}, created)
        self.assertEqual(json.loads((self.state / ".stopped.json").read_text()), logs[0])
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(list(self.state.iterdir()), [self.state / ".stopped.json"])

    def test_existing_stop_marker_exits_before_any_attempt(self):
        marker = self.state / ".stopped.json"
        marker.write_text("previous durable decision")
        code, logs = self.invoke([])
        self.assertEqual(code, 0)
        self.assertEqual(self.starts, [])
        self.assertEqual(logs[0]["status"], "stopped")
        self.assertTrue(logs[0]["stop"])
        self.assertEqual(marker.read_text(), "previous durable decision")

    def test_only_capacity_and_throttle_repeat_start_to_start(self):
        terminal = outcome("existing", True, "a1_already_exists", "ocid1.instance.oc1.ap-osaka-1.existing")
        code, logs = self.invoke([(0, outcome()), (0, outcome("throttled", False, "rate_limited")), (0, terminal)], durations=[7, 4, 0])
        self.assertEqual(code, 0)
        self.assertEqual(self.starts, [0, 90, 180])
        self.assertEqual(self.clock.sleeps, [83, 86])
        self.assertEqual([item["status"] for item in logs], ["capacity", "throttled", "existing"])
        self.assertEqual(json.loads((self.state / ".stopped.json").read_text())["status"], "existing")

    def test_slow_attempt_never_overlaps_or_creates_catchup_burst(self):
        code, logs = self.invoke([(0, outcome()), (0, outcome()), (1, outcome("error", True, "invalid_configuration"))], durations=[105, 6, 0])
        self.assertEqual(code, 1)
        self.assertEqual(self.starts, [0, 105, 195])
        self.assertEqual(self.clock.sleeps, [84])

    def test_malformed_or_contradictory_result_stops_sanitized(self):
        cases = [(0, "secret-not-json"), (0, {}), (0, dict(outcome(), leaked="secret")),
                 (1, outcome()), (0, outcome("created", False)), (0, outcome("unknown", True)),
                 (0, outcome(stop="false")), (True, outcome()),
                 (0, outcome(reason="secret-not-approved")), (0, outcome(instance_id="secret"))]
        for response in cases:
            with self.subTest(response=response):
                (self.state / ".stopped.json").unlink(missing_ok=True)
                self.starts.clear()
                code, logs = self.invoke([response])
                self.assertEqual((code, logs[-1]["status"], logs[-1]["stop"]), (1, "uncertain", True))
                self.assertEqual(logs[-1]["reason"], "invalid_provision_result")
                self.assertEqual(len(self.starts), 1)
                self.assertEqual(json.loads((self.state / ".stopped.json").read_text()), logs[-1])
                self.assertNotIn("secret", json.dumps(logs))

    def test_daemon_passes_copied_environment_without_github_output(self):
        self.invoke([(1, outcome("error", True, "invalid_configuration"))])
        self.assertNotIn("GITHUB_OUTPUT", self.received_env[0])
        self.assertEqual(self.received_env[0]["OCI_CLI_KEY_CONTENT"], "must-not-be-logged")
        self.assertIn("GITHUB_OUTPUT", self.environ)

    def test_exception_or_interrupt_keeps_durable_uncertain_marker(self):
        for error in (RuntimeError("must-not-be-logged"), KeyboardInterrupt(), SystemExit(0)):
            with self.subTest(error=type(error).__name__):
                (self.state / ".stopped.json").unlink(missing_ok=True)
                observed = []
                def crash(env):
                    observed.append(json.loads((self.state / ".stopped.json").read_text()))
                    raise error
                code, logs = self.invoke([(0, outcome())], callback=crash)
                self.assertEqual(observed[0]["status"], "uncertain")
                self.assertEqual((code, logs[-1]["status"], logs[-1]["stop"]), (1, "uncertain", True))
                self.assertEqual(json.loads((self.state / ".stopped.json").read_text()), logs[-1])

    def test_sigterm_raises_outside_provision_exception_handler_and_latches(self):
        original = signal.getsignal(signal.SIGTERM)
        swallowed = []
        def terminate(env):
            try:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            except Exception:
                swallowed.append(True)
                raise
        code, logs = self.invoke([(0, outcome())], callback=terminate)
        self.assertEqual((code, logs[-1]["reason"]), (1, "interrupted"))
        self.assertEqual(swallowed, [])
        self.assertEqual(signal.getsignal(signal.SIGTERM), original)
        self.assertTrue((self.state / ".stopped.json").exists())

    def test_marker_created_during_wait_prevents_next_attempt(self):
        original_sleep = self.clock.sleep
        def latch_during_wait(delay):
            original_sleep(delay)
            (self.state / ".stopped.json").write_text("human-stop")
        self.clock.sleep = latch_during_wait
        code, logs = self.invoke([(0, outcome()), (1, outcome("error", True, "invalid_configuration"))])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(logs[-1]["reason"], "stop_latch_present")
        self.assertEqual((self.state / ".stopped.json").read_text(), "human-stop")

    def test_linux_flock_is_nonblocking_whole_context_and_separate_from_latch(self):
        from scripts import retry
        from types import SimpleNamespace
        from unittest.mock import patch
        calls = []
        fake = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=lambda fd, flags: calls.append(flags))
        with patch.dict(sys.modules, {"fcntl": fake}), patch.object(retry, "sys", SimpleNamespace(platform="linux")):
            with retry.daemon_lock(self.state):
                self.assertEqual(calls, [6])
                self.assertTrue((self.state / "runner.lock").exists())
                self.assertFalse((self.state / ".stopped.json").exists())
            self.assertEqual(calls, [6, 8])
            fake.flock = lambda fd, flags: (_ for _ in ()).throw(BlockingIOError())
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = retry.run(self.state, attempt=lambda *a, **k: self.fail("overlap"))
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(stream.getvalue())["reason"], "already_running")
            self.assertFalse((self.state / ".stopped.json").exists())

    def test_loop_records_and_notifies_every_50_then_success(self):
        from scripts import notifications
        from unittest.mock import patch
        self.environ.update(QQ_APP_ID='example', QQ_CLIENT_SECRET='private', QQ_TARGET_ID='A' * 32)
        tracker = notifications.Tracker(self.state, self.environ, sender=lambda text: {'message_id': 'initial'})
        tracker.state['attempts'] = 49
        notifications.atomic_json(tracker.path, tracker.state)
        sent = []
        sender = lambda text: sent.append(text) or {'message_id': 'accepted'}
        created = outcome('created', True, 'launch_verified', 'ocid1.instance.oc1.ap-osaka-1.created')
        with patch('scripts.notifications.QQSender', return_value=sender):
            code, logs = self.invoke([(0, outcome()), (0, created)])
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 2)
        self.assertIn('50', sent[0])
        self.assertIn('创建成功', sent[1])
        self.assertEqual(notifications.Tracker(self.state, self.environ, sender=sender).state['attempts'], 51)

    def test_success_delivery_retry_never_relaunches(self):
        from unittest.mock import patch
        self.environ.update(QQ_APP_ID='example', QQ_CLIENT_SECRET='private', QQ_TARGET_ID='A' * 32)
        calls = []
        def sender(text):
            calls.append(text)
            if len(calls) == 1:
                raise OSError('secret-network-detail')
            return {'message_id': 'accepted'}
        created = outcome('created', True, 'launch_verified', 'ocid1.instance.oc1.ap-osaka-1.created')
        with patch('scripts.notifications.QQSender', return_value=sender):
            code, logs = self.invoke([(0, created)])
        self.assertEqual(code, 0)
        self.assertEqual(self.starts, [0])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.clock.sleeps, [90])
        self.assertEqual(json.loads((self.state / '.stopped.json').read_text())['status'], 'created')

    def test_sigterm_queues_terminal_qq_without_counting_another_attempt(self):
        from scripts import notifications
        from unittest.mock import patch
        self.environ.update(QQ_APP_ID='example', QQ_CLIENT_SECRET='private', QQ_TARGET_ID='A' * 32)
        sent = []
        def sender(text):
            marker = json.loads((self.state / '.stopped.json').read_text())
            self.assertEqual((marker['status'], marker['reason']), ('uncertain', 'interrupted'))
            queued = json.loads((self.state / 'notifications.json').read_text())
            self.assertEqual(queued['attempts'], 1)
            self.assertEqual(len(queued['pending']), 1)
            sent.append(text)
            if len(sent) == 1:
                raise OSError('must-not-be-logged')
            return {'message_id': 'accepted'}
        original_sleep = self.clock.sleep
        def interrupt_first_wait(delay):
            original_sleep(delay)
            if len(self.clock.sleeps) == 1:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        self.clock.sleep = interrupt_first_wait
        with patch('scripts.notifications.QQSender', return_value=sender):
            code, logs = self.invoke([(0, outcome())])
        self.assertEqual(code, 1)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertIn('uncertain / interrupted', sent[0])
        self.assertNotIn('must-not', sent[0])
        self.assertEqual(self.starts, [0])
        self.assertEqual(self.clock.sleeps, [90, 90])
        state = notifications.Tracker(self.state, self.environ, sender=sender).state
        self.assertEqual(state['attempts'], 1)
        self.assertEqual(state['pending'], [])
        self.assertEqual(state['last_receipt']['message_id'], 'accepted')
        self.assertEqual(logs[-1]['reason'], 'qq_delivery_failed')

    def test_interrupted_attempt_pending_qq_is_delivered_after_restart_without_oci(self):
        from scripts import notifications, retry
        from unittest.mock import patch
        self.environ.update(QQ_APP_ID='example', QQ_CLIENT_SECRET='private', QQ_TARGET_ID='A' * 32)
        tracker = notifications.Tracker(self.state, self.environ, sender=lambda text: None)
        tracker.state['attempts'] = 7
        notifications.atomic_json(tracker.path, tracker.state)
        def terminate(env):
            raise retry.Terminated('must-not-be-logged')
        def unavailable(text):
            raise OSError('must-not-be-logged')
        def stop_wait(delay):
            raise RuntimeError('must-not-be-logged')
        self.clock.sleep = stop_wait
        with patch('scripts.notifications.QQSender', return_value=unavailable):
            code, logs = self.invoke([(0, outcome())], callback=terminate)
        self.assertEqual(code, 1)
        queued = json.loads(tracker.path.read_text())
        self.assertEqual(len(queued['pending']), 1)
        self.assertEqual(queued['attempts'], 7)
        marker = (self.state / '.stopped.json').read_text()
        self.starts.clear()
        delivered = []
        sender = lambda text: delivered.append(text) or {'message_id': 'restart-accepted'}
        with patch('scripts.notifications.QQSender', return_value=sender):
            code, logs = self.invoke([])
        self.assertEqual(code, 0)
        self.assertEqual(self.starts, [])
        self.assertEqual(delivered, [queued['pending'][0]['content']])
        self.assertEqual((self.state / '.stopped.json').read_text(), marker)
        state = json.loads(tracker.path.read_text())
        self.assertEqual((state['attempts'], state['pending']), (7, []))
        self.assertEqual(state['last_receipt']['message_id'], 'restart-accepted')
        self.assertEqual(logs[-1]['reason'], 'stop_latch_present')

    def test_interval_below_90_never_calls_provision(self):
        for interval in (0, 89, True, 90.5):
            with self.subTest(interval=interval):
                code, logs = self.invoke([], interval=interval)
                self.assertEqual((code, logs[-1]["reason"]), (1, "invalid_interval"))
                self.assertEqual(self.starts, [])

    def test_cli_defaults_and_flags_reach_loop_on_linux(self):
        from scripts import retry
        from types import SimpleNamespace
        from unittest.mock import patch
        with patch.object(retry, "sys", SimpleNamespace(platform="linux")), patch.object(retry, "run", return_value=0) as runner:
            self.assertEqual(retry.main([]), 0)
            runner.assert_called_once_with(Path("/var/lib/oci-arm-retry"), interval=90)
            runner.reset_mock()
            self.assertEqual(retry.main(["--state-dir", str(self.state), "--interval", "120"]), 0)
            runner.assert_called_once_with(self.state, interval=120)


if __name__ == "__main__":
    unittest.main()
