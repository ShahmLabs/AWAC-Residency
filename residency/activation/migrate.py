"""One-time native storage cutover. Never remove old model files or owned drains."""
import datetime, hashlib, json, os, pathlib, sqlite3, subprocess, sys, time, uuid, zipfile, tempfile, ctypes
from contextlib import closing, contextmanager
P=pathlib.Path; package=P(__file__).resolve().parent; root=P(r'C:\Program Files\AWAC'); state=root/'state'; media=P(r'D:\Docker\Automation\Media-HEVC-Worker'); journal=state/'native-storage-maintenance.json'
report={'checks':[],'result':'BLOCKED','production_mutation':False}; started=time.monotonic(); tx=None
entries=json.loads((package/'candidate-index.json').read_text()); overlay=json.loads((package/'overlay-index.json').read_text()); all_entries=entries+overlay
controller='Custom - AWAC - Controller'; watchdog='Custom - AWAC - Controller Recovery Watchdog'; producers=['photoprism','hevc','whisper']; tasks=['Custom - Media - HEVC Unattended Coordinator','Custom - Media - HEVC Validation Worker','Custom - Nextcloud Media - One-Way HEVC']; markers=[media/'maintenance-drain.request.json',media/'coordinator-stop.request']; backup=None

def require(v,m):
    if not v: raise RuntimeError(m)
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest().upper()
def step(n,message):
    print(f'[{n}/10] {message} | {time.monotonic()-started:.1f}s',flush=True);report['checks'].append(message)
def run(args,timeout=60):return subprocess.run(args,check=True,capture_output=True,text=True,timeout=timeout).stdout.strip()
def ps(code):return run([r'C:\Program Files\PowerShell\7\pwsh.exe','-NoProfile','-NonInteractive','-Command',"$ErrorActionPreference='Stop'; "+code],45)
def docker(*args,timeout=90):return run(['docker.exe','--context','desktop-linux',*args],timeout)
def task(name):return json.loads(ps(f"$t=Get-ScheduledTask -TaskPath '\\' -TaskName '{name}'; [pscustomobject]@{{enabled=[bool]$t.Settings.Enabled;state=[string]$t.State}} | ConvertTo-Json -Compress"))
def task_set(name,enable):
    ps(f"{'Enable' if enable else 'Disable'}-ScheduledTask -TaskPath '\\' -TaskName '{name}' | Out-Null")
    require(task(name)['enabled'] is enable,'Task enabled drift: '+name)
