"""Authenticated, expiring gateway admission control. No production installation."""
import hashlib
import hmac
import json
import secrets
import threading
import time
from admission import Admission

class Control:
    def __init__(self, key, clock=time.monotonic):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError('Expected 256-bit key')
        self.key, self.clock = key, clock
        self.lock = threading.RLock()
        self.epoch = secrets.token_hex(32)
        self.sequence = 0
        self.expires = 0
        self.enabled = False
        self.gate = Admission(self.permits)

    def permits(self):
        # Admission holds its own lock; never acquire control lock here.
        return self.enabled and self.clock() < self.expires

    def challenge(self):
        with self.lock:
            return {'epoch': self.epoch, 'sequence': self.sequence + 1}

    @staticmethod
    def sign(key, message):
        return hmac.new(key, json.dumps(message, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()

    def execute(self, message, signature):
        with self.lock:
            if not isinstance(message, dict) or set(message) != {'epoch','sequence','action','seconds'}:
                raise ValueError('Invalid command')
            if not isinstance(signature, str) or not hmac.compare_digest(self.sign(self.key, message), signature):
                raise PermissionError('Invalid signature')
            if message['epoch'] != self.epoch or type(message['sequence']) is not int or message['sequence'] != self.sequence + 1:
                raise PermissionError('Stale command')
            action, seconds = message['action'], message['seconds']
            if action not in ('open','close','status') or type(seconds) is not int or not 0 <= seconds <= 10 or (action == 'open' and seconds == 0):
                raise ValueError('Invalid action or duration')
            self.sequence += 1
            if action == 'open':
                # Do not reopen while previously admitted requests remain active.
                with self.gate.cv:
                    if (self.gate.closed or not self.permits()) and self.gate.active:
                        raise RuntimeError('Drain incomplete')
                    self.expires = self.clock() + seconds
                    self.enabled = True
                    self.gate.open()
            elif action == 'close':
                self.enabled = False
                self.expires = 0
                self.gate.drain(seconds)
            with self.gate.cv:
                return {'admitting': not self.gate.closed and self.permits(), 'active': self.gate.active, 'drained': self.gate.closed and self.gate.active == 0}
