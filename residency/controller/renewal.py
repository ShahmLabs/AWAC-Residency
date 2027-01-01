"""Isolated controller-side renewal. No production installation."""
import http.client
import secrets
import hmac
import json
import logging
import threading
import time
from gateway_control import Control

log = logging.getLogger(__name__)

class Client:
    def __init__(self, address, key):
        if address[0] != '127.0.0.1' or len(key) != 32:
            raise ValueError('Loopback and 256-bit key required')
        self.address, self.key = address, key
        self.lock = threading.Lock()
    def call(self, method, path, body=None, message=None, *, deadline=None):
        timeout = 3 if deadline is None else min(3, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError('Gateway retry deadline expired')
        c = http.client.HTTPConnection(*self.address, timeout=timeout)
        try:
            nonce = secrets.token_hex(32)
            c.request(method, path, body=body, headers={'Content-Type':'application/json','X-AWAC-Nonce':nonce})
            r = c.getresponse()
            data = r.read(4097)
            if r.status != 200:
                log.warning('AWAC gateway command rejected: client=%s method=%s status=%d',
                            type(self).__name__, method, r.status)
            if r.status != 200 or len(data)>4096:
                raise RuntimeError(f'Control {method} {path} failed (HTTP {r.status}, {len(data)} bytes)')
            result = json.loads(data)
            if message is not None:
                expected = Control.sign(self.key, {'domain':'response-v1','nonce':nonce,'message':message,'result':result})
                if not hmac.compare_digest(expected, r.getheader('X-AWAC-Response','')):
                    raise PermissionError('Unauthenticated control response')
            return result
        except (TimeoutError, ConnectionResetError, BrokenPipeError) as error:
            log.warning('AWAC gateway transport failure: method=%s path=%s error=%s',
                        method, path, type(error).__name__)
            raise
        finally:
            c.close()
    def command(self, action, seconds=0, *, challenge_retry_until=None, retry_policy=None):
        with self.lock:
            deadline = None
            try:
                challenge = self.call('GET','/challenge')
            except (TimeoutError, ConnectionResetError, BrokenPipeError) as error:
                # Only the read-only challenge can be repeated. A lost POST may have committed.
                if (action != 'open' or challenge_retry_until is None
                        or time.monotonic() >= challenge_retry_until or retry_policy is None
                        or retry_policy() is not True):
                    raise
                deadline = challenge_retry_until
                challenge = self.call('GET','/challenge', deadline=deadline)
                if time.monotonic() >= deadline or retry_policy() is not True:
                    raise TimeoutError('Gateway renewal is no longer eligible')
                log.info('AWAC recovered a gateway challenge within the prior lease: error=%s',
                         type(error).__name__)
            m = dict(challenge, action=action, seconds=seconds)
            result = self.call('POST','/command',json.dumps({'message':m,'signature':Control.sign(self.key,m)}),
                               message=m, deadline=deadline)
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
        self.lease_until = None
    def tick(self):
        with self.lock:
            if not self.enabled or self.fault: return False
            stage = 'policy'
            try:
                if self.policy() is not True: raise RuntimeError('Policy denied')
                stage = 'open'
                started = time.monotonic()
                if isinstance(self.client, Client) and type(self.client).command is Client.command:
                    reply = self.client.command('open', self.duration,
                                                challenge_retry_until=self.lease_until, retry_policy=self.policy)
                else:
                    reply = self.client.command('open', self.duration)
                if not reply['admitting']:
                    raise RuntimeError('Admission denied')
                self.lease_until = started + self.duration
                return True
            except Exception as error:
                self.enabled = False
                self.fault = True
                try: self.client.command('close',0)
                except Exception as cleanup:
                    log.warning('AWAC gateway fault cleanup failed: client=%s error=%s',
                                type(self.client).__name__, type(cleanup).__name__)
                log.warning('AWAC gateway renewal fault: client=%s stage=%s error=%s',
                            type(self.client).__name__, stage, type(error).__name__)
                return False
    def enable(self, *, reconciled=False):
        with self.lock:
            if self.fault and not reconciled: raise RuntimeError('Explicit reconciliation required')
            self.fault = False
            self.enabled = True
            self.lease_until = None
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