def rows(p,q):
    with closing(sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:return db.execute(q).fetchall()
expected_image_receipt = None

def coord():
    s=json.loads(rows(state/'controller.db','SELECT data FROM coordination WHERE id=1')[0][0]);require(s['mode']=='maintenance' and s['target'] is None,'Not committed Maintenance')
    for t in ('ownership','lease_intent'):require(not rows(state/'controller.db','SELECT 1 FROM '+t+' LIMIT 1'),t+' exists')
    for f,t in [('update.db','update_intent'),('wud-reservations.db','reservation')]:
        if (state/f).exists():require(not rows(state/f,'SELECT 1 FROM '+t+' LIMIT 1'),f+' pending')
    require(not (state/'backend-rollback-requested.json').exists(),'Rollback fence exists')
    require(not (state/'ai-availability-r11.json').exists(),'AI availability transaction exists')
    require(json.loads((state/'backend-transaction.json').read_text(encoding='utf-8-sig'))['phase']=='Deployed','Backend not deployed')
    receipt = state/'image-state.json'
    require((sha(receipt) if receipt.exists() else None) == expected_image_receipt, 'Image receipt changed')
    p=state/'wud-reservations.db'
    if p.exists() and rows(p,"SELECT name FROM sqlite_master WHERE type='table' AND name='image_baseline'"):require(not rows(p,'SELECT 1 FROM image_baseline LIMIT 1'),'Image baseline changed')
def source(e):return package/e['name'] if e in overlay else package/'candidate'/e['name']
def pins():
    for e in all_entries:
        require(sha(P(e['path']))==e['original'],'Live pin mismatch: '+e['name']);require(sha(source(e))==e['candidate'],'Candidate pin mismatch: '+e['name'])
    for n,h in {**json.loads((package/'dependency-pins.json').read_text()),**json.loads((package/'runtime-pins.json').read_text())}.items():require(sha(root/n)==h,'Runtime dependency drift: '+n)
def atomic(path,data):
    # In-place overwrite would expose partially written protected source. Copy original ACL by replacing via Windows ReplaceFileW.
    fd,tmp=tempfile.mkstemp(prefix='.native-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        kernel=ctypes.WinDLL('kernel32',use_last_error=True); fn=kernel.ReplaceFileW;fn.argtypes=[ctypes.c_wchar_p,ctypes.c_wchar_p,ctypes.c_wchar_p,ctypes.c_uint,ctypes.c_void_p,ctypes.c_void_p];fn.restype=ctypes.c_int
        if not fn(str(path),tmp,None,0,None,None):raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
def create(path,data):
    with path.open('xb') as f:f.write(data);f.flush();os.fsync(f.fileno())
def save(phase):
    tx['phase']=phase;raw=json.dumps(tx,indent=2).encode();atomic(journal,raw) if journal.exists() else create(journal,raw);report['phase']=phase
@contextmanager
def wud_lock(path=r'D:\Docker\Maintenance\WUD-Custom-Updates\managed-update.lock'):
    from win_pipe import API
    a=API();h=a.CreateFileW(str(path),0xC0000000,0,None,4,0x80,None)
    require(h!=ctypes.c_void_p(-1).value,'WUD interlock occupied')
    try:yield
    finally:a.CloseHandle(h)
def gateway():
    from renewal import Client
    from whisper_admission import keyfile
    return Client(('127.0.0.1',11435),keyfile(state/'gateway.key')).command('status')
def drained():require(gateway()=={'admitting':False,'active':0,'drained':True},'Gateway not drained')
def pipe(action):
    from win_pipe import client
    benchmark=os.environ.get('AWAC_BENCHMARK_MANIFEST') and action in ('native-storage-status','native-benchmark-launcher')
    pipe_name='AWAC-Benchmark-Status' if benchmark else 'AWAC-Production'
    r=client(pipe_name,{'action':action},timeout=12);require(r.get('ok') is True,'Authenticated controller rejected '+action);return r['result']
def inspect():return json.loads(docker('inspect','ollama'))[0]
def identities():
    return {x.split(' ',1)[1]:x.split(' ',1)[0] for x in docker('ps','-a','--no-trunc','--format','{{.ID}} {{.Names}}').splitlines()}
def verify_projection(which):
    from wud_strict import verify
    c=inspect();verify(c,json.loads((package/which/'wud-strict-baseline.json').read_text())['ollama']);return c

def model_inventory():
    # Run inside the existing backend. No temporary container, no exposed ports, no inference.
    cmd='set -eu; cd /root/.ollama/models; find blobs manifests -type l -print; find blobs manifests -type f -exec sha256sum {} +'
    output=docker('exec','ollama','sh','-c',cmd,timeout=900); result={}
    for line in output.splitlines():
        h,sep,path=line.partition('  ');require(sep and len(h)==64 and all(c in '0123456789abcdef' for c in h),'Unexpected model entry or symlink');require(path not in result,'Duplicate model path');result[path]=h
        if path.startswith('blobs/sha256-'):require(path=='blobs/sha256-'+h,'Blob digest mismatch: '+path)
    require(sum(p.startswith('blobs/') for p in result)==13,'Unexpected blob count')
    require(any('qwen3.5' in p and p.endswith('/4b-q4_K_M') for p in result),'4B manifest missing');require(any('Qwen3.8-abliterated'.lower() in p.lower() and p.endswith('/latest') for p in result),'27B manifest missing')
    return result

def recreate():
    base=P(entries[0]['path']);docker('compose','--project-directory',str(base.parent),'-f',str(base),'-f',str(base.parent/'compose.stability.yaml'),'up','-d','--no-deps','--pull','never','--no-build','--force-recreate','ollama',timeout=180)
def wait_health():
    for _ in range(75):
        c=inspect()
        if c['State'].get('Health',{}).get('Status')=='healthy':return
        time.sleep(2)
    raise RuntimeError('Ollama health timeout')
def stop_controller():
    # Scheduler owns lifecycle. No force-killing Python or active encoders.
    task_set(controller,False)
    ps(f"Stop-ScheduledTask -TaskPath '\\' -TaskName '{controller}'")
    for _ in range(30):
        if task(controller)['state']!='Running':
            # Verify actual controller instance lock is free, not just task status.
            from runtime_host import InstanceLock
            try:
                with closing(InstanceLock(state/'boot.lock')):return
            except OSError:pass
        time.sleep(1)
    raise RuntimeError('Controller shutdown not verified')
def start_controller():
    task_set(controller,True);ps(f"Start-ScheduledTask -TaskPath '\\' -TaskName '{controller}'")
    for _ in range(60):
        try:
            q=pipe('native-storage-status');require(q['fenced'] is True and q['mode']=='maintenance' and all(x=={'closed':True,'active':0} for x in q['gates'].values()) and q['gateway']=={'admitting':False,'active':0,'drained':True},'Fence readback mismatch');return q
        except Exception:time.sleep(2)
    raise RuntimeError('Patched controller readiness not verified')
def related_processes():
    q=json.loads(ps(r"$p=@(Get-CimInstance Win32_Process | Where-Object { (($_.Name -match '^(ffmpeg|ffprobe|HEVC-BackgroundSupervisor)\.exe$') -or ($_.Name -match '^(pwsh|powershell|wscript|cscript)\.exe$' -and $_.CommandLine -match 'Invoke-Media-HEVC-(Unattended|Coordinator)|Media-HEVC-Validation-Worker|OneWay-HEVC-Watcher')) -and $_.ProcessId -ne $PID } | Select-Object ProcessId,ParentProcessId,Name,CreationDate,ExecutablePath); ConvertTo-Json -InputObject $p -Compress"));return q

def check_processes():
    q=related_processes();require(not q,'HEVC-related process remains active: '+json.dumps(q,default=str))
def all_drained():
    require(all(rows(state/(n+'.db'),'SELECT closed FROM gate WHERE id=1')==[(1,)] and not rows(state/(n+'.db'),'SELECT 1 FROM tickets LIMIT 1') for n in producers),'Producer gates not drained');drained();coord()
def rollback_known():
    phase=tx['phase']
    if phase not in ('ControllerStopped','SourceMutationIntent','DockerRecreated','NativeStorageVerified'):return
    # Do not restore across an ambiguous daemon operation or a controller that may have started.
    if task(controller)['state']=='Running':raise RuntimeError('Controller running: rollback requires reconciliation')
    all_drained()
    for e in all_entries:
        require(sha(P(e['path'])) in (e['original'],e['candidate']),'Unexpected source drift during rollback')
        require(sha(backup/e['name'])==e['original'],'Rollback backup drift')
    recreate_needed=phase in ('DockerRecreated','NativeStorageVerified')
    save('RollbackIntent')
    for e in entries:
        if sha(P(e['path']))!=e['original']:atomic(P(e['path']),(backup/e['name']).read_bytes())
        require(sha(P(e['path']))==e['original'],'Restore hash mismatch')
    # Retain the patched runtime to enforce the owned drain after restart.
    for e in overlay:
        if sha(P(e['path']))!=e['candidate']:atomic(P(e['path']),source(e).read_bytes())
        require(sha(P(e['path']))==e['candidate'],'Fence runtime restore mismatch')
    if recreate_needed:
        save('RollbackDockerIntent');recreate()
    wait_health();verify_projection('original');require(model_inventory()==tx['source_models'],'Rollback model store mismatch')
    save('RollbackControllerIntent');report['controller_fence']=start_controller();all_drained()
    if tx['prior_tasks'][watchdog]['enabled']:task_set(watchdog,True)
    save('RolledBackDrainRetained');report['rollback']='Verified original storage and protected sources, fenced controller running'

def main():
    global tx,backup
    require(os.name=='nt' and ctypes.windll.shell32.IsUserAnAdmin(),'Elevated Windows PowerShell required');require(not journal.exists() and not any(p.exists() for p in markers),'Existing maintenance ownership: no adoption or overwrite');pins();sys.path.insert(0,str(root));coord();drained();q=pipe('status');require(q['mode']=='maintenance' and q['target'] is None and q['ready'] and not q['fault'],'Controller not ready');step(1,'Exact protected sources and authenticated Maintenance verified')
    with wud_lock():
        try:
            coord();drained();pins();before=identities();old=verify_projection('original');require(docker('image','inspect','ollama/ollama:latest','--format','{{.Id}}')==old['Image'],'Image tag drift');v=json.loads(docker('volume','inspect','ollama-native-models-v1'))[0];require(v['Driver']=='local' and v['Scope']=='local' and not v.get('Options') and v['Mountpoint']=='/var/lib/docker/volumes/ollama-native-models-v1/_data','Native volume identity mismatch');require(not docker('ps','-a','--filter','volume=ollama-native-models-v1','--format','{{.Names}}'),'Native volume already attached');step(2,'WUD lock, immutable image and unused native volume verified')
            original_models=model_inventory();report['source_model_files']=len(original_models);step(3,'Source model manifests and blob digests verified')
            from boundaries import Boundary
            bs={n:Boundary(state/(n+'.db')) for n in producers};snap={n:bs[n].snapshot() for n in producers};task_snap={n:task(n) for n in [controller,watchdog,*tasks]};require(task_snap[controller]['enabled'] and task_snap[controller]['state']=='Running','Controller task not running');require(all(task_snap[n]['state'] in ('Ready','Disabled') for n in [watchdog,*tasks]),'Producer or watchdog task active');check_processes()
            ident=str(uuid.uuid4());backup=state/('native-storage-backup-'+ident);backup.mkdir();tx={'schema':1,'owner':'AWAC-native-storage','transaction':ident,'created_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'operator_sid':__import__('win_pipe').API().process_sid(),'pid':os.getpid(),'backup':str(backup),'prior_gates':snap,'prior_tasks':task_snap,'original_container':old['Id'],'source_models':original_models,'entries':all_entries};
            for e in all_entries:(backup/e['name']).write_bytes(P(e['path']).read_bytes());require(sha(backup/e['name'])==e['original'],'Backup hash mismatch')
            save('AcquireIntent');report['production_mutation']=True
            marker_data=json.dumps({'owner':tx['owner'],'transaction':ident,'reason':'Native Ollama storage migration','created_utc':tx['created_utc']}).encode();tx['marker_sha256']=hashlib.sha256(marker_data).hexdigest().upper();save('MarkerIntent')
            for p in markers:create(p,marker_data)
            for n in tasks+[watchdog]:
                if task_snap[n]['enabled']:task_set(n,False)
            for b in bs.values():b.pause()
            for _ in range(150):
                if all(b.paused() for b in bs.values()) and all(task(n)['state'] in ('Ready','Disabled') for n in tasks):break
                time.sleep(2)
            all_drained();check_processes();save('Drained');step(4,'Owned producer drain installed; zero tickets and gateway requests')
            all_drained();stop_controller();all_drained();pins();require(identities()==before,'Unrelated Docker identity drift');save('ControllerStopped');step(5,'Controller safely stopped, persistent fence retained')
            # Recheck Compose delta using native compose parser before touching live files.
            base=P(entries[0]['path']);args=('compose','--project-directory',str(base.parent),'-f');over=base.parent/'compose.stability.yaml'
            a=json.loads(docker(*args,str(base),'-f',str(over),'config','--format','json'));b=json.loads(docker(*args,str(package/'candidate'/'compose.yaml'),'-f',str(over),'config','--format','json'));a.setdefault('volumes',{})['ollama-native-models-v1']=b['volumes']['ollama-native-models-v1'];mount=[m for m in b['services']['ollama']['volumes'] if m['target']=='/root/.ollama/models'];require(len(mount)==1 and mount[0]['type']=='volume' and mount[0]['source']=='ollama-native-models-v1' and mount[0].get('volume',{}).get('nocopy') is True,'Resolved mount mismatch');a['services']['ollama']['volumes'].append(mount[0]);require(a==b,'Unexpected Compose change')
            save('SourceMutationIntent')
            for e in all_entries:
                require(sha(P(e['path']))==e['original'],'Concurrent protected source drift');atomic(P(e['path']),source(e).read_bytes());require(sha(P(e['path']))==e['candidate'],'Write verification failed')
            save('DockerMutationIntent');step(6,'All eight protected files installed and fingerprinted')
            try:recreate()
            except (subprocess.TimeoutExpired,subprocess.CalledProcessError):save('DockerOutcomeUncertain');raise RuntimeError('Docker outcome uncertain: retain sources, backups and drain for reconciliation')
            save('DockerRecreated');wait_health();c=verify_projection('candidate');require(c['Id']!=old['Id'],'Backend not recreated');after=identities();require({k:v for k,v in before.items() if k!='ollama'}=={k:v for k,v in after.items() if k!='ollama'},'Unrelated container identity changed');step(7,'Only Ollama recreated; native mount and strict projection verified')
            require(model_inventory()==original_models,'Native/source model store mismatch');require(len(docker('exec','ollama','ollama','ps').splitlines())==1,'Unexpected model residency');report['native_model_files']=len(original_models);save('NativeStorageVerified');step(8,'Native model content matches original source exactly')
            save('ControllerStartIntent');report['controller_fence']=start_controller();all_drained();save('ControllerReady');step(9,'Patched controller authenticated and all fences confirmed')
            if task_snap[watchdog]['enabled']:task_set(watchdog,True)
            save('AwaitingProductionAcceptance');report['result']='PASS_CUTOVER_PENDING_INFERENCE_AND_CLEANUP';step(10,'Cutover verified; original files and owned drains retained')
        except Exception:
            if tx is not None:
                try:rollback_known()
                except Exception as rb:report['rollback_error']=str(rb)[:500]
            raise


# Imported compatibility helpers only.
