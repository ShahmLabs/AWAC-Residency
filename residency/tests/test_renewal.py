import http.client
import time
import unittest
from unittest.mock import Mock, patch

from renewal import Client, Renewal
from residency_client import ResidencyClient


class RenewalTests(unittest.TestCase):
    def setUp(self):
        self.client = ResidencyClient(('127.0.0.1', 1), bytes(32))
        self.until = time.monotonic() + 5
        self.opened = dict(admitting=True, active=0, drained=True)

    def test_retry_challenge_once_within_current_lease(self):
        for failure in (TimeoutError, http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
            with self.subTest(failure=failure):
                self.client.call = Mock(side_effect=[failure(), {}, self.opened])
                renewal = Renewal(self.client, lambda: True)
                renewal.enabled = True
                renewal.lease_until = self.until
                self.assertTrue(renewal.tick())
                calls = self.client.call.call_args_list
                self.assertEqual([c.args[0] for c in calls], ['GET', 'GET', 'POST'])
                self.assertEqual([c.kwargs['deadline'] for c in calls[1:]], [self.until] * 2)

    def test_no_retry_on_initial_open_expiry_denial_or_close(self):
        for action, deadline, allowed in [('open', None, True), ('open', 0, True),
                                         ('open', self.until, False), ('close', self.until, True)]:
            with self.subTest(action=action, deadline=deadline, allowed=allowed):
                self.client.call = Mock(side_effect=http.client.RemoteDisconnected)
                with self.assertRaises(http.client.RemoteDisconnected):
                    self.client.command(action, challenge_retry_until=deadline, retry_policy=lambda: allowed)
                self.client.call.assert_called_once_with('GET', '/challenge')

    def test_lost_command_reply_is_never_replayed(self):
        self.client.call = Mock(side_effect=[{}, http.client.RemoteDisconnected()])
        with self.assertRaises(http.client.RemoteDisconnected):
            self.client.command('open', 8, challenge_retry_until=self.until, retry_policy=lambda: True)
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['GET', 'POST'])

    def test_policy_change_or_expiry_after_second_read_blocks_post(self):
        for now, allowed in [(self.until, True), (self.until - 1, False)]:
            with self.subTest(now=now, allowed=allowed):
                self.client.call = Mock(side_effect=[TimeoutError(), {}])
                with patch('renewal.time.monotonic', side_effect=[self.until - 2, now]):
                    with self.assertRaises(TimeoutError):
                        self.client.command('open', 8, challenge_retry_until=self.until,
                                            retry_policy=Mock(side_effect=[True, allowed]))
                self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['GET', 'GET'])

    def test_repeated_failure_closes_and_requires_reconciliation(self):
        self.client.call = Mock(side_effect=[TimeoutError(), TimeoutError(), {},
                                             dict(admitting=False, active=0, drained=True)])
        renewal = Renewal(self.client, lambda: True)
        renewal.enabled = True
        renewal.lease_until = self.until
        self.assertFalse(renewal.tick())
        self.assertTrue(renewal.fault)
        self.assertFalse(renewal.enabled)
        self.assertEqual(self.client.call.call_args.kwargs['message']['action'], 'close')
        with self.assertRaises(RuntimeError):
            renewal.enable()
