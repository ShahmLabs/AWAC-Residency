"""One request queue for on-demand and operator-controlled residency."""
from native_chat import RP_CONTEXT
import logging
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)
LOAD_CONTEXTS = {'residency-load-64k': 65536, 'residency-load-128k': 131072}
RP_ACTIONS = {'residency-load-rp': 0, **{f'residency-load-rp-mtp{n}': n for n in range(1, 5)}}
RESIDENCY_ACTIONS = frozenset(RP_ACTIONS) | frozenset(LOAD_CONTEXTS) | {'residency-load', 'residency-unload'}
PRESSURE_RAM_MIB = 1536
PRESSURE_VRAM_MIB = 1024
CRITICAL_RAM_MIB = 512
CRITICAL_VRAM_MIB = 256
PRESSURE_RECOVERY_RAM_MIB = 4608


class LargeLoadRolledBack(RuntimeError):
    """The 27B request failed and its handoff restored RTX 4B."""


class RpRolledBack(LargeLoadRolledBack):
    """RP failed and the normal profile has been restored."""


class LargePressureHold(RuntimeError):
    """27B requests must wait for the pressure hold to clear."""


class ResidencyRequests:
    def __init__(self, handoff, allowed, *, configure_context=None):
        self.handoff = handoff
        self.allowed = allowed
        self.configure_context = configure_context
        self.context = None
        self.target = 'normal'
        self.draft = 0
        self.blocker = None
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='awac-residency')
        self.future = None
        self.desired = False
        self.state = 'unloaded'
        self.stage = ''
        self.started = None
        self.closed = False
        self.retry_at = 0
        self.pressure_held = False
        self.pressure_context = None
        self.pressure_vram = None
        self.pressure_since = None
        self.pressure_sample_at = None

    def request_rp(self, draft=None):
        if draft is not None and (type(draft) is not int or draft not in range(5)):
            raise ValueError('Invalid RP draft setting')
        with self.lock:
            if self.closed or self.pressure_held:
                raise LargePressureHold('RP is unavailable')
            busy = self.future is not None and not self.future.done()
            if self.target == 'rp' and self.desired and (busy or self.state == 'loaded'):
                if draft is not None and draft != self.draft:
                    raise RuntimeError('Unload before changing the RP draft setting')
                return self.future
            if busy or self.target != 'normal' or self.state != 'unloaded' or self.allowed() is not True:
                raise RuntimeError('Return to normal before loading RP')
            self.draft = draft or 0
            return self._queue_locked(True, RP_CONTEXT, profile='rp')

    def rp_event(self, event):
        with self.lock:
            if (self.closed or self.target != 'rp' or self.state != 'loaded'
                    or self.future is not None and not self.future.done() or not self.allowed()):
                return None
            if event == 'vram':
                self.blocker = 'Switching 4B to Intel for VRAM headroom'
                return self._queue_locked(True, RP_CONTEXT, profile='rp-intel')
            self.blocker = event
            return self._queue_locked(False, None, keep_blocker=True)

    def request(self, load, context=None):
        if type(load) is not bool:
            raise ValueError('A residency target is required')
        if context is not None and (not load or self.configure_context is None or context not in LOAD_CONTEXTS.values()):
            raise ValueError('Unsupported 27B context')
        with self.lock:
            if self.closed or self.allowed() is not True:
                raise RuntimeError('AWAC residency changes are unavailable')
            if load and self.target == 'rp':
                raise RuntimeError('Unload RP before loading 27B')
            if self.pressure_held:
                if load:
                    raise LargePressureHold('27B is paused for system memory pressure')
                self.pressure_context = None
                return self.future
            return self._request_locked(load, context)

    def _request_locked(self, load, context):
        if self.future is not None and not self.future.done():
            if self.desired != load:
                raise RuntimeError('AWAC is already changing 27B residency')
            if context is not None and context != self.context:
                raise RuntimeError('The 27B context cannot change during a residency transition')
            return self.future
        if self.state == ('loaded' if load else 'unloaded'):
            if context is not None and context != self.context:
                raise RuntimeError('Unload 27B before changing its context')
            return self.future
        return self._queue_locked(load, context)

    def _queue_locked(self, load, context, *, profile=None, keep_blocker=False, pressure_retry_vram=None):
        if not keep_blocker:
            self.blocker = None
        if profile in ('rp', 'rp-intel'):
            self.context = RP_CONTEXT
        elif load and self.configure_context is not None:
            self.context = self.configure_context(context)
        self.target = 'normal' if not load else 'rp' if profile else 'large'
        if self.target != 'rp':
            self.draft = 0
        self.desired = load
        self.state = 'loading' if load else 'unloading'
        self.stage = ''
        self.started = time.monotonic()
        self.future = self.executor.submit(self._apply, load, self.handoff, profile=profile,
                                           pressure_retry_vram=pressure_retry_vram)
        return self.future

    def monitor_pressure(self):
        with self.lock:
            return not self.closed and (self.state == 'loaded' or self.pressure_held)

    def observe_pressure(self, ram, vram, *, large_alive, now, resident_vram, reserve, large_busy=False):
        """Use consecutive samples and the same queue as manual residency changes."""
        with self.lock:
            if self.closed or self.allowed() is not True:
                return None
            if self.future is not None and not self.future.done():
                self.pressure_since = None
                return None
            held = self.pressure_held
            verified_vram = type(resident_vram) is int and resident_vram > 0
            if held:
                context = self.pressure_context
                eligible = False
                if self.state == 'unloaded' and verified_vram and ram >= PRESSURE_RECOVERY_RAM_MIB:
                    extra_bytes = max(0, self.pressure_vram - resident_vram)
                    extra_mib = (extra_bytes + 1024**2 - 1) // 1024**2
                    eligible = vram >= extra_mib + reserve
                delay = 90
            else:
                critical = ram < CRITICAL_RAM_MIB or vram < CRITICAL_VRAM_MIB
                eligible = (self.state == 'loaded' and large_alive and verified_vram
                            and self.context in LOAD_CONTEXTS.values()
                            and (not large_busy or critical)
                            and (ram < PRESSURE_RAM_MIB or vram < PRESSURE_VRAM_MIB))
                delay = 300
            if not eligible or self.pressure_sample_at is None or now - self.pressure_sample_at > 25:
                self.pressure_since = None
            self.pressure_sample_at = now
            if not eligible:
                return None
            if self.pressure_since is None:
                self.pressure_since = now
                return None
            if now - self.pressure_since < delay:
                return None
            self.pressure_since = None
            if held:
                future = None
                if context is not None:
                    log.warning('AWAC restoring 27B at %s context after memory pressure', context)
                    future = self._queue_locked(True, context, pressure_retry_vram=self.pressure_vram)
                self.pressure_held = False
                self.pressure_context = None
                self.pressure_vram = None
                return future
            self.pressure_held = True
            self.pressure_context = self.context
            self.pressure_vram = resident_vram
            log.warning('AWAC unloading 27B for memory pressure: RAM=%s MiB, VRAM=%s MiB', ram, vram)
            return self._queue_locked(False, None)

    def watch(self, failed, recover):
        """Called by the AWAC controller while it owns normal admission."""
        with self.lock:
            if (self.closed or self.future is not None and not self.future.done()
                    or time.monotonic() < self.retry_at or self.allowed() is not True
                    or not failed(self.desired)):
                return None
            self.state = 'recovering'
            self.stage = ''
            self.started = time.monotonic()
            self.future = self.executor.submit(self._apply, self.desired, recover, recovery=True)
            return self.future

    def _progress(self, stage):
        with self.lock:
            self.stage = stage

    def _apply(self, load, transition, *, recovery=False, profile=None, pressure_retry_vram=None):
        try:
            target = load if recovery else (profile or ('large' if load else 'normal'))
            result = transition(target, self._progress)
            restored = result['profile'] in ('large', 'rp', 'rp-intel')
        except Exception as error:
            rolled_back = isinstance(error, LargeLoadRolledBack)
            with self.lock:
                stage = self.stage
                self.state = 'unloaded' if rolled_back else 'failed'
                if rolled_back:
                    self.desired = False
                    self.target = 'normal'
                    self.draft = 0
                    self.blocker = str(error)[:220]
                    self.stage = ''
                    if pressure_retry_vram is not None and not self.closed:
                        self.pressure_held = True
                        self.pressure_context = self.context
                        self.pressure_vram = pressure_retry_vram
                if self.pressure_held and not load and stage == 'load:rtx-4b':
                    self.retry_at = time.monotonic() + 90
                elif recovery:
                    self.retry_at = time.monotonic() + 15
            if rolled_back:
                stage = 'RP load (RTX 4B restored)' if isinstance(error, RpRolledBack) else '27B load (RTX 4B restored)'
                error = error.__cause__ or error
            frame = traceback.extract_tb(error.__traceback__)[-1]
            reason = f': {error}' if type(error) is RuntimeError else ''
            log.error('AWAC residency failed at %s in %s:%s: %s%s',
                      stage or 'transition', frame.name, frame.lineno, type(error).__name__, reason)
            raise
        with self.lock:
            if restored != load:
                self.state = 'failed'
            else:
                self.state = 'loaded' if load else 'unloaded'
                self.stage = ''
        return result

    def command(self, action):
        if action not in RESIDENCY_ACTIONS:
            raise ValueError('Unsupported residency command')
        if action in RP_ACTIONS:
            self.request_rp(RP_ACTIONS[action])
        else:
            self.request(action != 'residency-unload', LOAD_CONTEXTS.get(action))
        return {'accepted': True}

    def status(self):
        with self.lock:
            busy = self.future is not None and not self.future.done()
            result = {'state': self.state, 'desired': self.desired,
                      'can_change': not busy and not self.closed and self.allowed() is True}
            result.update(target=self.target, draft=self.draft)
            if self.blocker:
                result['blocker'] = self.blocker
            if self.desired and self.context is not None:
                result['context'] = self.context
            if self.pressure_held:
                result['pressure_hold'] = True
                if self.pressure_context is not None:
                    result['context'] = self.pressure_context
                result['blocker'] = 'Paused for memory pressure'
                result['can_change'] = False
            if busy or self.state == 'failed':
                result.update(stage=self.stage, elapsed_seconds=round(time.monotonic() - self.started, 1))
            return result

    def close(self):
        with self.lock:
            self.closed = True
        self.executor.shutdown(wait=True, cancel_futures=True)
