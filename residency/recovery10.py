"""Bounded retry only for a supervisor with unidentified shell children; never admit compute until strict guard passes."""
import time
class SupervisorBusy(RuntimeError):pass

def transient(blockers):
    return bool(blockers) and all(b.get('reason')=='Supervisor has live children' and b.get('children') and all((c.get('Name') or '').lower() in ('pwsh.exe','powershell.exe','wscript.exe','cscript.exe') and c.get('CreationDate') and c.get('ExecutablePath') for c in b['children']) for b in blockers)

def retry_guard(check,drained,log,timeout=90,clock=time.monotonic,sleep=time.sleep):
    start=clock()
    while True:
        try:return check()
        except SupervisorBusy:
            drained()
            if clock()-start>=timeout:raise
            log('Supervisor shell active; awaiting strict idle verification (not authorized for inference)')
            sleep(3)
