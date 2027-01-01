"""Run with the staged production residency modules on the import path. No live workers."""
from contextlib import nullcontext
import unittest
from unittest.mock import Mock, patch

from residency_runtime import NativeResidencyRuntime


class CompactPressureTests(unittest.TestCase):
    def setUp(self):
        host = self.host = NativeResidencyRuntime.__new__(NativeResidencyRuntime)
        host.requests = Mock(pressure_held=True, pressure_context=None)
        host.requests.watch.side_effect = lambda failed, recover: 'recover' if failed(False) else None
        host.control = Mock()
        host.control.gate.active = 0
        host.pressure_sample_at = 0
        host.compact_ready_since = None
        host.pressure_probe = Mock(return_value=(5300, 10000, 30000))
        host.transition_scope = nullcontext
        host._allowed = lambda: True
        host._solo_target = lambda: 262144
        host.owner_sid = 'owner'
        host.verify_release = Mock(return_value=True)
        host.free_vram = Mock(return_value=14000)
        host._configure_large_context = Mock()
        host.renewal = Mock(fault=None)
        host.renewal.client.command.return_value = {'admitting': True}
        host.journal = Mock()
        host.journal.active.return_value = {'profile': 'large'}
        host.journal.begin_handoff.side_effect = lambda target, *_: target
        host.journal.commit.side_effect = lambda target, placements, _: {'profile': target, 'placements': placements}
        host.endpoints = Mock()
        host.endpoints.endpoints = {'rtx-27b': object(), 'rtx-4b-small': object()}
        host.endpoints.wait_drained.return_value = True
        host.runners = {k: Mock() for k in ('rtx-27b', 'rtx-4b-small', 'rtx-4b')}
        host.runners['rtx-4b-small'].exited.return_value = False
        host.runners['rtx-4b'].start.return_value = (object(), None, None)
        host.settings = {k: {} for k in host.runners}

    def compact(self):
        h = self.host
        helper = h.endpoints.endpoints['rtx-4b-small']
        current = h._handoff('normal', lambda _: None)
        self.assertEqual(current['profile'], 'compact')
        self.assertEqual(h.endpoints.endpoints, {'rtx-4b-small': helper})
        h.runners['rtx-4b'].start.assert_not_called()
        h.runners['rtx-27b'].stop.assert_called_once()
        h.verify_release.assert_called_once_with('rtx-27b', current)
        h.journal.active.return_value = current

    def poll(self, at):
        with patch('residency_runtime.time.monotonic', return_value=at):
            return self.host.poll()

    def test_replay_pressure_then_stable_upgrade(self):
        self.compact()
        h = self.host
        for at, ram in enumerate((1118, 286, 95, 408, 5300, 3100, 5300, 5300, 5300), 1):
            h.pressure_probe.return_value = (ram, 14000, 30000)
            self.assertIsNone(self.poll(at * 10))
        self.assertEqual(self.poll(100), 'recover')
        result = h._recover(False, lambda _: None)
        self.assertEqual(result['profile'], 'normal')
        self.assertEqual(set(h.endpoints.endpoints), {'rtx-4b'})

    def test_busy_or_stale_samples_break_streak(self):
        self.compact()
        h = self.host
        self.assertIsNone(self.poll(10))
        self.assertIsNone(self.poll(60))
        h.control.gate.active = 1
        self.assertIsNone(self.poll(70))
        h.control.gate.active = 0
        self.assertIsNone(self.poll(80))
        h.pressure_probe.side_effect = OSError()
        self.assertIsNone(self.poll(90))
        h.pressure_probe.side_effect = None
        self.assertIsNone(self.poll(100))
        self.assertIsNone(self.poll(110))
        for sample in [(5300, 1024, 30000), (5300, 10000, 11000)]:
            h.pressure_probe.return_value = sample
            self.assertIsNone(self.poll(h.pressure_sample_at + 10))
            self.assertIsNone(h.compact_ready_since)

    def test_dead_helper_recovered_immediately(self):
        self.compact()
        self.host.runners['rtx-4b-small'].exited.return_value = True
        self.assertEqual(self.poll(1), 'recover')

    def test_manual_unload_and_vram_only_hold_keep_normal_path(self):
        for held, context in [(False, None), (True, 131072)]:
            with self.subTest(held=held):
                self.setUp()
                self.host.requests.pressure_held = held
                self.host.requests.pressure_context = context
                result = self.host._handoff('normal', lambda _: None)
                self.assertEqual(result['profile'], 'normal')

    def test_failed_release_does_not_launch_replacement(self):
        self.host.verify_release.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'release cannot be verified'):
            self.host._handoff('normal', lambda _: None)
        self.host.runners['rtx-4b'].start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
