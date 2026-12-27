"""Private endpoints registered by the native AWAC runner owner."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import time

from native_chat import MODEL_4B, MODEL_RP, RP_CONTEXT
from residency_control import MODEL_27B, profile_models


@dataclass(frozen=True)
class NativeEndpoint:
    port: int
    token: str = field(repr=False)
    context: int

    def __post_init__(self):
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError('Invalid loopback port')
        if not isinstance(self.token, str) or not re.fullmatch(r'[0-9a-f]{64}', self.token):
            raise ValueError('Invalid native runner key')
        if type(self.context) is not int or self.context < 1:
            raise ValueError('Invalid committed context')


class NativeChatEndpoints:
    def __init__(self, control, endpoints, timeout=750, large_requested=None, *,
                 snapshot=None, runners=None, metadata=None, requests=None, large_context=None):
        if timeout <= 0 or not all(isinstance(value, NativeEndpoint) for value in endpoints.values()):
            raise ValueError('Invalid native endpoint settings')
        self.control = control
        self.endpoints = dict(endpoints)
        self.timeout = timeout
        self.large_requested = large_requested
        self.snapshot = snapshot
        self.runners = runners
        self.metadata = metadata
        self.requests = requests
        self.large_context = large_context
        self._inflight = Counter()
        self._last_large_finish = None

    def large_busy(self, now):
        with self.control.gate.cv:
            return (self._inflight['rtx-27b'] > 0 or
                    self._last_large_finish is not None and now - self._last_large_finish < 60)

    def pending_context(self, model):
        if model == MODEL_RP and self.requests is not None:
            current = self.snapshot() if self.snapshot is not None else None
            if not current or current['profile'] not in ('rp', 'rp-intel'):
                return RP_CONTEXT
        if (model == MODEL_27B and self.requests is not None and self.large_requested is not None
                and not self.large_requested()):
            return self.large_context
        return None

    def prepare_large(self, timeout):
        pending = self.requests.request(True)
        if pending is not None:
            pending.result(timeout)

    def prepare_rp(self, timeout):
        """Join an in-progress load without overriding the operator's draft count."""
        requests = self.requests
        if requests is None:
            raise LookupError('RP is unavailable')
        pending = requests.request_rp()
        if pending is not None:
            pending.result(timeout)

    def catalog(self):
        if self.metadata is None:
            raise RuntimeError('Native model catalog is unavailable')
        catalog = {name: self.metadata[name] for name in (MODEL_4B, MODEL_27B, MODEL_RP)
                   if name in self.metadata}
        committed = self.snapshot() if self.snapshot else None
        if committed and committed['profile'] == 'normal' and 'rtx-4b' in self.metadata:
            catalog[MODEL_4B] = self.metadata['rtx-4b']
        return catalog

    def _verify_rp(self, backend):
        """Require the committed pair and the original live process identities."""
        current = self.snapshot() if self.snapshot is not None else None
        if (not current or current['profile'] not in ('rp', 'rp-intel')
                or self.runners is None or backend != 'rtx-rp'):
            raise LookupError('No committed RP pair')
        roles = profile_models(current['profile'])
        for name, role in roles.items():
            proof = current['placements'].get(role)
            expected = RP_CONTEXT if name == MODEL_RP else 16384
            if (not proof or proof.get('model') != name or proof.get('ready') is not True
                    or role not in self.endpoints or self.endpoints[role].context != expected
                    or self.runners[role].resident_vram(proof) is None):
                raise LookupError('RP runner pair is unavailable')
        if self.snapshot() != current:
            raise LookupError('RP changed during admission')

    @contextmanager
    def route(self, model, *, require_open=False):
        cv = self.control.gate.cv
        with cv:
            if require_open and (self.control.gate.closed or not self.control.permits()):
                raise RuntimeError('Native admission closed while waiting for the model')
            backend = self.control.backend(model)
            if model == MODEL_RP:
                self._verify_rp(backend)
            if model == MODEL_27B and (self.large_requested is None or not self.large_requested()):
                raise LookupError('No active 27B lease')
            record = self.endpoints[backend]
            self._inflight[backend] += 1
        try:
            yield record.port, record.token, record.context
        finally:
            with cv:
                self._inflight[backend] -= 1
                if backend == 'rtx-27b':
                    self._last_large_finish = time.monotonic()
                cv.notify_all()

    def wait_drained(self, backend, timeout):
        with self.control.gate.cv:
            if self.control.routes_backend(backend) and backend in self.endpoints:
                raise RuntimeError('Cannot drain a backend that is still routed')
            return self.control.gate.cv.wait_for(lambda: self._inflight[backend] == 0, timeout)

    def running_models(self):
        if self.snapshot is None or self.runners is None or self.metadata is None:
            raise RuntimeError('Native residency status is unavailable')
        committed = self.snapshot()
        if committed is None:
            return []
        endpoints = self.endpoints
        # Normal is resident for the lifetime of the controller.
        expires = '9999-12-31T23:59:59Z'
        if committed['profile'] == 'large':
            deadlines = [lease['expires'] for lease in committed['leases'].values() if not lease['released']]
            if None not in deadlines:
                expires = datetime.fromtimestamp(max(deadlines, default=0), timezone.utc).isoformat().replace('+00:00', 'Z')
        result = []
        for model, backend in profile_models(committed['profile']).items():
            placement = committed['placements'][backend]
            allocated = self.runners[backend].resident_vram(placement)
            if allocated is not None and backend in endpoints:
                metadata = self.metadata.get(backend, self.metadata[model])
                result.append(dict(metadata, context_length=endpoints[backend].context,
                                   size_vram=allocated, expires_at=expires, device=placement['device'],
                                   residency_epoch=committed['epoch']))
        return result if self.snapshot() == committed else []
