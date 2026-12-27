"""Queue one named 27B screening case under a verified AWAC operator."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
import time
from uuid import uuid4

from native_27b_benchmark import preliminary_cases, strict_cases


CASES = frozenset(case['id'] for case in preliminary_cases() + strict_cases())
OUTCOMES = frozenset(('MEASURED_VERIFIED', 'SAFETY_ABORTED', 'FAILED', 'NOT_RUN'))


class BenchmarkRequests:
    def __init__(self, authorize, run_case):
        self._authorize = authorize
        self._run_case = run_case
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='awac-benchmark')
        self._stopping = Event()
        self._job = None
        self._owner = None
        self._future = None

    def dispatch(self, sid, request):
        if request == {'action': 'native-benchmark-status'}:
            with self._lock:
                if self._job is not None and self._owner != sid:
                    raise PermissionError('Benchmark belongs to another operator')
                return self._status()

        if not isinstance(request, dict) or set(request) != {'action', 'case'} or request['action'] != 'native-benchmark-start':
            raise ValueError('Invalid benchmark request')
        case = request['case']
        if not isinstance(case, str) or case not in CASES:
            raise ValueError('Unknown native benchmark case')

        with self._lock:
            existing = self._in_flight(sid, case)
            if existing is not None:
                return existing
        # The controller callback checks the storage operator and the live Maintenance fence.
        if self._authorize(sid) is not True:
            raise PermissionError('AWAC does not authorize a benchmark in the current state')
        with self._lock:
            if self._stopping.is_set():
                raise RuntimeError('Benchmark queue is shutting down')
            existing = self._in_flight(sid, case)
            if existing is not None:
                return existing
            self._owner = sid
            self._job = {'id': uuid4().hex, 'case': case, 'state': 'QUEUED', 'started': time.monotonic()}
            self._future = self._executor.submit(self._execute, sid, case, self._job['id'])
            return self._status()

    def _in_flight(self, sid, case):
        if self._future is not None and not self._future.done():
            if self._owner == sid and self._job['case'] == case:
                return self._status()
            raise RuntimeError('A native benchmark case is already running')

    def _execute(self, sid, case, run_id):
        outcome = 'NOT_RUN'
        try:
            if self._stopping.is_set():
                return
            if self._authorize(sid) is not True:
                return
            with self._lock:
                self._job['state'] = 'RUNNING'
            outcome = 'FAILED'
            result = self._run_case(case, run_id, self._stopping)
            if isinstance(result, str) and result in OUTCOMES:
                outcome = result
        finally:
            with self._lock:
                self._job['state'] = outcome
                self._job['finished'] = time.monotonic()

    def _status(self):
        if self._job is None:
            return {'state': 'IDLE'}
        return {key: self._job[key] for key in ('id', 'case', 'state')} | {
            'elapsed_seconds': round(self._job.get('finished', time.monotonic()) - self._job['started'], 3),
        }

    def active(self):
        with self._lock:
            return self._future is not None and not self._future.done()

    def close(self):
        with self._lock:
            self._stopping.set()
        self._executor.shutdown(wait=True)
