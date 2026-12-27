"""Initial normal boundary setup. Existing runtime state is never reset on restart."""
import os,json,tempfile
from pathlib import Path
from contextlib import closing
import sqlite3

def atomic_json(path,value):
    path=Path(path); fd,tmp=tempfile.mkstemp(prefix='.awac-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf8') as f:
            json.dump(value,f,sort_keys=True); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def initialize(state,boundaries,verified,pristine=None):
    state=Path(state); marker=state/'initial-normal.json'; db=state/'controller.db'
    if verified() is not True: raise PermissionError('Deployment not verified')
    if marker.exists():
        if json.loads(marker.read_text())!={'state':'Initialized'}: raise RuntimeError('Invalid initialization receipt')
        if not db.is_file(): raise RuntimeError('Controller database lost after initialization')
        return False
    if db.exists() and (pristine is None or pristine() is not True): raise RuntimeError('Unrecognized controller database; no automatic reset')
    if set(boundaries)!={'photoprism','hevc','whisper'}: raise ValueError('Invalid boundary set')
    # No producer listeners may be active during first initialization. A crash before
    # receipt creation leaves no accessible listener; a retry closes gates first.
    try:
        for b in boundaries.values(): b.pause()
        if not all(b.paused() for b in boundaries.values()): raise RuntimeError('Outstanding producer tickets')
        if verified() is not True: raise RuntimeError('Deployment changed')
        for b in boundaries.values(): b.restore(False)
        atomic_json(marker,{'state':'Initialized'})
    except BaseException:
        for b in boundaries.values(): b.pause()
        raise
    return True
