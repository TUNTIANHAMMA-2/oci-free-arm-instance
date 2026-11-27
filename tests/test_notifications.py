"""Counter/outbox contracts independent of cloud and QQ HTTP."""
from pathlib import Path
import tempfile
import unittest
import importlib.util


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('scripts.notifications'), 'notification tracker is missing')
        global notifications
        from scripts import notifications
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.env = {'QQ_APP_ID': 'example', 'QQ_CLIENT_SECRET': 'private', 'QQ_TARGET_ID': 'target'}
        self.sent = []
        self.sender = lambda text: self.sent.append(text) or {'message_id': 'receipt'}

    def tracker(self, sender=None):
        return notifications.Tracker(self.path, self.env, sender=sender or self.sender)

    def test_every_50_actual_attempts_and_persists_count(self):
        tracker = self.tracker()
        for _ in range(49):
            tracker.record({'status': 'throttled', 'stop': False, 'instance_id': None, 'reason': 'rate_limited'})
        self.assertTrue(tracker.flush())
        self.assertEqual(self.sent, [])
        tracker = self.tracker()
        tracker.record({'status': 'capacity', 'stop': False, 'instance_id': None, 'reason': 'out_of_host_capacity'})
        self.assertTrue(tracker.flush())
        self.assertEqual(len(self.sent), 1)
        self.assertIn('50', self.sent[0])
        self.assertIn('尚未创建', self.sent[0])
        self.assertEqual(self.tracker().state['attempts'], 50)

    def test_success_immediate_and_no_duplicate_at_boundary(self):
        tracker = self.tracker()
        for _ in range(49):
            tracker.record({'status': 'capacity', 'stop': False, 'instance_id': None, 'reason': 'out_of_host_capacity'})
        tracker.record({'status': 'created', 'stop': True, 'instance_id': 'ocid1.instance.oc1.ap-osaka-1.created', 'reason': 'launch_verified'})
        self.assertTrue(tracker.flush())
        self.assertEqual(len(self.sent), 1)
        self.assertIn('创建成功', self.sent[0])
        self.assertIn('50', self.sent[0])
        self.assertTrue(self.tracker().flush())
        self.assertEqual(len(self.sent), 1)

    def test_failure_keeps_durable_outbox_and_retries_without_recording_attempt(self):
        def fail(text):
            raise RuntimeError('private must not be exposed')
        tracker = self.tracker(fail)
        tracker.record({'status': 'error', 'stop': True, 'instance_id': None, 'reason': 'oci_request_failed'})
        self.assertFalse(tracker.flush())
        reloaded = self.tracker()
        self.assertEqual(reloaded.state['attempts'], 1)
        self.assertEqual(len(reloaded.state['pending']), 1)
        self.assertTrue(reloaded.flush())
        self.assertEqual(reloaded.state['pending'], [])
        self.assertEqual(reloaded.state['attempts'], 1)

    def test_partial_configuration_and_corrupt_state_fail_closed(self):
        with self.assertRaises(ValueError):
            notifications.Tracker(self.path, {'QQ_APP_ID': 'example'})
        (self.path / 'notifications.json').write_text('{broken')
        with self.assertRaises(ValueError):
            self.tracker()


if __name__ == '__main__':
    unittest.main()
