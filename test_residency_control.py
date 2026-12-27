import threading
import unittest

from control_http import ControlServer
from native_chat import MODEL_4B
from native_endpoint import NativeChatEndpoints, NativeEndpoint
from residency_client import ResidencyClient
from residency_control import MODEL_27B, ResidencyControl


class ResidencyControlTests(unittest.TestCase):
    def setUp(self):
        self.control = ResidencyControl(b'a' * 32)

    def message(self, action, **fields):
        return dict(self.control.challenge(), action=action, **fields)

    def send(self, message):
        return self.control.execute(message, self.control.sign(self.control.key, message))

    def commit(self, epoch, profile):
        return self.send(self.message('commit_residency', residency_epoch=epoch, profile=profile))

    def test_startup_requires_valid_commit_and_open(self):
        with self.assertRaises(RuntimeError):
            self.send(self.message('open', seconds=8))
        with self.assertRaises(RuntimeError):
            self.control.backend(MODEL_4B)
        forged = self.message('commit_residency', residency_epoch=1, profile='normal')
        with self.assertRaises(PermissionError):
            self.control.execute(forged, '0' * 64)
        self.commit(1, 'normal')
        self.assertFalse(self.send(self.message('status', seconds=0))['admitting'])
        self.send(self.message('open', seconds=8))
        with self.control.gate.request():
            self.assertEqual(self.control.backend(MODEL_4B), 'rtx-4b')
            with self.assertRaises(LookupError):
                self.control.backend(MODEL_27B)

    def test_drains_before_swap_and_rejects_stale_epochs(self):
        self.commit(3, 'normal')
        self.send(self.message('open', seconds=8))
        with self.control.gate.request():
            self.assertFalse(self.send(self.message('close', seconds=0))['drained'])
            with self.assertRaises(RuntimeError):
                self.commit(4, 'large')
            self.assertEqual(self.control.backend(MODEL_4B), 'rtx-4b')
        self.assertTrue(self.send(self.message('status', seconds=0))['drained'])
        with self.assertRaises(PermissionError):
            self.commit(3, 'large')
        valid = self.message('commit_residency', residency_epoch=4, profile='large')
        self.send(valid)
        with self.assertRaises(PermissionError):
            self.send(valid)
        self.assertTrue(self.send(self.message('open', seconds=8))['admitting'])
        with self.control.gate.request():
            self.assertEqual(self.control.backend(MODEL_4B), 'intel-4b')
            self.assertEqual(self.control.backend(MODEL_27B), 'rtx-27b')

    def test_commits_using_the_existing_signed_http_exchange(self):
        server = ControlServer(self.control)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = ResidencyClient(server.server_address, self.control.key)
            self.assertEqual(client.commit_residency(1, 'large'),
                             {'profile': 'large', 'residency_epoch': 1})
            self.assertTrue(client.command('open', seconds=8)['admitting'])
            bad = ResidencyClient(server.server_address, b'z' * 32)
            with self.assertRaises(RuntimeError):
                bad.commit_residency(2, 'normal')
            self.assertEqual(self.control.backend(MODEL_4B), 'intel-4b')
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_handoff_keeps_old_request_on_rtx_and_admits_new_request_on_intel(self):
        self.commit(1, 'normal')
        self.send(self.message('open', seconds=8))
        endpoints = NativeChatEndpoints(self.control, {
            'rtx-4b': NativeEndpoint(31001, 'a' * 64, 32768),
            'intel-4b': NativeEndpoint(31002, 'b' * 64, 32768),
        })
        with self.control.gate.request(), endpoints.route(MODEL_4B) as old:
            with self.assertRaisesRegex(RuntimeError, 'handoff'):
                self.send(self.message('handoff_residency', residency_epoch=2, profile='large'))
            self.send(self.message('handoff_residency', residency_epoch=2, profile='intel'))
            self.assertTrue(self.send(self.message('status', seconds=0))['admitting'])
            self.assertEqual(old[0], 31001)
            self.assertFalse(endpoints.wait_drained('rtx-4b', 0))
            with self.control.gate.request(), endpoints.route(MODEL_4B) as new:
                self.assertEqual(new[0], 31002)
        self.assertTrue(endpoints.wait_drained('rtx-4b', 0))
        with self.assertRaisesRegex(RuntimeError, 'routed'):
            endpoints.wait_drained('intel-4b', 0)
        self.send(self.message('close', seconds=0))
        with self.assertRaisesRegex(RuntimeError, 'handoff'):
            self.send(self.message('handoff_residency', residency_epoch=3, profile='large'))
