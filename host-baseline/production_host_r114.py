"""Permanent protected controller entry point. Refuses to start without a verified activation receipt."""
import json,os,sys,time,threading,sqlite3,hashlib
from contextlib import closing
from pathlib import Path
from boundaries import Boundary
from boot_gate import BootGate, DockerReadUnavailable
from runtime_recovery_r9 import Recovery, RecoveryBlocked, RetryLater, settled, monitor86_status
from initial_activation import initialize,atomic_json
from production_runtime import compose
from runtime_host import InstanceLock
from runtime_service import Runtime,Outbox
from worker_dispatch import WorkerDispatch
from win_pipe import Pipe,API
from renewal import Client
from whisper_admission import keyfile
from docker_update_transport import DockerUpdate
from update_transaction import UpdateTransaction
from credential_config import validate
from monitoring_production import read_protected, KumaTransport
from private_ollama import PrivateOllama
from wud_evidence import Evidence, Endpoint
from wud_reservation import Journal, Reservations, FencedBoundary
from wud_completion import Completion
from ai_availability_r11 import Availability
from stall_recovery_r11 import StallRecovery
from residency_loader_r114 import Loader, RetryLoader, launch_guard, GUARD
from workload_production import ProductionTasks, MAINTENANCE_TASKS, TRAINING_TASKS

def training_idle_with_progress(evidence, adapters, *, clock=time.monotonic, sleep=time.sleep, log=lambda message: print(message, flush=True), window=50):
    """Same safety predicates as TrainingEvidence; retry only valid busy GPU samples.
    No changes to the original boundary, residency, identity or utilization policy.
    """
    from adapters import GpuEvidence
    import re
    stage = 'binding'
    def emit(message):
        log(time.strftime('[%H:%M:%S] ') + 'AWAC idle ' + message)
    def boundaries(when):
        nonlocal stage
        for name, check in named:
            stage = when + ' boundary ' + name
            emit(stage + ' BEGIN')
            result = check()
            emit(stage + (' PASS' if result is True else ' REJECTED'))
            if result is not True:
                return False
        stage = when + ' Ollama residency'
        result = evidence.resident()
        emit(stage + (' PASS' if result == [] else ' REJECTED'))
        return result == []
    try:
        named = tuple((name, adapter.paused) for name, adapter in adapters.items())
        if not named or tuple(check for _, check in named) != tuple(evidence.boundaries):
            emit('REJECTED: boundary registry mismatch'); return False
        ceiling = evidence.max_used_mib
        if type(ceiling) is not int or not 0 <= ceiling < 24576:
            emit('REJECTED: invalid configured memory ceiling'); return False
        if not boundaries('before GPU'):
            return False
        stage = 'GPU sampling'
        start = clock(); good = 0
        while clock() - start < window:
            raw = evidence.gpu.query('uuid,memory.used,utilization.gpu')
            rows = raw.strip().splitlines()
            fields = [v.strip() for v in rows[0].split(',')] if len(rows) == 1 else []
            if (len(fields) != 3 or fields[0] != evidence.uuid or
                not re.fullmatch(r'[0-9]+', fields[1]) or not re.fullmatch(r'[0-9]+', fields[2]) or int(fields[2]) > 100):
                emit('REJECTED: malformed GPU sample or GPU identity mismatch'); return False
            good = good + 1 if GpuEvidence.idle(raw, evidence.uuid, ceiling) else 0
            emit('GPU sample: '+fields[1]+'/'+str(ceiling)+' MiB; '+fields[2]+'% utilization; consecutive '+str(good)+'/3; elapsed '+str(round(clock()-start,1))+'s')
            if clock()-start >= window:
                break
            if good >= 3:
                return boundaries('after GPU')
            sleep(.5)
        emit('REJECTED: no three consecutive compliant GPU samples in '+str(window)+'s'); return False
    except Exception as exc:
        # Do not print raw subprocess input or credential-bearing exception strings.
        emit('REJECTED: '+stage+' raised '+type(exc).__name__); return False

WUD_LOCK=r'D:\Docker\Maintenance\WUD-Custom-Updates\managed-update.lock'
class WudLock:
    def __enter__(self):
        import ctypes as C
        self.a=API();self.h=self.a.CreateFileW(WUD_LOCK,0xC0000000,0,None,4,0x80,None)
        if self.h==C.c_void_p(-1).value: raise RuntimeError('WUD update interlock occupied')
        return self
    def __exit__(self,*args): self.a.CloseHandle(self.h)

