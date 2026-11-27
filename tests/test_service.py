"""Deployment unit must preserve daemon ownership and stop semantics."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ServiceTests(unittest.TestCase):
    def test_isolated_90_second_daemon_has_no_automatic_restart(self):
        unit = ROOT / 'deploy' / 'oci-arm-retry.service'
        self.assertTrue(unit.is_file(), 'isolated deployment unit is missing')
        text = unit.read_text(encoding='utf-8')
        for setting in (
            'User=oci-arm-retry', 'Group=oci-arm-retry',
            'WorkingDirectory=/opt/oci-arm-retry',
            'ExecStart=/opt/oci-arm-retry/.venv/bin/python -u scripts/retry.py --interval 90 --state-dir /var/lib/oci-arm-retry',
            'EnvironmentFile=/etc/oci-arm-retry/environment',
            'StateDirectory=oci-arm-retry', 'StateDirectoryMode=0700',
            'Restart=no', 'UMask=0077', 'NoNewPrivileges=true',
            'ProtectHome=true', 'ProtectSystem=strict', 'PrivateTmp=true',
            'ReadWritePaths=/var/lib/oci-arm-retry', 'TimeoutStopSec=90',
            'WantedBy=multi-user.target',
        ):
            self.assertIn(setting, text)
        self.assertNotIn('Restart=always', text)


if __name__ == '__main__':
    unittest.main()
