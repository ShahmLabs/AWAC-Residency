import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from residency_transition import crashed_backends, handoff_profile, recover_backends, switch_profile
from residency_requests import LargePressureHold, ResidencyRequests
from residency_runtime import NativeResidencyRuntime


class ResidencyTransitionTests(unittest.TestCase):
    def test_pressure_restores_only_its_own_unload_and_preserves_context(self):
        for cancel_restore in (False, True):
            with self.subTest(cancel_restore=cancel_restore):
                handoff = Mock(side_effect=lambda profile, _: {'profile': profile})
                requests = ResidencyRequests(handoff, lambda: True, configure_context=lambda context: context or 131072)
                def sample(ram, free, alive, now, dedicated_mib):
                    return requests.observe_pressure(ram, free, large_alive=alive, now=now,
                                                     resident_vram=dedicated_mib * 1024**2, reserve=2048)
                try:
                    for now in (0, 10, 20, 30):
                        self.assertIsNone(sample(500, 500, False, now, 4834))
                    handoff.assert_not_called()

                    requests.request(True, 131072).result(5)
                    for now in (40, 50):
                        self.assertIsNone(sample(800, 500, True, now, 18972))
                    sample(800, 500, True, 60, 18972).result(5)
                    self.assertTrue(requests.status()['pressure_hold'])
                    with self.assertRaises(LargePressureHold):
                        requests.request(True)
                    if cancel_restore:
                        requests.command('residency-unload')
                    for now in range(70, 170, 10):
                        self.assertIsNone(sample(5000, 16185, False, now, 4834))
                    for now in range(170, 260, 10):
                        self.assertIsNone(sample(5000, 16186, False, now, 4834))
                    result = sample(5000, 16186, False, 260, 4834)
                    if cancel_restore:
                        self.assertIsNone(result)
                        self.assertEqual(requests.status()['state'], 'unloaded')
                    else:
                        result.result(5)
                        self.assertEqual(requests.status()['context'], 131072)
                    self.assertEqual([call.args[0] for call in handoff.call_args_list],
                                     ['large', 'normal'] + ([] if cancel_restore else ['large']))
                finally:
                    requests.close()

    def test_failed_large_load_restores_rtx_only_after_verified_release(self):
        for safe in (True, False):
            with self.subTest(verified_release=safe):
                current = {'profile': 'intel'}
                runtime = SimpleNamespace(
                    transition_scope=nullcontext, _allowed=lambda: True,
                    journal=Mock(**{'active.return_value': current}),
                    renewal=Mock(fault=False), endpoints=SimpleNamespace(endpoints={'intel-4b': object()}),
                    runners={}, settings={}, owner_sid='S-1-5-18',
                    verify_release=Mock(return_value=safe), free_vram=lambda: 4096,
                    _configure_large_context=Mock(),
                )
                with patch('residency_runtime.handoff_profile') as handoff:
                    handoff.side_effect = [RuntimeError('27B load failed'), {'profile': 'normal'}]
                    requests = ResidencyRequests(
                        lambda profile, progress: NativeResidencyRuntime._handoff(runtime, profile, progress),
                        lambda: True,
                    )
                    try:
                        with self.assertLogs('residency_requests', level='ERROR'):
                            with self.assertRaises(RuntimeError):
                                requests.request(True).result(5)
                        runtime.verify_release.assert_called_once_with('rtx-27b', current)
                        self.assertEqual(requests.status()['state'], 'unloaded' if safe else 'failed')
                        self.assertEqual(requests.status()['desired'], not safe)
                        self.assertEqual([call.args[5] for call in handoff.call_args_list],
                                         ['large', 'normal'] if safe else ['large'])
                    finally:
                        requests.close()

    def test_failed_handoff_reports_failure_to_controller_log(self):
        handoff = Mock(side_effect=RuntimeError('Native runner listener ownership mismatch'))
        requests = ResidencyRequests(handoff, lambda: True)
        try:
            with self.assertLogs('residency_requests', level='ERROR') as captured:
                with self.assertRaisesRegex(RuntimeError, 'listener ownership mismatch'):
                    requests.request(True).result(5)
            self.assertIn('listener ownership mismatch', captured.output[0])
            self.assertEqual(requests.status()['state'], 'failed')
        finally:
            requests.close()

    def test_explicit_context_survives_recovery_and_automatic_load_uses_default(self):
        selected = []

        def configure(context):
            selected.append(context or 65536)
            return selected[-1]

        handoff = Mock(return_value={'profile': 'large'})
        requests = ResidencyRequests(handoff, lambda: True, configure_context=configure)
        try:
            requests.command('residency-load-128k')
            requests.future.result(5)
            self.assertEqual(requests.status()['context'], 131072)
            with self.assertRaisesRegex(RuntimeError, 'context'):
                requests.command('residency-load-64k')
            restore = Mock(return_value={'profile': 'large'})
            requests.watch(lambda _: True, restore).result(5)
            self.assertEqual(requests.status()['context'], 131072)
            requests.command('residency-unload')
            requests.future.result(5)
            requests.request(True).result(5)
            self.assertEqual(requests.status()['context'], 65536)
            self.assertEqual(selected, [131072, 65536])
        finally:
            requests.close()

    def test_27b_requests_share_the_handoff_and_operator_can_unload(self):
        started, finish = threading.Event(), threading.Event()
        targets = []

        def handoff(profile, progress):
            targets.append(profile)
            if profile == 'large':
                progress('start:intel-4b')
                started.set()
                self.assertTrue(finish.wait(5))

        requests = ResidencyRequests(handoff, lambda: True)
        try:
            first = requests.request(True)
            self.assertTrue(started.wait(5))
            self.assertIs(requests.request(True), first)
            self.assertEqual(requests.command('residency-load'), {'accepted': True})
            with self.assertRaises(RuntimeError):
                requests.command('residency-unload')
            status = requests.status()
            self.assertEqual((status['state'], status['stage']), ('loading', 'start:intel-4b'))
            self.assertFalse(status['can_change'])
            finish.set()
            first.result(5)
            self.assertTrue(requests.status()['desired'])
            self.assertEqual(requests.command('residency-unload'), {'accepted': True})
            requests.future.result(5)
            self.assertEqual(requests.status(), {'state': 'unloaded', 'desired': False, 'can_change': True})
            self.assertEqual(targets, ['large', 'normal'])
        finally:
            finish.set()
            requests.close()

    def fixtures(self):
        trace = []
        journal = Mock()
        journal.begin.return_value = 4
        journal.commit.return_value = {'epoch': 4, 'profile': 'large'}
        renewal = Mock()
        renewal.fault = False
        renewal.lock = threading.RLock()
        renewal.enable.side_effect = lambda **options: trace.append('open') or True
        renewal.close.side_effect = lambda: trace.append('close')
        renewal.client.command.return_value = {'admitting': False, 'active': 0, 'drained': True}
        renewal.client.commit_residency.side_effect = lambda *_: trace.append('routes')
        endpoints = Mock()
        runners = {name: Mock() for name in ('rtx-4b', 'intel-4b', 'rtx-27b')}
        for name, runner in runners.items():
            runner.stop.side_effect = lambda name=name: trace.append('stop ' + name)
            runner.start.side_effect = lambda name: (trace.append('start ' + name), None, None)
        settings = {name: {} for name in runners}
        return trace, journal, renewal, endpoints, runners, settings

    def test_watcher_repairs_only_an_exited_runner_in_the_authorized_profile(self):
        _, _, _, endpoints, runners, _ = self.fixtures()
        endpoints.endpoints = {'intel-4b': object(), 'rtx-27b': object()}
        current = {'profile': 'large', 'placements': {name: object() for name in endpoints.endpoints}}
        runners['intel-4b'].exited.return_value = False
        runners['rtx-27b'].exited.return_value = True
        recovered = Mock(return_value={'profile': 'large'})
        allowed = False
        requests = ResidencyRequests(Mock(), lambda: allowed)
        self.addCleanup(requests.close)

        def failed(desired):
            return crashed_backends(current, endpoints, runners, desired)

        self.assertIsNone(requests.watch(failed, recovered))
        allowed = True
        self.assertIsNone(requests.watch(failed, recovered))
        requests.request(True).result(5)
        self.assertEqual(failed(True), ('rtx-27b',))
        requests.watch(failed, recovered).result(5)
        recovered.assert_called_once()
        self.assertIs(recovered.call_args.args[0], True)
        self.assertEqual(requests.status()['state'], 'loaded')

    def test_recovery_keeps_the_surviving_endpoint_and_publishes_only_after_commit(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        endpoints.control.gate.cv = threading.Condition()
        intel_endpoint = object()
        endpoints.endpoints = {'intel-4b': intel_endpoint, 'rtx-27b': object()}
        endpoints.wait_drained.return_value = True
        journal.active.return_value = {'profile': 'large', 'placements': dict(endpoints.endpoints)}
        journal.begin_replacement.return_value = 5
        renewal.client.command.return_value = {'admitting': True, 'active': 1, 'drained': False}
        runners['intel-4b'].exited.return_value = False
        runners['rtx-27b'].exited.return_value = True

        def sign(epoch, profile, *, handoff):
            self.assertEqual(endpoints.endpoints, {'intel-4b': intel_endpoint})
            self.assertEqual((epoch, profile, handoff), (5, 'large', True))
            trace.append('routes')

        renewal.client.commit_residency.side_effect = sign
        recover_backends(journal, renewal, endpoints, runners, settings, True,
                         lambda backend, serving: list(serving['placements']) == ['intel-4b'],
                         lambda: 4371, lambda _: None)
        self.assertEqual(trace, ['stop rtx-27b', 'start rtx-27b', 'routes'])
        self.assertIs(endpoints.endpoints['intel-4b'], intel_endpoint)
        self.assertIn('rtx-27b', endpoints.endpoints)
        renewal.close.assert_not_called()

    def test_switch_stops_only_after_drain_and_opens_after_verified_split(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        result = switch_profile(journal, renewal, endpoints, runners, settings, 'large',
                                'S-1-5-18', 'request-42', lambda: True, lambda: 4096, lease_seconds=30)
        self.assertEqual(result, {'epoch': 4, 'profile': 'large'})
        self.assertEqual(trace, ['close', 'stop rtx-4b', 'stop intel-4b', 'stop rtx-27b',
                                 'start rtx-27b', 'start intel-4b', 'routes', 'open'])
        journal.verify_pending.assert_called_once()
        self.assertEqual(set(endpoints.endpoints), {'intel-4b', 'rtx-27b'})

    def test_drain_timeout_leaves_live_process_untouched(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        renewal.client.command.return_value = {'admitting': False, 'active': 1, 'drained': False}
        with self.assertRaisesRegex(TimeoutError, 'drain'):
            switch_profile(journal, renewal, endpoints, runners, settings, 'large',
                           'S-1-5-18', 'request-42', lambda: True, lambda: 4096, drain_timeout=0)
        self.assertEqual(trace, ['close'])
        journal.begin.assert_not_called()

    def test_recovery_retires_the_old_epoch_only_after_verified_release(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        renewal.fault = True
        idle = False

        def recover():
            return switch_profile(journal, renewal, endpoints, runners, settings, 'normal',
                                  'S-1-5-18', 'restart', lambda: idle, lambda: 4096,
                                  recovery=True)

        with self.assertRaisesRegex(RuntimeError, 'release'):
            recover()
        journal.begin.assert_not_called()
        renewal.enable.assert_not_called()
        self.assertFalse(any(entry.startswith('start') for entry in trace))
        idle = True
        recover()
        journal.begin.assert_called_once_with('normal', 'S-1-5-18', 'restart', recovery=True)
        renewal.enable.assert_called_once_with()
        self.assertEqual(trace[-3:], ['start rtx-4b', 'routes', 'open'])

    def test_ordered_handoffs_keep_outgoing_4b_until_replacement_routes(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        endpoints.endpoints = {'rtx-4b': object()}
        endpoints.wait_drained.side_effect = lambda backend, _: trace.append('drain ' + backend) or True
        journal.active.return_value = {'profile': 'normal'}
        renewal.client.command.return_value = {'admitting': True, 'active': 0, 'drained': False}
        journal.begin_handoff.side_effect = lambda profile, *args: journal.begin_handoff.call_count
        journal.commit.side_effect = lambda epoch, *args: {
            'profile': journal.begin_handoff.call_args.args[0], 'epoch': epoch}
        renewal.client.commit_residency.side_effect = lambda epoch, profile, **kwargs: trace.append('route ' + profile)
        args = (journal, renewal, endpoints, runners, settings)
        policy = ('S-1-5-18', 'handoff', lambda backend, _: trace.append('release ' + backend) or True,
                  lambda: 4371)
        large = handoff_profile(*args, 'large', *policy)
        self.assertEqual(trace, ['start intel-4b', 'route intel', 'drain rtx-4b', 'stop rtx-4b',
                                 'release rtx-4b', 'start rtx-27b', 'route large'])
        self.assertEqual(set(endpoints.endpoints), {'intel-4b', 'rtx-27b'})
        journal.active.return_value = large
        trace.clear()
        handoff_profile(*args, 'normal', *policy)
        self.assertEqual(trace, ['route intel', 'drain rtx-27b', 'stop rtx-27b', 'release rtx-27b',
                                 'start rtx-4b', 'route normal', 'drain intel-4b', 'stop intel-4b',
                                 'release intel-4b'])
        self.assertEqual(set(endpoints.endpoints), {'rtx-4b'})
        renewal.close.assert_not_called()

    def test_unload_releases_27b_before_checking_rtx_capacity(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        intel = object()
        endpoints.endpoints = {'intel-4b': intel, 'rtx-27b': object()}
        endpoints.wait_drained.return_value = True
        journal.active.return_value = {'profile': 'large'}
        journal.commit.return_value = {'profile': 'intel'}
        renewal.client.command.return_value = {'admitting': True}
        renewal.client.commit_residency.side_effect = None

        def crowded_gpu():
            self.assertNotIn('rtx-27b', endpoints.endpoints)
            runners['rtx-27b'].stop.assert_called_once()
            raise RuntimeError('RTX is still busy')

        with self.assertRaisesRegex(RuntimeError, 'RTX is still busy'):
            handoff_profile(journal, renewal, endpoints, runners, settings, 'normal',
                            'S-1-5-18', 'release', lambda *_: True, crowded_gpu)
        self.assertEqual(endpoints.endpoints, {'intel-4b': intel})
        runners['intel-4b'].stop.assert_not_called()
        runners['rtx-4b'].start.assert_not_called()

    def test_watch_retries_rtx_4b_restoration_after_releasing_27b(self):
        runtime = SimpleNamespace(requests=Mock(), journal=Mock(), endpoints=Mock(), runners={}, _recover=Mock())
        runtime.journal.active.return_value = {'profile': 'intel', 'placements': {}}
        NativeResidencyRuntime.poll(runtime)
        needs_recovery, _ = runtime.requests.watch.call_args.args
        self.assertTrue(needs_recovery(False))
        self.assertFalse(needs_recovery(True))

        runtime.transition_scope = nullcontext
        runtime._allowed = lambda: True
        runtime.renewal, runtime.settings = Mock(), {}
        runtime.owner_sid = 'S-1-5-18'
        runtime.verify_release, runtime.free_vram = Mock(), Mock()
        runtime._configure_large_context = Mock()
        with patch('residency_runtime.handoff_profile', return_value={'profile': 'normal'}) as restore:
            self.assertEqual(NativeResidencyRuntime._recover(runtime, False, Mock()), {'profile': 'normal'})
            self.assertEqual(restore.call_args.args[5], 'normal')
        runtime._configure_large_context.assert_called_once_with()

    def test_failed_intel_start_leaves_rtx_4b_routed(self):
        trace, journal, renewal, endpoints, runners, settings = self.fixtures()
        old_endpoint = object()
        endpoints.endpoints = {'rtx-4b': old_endpoint}
        renewal.client.command.return_value = {'admitting': True, 'active': 1, 'drained': False}
        journal.active.return_value = {'profile': 'normal'}
        runners['intel-4b'].start.side_effect = RuntimeError('Cannot load Intel 4B')
        with self.assertRaisesRegex(RuntimeError, 'Cannot load Intel'):
            handoff_profile(journal, renewal, endpoints, runners, settings, 'large',
                            'S-1-5-18', 'failed-preload', lambda *args: True, lambda: 4390)
        self.assertEqual(endpoints.endpoints, {'rtx-4b': old_endpoint})
        renewal.client.commit_residency.assert_not_called()
        runners['rtx-4b'].stop.assert_not_called()
        renewal.close.assert_not_called()

        runners['intel-4b'].start.side_effect = lambda backend: (object(), None, None)
        runners['intel-4b'].placement.side_effect = RuntimeError('Intel placement could not be verified')
        with self.assertRaisesRegex(RuntimeError, 'Intel placement'):
            handoff_profile(journal, renewal, endpoints, runners, settings, 'large',
                            'S-1-5-18', 'failed-placement', lambda *args: True, lambda: 4390)
        self.assertEqual(endpoints.endpoints, {'rtx-4b': old_endpoint})
        runners['intel-4b'].stop.assert_called_once()
        runners['rtx-4b'].stop.assert_not_called()
        renewal.client.commit_residency.assert_not_called()
