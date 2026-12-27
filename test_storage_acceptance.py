import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

import activate_native_fenced as activation
from storage_acceptance import StorageAcceptance
from preflight import reviewed_approval_digests


class StorageAcceptanceTests(unittest.TestCase):
    def test_wud_manifest_updates_only_the_reviewed_interlock(self):
        old = 'A' * 64
        candidate = b'reviewed AWAC interlock'
        after = hashlib.sha256(candidate).hexdigest().upper()
        original = json.dumps({'Assert-AwacIdle.py': old, 'Unchanged.ps1': 'B' * 64}).encode()
        with (patch.object(activation, 'WUD_GUARD_PIN', old),
              patch.object(activation, 'WUD_RELEASED_GUARD_PIN', after),
              patch.object(activation, 'WUD_PACKAGE_BEFORE', hashlib.sha256(original).hexdigest().upper(), create=True)):
            revised = activation.project_wud_release_manifest(original, candidate)
            self.assertEqual(revised, original.replace(old.encode(), after.encode()))
            with self.assertRaises(RuntimeError):
                activation.project_wud_release_manifest(original, candidate + b' drift')
            with self.assertRaises(RuntimeError):
                activation.project_wud_release_manifest(original + b' ', candidate)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.markers = [self.state / 'drain', self.state / 'stop']
        self.owner = 'S-1-5-21-1'
        self.tx = '64d38175-9a1b-40b3-a842-4340d58fd36b'
        marker = json.dumps({'owner': 'AWAC-native-storage', 'transaction': self.tx}).encode()
        for path in self.markers:
            path.write_bytes(marker)
        self.journal = self.state / 'native-storage-maintenance.json'
        self.journal.write_text(json.dumps({
            'schema': 1, 'owner': 'AWAC-native-storage', 'transaction': self.tx,
            'operator_sid': self.owner, 'phase': 'AwaitingProductionAcceptance',
            'marker_sha256': hashlib.sha256(marker).hexdigest().upper(),
        }), encoding='utf-8')
        self.original = self.journal.read_bytes()
        self.pin = hashlib.sha256(self.original).hexdigest().upper()
        self.time = 100

    def acceptance(self):
        return StorageAcceptance(self.state, self.markers, self.pin, clock=lambda: self.time)

    def test_restart_requires_return_to_maintenance_before_retry(self):
        acceptance = self.acceptance()
        self.assertFalse(acceptance.permits())
        acceptance.start(self.owner)
        self.assertTrue(acceptance.permits())
        restarted = self.acceptance()
        self.assertFalse(restarted.permits())
        self.assertTrue(restarted.interrupted())
        with self.assertRaises(RuntimeError):
            restarted.start(self.owner)
        restarted.complete(self.owner)
        self.assertFalse(restarted.interrupted())
        self.assertEqual(self.journal.read_bytes(), self.original)
        restarted.start(self.owner)
        self.assertTrue(restarted.permits())

    def test_changed_marker_revokes_until_a_new_acceptance(self):
        acceptance = self.acceptance()
        acceptance.start(self.owner)
        self.markers[0].write_bytes(b'foreign')
        self.assertFalse(acceptance.permits())
        self.assertTrue(acceptance.interrupted())
        self.assertFalse(acceptance.complete(self.owner))
        self.assertEqual(self.markers[0].read_bytes(), b'foreign')
        with self.assertRaises(RuntimeError):
            acceptance.start(self.owner)
        self.markers[0].write_bytes(self.markers[1].read_bytes())
        self.assertFalse(acceptance.permits())
        acceptance.start(self.owner)
        self.assertTrue(acceptance.permits())

    def test_deadline_requires_a_fresh_acceptance(self):
        acceptance = self.acceptance()
        self.assertIsNone(acceptance.reconciliation_owner())
        acceptance.start(self.owner)
        self.assertIsNone(acceptance.reconciliation_owner())
        self.time += 1800
        self.assertFalse(acceptance.permits())
        self.assertTrue(acceptance.interrupted())
        self.assertEqual(acceptance.reconciliation_owner(), self.owner)
        self.assertEqual(self.acceptance().reconciliation_owner(), self.owner)
        acceptance.complete(self.owner)
        self.assertIsNone(acceptance.reconciliation_owner())

    def test_reconciliation_refuses_a_changed_receipt(self):
        acceptance = self.acceptance()
        acceptance.start(self.owner)
        self.journal.write_bytes(self.original + b' ')
        with self.assertRaisesRegex(RuntimeError, 'receipt changed'):
            acceptance.reconciliation_owner()

    def test_wrong_operator_and_changed_receipt_cannot_arm(self):
        acceptance = self.acceptance()
        with self.assertRaises(PermissionError):
            acceptance.start('wrong')
        self.journal.write_bytes(self.original + b' ')
        with self.assertRaises(RuntimeError):
            acceptance.start(self.owner)
        self.assertFalse(acceptance.permits())

    def test_wrong_operator_cannot_revoke_an_active_acceptance(self):
        acceptance = self.acceptance()
        acceptance.start(self.owner)
        with self.assertRaises(PermissionError):
            acceptance.complete('wrong')
        self.assertTrue(acceptance.permits())


