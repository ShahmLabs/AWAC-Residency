import threading
import unittest
from unittest.mock import Mock

from benchmark_requests import BenchmarkRequests


class BenchmarkRequestTests(unittest.TestCase):
    def test_one_owned_case_and_no_paths_in_request(self):
        entered, release = threading.Event(), threading.Event()

        def run_case(case, run_id, stopping):
            self.assertEqual(case, 'f16-262144')
            self.assertEqual(len(run_id), 32)
            entered.set()
            release.wait(5)
            return 'SAFETY_ABORTED'

        queue = BenchmarkRequests(lambda sid: sid in ('owner', 'other'), run_case)
        self.addCleanup(queue.close)
        self.addCleanup(release.set)
        start = {'action': 'native-benchmark-start', 'case': 'f16-262144'}
        status = {'action': 'native-benchmark-status'}
        self.assertEqual(queue.dispatch('owner', status), {'state': 'IDLE'})
        with self.assertRaises(ValueError):
            queue.dispatch('owner', dict(start, path='C:/pilot.py'))
        with self.assertRaises(ValueError):
            queue.dispatch('owner', dict(start, case='../../pilot.py'))
        with self.assertRaises(PermissionError):
            queue.dispatch('unauthorized', start)
        accepted = queue.dispatch('owner', start)
        self.assertTrue(entered.wait(5))
        self.assertTrue(queue.active())
        self.assertEqual(queue.dispatch('owner', start)['id'], accepted['id'])
        with self.assertRaises(RuntimeError):
            queue.dispatch('owner', dict(start, case='mapped-q8_0'))
        with self.assertRaises(PermissionError):
            queue.dispatch('other', status)
        release.set()
        queue.close()
        self.assertFalse(queue.active())
        self.assertEqual(queue.dispatch('owner', status)['state'], 'SAFETY_ABORTED')

    def test_queued_case_checks_authority_again_before_launch(self):
        evaluated = threading.Event()
        run_case = Mock()

        def recheck(sid):
            if threading.current_thread() is threading.main_thread():
                return True
            evaluated.set()
            return False

        queue = BenchmarkRequests(recheck, run_case)
        self.addCleanup(queue.close)
        queue.dispatch('owner', {'action': 'native-benchmark-start', 'case': 'q4_0-8192'})
        self.assertTrue(evaluated.wait(5))
        queue.close()
        run_case.assert_not_called()
        self.assertEqual(queue.dispatch('owner', {'action': 'native-benchmark-status'})['state'], 'NOT_RUN')