def assert_rollback_safe(state):
    state=Path(state)
    # A successful image update changes the canonical baseline; restoring that
    # baseline requires a separately reviewed image reconciliation.
    from wud_baseline import accepted
    if (state/'image-state.json').exists() or any(accepted(state,n) for n in ('ollama','local-whispersubs-gpu-worker','local-whispersubs-chunk-proxy')):raise RuntimeError('Image baseline changed')
    reservation=state/'wud-reservations.db'
    if reservation.exists():
        with closing(sqlite3.connect(reservation.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            if db.execute('SELECT 1 FROM reservation LIMIT 1').fetchone():raise RuntimeError('Unresolved WUD reservation')
    update=state/'update.db'
    if update.exists():
        with closing(sqlite3.connect(update.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            if db.execute('SELECT 1 FROM update_intent LIMIT 1').fetchone():raise RuntimeError('Pending image update')
    path=state/'controller.db'
    if not path.exists():return
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        row=db.execute('SELECT data FROM coordination WHERE id=1').fetchone()
        if row is None:raise RuntimeError('Missing coordination state')
        s=json.loads(row[0])
        if s['mode']!='normal' or s['target'] is not None or s['snapshots']!={}:raise RuntimeError('Controller not in stable normal mode')
        for table in ('ownership','lease_intent'):
            if db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():raise RuntimeError('Training lease or intent exists')

class Commands:
    def __init__(self,host,gate,state,config,client,reservation=None):
        self.host,self.gate,self.state,self.config,self.client=host,gate,Path(state),config,client
        self.reservation=reservation
    def dispatch(self,sid,request):
        if sid not in self.config['operators']: raise PermissionError('Operator denied')
        action=request.get('action') if isinstance(request,dict) else None
        with self.host.lock:
            if action!='status' and self.reservation is not None and self.reservation.active():raise RuntimeError('WUD reservation active')
            marker=self.state/'backend-rollback-requested.json'
            if action=='prepare-backend-rollback':
                if set(request)!={'action'}:raise ValueError('Invalid rollback request')
                assert_rollback_safe(self.state)
                # Persist the restart fence while holding the same lock as all
                # mode and image commands. New tickets cannot enter closed gates.
                atomic_json(marker,{'state':'Draining'})
                for n in ('photoprism','hevc','whisper'):Boundary(self.state/(n+'.db')).pause()
                self.host.bridge._drain(5)
                if not all(Boundary(self.state/(n+'.db')).paused() for n in ('photoprism','hevc','whisper')):raise RuntimeError('Producer tickets remain; retry after drain')
                assert_rollback_safe(self.state)
                atomic_json(marker,{'state':'Ready'})
                return {'state':'Ready'}
            if action!='status':
                if marker.exists():raise RuntimeError('Backend rollback fenced')
                journal=json.loads((self.state/'backend-transaction.json').read_text(encoding='utf-8-sig'))
                if journal['phase']!='Deployed':raise RuntimeError('Backend activation not committed')
            return self._dispatch(sid,request)
    def _dispatch(self,sid,request):
        action=request.get('action') if isinstance(request,dict) else None
        if action not in ('update','update-rollback'):
            with self.host.lock:
                if action=='acquire' and self.config.get('max_used_mib') is None: raise RuntimeError('GPU idle ceiling not configured')
                if action!='status': self.gate.live(self.config,allow_update=True)
                if action in ('normal','acquire') and self.gate.pending_update(): raise RuntimeError('Update recovery required')
                return self.host.dispatch(sid,request)
        if (action=='update' and set(request)!={'action','image'}) or (action=='update-rollback' and set(request)!={'action'}): raise ValueError('Invalid update request')
        from wud_baseline import accepted
        if accepted(self.state):raise RuntimeError('Use coordinated WUD update route after baseline transition')
        with self.host.lock,WudLock():
            b=self.host.bridge
            if not b.ready or b.r.fault: raise RuntimeError('Controller reconciliation required')
            def mode():
                s=b.u.status();return s['mode'] if s['target'] is None else 'transition'
            def drained():
                s=self.client.command('status');return s['admitting'] is False and s['drained'] is True and s['active']==0
            def interlock():return mode()=='maintenance' and drained()
            def topology():return self.gate.live(self.config,allow_update=True)
            t=DockerUpdate(Path(r'D:\Docker\Compose\ollama'),interlock,topology)
            def verify(image):
                if not topology() or t.current()!=image:return False
                # Read-only private API health, no inference or autoload.
                code="import urllib.request,json;print(json.load(urllib.request.urlopen('http://awac-backend:11434/api/version',timeout=5))['version'])"
                if not t.run('exec','awac-gateway','python','-c',code):return False
                atomic_json(self.state/'image-state.json',{'image':image});return True
            self.gate.live(self.config,allow_update=True)
            tx=UpdateTransaction(self.state/'update.db',mode,drained,t.current,t.replace,verify)
            if action=='update':
                self.gate.require_monitor_review()
                # Retain old image under an exact private rollback tag before replacing.
                if not interlock():raise RuntimeError('Maintenance and drain required')
                old=t.current(); new=UpdateTransaction.image(request['image'])
                local=json.loads(t.run('image','inspect',new))
                if len(local)!=1 or local[0]['Id']!=new or not any(x.startswith(('ollama/ollama@sha256:','docker.io/ollama/ollama@sha256:')) for x in local[0].get('RepoDigests',[])):raise RuntimeError('Expected local official Ollama image digest')
                tag='local/awac-ollama-rollback:'+old[7:]
                tags=t.run('image','ls','--no-trunc','--format','{{.Repository}}:{{.Tag}} {{.ID}}').splitlines()
                existing=[x.split()[-1] for x in tags if x.startswith(tag+' ')]
                if existing and existing!=[old]:raise RuntimeError('Rollback tag collision')
                if not existing:t.run('image','tag',old,tag)
                if t.run('image','inspect',tag,'--format','{{.Id}}')!=old:raise RuntimeError('Rollback image pin failed')
                tx.apply(new)
            else:tx.rollback()
            return {'ok':True,'image':t.current()}

class HealthFencedBoundary(FencedBoundary):
    def __init__(self,boundary,journal,lock,admission_ready):
        super().__init__(boundary,journal,lock);self.admission_ready=admission_ready
    def enter(self,producer):
        with self.lock:
            if not self.admission_ready():raise PermissionError('Controller recovery active')
            return super().enter(producer)

class Telemetry:
    def __init__(self,state,runtime,operators,healthy,gate=None):
        self.state=Path(state);self.runtime=runtime;self.operators=frozenset(operators);self.healthy=healthy;self.gate=gate
        self.recovery=None;self.availability=None;self.cache={};self.stop=threading.Event();self.threads=[]
    def sample(self,label,fn):
        try: value=fn()
        except Exception: value='Unavailable'
        self.cache[label]=(time.monotonic(),value)
    def cached(self,label,age):
        stamp,value=self.cache.get(label,(0,'Unavailable'))
        return value if time.monotonic()-stamp<=age else 'Unavailable'
    def start(self,record):
        # Use the bridge's shared client lock, never a competing challenge sequence.
        client=self.runtime.host.bridge.client
        def gateway():
            result=client.command('status')
            return ('Open' if result['admitting'] else 'Closed')+' | '+str(result['active'])+' active | '+('drained' if result['drained'] else 'not drained')
        def models():
            names=PrivateOllama(lambda:False).inventory()
            # Bound output and avoid displaying arbitrary control characters.
            return str(len(names))+' loaded'+(': '+', '.join(''.join(c for c in n[:60] if c.isascii() and c.isprintable()) for n in names[:4]) if names else '')
        def kuma():
            return 'Maintenance active' if KumaTransport(self.state/'credentials.dpapi').read(record)['active'] else 'Maintenance inactive'
        def monitor86():
            if self.gate is None:return 'Unavailable'
            return monitor86_status(self.gate.docker('exec','local-uptime-kuma','sqlite3','-readonly','/app/data/kuma.db','SELECT active FROM monitor WHERE id=86'))
        def poll(label,fn,interval):
            while not self.stop.is_set():
                self.sample(label,fn)
                self.stop.wait(interval)
        for label,fn,interval in [('gateway',gateway,5),('models',models,15),('kuma',kuma,60),('monitor86',monitor86,30)]:
            t=threading.Thread(target=poll,args=(label,fn,interval),daemon=True);self.threads.append(t);t.start()
    def close(self):
        self.stop.set()
        # Read-only subprocesses have their own timeouts; no new calls after stop.
        for t in self.threads:t.join(.2)
    def read(self,name,fn):
        try:
            path=self.state/name
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.12)) as db:
                db.execute('BEGIN')
                return fn(db)
        except Exception:return None
    @staticmethod
    def controller(db):
        s=json.loads(db.execute('SELECT data FROM coordination WHERE id=1').fetchone()[0])
        mode,target=s['mode'],s['target']
        if mode not in ('normal','maintenance','training') or target not in (None,'normal','maintenance','training'):raise ValueError()
        lease=bool(db.execute('SELECT 1 FROM ownership LIMIT 1').fetchone())
        intent=db.execute('SELECT action FROM lease_intent WHERE id=1').fetchone()
        if intent and intent[0] not in ('acquire','release'):raise ValueError()
        event=db.execute('SELECT payload,delivered FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        last='No committed mode event'
        if event:
            e=json.loads(event[0]);m=e.get('mode')
            if m in ('normal','maintenance','training'):last='Committed '+m+'; '+('routine mode notification suppressed' if event[1]==1 else 'notification pending')
        pending=db.execute('SELECT COUNT(*) FROM events WHERE delivered=0').fetchone()[0]
        return mode,target,lease,intent[0] if intent else None,last,pending
    @staticmethod
    def boundary(db,producer=None):
        closed=db.execute('SELECT closed FROM gate WHERE id=1').fetchone()[0]
        if closed not in (0,1):raise ValueError()
        n=db.execute('SELECT COUNT(*) FROM tickets' + (' WHERE producer=?' if producer else ''), (producer,) if producer else ()).fetchone()[0]
        return ('Closed' if closed else 'Open')+' | '+str(n)+' ticket(s)'
    def dispatch(self,sid,request):
        if sid not in self.operators:raise PermissionError('Operator denied')
        if request!={'action':'telemetry'}:raise ValueError('Read-only telemetry only')
        result=dict.fromkeys(('Ollama','WhisperSubs','HEVC encoding','PhotoPrism','Nextcloud','Training lease','Transition','Ollama update','Monitoring','Last event','Controller health','Backend version','Staged backend','AI availability'),'Unavailable')
        c=self.read('controller.db',self.controller)
        if c is not None:
            mode,target,lease,intent,last,pending=c
            result['Training lease']=('Held' if lease else 'None recorded')+(' | '+intent+' intent' if intent else '')
            result['Transition']=mode+' -> '+target if target else ('Lease '+intent+' pending' if intent else 'Committed '+mode)
            result['Last event']=last
            result['Monitoring']=str(pending)+' queued event(s) | '+('ServiceAPI submission OK' if self.runtime.notification_ok is True else 'Submission failed' if self.runtime.notification_ok is False else 'Submission not observed')
        b=self.runtime.host.bridge
        result['Controller health']='Recovering topology' if self.recovery is not None and self.recovery.active else 'Fault or topology check failed' if b.r.fault or not self.healthy.is_set() else 'Ready flag set' if b.ready else 'Not ready / draining'
        result['Backend version']='R11'
        result['Runtime patch']='R11.4'
        result['Residency loader']=self.loader.status if getattr(self,'loader',None) is not None else 'Unavailable'
        if self.availability is not None:
            try:result['AI availability']=self.availability.status()
            except Exception:result['AI availability']='Invalid journal; fenced'
        # This module is loaded only by the exact hash-verified R10 launcher.
        expected=globals().get('STAGED_HASHES',{})
        try:
            verified=bool(expected) and all(hashlib.sha256((self.state/name).read_bytes()).hexdigest().upper()==digest for name,digest in expected.items())
            result['Staged backend']='R11 (verified)' if verified else 'R11 files changed or unverified'
        except OSError:result['Staged backend']='R11 files unavailable'
        for label,db,producer in [('WhisperSubs','whisper.db',None),('HEVC encoding','hevc.db','hevc-validation'),('PhotoPrism','photoprism.db',None),('Nextcloud','hevc.db','nextcloud-hevc')]:
            value=self.read(db,lambda conn:self.boundary(conn,producer))
            if value is not None:
                result[label]='Recovery fenced | '+value if self.recovery is not None and self.recovery.active else value
        # Do not infer actual gateway admission from the renewal flag.
        result['Ollama']='Gateway '+self.cached('gateway',15)+' | Models '+self.cached('models',45)
        if self.recovery is not None and self.recovery.active:result['Ollama']='Recovery fenced | '+result['Ollama']
        result['Monitoring']+=' | Kuma: '+self.cached('kuma',120)+' | Monitor 86: '+self.cached('monitor86',65)
        if self.gate is not None:result['Monitoring']+=' | Collector: '+self.gate.monitor_status[0]
        try:
            if Path(r'D:\Docker\Compose\ollama\.awac-update-ambiguous.json').exists():result['Ollama update']='Docker outcome ambiguous'
            elif not (self.state/'update.db').exists():result['Ollama update']='No transaction database'
            else:
                pending=self.read('update.db',lambda db:bool(db.execute('SELECT 1 FROM update_intent LIMIT 1').fetchone()))
                if pending is not None:result['Ollama update']='Pending recovery' if pending else 'No pending intent'
        except Exception:pass
        return result

def progress_pulse(state):
    # Diagnostics only. A failed heartbeat must not alter admission or authorization.
    # The launcher supplies a unique file under protected state for this invocation.
    try:
        name=os.environ.get('AWAC_R11_PROGRESS','')
        if not name.startswith('r11-progress-') or not name.endswith('.pulse') or len(name)!=51 or any(c not in '0123456789abcdef' for c in name[13:-6]):return
        with (Path(state)/name).open('ab') as f:f.write(b'.')
    except OSError:pass

def main(root):
    if API().process_sid()!='S-1-5-18':raise PermissionError('SYSTEM required')
    root=Path(root);state=root/'state'; lock=InstanceLock(state/'boot.lock'); runtime=None;pipes=[];telemetry=None
    progress_pulse(state)
    stopping=threading.Event();watch_thread=None;loader_thread=None
    try:
        reservation=Journal(state/'wud-reservations.db')
        if reservation.active():
            for n in ('photoprism','hevc','whisper'):
                if (state/(n+'.db')).is_file():Boundary(state/(n+'.db')).pause()
        if (state/'backend-rollback-requested.json').exists():raise RuntimeError('Backend rollback restart fence')
        config=json.loads((state/'config.pending.json').read_text(encoding='utf-8-sig'))
        secrets=read_protected(state/'credentials.dpapi'); token=secrets['kuma'];service=secrets['service']
        validate(config,token,service)
        gate=BootGate(state)
        if reservation.active():
            if (state/'ai-availability-r11.json').exists():raise RuntimeError('AI journal conflicts with WUD recovery; review required')
            from wud_restart_recovery import serve_recovery
            serve_recovery(state,gate,config,Client(('127.0.0.1',11435),keyfile(state/'gateway.key')),reservation,Pipe)
            raise RuntimeError('Recovery completed; restart controller through scheduler')
        # Bounded read-only startup retry; all critical checks still run.
        gate.startup_live(config,fenced=reservation.active)
        if gate.pending_update() and gate.mode()!='maintenance':raise RuntimeError('Update recovery mode mismatch')
        factory,whisper,key,service_api=compose(state,config,state/'gateway.key',state/'whisper.key',verified=True)
        boundaries={n:Boundary(state/(n+'.db')) for n in ('photoprism','hevc','whisper')}
        storage_fence=state/'native-storage-maintenance.json'
        def storage_active(): return storage_fence.exists()
        if storage_active():
            with closing(sqlite3.connect((state/'controller.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
                c=json.loads(db.execute('SELECT data FROM coordination WHERE id=1').fetchone()[0])
                if c['mode']!='maintenance' or c['target'] is not None or any(db.execute('SELECT 1 FROM '+t+' LIMIT 1').fetchone() for t in ('ownership','lease_intent')):
                    raise RuntimeError('Native storage fence requires committed Maintenance')
            for boundary in boundaries.values(): boundary.pause()

        healthy=threading.Event();healthy.set()
        recovery=Recovery(healthy,log=lambda message:print(message,flush=True))
        admission_lock=threading.RLock()
        def ai_check():
            if reservation.active() or gate.pending_update() or (state/'backend-rollback-requested.json').exists():raise RuntimeError('AI switch conflicts with transaction')
            if json.loads((state/'backend-transaction.json').read_text(encoding='utf-8-sig'))['phase']!='Deployed':raise RuntimeError('Backend not deployed')
            with closing(sqlite3.connect((state/'controller.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
                db.execute('BEGIN')
                row=db.execute('SELECT data FROM coordination WHERE id=1').fetchone()
                s=json.loads(row[0]);
                if s['mode']!='normal' or s['target'] is not None or s['snapshots']!={}:raise RuntimeError('AI switch requires stable Normal')
                if any(db.execute('SELECT 1 FROM '+n+' LIMIT 1').fetchone() for n in ('ownership','lease_intent')):raise RuntimeError('Training lease or intent exists')
            if gate.live(config,allow_update=True) is not True:raise RuntimeError('Topology not verified')
            from wud_baseline import expected_projection
            from wud_strict import verify as verify_strict
            expected,_=expected_projection(state,'ollama')
            rows=json.loads(gate.docker('container','inspect','ollama'))
            if len(rows)!=1 or rows[0]['Name']!='/ollama':raise RuntimeError('Ollama identity mismatch')
            verify_strict(rows[0],expected)
        def ai_drained():
            if runtime is None:return False
            return runtime.host.bridge.client.command('status')=={'admitting':False,'active':0,'drained':True}
        ai_tasks=ProductionTasks(MAINTENANCE_TASKS)
        loader=Loader(log=lambda message:print(message,flush=True))
        availability=Availability(state,atomic_json,boundaries['photoprism'],ai_tasks,KumaTransport(state/'credentials.dpapi').scoped(config['kuma_record']),PrivateOllama(ai_drained),config['allowed_models'],ai_check,admission_lock)
        # Validate persisted AI state before starting any listeners. Off or
        # incomplete states never authorize inference, including after reboot.
        if not availability.enabled():ai_check()
        def build():
            bridge=factory()
            try:
                initialize(state,boundaries,lambda:gate.live(config,allow_update=True),gate.pristine)
                policy=bridge.r.policy
                bridge.r.policy=lambda:healthy.is_set() and availability.enabled() and not gate.pending_update() and not reservation.active() and not storage_active() and policy()
                # V14: trace managed pause/restore, without changing adapter semantics.
                def trace_operation(name, operation, fn):
                    def traced(*args, **kwargs):
                        print('AWAC transition '+name+' '+operation+' BEGIN',flush=True)
                        try:
                            result=fn(*args, **kwargs)
                        except Exception as exc:
                            print('AWAC transition '+name+' '+operation+' FAILED '+type(exc).__name__,flush=True)
                            raise
                        print('AWAC transition '+name+' '+operation+' PASS',flush=True)
                        return result
                    return traced
                # V16: directly cover intentional WhisperSubs downtime at the gate boundary.
                # A failed monitoring operation is logged, never allowed to weaken admission.
                import importlib.util, hashlib
                sync_path=state/'whispersubs-monitor-v15'/'KumaSync.py'
                for name, expected in (('KumaSync.py','E0F3D3E866316A54772D613713100ADE2BC729BF8ACC19313A268751116D681A'),('KumaRPC.js','361BC4634BDF36D3CF17CBC69394716A859FEEC3B50FBB38855DB65512CC1E81')):
                    if hashlib.sha256((sync_path.parent/name).read_bytes()).hexdigest().upper()!=expected:
                        raise RuntimeError('WhisperSubs monitoring helper drift: '+name)
                spec=importlib.util.spec_from_file_location('awac_whisper_kuma_v16',sync_path)
                sync=importlib.util.module_from_spec(spec);spec.loader.exec_module(sync)
                def whisper_monitor(desired):
                    try:sync.set_desired(desired)
                    except Exception as e:print('AWAC WhisperSubs maintenance reconciliation pending: '+type(e).__name__,flush=True)
                def monitor_gate(operation,fn):
                    def wrapped(*args,**kwargs):
                        if operation=='pause':whisper_monitor(True)
                        result=fn(*args,**kwargs)
                        if operation=='restore':whisper_monitor(False)
                        return result
                    return wrapped
                adapter=bridge.u.c.adapters['whisper_gate']
                for operation in ('pause','restore'):
                    setattr(adapter,operation,monitor_gate(operation,getattr(adapter,operation)))
                for name, adapter in bridge.u.c.adapters.items():
                    for operation in ('pause','restore'):
                        setattr(adapter,operation,trace_operation(name,operation,getattr(adapter,operation)))
                original_idle=bridge.u.gpu_idle
                def idle_with_evidence():
                    result=training_idle_with_progress(original_idle,bridge.u.c.adapters)
                    print('AWAC GPU idle evidence: '+str(result),flush=True)
                    return result
                bridge.u.gpu_idle=idle_with_evidence
                original_resume=bridge._resume
                def resume():
                    if availability.enabled():return original_resume()
                    # Bridge.startup has already completed authenticated drain
                    # and persistent coordinator reconciliation.
                    bridge.ready=True
                bridge._resume=resume
                return bridge
            except BaseException:bridge.close();raise
        def admission_ready():
            return not storage_active() and healthy.is_set() and runtime is not None and not runtime.host.bridge.r.fault and runtime.host.bridge.ready
        def submit_event(seq,payload):
            if isinstance(payload,dict) and set(payload)=={'source','mode'} and payload['source']=='AWAC' and payload['mode'] in ('normal','maintenance','training'):
                print('AWAC routine mode notification intentionally suppressed: '+payload['mode'],flush=True)
                return True
            return service_api.submit(seq,payload)
        runtime=Runtime(state/'controller.lock',build,config['operators'],HealthFencedBoundary(whisper,reservation,admission_lock,admission_ready),key,('127.0.0.1',11436),Outbox(state/'controller.db',submit_event))
        commands=Commands(runtime.host,gate,state,config,Client(('127.0.0.1',11435),keyfile(state/'gateway.key')),reservation)
        workers=WorkerDispatch(runtime.host,{n:boundaries[n] for n in ('photoprism','hevc')},config['operators'])
        def worker(sid,r):
            if r.get('action') not in ('worker-enter','worker-leave'):raise PermissionError('Worker commands only')
            if r['action']=='worker-enter':
                with admission_lock:
                    if not admission_ready() or reservation.active() or (r.get('producer')=='photoprism' and not availability.enabled()):return {'admitted':False}
                    return workers.dispatch(sid,r)
            return workers.dispatch(sid,r)
        telemetry=Telemetry(state,runtime,config['operators'],healthy,gate)
        telemetry.recovery=recovery
        telemetry.availability=availability
        telemetry.loader=loader
        telemetry.start(config['kuma_record'])
        def command(sid,r):
            with runtime.host.lock:
                if sid not in config['operators']:raise PermissionError('Operator denied')
                action=r.get('action') if isinstance(r,dict) else None
                if action=='native-storage-status' and r=={'action':'native-storage-status'}:
                    return {'fenced':storage_active(),'mode':runtime.host.bridge.u.status()['mode'],
                            'gates':{n:{'closed':b.snapshot(),'active':b.active()} for n,b in boundaries.items()},
                            'gateway':runtime.host.bridge.client.command('status')}
                if storage_active() and action not in ('status','ai-status'):
                    raise RuntimeError('Native storage maintenance owns admission')
                if action=='ai-status' and r=={'action':'ai-status'}:return {'state':availability.status()}

                if not healthy.is_set() and action!='status':raise RuntimeError('Controller recovery active')
                if action in ('ai-disable','ai-enable'):
                    if set(r)!={'action'}:raise ValueError('Invalid AI request')
                    if runtime.host.bridge.r.fault:raise RuntimeError('Controller reconciliation required')
                    with WudLock():
                        # Serialize only the initial fence publication against
                        # worker-enter. Existing worker-leave never needs this lock.
                        try:
                            was_enabled=availability.enabled()
                            result=(availability.disable if action=='ai-disable' else availability.enable)(runtime.host.bridge)
                            if action=='ai-enable' and not was_enabled and result.get('state')=='Enabled':loader.request('AI enable')
                            if action=='ai-disable':loader.finish('Suppressed by AI disable')
                            return result
                        except Exception as exc:
                            print('AWAC AI switch rejected: '+type(exc).__name__+'; journal '+availability.status(),flush=True)
                            if availability.enabled() and not runtime.host.bridge.ready:recovery.begin('AI enable reconciliation')
                            raise
                if action!='status' and not availability.enabled():raise RuntimeError('AI availability transition owns resources; enable AI before mode or update changes')
                try:
                    result=commands.dispatch(sid,r)
                except Exception as exc:
                    if action in ('acquire','release','normal','maintenance'):
                        import traceback
                        print('AWAC mode command failed: '+action+' '+type(exc).__name__,flush=True)
                        for frame in traceback.extract_tb(exc.__traceback__):
                            print('  '+Path(frame.filename).name+':'+str(frame.lineno)+' '+frame.name,flush=True)
                        if type(exc) in (RuntimeError,TimeoutError):
                            print('AWAC transition reason: '+str(exc)[:300],flush=True)
                    if action=='release':
                        # A rejected pre-intent release must not strand a valid held lease.
                        # Never clear an intent, change ownership, or reopen admission here.
                        b=runtime.host.bridge
                        try:
                            import hmac
                            token=r.get('token')
                            if sid not in config['trainers'] or not isinstance(token,str):raise RuntimeError('Release identity unverified')
                            if reservation.active() or gate.pending_update():raise RuntimeError('Update ownership present')
                            with closing(sqlite3.connect((state/'controller.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
                                c=json.loads(db.execute('SELECT data FROM coordination WHERE id=1').fetchone()[0])
                                owner=db.execute('SELECT owner,digest FROM ownership').fetchall()
                                if c['mode']!='training' or c['target'] is not None or db.execute('SELECT 1 FROM lease_intent').fetchone():raise RuntimeError('Release remains unresolved')
                                if len(owner)!=1 or owner[0][0]!=sid or not hmac.compare_digest(owner[0][1],hashlib.sha256(token.encode()).hexdigest()):raise RuntimeError('Lease identity changed')
                            if not b.ready:
                                with WudLock(), admission_lock:
                                    if reservation.active() or gate.pending_update() or gate.live(config,allow_update=True) is not True:raise RuntimeError('Topology or update fence')
                                    if b.client.command('status')!={'admitting':False,'active':0,'drained':True}:raise RuntimeError('Gateway not drained')
                                    b.startup()
                                    if not b.ready or b.r.fault or b.client.command('status')!={'admitting':False,'active':0,'drained':True}:raise RuntimeError('Recovery readback failed')
                                    print('AWAC rejected release reconciled; original training lease still held',flush=True)
                        except Exception as recovery_exc:
                            print('AWAC release reconciliation held: '+type(recovery_exc).__name__,flush=True)
                    if action=='acquire':
                        # Recover readiness only after an already completed rollback.
                        # Pending intents, ownership, drift and WUD reservations stay fenced.
                        b=runtime.host.bridge
                        try:
                            if reservation.active() or gate.pending_update():raise RuntimeError('Update ownership present')
                            with closing(sqlite3.connect((state/'controller.db').resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
                                row=db.execute('SELECT data FROM coordination WHERE id=1').fetchone()
                                c=json.loads(row[0])
                                if c['mode']!='maintenance' or c['target'] is not None or db.execute('SELECT 1 FROM ownership').fetchone() or db.execute('SELECT 1 FROM lease_intent').fetchone():raise RuntimeError('Acquisition remains unresolved')
                            if not b.ready:
                                with WudLock(), admission_lock:
                                    if reservation.active() or gate.pending_update() or gate.live(config,allow_update=True) is not True:raise RuntimeError('Topology or update fence')
                                    if b.client.command('status')!={'admitting':False,'active':0,'drained':True}:raise RuntimeError('Gateway not drained')
                                    b.startup()
                                    if not b.ready or b.r.fault or b.client.command('status')!={'admitting':False,'active':0,'drained':True}:raise RuntimeError('Recovery readback failed')
                                    print('AWAC acquisition rollback reconciled; Maintenance ready',flush=True)
                        except Exception as recovery_exc:
                            print('AWAC acquisition recovery held: '+type(recovery_exc).__name__+' '+str(recovery_exc)[:200],flush=True)
                    raise
                if r.get('action')=='status' and not healthy.is_set():result=dict(result,ready=False)
                return result
        wud_endpoint=Endpoint(Evidence(state,gate,config,runtime.host.bridge.client))
        # Deliberately expose evidence only until the joint WUD deployment route is reviewed.
        # No caller flag or presence of an approval file enables new reservations.
        # Existing unresolved reservations still enter the dedicated recovery-only path above.
        wud_pipe=Pipe('AWAC-WUD-Reservation-v2',['S-1-5-18'],wud_endpoint.dispatch)
        pipes.append(wud_pipe);wud_pipe.start()
        for name,fn in [('AWAC-Production',command),('AWAC-Workers',worker),('AWAC-Telemetry',telemetry.dispatch)]:
            p=Pipe(name,config['operators'],fn);pipes.append(p);p.start()
        # This worker only requests the pre-existing guard. Host and WUD locks
        # serialize it with AI/mode/update changes; it never opens admission.
        def loader_loop():
            while not stopping.wait(2):
                if storage_active() or not loader.due() or not runtime.host.lock.acquire(blocking=False):continue
                try:
                    if stopping.is_set():return
                    b=runtime.host.bridge
                    try:ctx=WudLock();ctx.__enter__()
                    except RuntimeError:loader.retry();continue
                    try:
                        def normal():
                            q=b.u.status();return q['mode']=='normal' and q['target'] is None
                        loader.attempt(enabled=availability.enabled,normal=normal,
                            ready=lambda:not stopping.is_set() and healthy.is_set() and b.ready and not b.r.fault and b.r.enabled and not recovery.active,
                            task=lambda:ai_tasks.evidence(GUARD),inventory=availability.ollama.inventory,
                            allowed=config['allowed_models'],check=ai_check,
                            gateway=lambda:b.client.command('status'),launch=launch_guard)
                    except RetryLoader:loader.retry()
                    except DockerReadUnavailable:loader.retry()
                    except Exception as e:loader.finish('Not requested: '+type(e).__name__)
                    finally:ctx.__exit__(None,None,None)
                finally:runtime.host.lock.release()
        if availability.enabled():loader.request('controller startup')
        loader_thread=threading.Thread(target=loader_loop,daemon=True);loader_thread.start()
        print('AWAC controller started',flush=True)
        last_check=time.monotonic();last_pulse=0
        watchdog=StallRecovery(log=lambda message:print(message,flush=True))
        def watchdog_loop():
            tasks=ProductionTasks(MAINTENANCE_TASKS+TRAINING_TASKS)
            def check():
                settled(state)
                if not availability.enabled():raise RecoveryBlocked('AI journal active')
                if any(tasks.evidence(n)['state'] not in ('Ready','Disabled') for n in tasks.names):raise RetryLater('Scheduled workload active')
                if gate.live(config,allow_update=True) is not True:raise RecoveryBlocked('Topology not verified')
            def tick():
                b=runtime.host.bridge
                return watchdog.step(stopping=stopping.is_set,host_lock=runtime.host.lock,admission_lock=admission_lock,wud_lock=WudLock,
                    eligible=lambda owned:(healthy.is_set() and b.ready and not b.r.fault and not recovery.active or owned and recovery.active) and availability.enabled(),
                    check=check,fence=lambda:recovery.begin('cooperative watchdog stall fence'),drain=lambda:b._drain(30),
                    verify=lambda:b.client.command('status')=={'admitting':False,'active':0,'drained':True},restart=lambda:os._exit(1))
            while not stopping.wait(5):
                try:
                    if storage_active():continue
                    outcome=tick()
                    if outcome not in ('Progressing','Cooldown','Exhausted'):print('AWAC watchdog: '+outcome,flush=True)
                except Exception as e:print('AWAC watchdog check failed: '+type(e).__name__,flush=True)
        watch_thread=threading.Thread(target=watchdog_loop,daemon=True);watch_thread.start()
        while True:
            watchdog.pulse()
            if time.monotonic()-last_pulse>=10:
                progress_pulse(state);last_pulse=time.monotonic()
            time.sleep(2)
            if any(p.failure or not p.thread.is_alive() for p in pipes):raise RuntimeError('Pipe listener failure')
            if not runtime.listener.is_alive():raise RuntimeError('Admission listener failure')
            # No new admission during recovery. Existing leave operations stay available.
            # Use the original authenticated bridge startup, never reset the renewal fault directly.
            b=runtime.host.bridge
            if storage_active() and time.monotonic()-last_check>=30:
                try:
                    if gate.live(config,allow_update=True) is not True:raise RuntimeError('Fenced topology not verified')
                except Exception as e:
                    print('Native storage fenced topology check: '+type(e).__name__,flush=True)
                last_check=time.monotonic()
            if not storage_active() and (recovery.due() or (not recovery.active and (b.r.fault or time.monotonic()-last_check>=30))) and runtime.host.lock.acquire(blocking=False):
                try:
                    if not recovery.active:
                        try:
                            if b.r.fault:
                                with admission_lock:recovery.begin('renewal fault')
                            elif gate.live(config,allow_update=True) is not True:raise RuntimeError('Live validation incomplete')
                        except DockerReadUnavailable:
                            with admission_lock:recovery.begin('Docker read unavailable')
                        except BaseException:healthy.clear();raise
                    elif recovery.due():
                        # Existing WUD lock remains the sole mutation interlock. A busy
                        # lock never triggers cancellation or another task.
                        try:
                            lock_context=WudLock();lock_context.__enter__()
                        except RuntimeError:
                            recovery.retry();continue
                        try:
                            with admission_lock:
                                def check():
                                    if reservation.active():raise RecoveryBlocked('WUD reservation active')
                                    settled(state)
                                    if gate.live(config,allow_update=True) is not True:raise RecoveryBlocked('Topology not verified')
                                def verify():
                                    if reservation.active():return False
                                    settled(state)
                                    return b.ready and not b.r.fault and b.client.command('status')['admitting'] is availability.enabled()
                                recovery.step(check=check,drain=lambda:b._drain(5),reauthorize=b.startup,verify=verify,transient=(DockerReadUnavailable,))
                        finally:lock_context.__exit__(None,None,None)
                except BaseException:healthy.clear();raise
                finally:
                    last_check=time.monotonic();runtime.host.lock.release()
    finally:
        stopping.set()
        if loader_thread is not None:loader_thread.join(.2)
        if watch_thread is not None:watch_thread.join(.2)
        if telemetry is not None:telemetry.close()
        for p in reversed(pipes):
            try:p.close()
            except TimeoutError:os._exit(1)
        try:
            if runtime is not None:
                original=sys.exc_info()[0]
                try:runtime.close()
                except Exception as exc:
                    print('AWAC shutdown cleanup failed: '+type(exc).__name__,flush=True)
                    if original is None:raise
        finally:lock.close()
if __name__=='__main__':
    try:main(sys.argv[1])
    except Exception as e:print('AWAC startup/runtime blocked: '+type(e).__name__,file=sys.stderr);sys.exit(1)
