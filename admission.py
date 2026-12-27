"""In-process admission gate prototype, not an HTTP server."""
import threading
import time
from contextlib import contextmanager

class Admission:
    def __init__(self, policy):
        self.policy = policy
        self.cv = threading.Condition()
        self.closed = True
        self.active = 0
    def open(self):
        with self.cv:
            if not self.policy(): raise RuntimeError('Policy denied')
            self.closed = False
    @contextmanager
    def request(self):
        with self.cv:
            if self.closed or not self.policy(): raise RuntimeError('AI_MAINTENANCE: HTTP 503')
            self.active += 1
        try: yield
        finally:
            with self.cv:
                self.active -= 1
                self.cv.notify_all()
    def drain(self, timeout):
        with self.cv:
            self.closed = True
            end = time.monotonic()+timeout
            while self.active:
                remaining = end-time.monotonic()
                if remaining <= 0: return False
                self.cv.wait(remaining)
            return True
