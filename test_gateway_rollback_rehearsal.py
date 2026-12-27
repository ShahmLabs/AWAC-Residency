import unittest
from unittest.mock import Mock, patch

from gateway_rollback_rehearsal import run_trial


class RollbackRehearsalTests(unittest.TestCase):
    def test_native_restoration_retries_once_after_controller_exit(self):
        import gateway_rollback_rehearsal as rehearsal

        with (patch.object(rehearsal.a, 'start_controller') as start,
              patch.object(rehearsal.a, 'wait_for', side_effect=[RuntimeError('Kuma RPC login timeout'), None]),
              patch.object(rehearsal.a.installed, 'task', return_value={'enabled': True, 'state': 'Ready'})):
            rehearsal.start_restored_controller()
        self.assertEqual(start.call_count, 2)

    def test_native_restoration_does_not_restart_running_controller(self):
        import gateway_rollback_rehearsal as rehearsal

        with (patch.object(rehearsal.a, 'start_controller') as start,
              patch.object(rehearsal.a, 'wait_for', side_effect=RuntimeError('Still starting')),
              patch.object(rehearsal.a.installed, 'task', return_value={'enabled': True, 'state': 'Running'})):
            with self.assertRaisesRegex(RuntimeError, 'Still starting'):
                rehearsal.start_restored_controller()
        start.assert_called_once_with()

    def test_restore_runs_even_when_the_switch_fails_partway(self):
        switch = Mock(side_effect=RuntimeError('gateway recreate failed'))
        infer = Mock()
        restore = Mock()
        with self.assertRaisesRegex(RuntimeError, 'gateway recreate failed'):
            run_trial(switch, infer, restore)
        infer.assert_not_called()
        restore.assert_called_once_with()

    def test_restore_error_is_reported_with_the_trial_error(self):
        switch = Mock()
        infer = Mock(side_effect=RuntimeError('inference failed'))
        restore = Mock(side_effect=RuntimeError('restore failed'))
        with self.assertRaisesRegex(ExceptionGroup, 'Native restoration') as captured:
            run_trial(switch, infer, restore)
        self.assertEqual([str(item) for item in captured.exception.exceptions], ['inference failed', 'restore failed'])
