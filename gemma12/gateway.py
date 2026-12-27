"""Loopback-only laboratory HTTP proxy. Not a production security boundary."""
import http.client
import hmac
from contextlib import ExitStack
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from native_chat import (MODEL_RP, generate_response, native_chat_response, native_chat_stream,
                         native_openai_stream, native_raw_response, native_raw_stream,
                         ollama_chat_to_native, ollama_generate_to_native, ollama_raw_to_native,
                         openai_chat_to_native, openai_completion_to_native)
from residency_requests import LargePressureHold

ROUTES = {'GET': {'/api/tags', '/api/ps', '/api/version', '/v1/models'},
          'POST': {'/api/generate', '/api/chat', '/api/embed', '/api/embeddings', '/api/show', '/v1/chat/completions', '/v1/completions', '/v1/embeddings'}}
MAX_BODY = 8 * 1024 * 1024
NATIVE_RELAY_ROUTES = (ROUTES['POST'] - {'/api/show'}) | {'/api/ps'}
NATIVE_TEXT_ROUTES = {'/api/chat', '/api/generate', '/v1/chat/completions', '/v1/completions'}
NATIVE_EMBEDDING_ROUTES = {'/api/embed', '/api/embeddings', '/v1/embeddings'}

class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, gate, backend, timeout=5, max_connections=16, max_body=MAX_BODY,
                 native_chat=None, data_key=None, listen_port=0):
        if backend[0] != '127.0.0.1':
            raise ValueError('Laboratory backend must use loopback')
        if max_connections < 1 or max_body < 0 or timeout <= 0:
            raise ValueError("Invalid resource limits")
        if type(listen_port) is not int or not 0 <= listen_port <= 65535:
            raise ValueError('Invalid loopback listener port')
        self.slots = threading.BoundedSemaphore(max_connections)
        self.max_body = max_body
        self.gate, self.backend, self.timeout = gate, backend, timeout
        self.native_chat = native_chat
        self.data_key = data_key
        super().__init__(('127.0.0.1', listen_port), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                # Read the request headers before responding. Closing a socket
                # with unread inbound bytes can reset the response on Windows.
                # Bound both time and bytes, including slow-drip clients.
                deadline = time.monotonic() + 0.2
                received = bytearray()
                while b'\r\n\r\n' not in received:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or len(received) >= 16384:
                        return
                    request.settimeout(remaining)
                    chunk = request.recv(min(4096, 16384 - len(received)))
                    if not chunk:
                        return
                    received.extend(chunk)
                request.settimeout(0.2)
                body = b'{"error":"Gateway busy","code":"CAPACITY_LIMIT"}'
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: '+str(len(body)).encode()+b'\r\nConnection: close\r\n\r\n'+body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    def setup(self):
        super().setup()
        self.connection.settimeout(self.server.timeout)
    def log_message(self, *args): pass
    def error_json(self, status, code, message):
        return self.reply_json(status, {'error': message, 'code': code})
    def reply_json(self, status, payload):
        body = json.dumps(payload, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self): self.proxy()
    def do_POST(self): self.proxy()
    def native_catalog(self, native, path, body):
        catalog = native.catalog()
        if path == '/api/show':
            try:
                request = json.loads(body)
                model = request.get('model') or request.get('name')
                if not isinstance(model, str) or not model:
                    raise ValueError()
            except (ValueError, AttributeError):
                return self.error_json(400, 'INVALID_BODY', 'Model is required')
            if model not in catalog:
                return self.error_json(404, 'MODEL_NOT_FOUND', 'Model is not available')
            details = catalog[model]['details']
            family = details['family']
            info = {'general.architecture': family}
            if 'context_length' in details:
                info[family + '.context_length'] = details['context_length']
            return self.reply_json(200, {'details': details, 'model_info': info,
                                         'capabilities': ['completion'] if model == MODEL_RP
                                         else ['completion', 'vision', 'tools']})
        if body:
            return self.error_json(400, 'INVALID_BODY', 'Model listing does not accept a body')
        if path == '/api/tags':
            return self.reply_json(200, {'models': list(catalog.values())})
        return self.reply_json(200, {'object': 'list', 'data': [
            {'id': name, 'object': 'model', 'created': 0, 'owned_by': 'awac'}
            for name in catalog]})

    def proxy(self):
        data_key = getattr(self.server, 'data_key', None)
        if data_key is not None:
            authorization = self.headers.get_all('Authorization', [])
            if len(authorization) != 1 or not hmac.compare_digest(
                    authorization[0].encode(), b'Bearer ' + data_key.encode('ascii')):
                return self.error_json(401, 'AUTH_REQUIRED', 'Gateway authentication required')
        path = urlsplit(self.path)
        if path.scheme or path.netloc or path.query or path.fragment or path.path not in ROUTES.get(self.command, set()):
            return self.error_json(404, 'ROUTE_DENIED', 'Unsupported route')
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) > 1:
            return self.error_json(400, 'INVALID_BODY', 'Unsupported framing')
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if not 0 <= n <= self.server.max_body: raise ValueError()
        except ValueError:
            return self.error_json(400, 'INVALID_BODY', 'Invalid body length')
        admitted = False
        started = False
        conn = None
        native = getattr(self.server, 'native_chat', None)
        readonly = self.command == 'GET' and n == 0 and (
            getattr(self.server, 'readonly_health', False)
            or (native is not None and path.path in ('/api/ps', '/api/tags', '/v1/models'))
        )
        try:
            with ExitStack() as admission, ExitStack() as routes:
                if not readonly:
                    admission.enter_context(self.server.gate.request())
                admitted = True
                try:
                    body = self.rfile.read(n)
                    if len(body) != n: raise ValueError('Incomplete body')
                    if native is not None and path.path in ('/api/tags', '/api/show', '/v1/models'):
                        return self.native_catalog(native, path.path, body)
                    if native is not None and path.path == '/api/ps':
                        if body:
                            return self.error_json(400, 'INVALID_BODY', 'Process listing does not accept a body')
                        payload = {'models': native.running_models()}
                        started = True
                        return self.reply_json(200, payload)
                    if native is not None and path.path in NATIVE_EMBEDDING_ROUTES:
                        try:
                            model = json.loads(body).get('model')
                        except (ValueError, AttributeError):
                            model = None
                        if not isinstance(model, str) or not model:
                            return self.error_json(400, 'INVALID_EMBEDDING', 'Model is required')
                        if model not in native.catalog():
                            return self.error_json(404, 'MODEL_NOT_FOUND', 'Model is not available')
                        return self.error_json(400, 'EMBEDDING_UNSUPPORTED', f'{model} does not support embeddings')
                    if native is not None and path.path in NATIVE_TEXT_ROUTES:
                        openai = path.path.startswith('/v1/')
                        generate = path.path == '/api/generate'
                        text_completion = path.path == '/v1/completions'
                        try:
                            request = json.loads(body)
                            model = request.get('model') if isinstance(request, dict) else None
                            if not isinstance(model, str) or not model:
                                raise ValueError('Native chat model required')
                            waiting = native.pending_context(model)
                            if waiting is None:
                                port, key, context = routes.enter_context(native.route(model))
                            else:
                                context = waiting
                            raw = generate and request.get('raw') is True
                            if text_completion:
                                upstream = openai_completion_to_native(request, model)
                            elif openai:
                                upstream = openai_chat_to_native(request, model)
                            elif raw:
                                upstream = ollama_raw_to_native(request, model, context)
                            elif generate:
                                upstream = ollama_generate_to_native(request, model, context)
                            else:
                                upstream = ollama_chat_to_native(request, model, context)
                            encoded = json.dumps(upstream, allow_nan=False)
                        except ValueError:
                            return self.error_json(400, 'INVALID_CHAT', 'Unsupported native chat request')
                        except LookupError:
                            return self.error_json(503, 'MODEL_NOT_RESIDENT', 'Native model is not ready')
                        if waiting is not None:
                            try:
                                if model == MODEL_RP:
                                    # RP changes both runners and drains this gate. Never
                                    # make the transition wait on its own requesting slot.
                                    admission.close()
                                    native.prepare_rp(timeout=600)
                                    admission.enter_context(self.server.gate.request())
                                else:
                                    native.prepare_large(timeout=180)
                                port, key, current_context = routes.enter_context(native.route(model, require_open=True))
                                if current_context != context:
                                    raise RuntimeError('Native context changed during loading')
                            except TimeoutError:
                                return self.error_json(503, 'MODEL_LOADING', 'AWAC is loading the native model')
                            except LargePressureHold:
                                return self.error_json(503, 'MODEL_PRESSURE_HOLD', 'AWAC paused the model for memory pressure')
                            except Exception:
                                return self.error_json(503, 'MODEL_NOT_RESIDENT', 'AWAC could not ready the native model')
                        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=native.timeout)
                        upstream_path = '/v1/completions' if text_completion or raw else '/v1/chat/completions'
                        conn.request('POST', upstream_path, body=encoded,
                                     headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
                        response = conn.getresponse()
                        if response.status != 200:
                            status = response.status if response.status in (400, 413, 422, 429, 503) else 502
                            return self.error_json(status, 'NATIVE_CHAT_FAILURE', 'Native chat request failed')
                        if upstream['stream']:
                            started = True
                            self.send_response(200)
                            self.send_header('Content-Type', 'text/event-stream' if openai else 'application/x-ndjson')
                            self.end_headers()
                            if openai:
                                frames = native_openai_stream(response, model)
                            else:
                                messages = (native_raw_stream(response, model) if raw else
                                            native_chat_stream(response, model))
                                if generate and not raw:
                                    messages = map(generate_response, messages)
                                frames = (json.dumps(message).encode() + b'\n' for message in messages)
                            for frame in frames:
                                self.wfile.write(frame)
                                self.wfile.flush()
                        else:
                            data = response.read(self.server.max_body + 1)
                            if len(data) > self.server.max_body: raise ValueError('Native response too large')
                            payload = json.loads(data)
                            if openai:
                                payload['model'] = model
                            elif raw:
                                payload = native_raw_response(payload, model)
                            else:
                                payload = native_chat_response(payload, model)
                                if generate:
                                    payload = generate_response(payload)
                            started = True
                            self.reply_json(200, payload)
                        return
                    headers = {'Content-Type': self.headers.get('Content-Type', 'application/json')}
                    relay = getattr(self.server, 'native_relay', None)
                    if relay is not None and path.path in NATIVE_RELAY_ROUTES:
                        port, key = relay
                        conn = http.client.HTTPConnection('host.docker.internal', port, timeout=750)
                        headers['Authorization'] = 'Bearer ' + key
                    else:
                        if native is not None and path.path in NATIVE_RELAY_ROUTES:
                            return self.error_json(501, 'NATIVE_ROUTE_UNAVAILABLE', 'Native route unavailable')
                        conn = http.client.HTTPConnection(*self.server.backend, timeout=self.server.timeout)
                    conn.request(self.command, path.path, body=body, headers=headers)
                    response = conn.getresponse()
                    started = True
                    self.send_response(response.status)
                    self.send_header('Content-Type', response.getheader('Content-Type', 'application/octet-stream'))
                    self.end_headers()
                    while True:
                        chunk = response.read1(65536)
                        if not chunk: break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                finally:
                    if conn: conn.close()
        except Exception:
            if not started:
                try:
                    if not admitted: self.error_json(503, 'AI_MAINTENANCE', 'AI inference intentionally unavailable or controller not ready')
                    else: self.error_json(502, 'BACKEND_FAILURE', 'Backend request failed')
                except OSError: pass
        finally:
            if conn: conn.close()
            self.close_connection = True
