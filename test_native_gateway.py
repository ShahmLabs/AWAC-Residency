import http.client
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from gateway import Gateway
from native_chat import MODEL_4B
from native_endpoint import NativeChatEndpoints, NativeEndpoint
from production_gateway import ProductionCandidate
from residency_control import MODEL_27B, ResidencyControl
from residency_journal import ResidencyJournal
from residency_requests import ResidencyRequests
from residency_runtime import NativeResidencyRuntime
from test_residency_journal import OWNER, RUNNER, SHA256, placement


class NativeResponse(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append((self.path, self.headers['Authorization'], body))
        choice = {'finish_reason': 'stop'}
        if self.path == '/v1/completions':
            choice['text'] = 'ready'
        else:
            choice['message'] = {'content': 'ready'}
        payload = json.dumps({'model': 'private-runner', 'created': 1760000000,
                              'choices': [choice]}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class NativeGatewayTests(unittest.TestCase):
    def test_native_controller_lifecycle_restarts_in_rtx_4b_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = ResidencyJournal(Path(directory) / 'residency.json', RUNNER, SHA256)
            runners = {name: Mock() for name in ('intel-4b', 'rtx-4b', 'rtx-27b')}
            rtx = runners['rtx-4b']
            rtx.start.return_value = (NativeEndpoint(12345, 'e' * 64, 32768), None, None)
            rtx.placement.side_effect = [placement(pid, MODEL_4B, 'CUDA0') for pid in (91, 92, 93)]
            settings = {name: {'context': 8192 if name == 'rtx-27b' else 32768} for name in runners}
            service = NativeResidencyRuntime(journal, runners, settings, {}, OWNER,
                                             data_key='b' * 64, listen_port=0, permitted=lambda: True,
                                             transition_scope=nullcontext, verify_idle=lambda: True,
                                             verify_release=lambda *_: True, free_vram=lambda: 18000)
            try:
                self.assertFalse(service.status()['can_change'])
                self.assertFalse(service.renewal.client.command('status')['admitting'])
                service.resume()
                first = journal.active()
                self.assertEqual(first['profile'], 'normal')
                self.assertTrue(service.status()['can_change'])
                service.pause(5)
                self.assertFalse(service.renewal.client.command('status')['admitting'])
                with self.assertRaisesRegex(RuntimeError, 'current AWAC mode'):
                    service.command('residency-load')
                service.resume()
                second = journal.active()
                self.assertEqual(second['profile'], 'normal')
                self.assertEqual(second['recovered_epoch'], first['epoch'])
                self.assertEqual(second['placements']['rtx-4b']['pid'], 92)
                self.assertFalse(service.status()['desired'])

                # The durable split survived a failed unload, but Intel 4B exited.
                self.assertTrue(service.renewal.close())
                epoch = journal.begin('large', OWNER, 'failed-unload')
                split = {'intel-4b': placement(96, MODEL_4B, 'Vulkan1'),
                         'rtx-27b': placement(97, MODEL_27B, 'CUDA0')}
                journal.commit(epoch, split, 5000)
                service.renewal.client.commit_residency(epoch, 'large')
                self.assertTrue(service.renewal.enable())
                service.endpoints.endpoints = dict.fromkeys(split, rtx.start.return_value[0])
                runners['intel-4b'].exited.return_value = True
                service.poll().result(5)
                self.assertEqual(journal.active()['placements']['rtx-4b']['pid'], 93)
                self.assertFalse(journal.large_requested())
                runners['rtx-27b'].start.assert_not_called()
            finally:
                service.close()

    def test_process_list_uses_verified_placement_and_omits_exited_runner(self):
        control = ResidencyControl(b'a' * 32)
        runner = Mock()
        runner.resident_vram.return_value = 4096
        committed = {'profile': 'normal', 'epoch': 9, 'placements': {'rtx-4b': {'pid': 42, 'device': 'CUDA0'}}}
        endpoints = NativeChatEndpoints(
            control, {'rtx-4b': NativeEndpoint(12345, 'e' * 64, 32768)},
            snapshot=lambda: committed, runners={'rtx-4b': runner},
            metadata={MODEL_4B: {'name': MODEL_4B, 'model': MODEL_4B, 'size': 5120,
                                 'digest': 'a' * 64, 'details': {}}},
        )
        row, = endpoints.running_models()
        self.assertEqual((row['model'], row['context_length'], row['size_vram']),
                         (MODEL_4B, 32768, 4096))
        self.assertEqual((row['device'], row['residency_epoch']), ('CUDA0', 9))
        runner.resident_vram.assert_called_once_with({'pid': 42, 'device': 'CUDA0'})
        runner.resident_vram.return_value = None
        self.assertEqual(endpoints.running_models(), [])

    def test_production_relay_uses_native_auth_and_fails_closed_without_fallback(self):
        runner = HTTPServer(('127.0.0.1', 0), NativeResponse)
        runner.requests = []
        token, relay_key = 'e' * 64, 'c' * 64
        control = ResidencyControl(b'a' * 32)
        endpoints = NativeChatEndpoints(control, {'rtx-4b': NativeEndpoint(runner.server_port, token, 32768)})
        windows = Gateway(control.gate, ('127.0.0.1', 1), native_chat=endpoints, data_key=relay_key)
        front_control = ResidencyControl(b'b' * 32)
        front = ProductionCandidate(front_control.gate, ('127.0.0.1', 0), ('127.0.0.1', 2),
                                    native_relay=(windows.server_port, relay_key))
        servers = (runner, windows, front)
        workers = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
        for worker in workers:
            worker.start()
        try:
            conn_factory = http.client.HTTPConnection
            targets = []
            route = '/api/chat'
            body = {'model': MODEL_4B, 'messages': [{'role': 'user', 'content': 'Reply ready.'}],
                    'stream': False, 'options': {'num_ctx': 65536}}

            def connect(host, port, **kwargs):
                targets.append((host, port))
                return conn_factory('127.0.0.1' if host == 'host.docker.internal' else host, port, **kwargs)

            def request(endpoint):
                with patch('gateway.http.client.HTTPConnection', side_effect=connect):
                    conn = conn_factory(*front.server_address, timeout=5)
                    try:
                        conn.request('POST', endpoint, json.dumps(body), {'Authorization': 'Bearer caller'})
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

            for instance in (control, front_control):
                message = dict(instance.challenge(), action='commit_residency', residency_epoch=1, profile='normal')
                instance.execute(message, instance.sign(instance.key, message))
            self.assertEqual(request(route)[0], 503)
            self.assertEqual(targets, [])
            for instance in (control, front_control):
                message = dict(instance.challenge(), action='open', seconds=8)
                instance.execute(message, instance.sign(instance.key, message))
            self.assertEqual(request('/api/pull')[0], 404)
            self.assertEqual(request(route)[1]['model'], MODEL_4B)
            self.assertIn(('host.docker.internal', windows.server_port), targets)
            self.assertEqual(runner.requests, [('/v1/chat/completions', 'Bearer ' + token,
                                                {key: value for key, value in body.items() if key != 'options'})])
            del body['options']
            self.assertEqual(request('/v1/chat/completions')[1]['model'], MODEL_4B)
            chat_body = dict(body)
            del body['messages']
            body.update(prompt='Reply ready.', system='Answer briefly.')
            status, reply = request('/api/generate')
            self.assertEqual((status, reply['model'], reply['response'], reply['done']),
                             (200, MODEL_4B, 'ready', True))
            self.assertEqual(runner.requests[-1][2]['messages'],
                             [{'role': 'system', 'content': 'Answer briefly.'},
                              {'role': 'user', 'content': 'Reply ready.'}])
            del body['system']
            self.assertEqual(request('/v1/completions')[1]['choices'][0]['text'], 'ready')
            body['raw'] = True
            self.assertEqual(request('/api/generate')[1]['response'], 'ready')
            self.assertEqual(runner.requests[-1][0], '/v1/completions')
            self.assertEqual(runner.requests[-1][2]['prompt'], 'Reply ready.')
            body.clear()
            body.update(chat_body)
            image = {'type': 'image_url', 'image_url': {'url': 'https://example.invalid/image.png'}}
            body['messages'][0]['content'] = [image]
            self.assertEqual(request('/v1/chat/completions')[0], 400)
            self.assertEqual(len(runner.requests), 5)
            front.native_relay = (windows.server_port, 'd' * 64)
            self.assertEqual(request(route)[0], 401)
            self.assertNotIn(('127.0.0.1', 2), targets)
        finally:
            for server, worker in zip(servers, workers):
                server.shutdown()
                server.server_close()
                worker.join()

    def test_closed_gate_and_authenticated_native_chat(self):
        runtime = HTTPServer(('127.0.0.1', 0), NativeResponse)
        runtime.requests = []
        control = ResidencyControl(b'a' * 32)
        token = 'e' * 64
        active_large_lease = True
        endpoint = NativeEndpoint(runtime.server_port, token, 32768)
        endpoints = NativeChatEndpoints(control, {'rtx-4b': endpoint, 'rtx-27b': endpoint, 'intel-4b': endpoint},
                                        large_requested=lambda: active_large_lease)
        data_key = 'b' * 64
        gateway = Gateway(control.gate, ('127.0.0.1', 1), native_chat=endpoints, data_key=data_key)
        servers = (runtime, gateway)
        workers = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
        for worker in workers:
            worker.start()
        try:
            body = {'model': MODEL_4B, 'messages': [{'role': 'user', 'content': 'Reply ready.'}],
                    'stream': False}

            def chat(key=data_key):
                conn = http.client.HTTPConnection(*gateway.server_address, timeout=5)
                try:
                    conn.request('POST', '/api/chat', json.dumps(body),
                                 {'Authorization': 'Bearer ' + key} if key else {})
                    result = conn.getresponse()
                    return result.status, json.loads(result.read())
                finally:
                    conn.close()

            def command(action, **fields):
                message = dict(control.challenge(), action=action, **fields)
                return control.execute(message, control.sign(control.key, message))

            self.assertEqual(chat()[0], 503)
            self.assertEqual(runtime.requests, [])
            command('commit_residency', residency_epoch=1, profile='normal')
            command('open', seconds=8)
            self.assertEqual(chat(None)[0], 401)
            self.assertEqual(chat('wrong')[0], 401)
            self.assertEqual(runtime.requests, [])
            status, reply = chat()
            self.assertEqual(status, 200)
            self.assertEqual(reply['model'], MODEL_4B)
            self.assertEqual(reply['message']['content'], 'ready')
            self.assertEqual(runtime.requests, [('/v1/chat/completions', 'Bearer ' + token, dict(body))])
            self.assertTrue(command('close', seconds=3)['drained'])
            command('commit_residency', residency_epoch=2, profile='large')
            command('open', seconds=8)
            body['model'] = MODEL_27B
            self.assertEqual(chat()[0], 200)
            active_large_lease = False
            self.assertEqual(chat()[1]['code'], 'MODEL_NOT_RESIDENT')
            self.assertEqual(len(runtime.requests), 2)
            self.assertTrue(command('close', seconds=3)['drained'])
            command('commit_residency', residency_epoch=3, profile='normal')
            command('open', seconds=8)

            def load(profile, progress):
                nonlocal active_large_lease
                self.assertEqual(profile, 'large')
                command('handoff_residency', residency_epoch=4, profile='intel')
                active_large_lease = True
                command('handoff_residency', residency_epoch=5, profile='large')

            requests = ResidencyRequests(load, control.permits)
            self.addCleanup(requests.close)
            endpoints.requests = requests
            endpoints.large_context = endpoint.context
            messages = body.pop('messages')
            self.assertEqual(chat()[0], 400)
            body['messages'] = messages
            self.assertEqual(chat(None)[0], 401)
            self.assertEqual(requests.status()['state'], 'unloaded')
            self.assertEqual(chat()[0], 200)
            self.assertEqual(requests.status()['state'], 'loaded')
            body['model'] = MODEL_4B
            self.assertEqual(chat()[0], 200)
        finally:
            for server, worker in zip(servers, workers):
                server.shutdown()
                server.server_close()
                worker.join()
