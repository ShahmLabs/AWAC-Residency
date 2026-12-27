from pathlib import Path
import tempfile
import unittest

from native_chat import MODEL_4B
from residency_control import MODEL_27B
from residency_journal import ResidencyJournal


RUNNER = r'D:\Runtime\llama-server.exe'
SHA256 = 'A' * 64
OWNER = 'S-1-5-18'


def placement(pid, model, device):
    return {'pid': pid, 'created_utc': '2026-12-05T19:00:00+00:00',
            'executable': RUNNER, 'sha256': SHA256, 'model': model,
            'device': device, 'ready': True}


class ResidencyJournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'residency.json'
        self.now = 1000
        self.journal = ResidencyJournal(self.path, RUNNER, SHA256, clock=lambda: self.now)

    def test_pending_switch_survives_restart_and_blocks_committed_route(self):
        self.assertIsNone(self.journal.active())
        normal = self.journal.begin('normal', OWNER, 'normal-start')
        self.journal.commit(normal, {'rtx-4b': placement(11, MODEL_4B, 'CUDA0')}, 23000)
        self.assertEqual(self.journal.active()['profile'], 'normal')
        restarted = ResidencyJournal(self.path, RUNNER, SHA256)
        self.assertIsNone(restarted.active())
        restarted.reconcile({'rtx-4b': placement(11, MODEL_4B, 'CUDA0')}, 23000)
        self.assertEqual(restarted.active()['profile'], 'normal')
        large = self.journal.begin('large', OWNER, 'user-27b', lease_seconds=30)
        self.assertGreater(large, normal)
        restarted = ResidencyJournal(self.path, RUNNER, SHA256)
        self.assertIsNone(restarted.active())
        self.assertEqual(restarted.read()['pending']['correlation_id'], 'user-27b')
        with self.assertRaisesRegex(RuntimeError, 'pending'):
            restarted.begin('normal', OWNER, 'concurrent')

    def test_only_verified_unique_placements_and_vram_can_commit(self):
        epoch = self.journal.begin('large', OWNER, 'user-27b', lease_seconds=30)
        placements = {'intel-4b': placement(41, MODEL_4B, 'Vulkan0'),
                      'rtx-27b': placement(42, MODEL_27B, 'CUDA0')}
        with self.assertRaisesRegex(RuntimeError, 'VRAM'):
            self.journal.commit(epoch, placements, 4095)
        with self.assertRaisesRegex(RuntimeError, 'epoch'):
            self.journal.commit(epoch - 1, placements, 4096)
        wrong = dict(placements, **{'intel-4b': placement(42, MODEL_4B, 'Vulkan0')})
        with self.assertRaisesRegex(RuntimeError, 'ownership'):
            self.journal.commit(epoch, wrong, 4096)
        self.assertIsNone(self.journal.active())
        self.journal.commit(epoch, placements, 4096)
        self.assertEqual(self.journal.active()['placements'], placements)

    def test_handoff_keeps_verified_outgoing_profile_and_large_has_no_expiry(self):
        original = self.journal.begin('normal', OWNER, 'startup')
        self.journal.commit(original, {'rtx-4b': placement(11, MODEL_4B, 'CUDA0')}, 21000)
        intel_placement = placement(12, MODEL_4B, 'Vulkan1')
        intel = self.journal.begin('intel', OWNER, 'transfer', handoff=True)
        self.assertEqual(self.journal.active()['epoch'], original)
        self.journal.commit(intel, {'intel-4b': intel_placement}, 21000)
        large = self.journal.begin('large', OWNER, 'load-27b', handoff=True)
        self.assertEqual(self.journal.active()['epoch'], intel)
        record = self.journal.commit(large, {'intel-4b': intel_placement,
                                             'rtx-27b': placement(13, MODEL_27B, 'CUDA0')}, 4371)
        self.assertIsNone(record['leases']['load-27b']['expires'])
        self.now += 30 * 86400
        self.assertTrue(self.journal.large_requested())

    def test_invalid_handoff_does_not_leave_a_pending_epoch(self):
        epoch = self.journal.begin('normal', OWNER, 'startup')
        original = self.journal.commit(epoch, {'rtx-4b': placement(11, MODEL_4B, 'CUDA0')}, 20000)
        intel = {'intel-4b': placement(12, MODEL_4B, 'Vulkan1')}
        with self.assertRaisesRegex(RuntimeError, 'VRAM'):
            self.journal.begin_handoff('intel', OWNER, 'unsafe', intel, 4095)
        self.assertEqual(self.journal.active(), original)
        self.assertIsNone(self.journal.read()['pending'])
        self.assertEqual(self.journal.begin_handoff('intel', OWNER, 'retry', intel, 20000), epoch + 1)

    def test_release_without_vram_reserve_retains_only_the_committed_intel_runner(self):
        intel = {'intel-4b': placement(12, MODEL_4B, 'Vulkan1')}
        split = self.journal.begin('large', OWNER, 'load')
        self.journal.commit(split, {**intel, 'rtx-27b': placement(13, MODEL_27B, 'CUDA0')}, 4371)
        different = {'intel-4b': placement(22, MODEL_4B, 'Vulkan1')}
        with self.assertRaises(RuntimeError):
            self.journal.begin_handoff('intel', OWNER, 'wrong-runner', different, None)
        release = self.journal.begin_handoff('intel', OWNER, 'release', intel, None)
        with self.assertRaises(RuntimeError):
            self.journal.commit(release, different, None)
        self.journal.commit(release, intel, None)
        self.assertFalse(self.journal.large_requested())
        with self.assertRaisesRegex(RuntimeError, 'VRAM'):
            self.journal.begin_handoff('normal', OWNER, 'want-rtx',
                                       {'rtx-4b': placement(23, MODEL_4B, 'CUDA0')}, None)

    def test_split_runner_replacement_preserves_the_original_lease_and_other_pid(self):
        epoch = self.journal.begin('large', OWNER, 'load-27b')
        old = {'intel-4b': placement(12, MODEL_4B, 'Vulkan1'), 'rtx-27b': placement(13, MODEL_27B, 'CUDA0')}
        current = self.journal.commit(epoch, old, 4371)
        self.now += 120
        new = dict(old, **{'rtx-27b': placement(14, MODEL_27B, 'CUDA0')})
        with self.assertRaisesRegex(RuntimeError, 'unexpected'):
            self.journal.begin_replacement(current, ('intel-4b',), new, 4371)
        updated = self.journal.begin_replacement(current, ('rtx-27b',), new, 4371)
        self.assertEqual(self.journal.active(), current)
        recovered = self.journal.commit(updated, new, 4371)
        self.assertEqual(recovered['leases'], current['leases'])
        self.assertEqual(recovered['placements'], new)

    def test_replacement_cannot_commit_a_lease_expired_after_preflight(self):
        epoch = self.journal.begin('large', OWNER, 'finite-user-lease', lease_seconds=30)
        placements = {'intel-4b': placement(12, MODEL_4B, 'Vulkan1'),
                      'rtx-27b': placement(13, MODEL_27B, 'CUDA0')}
        current = self.journal.commit(epoch, placements, 4371)
        replacement = dict(placements, **{'rtx-27b': placement(14, MODEL_27B, 'CUDA0')})
        updated = self.journal.begin_replacement(current, ('rtx-27b',), replacement, 4371)
        self.now += 30
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.journal.commit(updated, replacement, 4371)
        self.assertEqual(self.journal.active(), current)
        self.assertFalse(self.journal.large_requested())

    def test_recovery_supersedes_interrupted_transition_and_preserves_epoch(self):
        original = self.journal.begin('normal', OWNER, 'startup')
        self.journal.commit(original, {'rtx-4b': placement(11, MODEL_4B, 'CUDA0')}, 22000)
        interrupted = self.journal.begin('large', OWNER, 'interrupted', lease_seconds=30)
        restarted = ResidencyJournal(self.path, RUNNER, SHA256)
        recovered = restarted.begin('normal', OWNER, 'restart', recovery=True)
        self.assertEqual(recovered, interrupted + 1)
        self.assertEqual(restarted.read()['pending']['recovered_epoch'], interrupted)
        self.assertIsNone(restarted.active())
        with self.assertRaisesRegex(RuntimeError, 'epoch'):
            restarted.commit(interrupted, {}, 22000)
        record = restarted.commit(recovered, {'rtx-4b': placement(19, MODEL_4B, 'CUDA0')}, 22000)
        self.assertEqual(record['recovered_epoch'], interrupted)

    def test_large_admission_expires_after_the_last_authenticated_lease(self):
        epoch = self.journal.begin('large', OWNER, 'first', lease_seconds=30)
        self.now += 90
        self.journal.commit(epoch, {'intel-4b': placement(41, MODEL_4B, 'Vulkan1'),
                                    'rtx-27b': placement(42, MODEL_27B, 'CUDA0')}, 4371)
        self.assertTrue(self.journal.large_requested())
        self.now += 10
        lease = self.journal.acquire_large(epoch, OWNER, 'second', 30)
        self.assertEqual(self.journal.acquire_large(epoch, OWNER, 'second', 60), lease)
        with self.assertRaises(PermissionError):
            self.journal.release_large(epoch, 'S-1-5-19', 'second')
        self.now += 20
        self.assertTrue(self.journal.large_requested())
        self.assertFalse(ResidencyJournal(self.path, RUNNER, SHA256).large_requested())
        self.now += 10
        self.assertFalse(self.journal.large_requested())
        with self.assertRaisesRegex(RuntimeError, 'lease'):
            self.journal.acquire_large(epoch, OWNER, 'too-late', 30)
