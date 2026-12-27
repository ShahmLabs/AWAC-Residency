"""Bounded exclusive Windows lock acquisition, without stealing a lock."""
from contextlib import contextmanager
import time

@contextmanager
def acquire(api, get_error, invalid, report, timeout=600, clock=time.monotonic, sleep=time.sleep):
    start=clock(); attempts=0; last_notice=-30
    while True:
        attempts+=1
        h=api.CreateFileW(r'D:\Docker\Maintenance\WUD-Custom-Updates\managed-update.lock',0xC0000000,0,None,4,0x80,None)
        if h!=invalid and h is not None:
            report.update(attempts=attempts,wait_seconds=round(clock()-start,2),acquired=True)
            try:yield
            finally:
                report['closed']=bool(api.CloseHandle(h))
                if not report['closed']:raise RuntimeError('WUD interlock handle close failed')
            return
        error=get_error(); elapsed=clock()-start
        report.update(attempts=attempts,wait_seconds=round(elapsed,2),acquired=False,last_win32_error=error)
        if error not in (32,33):raise RuntimeError(f'WUD interlock open failed: Win32 {error}')
        if elapsed>=timeout:raise RuntimeError(f'WUD interlock remains occupied after {elapsed:.1f}s (Win32 {error}); no lock removed')
        if elapsed-last_notice>=30:
            print(f'WUD interlock occupied | waiting {elapsed:.0f}/{timeout}s | Win32 {error}',flush=True);last_notice=elapsed
        sleep(min(2,timeout-elapsed))
