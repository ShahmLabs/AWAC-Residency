"""Isolated controller-side renewal. No production installation."""
import http.client
import secrets
import hmac
import json
import threading
from gateway_control import Control

class Client:
    def __init__(self, address, key):
        if address[0] != '127.0.0.1' or len(key) != 32:
            raise ValueError('Loopback and 256-bit key required')
        self.address, self.key = address, key
        self.lock = threading.Lock()
    def call(self, method, path, body=None, message=None):
        c = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            nonce = secrets.token_hex(32)
            c.request(method, path, body=body, headers={'Content-Type':'application/json','X-AWAC-Nonce':nonce})
            r = c.getresponse()
            data = r.read(4097)
            if r.status != 200 or len(data)>4096:
                raise RuntimeError(f'Control {method} {path} failed (HTTP {r.status}, {len(data)} bytes)')
            result = json.loads(data)
            if message is not None:
                expected = Control.sign(self.key, {'domain':'response-v1','nonce':nonce,'message':message,'result':result})
                if not hmac.compare_digest(expected, r.getheader('X-AWAC-Response','')):
                    raise PermissionError('Unauthenticated control response')
            return result
        finally:
            c.close()
    def command(self, action, seconds=0):
        with self.lock:
            challenge = self.call('GET','/challenge')
            m = dict(challenge, action=action, seconds=seconds)
            result = self.call('POST','/command',json.dumps({'message':m,'signature':Control.sign(self.key,m)}), message=m)
            if set(result) != {'admitting','active','drained'} or type(result['active']) is not int or result['active']<0 or any(type(result[k]) is not bool for k in ('admitting','drained')):
                raise RuntimeError('Invalid control response')
            return result

class Renewal:
    def __init__(self, client, policy, interval=2, duration=8):
        if not 0 < interval < duration <= 10 or type(duration) is not int:
            raise ValueError('Invalid renewal timing')
        self.client, self.policy = client, policy
        self.interval, self.duration = interval, duration
        self.lock = threading.RLock()
        self.enabled = False
        self.fault = False
        self.stop = threading.Event()
        self.thread = None
    def tick(self):
        with self.lock:
            if not self.enabled or self.fault: return False
            try:
                if self.policy() is not True: raise RuntimeError('Policy denied')
                if not self.client.command('open', self.duration)['admitting']:
                    raise RuntimeError('Admission denied')
                return True
            except Exception:
                self.enabled = False
                self.fault = True
                try: self.client.command('close',0)
                except Exception: pass
                return False
    def enable(self, *, reconciled=False):
        with self.lock:
            if self.fault and not reconciled: raise RuntimeError('Explicit reconciliation required')
            self.fault = False
            self.enabled = True
            return self.tick()
    def close(self):
        with self.lock:
            self.enabled = False
            try:
                result = self.client.command('close',0)
                if result['admitting']: raise RuntimeError('Close failed')
                return result['drained'] and result['active']==0
            except Exception:
                self.fault=True
                raise
    def start(self):
        with self.lock:
            if self.thread is not None: raise RuntimeError('Already started')
            def run():
                while not self.stop.wait(self.interval): self.tick()
            self.thread=threading.Thread(target=run,daemon=True)
            self.thread.start()
    def shutdown(self):
        self.stop.set()
        try: return self.close()
        finally:
            if self.thread: self.thread.join(7)