class ReleaseApprovalTests(unittest.TestCase):
    def test_reviewed_approval_chain_rejects_unrelated_plan_changes(self):
        old_network = b'31684CB0C71053B74E0373FE42CE12A3FC665BD48DC483DC7E2CAE1BE698D95F'
        new_network = b'2DA0106FEE0E2E46DD699A396EF33D67DE1BC1927DED38581BA8AEF0A6C8BA02'
        old_photo = b'4614DFBD82ACBA36EFFD5726DAC41FF634E0013E84FBC18D1501F039227A0240'
        new_photo = b'EC2598DAFABA04B0C14DF61757953B378560C0539C6780EA83B43E30C0348A2E'

        def pin(raw):
            return hashlib.sha256(raw).hexdigest().upper().encode()

        manifest = b'{"files":["' + old_network + b'"]}'
        plan = b'{"docker_manifest":"' + pin(manifest) + b'","files":["' + old_network + b'","' + old_photo + b'"]}'
        receipt = b'{"state":"Active","plan_sha256":"' + pin(plan) + b'"}'
        new_manifest = manifest.replace(old_network, new_network)
        new_plan = plan.replace(old_network, new_network).replace(old_photo, new_photo).replace(pin(manifest), pin(new_manifest))
        new_receipt = receipt.replace(pin(plan), pin(new_plan))

        with tempfile.TemporaryDirectory() as directory:
            entries = []
            for name, original, updated in (
                ('manifest.json', manifest, new_manifest),
                ('activation-plan.json', plan, new_plan),
                ('activation.json', receipt, new_receipt),
            ):
                path = Path(directory) / name
                path.write_bytes(updated)
                entries.append({'name': name, 'path': str(path), 'candidate': pin(original).decode()})
            self.assertEqual(reviewed_approval_digests(entries), {
                entry['name']: pin(updated).decode()
                for entry, updated in zip(entries, (new_manifest, new_plan, new_receipt))
            })

            changed_plan = new_plan.replace(b'"files"', b'"other"')
            (Path(directory) / 'activation-plan.json').write_bytes(changed_plan)
            (Path(directory) / 'activation.json').write_bytes(receipt.replace(pin(plan), pin(changed_plan)))
            with self.assertRaisesRegex(RuntimeError, 'Activation plan'):
                reviewed_approval_digests(entries)

    def test_controller_release_restores_both_receipts_after_failed_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            receipt = state / 'native-storage-maintenance.json'
            intent = state / 'native-storage-normal-acceptance.json'
            receipt.write_text(json.dumps({
                'operator_sid': 'operator', 'prior_gates': {'photoprism': True, 'hevc': False, 'whisper': False},
            }), encoding='utf-8')
            intent.write_bytes(b'original acceptance intent')
            originals = {path: path.read_bytes() for path in (receipt, intent)}

            with (patch.object(activation.installed, 'state', state),
                  patch.object(activation.installed, 'journal', receipt),
                  patch.object(activation.installed, 'wud_lock', side_effect=lambda: nullcontext()),
                  patch.object(activation.installed, 'all_drained'),
                  patch.object(activation.installed, 'task_set') as task_set,
                  patch.object(activation, 'API') as api,
                  patch.object(activation, 'Boundary') as boundary,
                  patch.object(activation, 'preflight_release'),
                  patch.object(activation, 'stop_controller') as stop,
                  patch.object(activation, 'start_controller', side_effect=[RuntimeError('startup failure'), None]),
                  patch.object(activation, 'wait_for') as wait):
                api.return_value.process_sid.return_value = 'operator'
                with self.assertRaisesRegex(RuntimeError, 'startup failure'):
                    activation.release_controller_fence()

            for path, content in originals.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(set(state.iterdir()), set(originals))
            self.assertEqual(stop.call_count, 2)
            self.assertEqual(wait.call_count, 2)
            self.assertEqual(boundary.return_value.restore.call_count, 2)
            self.assertEqual(boundary.return_value.pause.call_count, 2)
            task_set.assert_called_once_with(activation.installed.watchdog, True)

    def test_hevc_release_keeps_the_original_markers_if_wud_cannot_verify(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            markers = [root / 'maintenance-drain.request.json', root / 'coordinator-stop.request']
            guard = root / 'Assert-AwacIdle.py'
            original = b'original migration marker'
            for marker in markers:
                marker.write_bytes(original)
            guard.write_bytes(b'original WUD guard')
            guard_pin = hashlib.sha256(guard.read_bytes()).hexdigest().upper()
            marker_pin = hashlib.sha256(original).hexdigest().upper()
            candidate = b'def verify(*args): raise RuntimeError("WUD still blocked")'

            with (patch.object(activation.installed, 'wud_lock', side_effect=lambda: nullcontext()),
                  patch.object(activation.installed, 'markers', markers),
                  patch.object(activation.installed, 'task_set') as task_set,
                  patch.object(activation, 'WUD_GUARD', guard),
                  patch.object(activation, 'WUD_GUARD_PIN', guard_pin),
                  patch.object(activation, 'hevc_release_preflight', return_value=(candidate, 'coordinator', marker_pin))):
                with self.assertRaisesRegex(RuntimeError, 'WUD still blocked'):
                    activation.release_hevc_and_wud()

            self.assertEqual([marker.read_bytes() for marker in markers], [original, original])
            self.assertEqual(guard.read_bytes(), b'original WUD guard')
            task_set.assert_not_called()

    def test_hevc_release_publishes_only_after_verification_and_recovers_on_publish_failure(self):
        original_guard = b'original WUD guard'
        original_marker = b'original migration marker'
        candidate = b'''def verify(root, drain, client):
    assert not (drain / "maintenance-drain.request.json").exists()
    assert not (drain / "coordinator-stop.request").exists()
    assert (drain / "Assert-AwacIdle.py").read_bytes() == b"original WUD guard"
'''
        for fail_publish in (False, True):
            with self.subTest(fail_publish=fail_publish), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                guard = root / 'Assert-AwacIdle.py'
                markers = [root / 'maintenance-drain.request.json', root / 'coordinator-stop.request']
                guard.write_bytes(original_guard)
                for marker in markers:
                    marker.write_bytes(original_marker)
                marker_pin = hashlib.sha256(original_marker).hexdigest().upper()
                guard_pin = hashlib.sha256(original_guard).hexdigest().upper()

                def publish(path, content):
                    path.write_bytes(content)
                    if fail_publish and content == candidate:
                        raise OSError('guard publication interrupted')

                with (patch.object(activation.installed, 'wud_lock', side_effect=lambda: nullcontext()),
                      patch.object(activation.installed, 'media', root),
                      patch.object(activation.installed, 'markers', markers),
                      patch.object(activation.installed, 'task_set') as task_set,
                      patch.object(activation.installed, 'atomic', side_effect=publish),
                      patch.object(activation, 'WUD_GUARD', guard),
                      patch.object(activation, 'WUD_GUARD_PIN', guard_pin),
                      patch.object(activation, 'hevc_release_preflight',
                                   return_value=(candidate, 'coordinator', marker_pin))):
                    if fail_publish:
                        with self.assertRaisesRegex(OSError, 'publication interrupted'):
                            activation.release_hevc_and_wud()
                    else:
                        result = activation.release_hevc_and_wud()

                self.assertEqual(guard.with_name(guard.name + activation.RELEASE_ARCHIVE_SUFFIX).read_bytes(),
                                 original_guard)
                if fail_publish:
                    self.assertEqual(task_set.call_args_list, [call('coordinator', True), call('coordinator', False)])
                    self.assertEqual(guard.read_bytes(), original_guard)
                    self.assertEqual([marker.read_bytes() for marker in markers], [original_marker, original_marker])
                else:
                    task_set.assert_called_once_with('coordinator', True)
                    self.assertEqual(guard.read_bytes(), candidate)
                    self.assertFalse(any(marker.exists() for marker in markers))
                    self.assertEqual([Path(path).read_bytes() for path in result['archived_markers']],
                                     [original_marker, original_marker])
