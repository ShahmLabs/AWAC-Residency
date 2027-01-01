import unittest
from unittest.mock import Mock, patch

import check_controller_release as release


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        self.native = dict(state='unloaded', profile='normal')
        self.gateway = dict(admitting=True, active=0)
        self.telemetry = {'Native residency': self.native, 'HEVC encoding': 'Open | 0 ticket(s)',
                          'Ollama': 'Gateway Open | 0 active | not drained'}
        self.data = {'telemetry': self.telemetry, 'native-storage-status': {'gateway': self.gateway},
                     'status': dict(mode='normal', target=None, ready=True, fault=False)}

    def client(self, pipe, request, timeout):
        return dict(ok=True, result=self.data[request['action']])

    def test_idle_required_only_before_stop(self):
        self.assertTrue(release.healthy(self.client, idle=True))
        for source, changes in [(self.gateway, dict(active=1)), (self.native, dict(state='loaded')),
                                (self.native, dict(pressure_hold=True)),
                                (self.telemetry, {'HEVC encoding': 'Open | 1 ticket(s)'}),
                                (self.telemetry, {'Ollama': 'Gateway Open | 1 active |'})]:
            with self.subTest(changes=changes), patch.dict(source, changes):
                self.assertFalse(release.healthy(self.client, idle=True))
                self.assertTrue(release.healthy(self.client, idle=False))

    def test_unready_states(self):
        for source, changes in [(self.gateway, dict(admitting=False)), (self.native, dict(state='failed')),
                                (self.native, dict(state='recovering')), (self.data['status'], dict(fault=True)),
                                (self.data['status'], dict(ready=False))]:
            with self.subTest(changes=changes), patch.dict(source, changes):
                for idle in (True, False):
                    self.assertFalse(release.healthy(self.client, idle))
        with self.assertRaises(ValueError):
            release.healthy(Mock(return_value={'ok': False}), idle=False)

    def test_requires_consecutive_replies_after_pipe_failure(self):
        with patch.object(release, 'healthy', side_effect=[True, OSError(), True, True]) as check, \
                patch.object(release.time, 'sleep'):
            self.assertTrue(release.wait_ready(self.client))
            self.assertEqual(check.call_count, 4)

    def test_timeout_does_not_issue_recovery_commands(self):
        with patch.object(release.time, 'monotonic', side_effect=[0, 1, 181]), patch.object(release.time, 'sleep'):
            client = Mock(side_effect=TimeoutError)
            self.assertFalse(release.wait_ready(client))
            client.assert_called_once_with('AWAC-Production', {'action': 'status'}, timeout=3)
