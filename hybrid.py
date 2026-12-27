"""Windows-native runner comparison. No production admission, config edits or WSL restart."""
import ctypes as C, ctypes.wintypes as W, pathlib, os, sys, json, time, datetime as dt, subprocess as sp, shutil, hashlib, urllib.request, zipfile, re, stat, socket, secrets, threading, concurrent.futures, http.client
import migrate as m, preflight as p, benchmark as b
import ntpath
import cpu_policy
from native_acceptance import run_near_limit
from notification_guard import notification_snapshot_pending, notification_proofs
from workload_guard import classify
from interlock import acquire
P=pathlib.Path
ASSET='ollama-windows-amd64.zip'
URL='https://github.com/ollama/ollama/releases/download/v0.40.17/'+ASSET
SHA='3dd80f6e3a9699f2eadf4ac418f00529cee594df9557541806eda1f1f3f5588a'
BASE=P(r'D:\Docker\Maintenance\Ollama-Hybrid-01')
OLD=P(r'D:\Docker\Volumes\ollama\models')
MODELS={'4b':('qwen3.5','4b-q4_K_M',32768),'27b':('Qwen3.8-abliterated','latest',8192)}
R={'result':'BLOCKED','cases':[],'model_files':[],'production_changed':False,'maintenance_released':False,'wsl_config_changed':False,'model_files_deleted':False,'diagnostic_only':True,'residency_policy_deployed':False,'strict_matrix_acceptance':False,'planned_cases':[]}
R['memory_policy']={'minimum_free_dedicated_vram_mib':4096,'fixed_system_ram_cutoff':False}
CASES=[('4b-cpu-f16-mmap',False,'mmap',True,'f16')]
VULKAN_CASES=[('4b-vulkan-acceptance',False,'mmap',True,'f16')]
R['planned_cases']=[c[0] for c in VULKAN_CASES]
T=time.monotonic(); OUT=None; WORK=None; NV=None; CID=None; INITIAL_IDENTITIES=None

def need(ok,msg):
    if not ok:raise RuntimeError(msg)
def log(s):print(f'{s} | {time.monotonic()-T:.1f}s',flush=True)
def dump(path,x):path.write_text(json.dumps(x,indent=2,default=str),encoding='utf-8')
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def no_reparse(path):
    # Reject existing junctions, symlinks and other reparse points, including ancestors.
    for x in [path,*path.parents]:
        try:s=x.lstat()
        except FileNotFoundError:continue
        need(not (getattr(s,'st_file_attributes',0)&0x400),f'Reparse point rejected: {x}')
def safe_relative(name):
    need(isinstance(name,str) and '\\' not in name and ':' not in name and not name.startswith('/'),'Unsafe relative path')
    parts=name.split('/');need(all(x not in ('','.','..') and not x.endswith(('.', ' ')) for x in parts),'Unsafe relative path component')
    need(all(not re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)',x,re.I) for x in parts),'Reserved Windows path component')
    return P(*parts)
def guard(full=False, idle=True, *, verified_launcher_sha256=None):
    if full:p.ownership(verified_launcher_sha256=verified_launcher_sha256);p.runtime()
    from residency_guard import verify
    R['legacy_automation']=verify(m,sha,full=full,verified_launcher_sha256=verified_launcher_sha256)
    p.controller_fence()
    if idle:
        from recovery10 import SupervisorBusy, transient
        for rechecks in range(5):
            snapshot=json.loads(m.ps(r"$x=@(Get-CimInstance Win32_Process | Where-Object {$_.ProcessId -ne $PID} | Select-Object ProcessId,ParentProcessId,Name,CreationDate,ExecutablePath,CommandLine); ConvertTo-Json -InputObject $x -Compress"))
            notifications=notification_proofs(snapshot,m.ps,sha,no_reparse)
            blockers,supervisors=classify(snapshot,notifications)
            if (rechecks == 4 or not blockers
                    or not all(b['reason']=='Supervisor has live children'
                               and notification_snapshot_pending(snapshot,b['ProcessId']) for b in blockers)):
                break
            time.sleep(.5)
        if notifications:
            observed=R.setdefault('verified_hevc_notifications',[])
            for item in notifications:
                if item not in observed:observed.append(item)
        R['last_workload_check']={'utc':dt.datetime.now(dt.timezone.utc).isoformat(),'supervisors':supervisors,
                                  'blockers':blockers,'identity_rechecks':rechecks}
        if transient(blockers):
            p.controller_fence()
            raise SupervisorBusy('Supervisor shell activity: '+json.dumps(blockers))
        need(not blockers,'Active or unattributed HEVC workload: '+json.dumps(blockers))
        # Recheck authoritative drainage after the process snapshot.
        p.controller_fence()
    need(m.inspect()['Id']==CID,'Ollama identity changed')
    need(not (m.state/'native09-acceptance-recovery').exists(),'Pending gateway restoration')
    need(not m.docker('exec',CID,'ollama','ps').splitlines()[1:],'Production model loaded')
    need(not b.runner_pids(),'Unexpected Linux runner exists')
    need(not m.docker('exec','ollama-cpu','ollama','ps').splitlines()[1:],'Existing CPU Ollama model is loaded; competing CPU workload')

def sample():
    # Host sampling only: WSL is not used to load Windows runner weights.
    fields='uuid,memory.free,memory.used,temperature.gpu,pstate,utilization.gpu,utilization.memory,pcie.link.gen.current,pcie.link.width.current,power.draw'
    v=[x.strip() for x in b.cmd(['nvidia-smi','--query-gpu='+fields,'--format=csv,noheader,nounits'],8).split(',')];need(len(v)==10,'Expected one GPU')
    return {'utc':dt.datetime.now(dt.timezone.utc).isoformat(),'gpu_uuid':v[0],'gpu_free_mib':int(v[1]),'gpu_used_mib':int(v[2]),'temperature_c':float(v[3]),'pstate':v[4],'gpu_util_pct':v[5],'memory_util_pct':v[6],'pcie_gen':v[7],'pcie_width':v[8],'power_w':v[9],**b.memory(),**NV.get()}
def wsl_sample():
    raw=m.docker('exec',CID,'sh','-c','cat /proc/meminfo /proc/pressure/memory /proc/vmstat',timeout=12)
    def mem(key):return int(re.search(r'^'+key+r':\s+(\d+)',raw,re.M)[1])//1024
    def counter(key):return int(re.search(r'^'+key+r'\s+(\d+)',raw,re.M)[1])
    return {'wsl_total_mib':mem('MemTotal'),'wsl_available_mib':mem('MemAvailable'),'wsl_swap_mib':mem('SwapTotal')-mem('SwapFree'),'wsl_psi_full_avg10':float(re.search(r'^full avg10=([\d.]+)',raw,re.M)[1]),'wsl_pswpout':counter('pswpout'),'wsl_pgmajfault':counter('pgmajfault')}
def process_gpu_memory(pid):
    try:
        rows=json.loads(m.ps(f"$x=@(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory | Where-Object {{ $_.Name -like 'pid_{pid}_*' }} | Select-Object Name,DedicatedUsage,SharedUsage,TotalCommitted); ConvertTo-Json -InputObject $x -Compress"))
        return {'instances':rows,'dedicated_bytes':sum(int(x['DedicatedUsage']) for x in rows),'shared_bytes':sum(int(x['SharedUsage']) for x in rows),'available':bool(rows)}
    except Exception as e:return {'available':False,'reason':str(e)[:300]}
class SafetyBlock(RuntimeError):pass
def safety(s):
    if s['temperature_c']>=85:raise SafetyBlock('GPU thermal cutoff')
    if s['gpu_free_mib']<4096:raise SafetyBlock('Dedicated VRAM reserve below 4096 MiB')

def memory_inventory():
    # Read-only. Do not collect command lines or terminate applications.
    try:
        rows=json.loads(m.ps(r"$x=@(Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 30 Name,Id,WorkingSet64,PrivateMemorySize64); ConvertTo-Json -InputObject $x -Compress"))
        if isinstance(rows,dict):rows=[rows]
        return rows
    except Exception as e:return {'unavailable':str(e)[:200]}

def save_memory_inventory(tag):
    rows=memory_inventory()
    dump(OUT/(tag+'-memory-inventory.json'),{'windows':b.memory(),'processes':rows})
    if isinstance(rows,list):
        for x in rows[:10]:
            log(f'  {x["Name"]} PID {x["Id"]}: working set {int(x["WorkingSet64"])//1048576} MiB, private commit {int(x["PrivateMemorySize64"])//1048576} MiB')

def require_case_headroom(x):
    safety(x)
    if x['wsl_psi_full_avg10']>=3:raise SafetyBlock('WSL memory pressure cutoff')

def wait_for_headroom(rec, seconds=120):
    start=time.monotonic(); last=-30; rec['preflight_samples']=[]; consecutive=0
    while True:
        x={**sample(),**wsl_sample()};rec['preflight_samples'].append(x)
        try:
            require_case_headroom(x)
            consecutive+=1
            if consecutive>=2:return x
        except SafetyBlock as e:
            consecutive=0;reason=str(e)
            if time.monotonic()-start-last>=30:
                log(f'Waiting for safe headroom: {reason}; Windows available {x["host_available_mib"]} MiB; GPU free {x["gpu_free_mib"]} MiB');last=time.monotonic()-start
            if time.monotonic()-start>=seconds:raise
        time.sleep(2)

def get_asset(archive=None):
    dest=archive if archive is not None else BASE/ASSET
    no_reparse(dest)
    if archive is not None:need(dest.is_file(),'Protected runner archive unavailable')
    if dest.exists():need(dest.is_file() and sha(dest)==SHA,'Cached official release hash mismatch; leave cache untouched')
    else:
        tmp=WORK/ASSET
        log('Downloading official Windows Ollama 0.40.17 (1.51 GB)')
        start=time.monotonic();total=0;last=0
        with urllib.request.urlopen(urllib.request.Request(URL,headers={'User-Agent':'AWAC-Hybrid-Diagnostics/1'}),timeout=60) as response,tmp.open('xb') as out:
            need(response.geturl().startswith('https://'),'Non-HTTPS download redirect')
            while True:
                chunk=response.read(4*1024*1024)
                if not chunk:break
                out.write(chunk);total+=len(chunk);need(total<3*1024**3,'Release download size unexpected');need(time.monotonic()-start<3600,'Download deadline exceeded')
                if total-last>=128*1024**2:log(f'  Downloaded {total//1048576} MiB');last=total
        need(sha(tmp)==SHA,'Official release digest mismatch');os.rename(tmp,dest)
    R['release']={'version':'0.40.17','asset':ASSET,'sha256':SHA,'source':URL,'verified':True}
    target=WORK/'portable';target.mkdir()
    with zipfile.ZipFile(dest) as z:
        seen=set();size=0
        for item in z.infolist():
            rel=safe_relative(item.filename.rstrip('/'));key=str(rel).lower();need(key not in seen,'Duplicate archive path');seen.add(key)
            need(not stat.S_ISLNK(item.external_attr>>16),'Archive symlink rejected');size+=item.file_size;need(size<=8*1024**3,'Unexpected unpacked size')
            destfile=target/rel
            if item.is_dir():destfile.mkdir(parents=True,exist_ok=True);continue
            destfile.parent.mkdir(parents=True,exist_ok=True)
            with z.open(item) as f,destfile.open('xb') as g:shutil.copyfileobj(f,g,1024*1024)
    candidates=list(target.rglob('llama-server.exe'));need(len(candidates)==1,'Expected exactly one bundled llama-server.exe')
    runner=candidates[0];need(runner.is_file(),'Runner missing');R['runner_sha256']=sha(runner);R['runner_path']=str(runner)
    return runner

def store_models():
    inventory=json.loads(m.journal.read_text(encoding='utf-8-sig'))['source_models']
    dest=P(r'D:\AI\Models\Ollama');no_reparse(dest)
    matches=[n for n in inventory if n.startswith('manifests/') and 'qwen3.5' in n.lower() and n.endswith('/4b-q4_K_M')]
    need(len(matches)==1,'4B manifest not unique');name=matches[0]
    def verified(n):
        f=dest/safe_relative(n);no_reparse(f);need(f.is_file(),'Verified candidate cache missing: '+n);need(n in inventory and sha(f)==inventory[n],'Candidate cache digest mismatch: '+n)
        R['model_files'].append({'path':n,'sha256':inventory[n],'bytes':f.stat().st_size});log(f'  4B file verified: {n}');return f
    manifest=json.loads(verified(name).read_text(encoding='utf-8-sig'));layers=manifest['layers'];paths={}
    for layer in [manifest['config']]+layers:
        digest=layer['digest'];need(re.fullmatch(r'sha256:[0-9a-f]{64}',digest),'Invalid layer digest');n='blobs/'+digest.replace(':','-');need(inventory.get(n)==digest[7:],'Unapproved 4B layer');
        if n not in paths:paths[n]=verified(n)
        need(paths[n].stat().st_size==layer['size'],'Layer size mismatch')
    def select(suffix):
        entries=[x for x in layers if x['mediaType'].endswith(suffix)];need(len(entries)==1,'4B layer not unique: '+suffix);return str(paths['blobs/'+entries[0]['digest'].replace(':','-')])
    model={'weights':select('.model'),'projector':select('.projector'),'context':32768,'manifest_digest':inventory[name]};R['models']={'4b':model};return {'4b':model}

class Job:
    """Kill only the owned process tree, with assignment before execution."""
    class BASIC(C.Structure):
        _fields_=[('PerProcessUserTimeLimit',C.c_longlong),('PerJobUserTimeLimit',C.c_longlong),('LimitFlags',W.DWORD),('MinimumWorkingSetSize',C.c_size_t),('MaximumWorkingSetSize',C.c_size_t),('ActiveProcessLimit',W.DWORD),('Affinity',C.c_size_t),('PriorityClass',W.DWORD),('SchedulingClass',W.DWORD)]
    class IO(C.Structure):_fields_=[(x,C.c_ulonglong) for x in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
    def __init__(self):
        class EXT(C.Structure):_fields_=[('BasicLimitInformation',Job.BASIC),('IoInfo',Job.IO),('ProcessMemoryLimit',C.c_size_t),('JobMemoryLimit',C.c_size_t),('PeakProcessMemoryUsed',C.c_size_t),('PeakJobMemoryUsed',C.c_size_t)]
        self.k=C.WinDLL('kernel32',use_last_error=True);self.n=C.WinDLL('ntdll');self.handle=None;self.proc=None
        for name,restype,types in [('CreateJobObjectW',W.HANDLE,[C.c_void_p,W.LPCWSTR]),('SetInformationJobObject',W.BOOL,[W.HANDLE,C.c_int,C.c_void_p,W.DWORD]),('AssignProcessToJobObject',W.BOOL,[W.HANDLE,W.HANDLE]),('CloseHandle',W.BOOL,[W.HANDLE]),('TerminateJobObject',W.BOOL,[W.HANDLE,W.UINT])]:
            f=getattr(self.k,name);f.restype=restype;f.argtypes=types
        self.handle=self.k.CreateJobObjectW(None,None);need(self.handle,'CreateJobObject failed')
        ext=EXT();ext.BasicLimitInformation.LimitFlags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k.SetInformationJobObject(self.handle,9,C.byref(ext),C.sizeof(ext)):
            self.close();raise C.WinError(C.get_last_error())
    def launch(self,args,env,stdout):
        try:
            self.proc=sp.Popen(args,env=env,cwd=str(P(args[0]).parent),stdout=stdout,stderr=sp.STDOUT,creationflags=0x00000004|0x08000000) # CREATE_SUSPENDED | CREATE_NO_WINDOW
            need(self.k.AssignProcessToJobObject(self.handle,int(self.proc._handle)),'Cannot assign suspended runner to owned job')
            resume=self.n.NtResumeProcess;resume.argtypes=[W.HANDLE];resume.restype=C.c_long
            need(resume(int(self.proc._handle))==0,'Cannot resume owned runner')
            return self.proc
        except BaseException:
            if self.proc and self.proc.poll() is None:self.proc.kill();self.proc.wait(timeout=10)
            self.close();raise
    def close(self):
        if self.handle:self.k.CloseHandle(self.handle);self.handle=None
        if self.proc and self.proc.poll() is None:self.proc.wait(timeout=20)

# No inherited OLLAMA/LLAMA settings that could silently change the experiments.
def clean_env(runner):
    env={k:v for k,v in os.environ.items() if not k.upper().startswith(('OLLAMA_','LLAMA_','GGML_','CUDA_','HIP_','ROCR_'))}
    candidates=[x for x in runner.parent.rglob('*.dll') if x.name.lower() in ('ggml-cuda.dll','libggml-cuda.dll')]
    preferred=[x for x in candidates if 'cuda_v13' in x.parent.name.lower()];candidates=preferred or candidates
    need(len(candidates)==1,'Cannot uniquely select official CUDA backend DLL');dll=candidates[0]
    env['GGML_BACKEND_PATH']=str(dll);env['PATH']=os.pathsep.join([str(runner.parent),str(dll.parent),env.get('PATH','')]);env['CUDA_VISIBLE_DEVICES']='0';return env

def cpu_env(runner):
    env={k:v for k,v in os.environ.items() if not k.upper().startswith(('OLLAMA_','LLAMA_','GGML_','CUDA_','HIP_','ROCR_','MTMD_'))}
    dll=runner.parent/'ggml-cpu-alderlake.dll'
    need(dll.is_file(),'Previously observed CPU backend DLL missing')
    env['GGML_BACKEND_PATH']=str(dll);env['PATH']=os.pathsep.join([str(runner.parent),env.get('PATH','')]);env['CUDA_VISIBLE_DEVICES']='-1';env['HIP_VISIBLE_DEVICES']='-1';env['ROCR_VISIBLE_DEVICES']='-1';return env

def windows_gpu_processes():
    return json.loads(m.ps(r"$x=@(Get-CimInstance Win32_Process | Where-Object {$_.Name -match '^(ollama|llama-server|ollama app)\.exe$'} | Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CreationDate); ConvertTo-Json -InputObject $x -Compress"))
def runner_http(port,route,key=None,payload=None,timeout=5):
    c=http.client.HTTPConnection('127.0.0.1',port,timeout=timeout)
    try:
        headers={'Content-Type':'application/json'}
        if key:headers['Authorization']='Bearer '+key
        c.request('POST' if payload is not None else 'GET',route,json.dumps(payload).encode() if payload is not None else None,headers);r=c.getresponse();raw=r.read(2*1024*1024+1);need(len(raw)<=2*1024*1024,'Response size exceeded');return r.status,json.loads(raw)
    finally:c.close()
def port_owner(port,pid):
    rows=json.loads(m.ps(f"$x=@(Get-NetTCPConnection -State Listen -LocalPort {port} -ErrorAction SilentlyContinue | Select-Object LocalAddress,OwningProcess); ConvertTo-Json -InputObject $x -Compress"));return bool(rows) and all(x['LocalAddress']=='127.0.0.1' and x['OwningProcess']==pid for x in rows)
def mapped_weight(pid,weight):
    # Actual file-backed mappings via VirtualQueryEx + GetMappedFileNameW.
    class MBI(C.Structure):
        _fields_=[('BaseAddress',C.c_void_p),('AllocationBase',C.c_void_p),('AllocationProtect',W.DWORD),('PartitionId',W.WORD),('RegionSize',C.c_size_t),('State',W.DWORD),('Protect',W.DWORD),('Type',W.DWORD)]
    k=C.WinDLL('kernel32',use_last_error=True);ps=C.WinDLL('psapi',use_last_error=True)
    k.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD];k.OpenProcess.restype=W.HANDLE;k.CloseHandle.argtypes=[W.HANDLE];k.VirtualQueryEx.argtypes=[W.HANDLE,C.c_void_p,C.POINTER(MBI),C.c_size_t];k.VirtualQueryEx.restype=C.c_size_t
    ps.GetMappedFileNameW.argtypes=[W.HANDLE,C.c_void_p,W.LPWSTR,W.DWORD];ps.GetMappedFileNameW.restype=W.DWORD
    h=k.OpenProcess(0x410,False,pid);need(h,'Mapping inspection OpenProcess failed');count=0;size=0;errors=0
    try:
        addr=0;buf=C.create_unicode_buffer(32768);info=MBI();name=P(weight).name.lower()
        while addr<0x800000000000:
            n=k.VirtualQueryEx(h,addr,C.byref(info),C.sizeof(info))
            if not n:break
            start=info.BaseAddress or 0;end=start+info.RegionSize
            if info.State==0x1000 and info.Type==0x40000:
                length=ps.GetMappedFileNameW(h,start,buf,len(buf))
                if length and buf.value.lower().endswith('\\'+name):count+=1;size+=info.RegionSize
                elif not length:errors+=1
            if end<=addr:break
            addr=end
    finally:k.CloseHandle(h)
    return {'regions':count,'bytes':size,'unresolved_mapped_regions':errors}

def args_for(runner,model,case,port,keyfile):
    name,mtp,mode,warm,kv=case
    a=[str(runner),'--model',model['weights']]
    if model['projector']:a+=['--mmproj',model['projector']]
    a+=['--port',str(port),'--host','127.0.0.1','--api-key-file',str(keyfile),'--no-webui','--offline','-c',str(model['context']),'-np','1','--log-verbosity','4','--no-jinja','--chat-template','chatml','--load-mode',mode,'--cache-type-k',kv,'--cache-type-v',kv,'--flash-attn','on','-b','512','-ub','512','-ngl','999','--cache-ram','2048','--spec-type','draft-mtp' if mtp else 'none']
    if mtp:a+=['--spec-draft-n-max','4','--spec-draft-backend-sampling']
    if not warm:a+=['--no-warmup']
    if name.endswith('ub128'):a[a.index('-ub')+1]='128'
    if name.startswith('4b-vulkan-'):
        a.remove('--no-jinja')
        index=a.index('--chat-template')
        del a[index:index+2]
        return a+['--jinja','--no-context-shift','--device','Vulkan1','--mmproj-device','Vulkan1']
    return cpu_policy.arguments(a)

def trial_env(runner,case):
    env=cpu_env(runner)
    if case[0].startswith('4b-vulkan-'):
        dll=runner.parent/'vulkan'/'ggml-vulkan.dll'
        no_reparse(dll)
        need(dll.is_file(),'Official Vulkan backend missing')
        env['GGML_BACKEND_PATH']=str(dll)
        env['PATH']=os.pathsep.join([str(dll.parent),env['PATH']])
    if case[0].endswith('no-graphs'):env['GGML_CUDA_DISABLE_GRAPHS']='1'
    return env

def trial(runner,model,case,index,total):
    name,mtp,mode,warm,kv=case;rec={'case':name,'status':'FAILED','requests':[],'mtp_requested':mtp,'load_mode_requested':mode,'warmup_requested':warm,'kv_requested':kv,'context':model['context']};R['cases'].append(rec);samples=[];job=None;proc=None;pool=None;keyfile=None;path=OUT/(name+'.log');log(f'[{index}/{total}] {name}')
    try:
        guard();need(not windows_gpu_processes(),'Other Windows Ollama/runner process exists');base=wait_for_headroom(rec);rec['baseline']=base;guard();need(not windows_gpu_processes(),'Other Windows Ollama/runner process appeared')
        with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
        key=secrets.token_hex(32);keyfile=WORK/('key-'+secrets.token_hex(12));keyfile.write_text(key+'\n',encoding='ascii');a=args_for(runner,model,case,port,keyfile);rec['graph_disable_requested']=name.endswith('no-graphs');rec['arguments']=[x if x!=str(keyfile) else '<ephemeral-key-file>' for x in a]
        job=Job();start=time.monotonic();last_guard=start
        with path.open('wb') as f:
            proc=job.launch(a,trial_env(runner,case),f);rec['owner']={'pid':proc.pid,'executable':str(runner),'sha256':R['runner_sha256'],'started_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'job_kill_on_close':True,'native_storage_transaction':p.TX,'run':WORK.name};dump(OUT/(name+'-owner.json'),rec['owner'])
            def tick(phase):
                nonlocal last_guard
                need(proc.poll() is None,'Native runner exited; inspect case log');x=sample();x.update(phase=phase,elapsed=time.monotonic()-start);samples.append(x);safety(x)
                if len(samples)==1 or len(samples)%5==0:log(f'  {phase}: host available {x["host_available_mib"]} MiB; GPU free {x["gpu_free_mib"]} MiB')
                if time.monotonic()-last_guard>=15:
                    guard();x.update(wsl_sample());x['process_gpu_memory']=process_gpu_memory(proc.pid);last_guard=time.monotonic()
                    
                    if x['wsl_psi_full_avg10']>=3 or x['wsl_swap_mib']>base['wsl_swap_mib']+512:raise SafetyBlock('WSL background services memory pressure cutoff')
                return x
            while True:
                tick('loading');need(time.monotonic()-start<240,'Native runner readiness timeout')
                try:status,body=runner_http(port,'/health',key,timeout=2)
                except (OSError,ValueError,http.client.HTTPException):status=0;body={}
                if status==200 and body.get('status')=='ok':break
                time.sleep(.5)
            need(port_owner(port,proc.pid),'Private loopback listener ownership mismatch');rec['ready_seconds']=round(time.monotonic()-start,3)
            # Check authentication on a zero-token completion, not just a possibly public health route.
            status,_=runner_http(port,'/completion',payload={'prompt':'auth check','n_predict':0},timeout=10);need(status in (401,403),'Unauthenticated completion not rejected');rec['unauthenticated_rejected']=True;rec['gpu_memory_at_ready']=process_gpu_memory(proc.pid)
            try:rec['mapping']=mapped_weight(proc.pid,model['weights'])
            except Exception as e:rec['mapping_error']=str(e)
            pool=concurrent.futures.ThreadPoolExecutor(max_workers=1)
            def request(label, operate, timeout):
                guard();need(port_owner(port,proc.pid),'Runner listener ownership changed')
                log('  '+label);t=time.monotonic();future=pool.submit(operate)
                try:
                    while not future.done():
                        tick(label);need(time.monotonic()-t<timeout+5,label+' deadline exceeded');time.sleep(.5)
                    status,result=future.result()
                except Exception as e:
                    rec['requests'].append({'phase':label,'status':'ABORTED','error':str(e)})
                    raise
                rec['requests'].append({'phase':label,'status':status,'wall_seconds':round(time.monotonic()-t,3),
                                        'gpu_memory_after':process_gpu_memory(proc.pid)})
                return status,result
            rec['compatibility_checks']={}
            def checkpoint(checks):
                path=OUT/'compatibility-checks.json'
                staged=path.with_suffix('.tmp')
                dump(staged,checks)
                staged.replace(path)
            run_near_limit(port,key,runner_http,request,rec['compatibility_checks'],checkpoint)
            rec['startup_plus_first_seconds']=round(rec['ready_seconds']+rec['requests'][0]['wall_seconds'],3)
            rec['status']='MEASURED_REVIEW_LOGS'
    except KeyboardInterrupt:
        rec['status']='ABORTED';rec['error']='Operator interrupted';raise
    except SafetyBlock as e:
        rec['status']='BLOCKED_SAFETY';rec['error']=str(e);raise
    except Exception as e:
        rec['error']=type(e).__name__+': '+str(e)[:700];raise
    finally:
        try:
            if job:job.close()
            if pool:pool.shutdown(wait=True,cancel_futures=True)
            if proc:need(proc.poll() is not None,'Owned runner did not exit')
            if keyfile and keyfile.exists():keyfile.unlink()
            need(not windows_gpu_processes(),'Windows Ollama process remains or appeared; no further tests')
        except Exception as e:rec['status']='CLEANUP_REQUIRED';rec['cleanup_error']=str(e);raise
        finally:
            if samples:
                rec['minimum_free_vram_mib']=min(x['gpu_free_mib'] for x in samples);rec['headroom_4096_pass']=rec['minimum_free_vram_mib']>=4096;rec['minimum_host_available_mib']=min(x['host_available_mib'] for x in samples)
                for k in ('pcie_tx_KBps','pcie_rx_KBps'):
                    vals=[x[k] for x in samples if x.get(k) is not None];rec['peak_'+k]=max(vals) if vals else None
            if path.exists():
                text=path.read_text(encoding='utf-8',errors='replace');off=re.findall(r'offloaded\s+(\d+)/(\d+)\s+layers to GPU',text,re.I);rec['all_layers_gpu_verified']=bool(off and all(a==bb for a,bb in off));rec['actual_kv_verified']=all(re.search(r'\btype_'+k+r'\s*=\s*[\'\"]?'+kv+r'\b',text,re.I) for k in ('k','v')) or bool(re.search(r'\bK\s*\('+kv+r'\).*\bV\s*\('+kv+r'\)',text,re.I));rec['mtp_log_observed']=bool(re.search(r"adding speculative implementation ['\"]draft-mtp|creating MTP draft context",text,re.I));rec['warmup_log_observed']=bool(re.search(r'warming up the model with an empty run',text,re.I));rec['mapping_log_lines']=[l for l in text.splitlines() if re.search(r'\bmmap\b|load.mode|memory.map',l,re.I)][:40]
                mapinfo=rec.get('mapping',{});rec['actual_load_mode_logged']=bool(re.search(r'load_mode\s*=\s*'+mode+r'\b',text,re.I));map_ok=rec['actual_load_mode_logged'] and (mapinfo.get('regions',0)>0 if mode=='mmap' else mapinfo.get('regions')==0 and mapinfo.get('unresolved_mapped_regions')==0)
                gpu_samples=[rec.get('gpu_memory_at_ready',{})]+[r.get('gpu_memory_after',{}) for r in rec['requests']]+[x.get('process_gpu_memory',{}) for x in samples]
                rec['intel_vulkan_model_logged']=bool(re.search(r'Vulkan1\s+model buffer size',text,re.I))
                rec['intel_vulkan_kv_logged']=bool(re.search(r'Vulkan1\s+KV buffer size',text,re.I))
                rec['intel_vulkan_projector_logged']=bool(re.search(r'mtmd_subcontext: using Vulkan1 backend',text,re.I))
                rec['peak_worker_shared_bytes']=max((x.get('shared_bytes',0) for x in gpu_samples if x.get('available')),default=0)
                rec['peak_worker_dedicated_bytes']=max((x.get('dedicated_bytes',0) for x in gpu_samples if x.get('available')),default=0)
                placement=(rec['all_layers_gpu_verified'] and rec['intel_vulkan_model_logged']
                    and rec['intel_vulkan_kv_logged'] and rec['intel_vulkan_projector_logged']
                    and rec['peak_worker_shared_bytes']>0 and rec['peak_worker_dedicated_bytes']<=64*1024**2)
                checks=rec.get('compatibility_checks',{})
                if (rec['status'].startswith('MEASURED') and placement and rec['actual_kv_verified']
                        and rec['mtp_log_observed']==mtp and rec['warmup_log_observed']==warm and map_ok
                        and rec.get('headroom_4096_pass',False) and checks
                        and all(x['passed'] for x in checks.values())):
                    rec['status']='MEASURED_VERIFIED'
                # Redact the one-use local key even if the runner unexpectedly logged it.
                if 'key' in locals() and key in text:path.write_text(text.replace(key,'<redacted>'),encoding='utf-8')
            dump(OUT/(name+'-samples.json'),samples);dump(OUT/(name+'-result.json'),rec);dump(OUT/'result.json',R)
    log('  '+rec['status']+(' | '+rec['error'] if 'error' in rec else ''))

def main():
    global OUT,WORK,NV,CID,INITIAL_IDENTITIES
    OUT=P(sys.argv[1])/('Ollama-Vulkan-Acceptance-18-Evidence-'+dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'));OUT.mkdir();need(os.name=='nt' and C.windll.shell32.IsUserAnAdmin(),'Run elevated');sys.path.insert(0,str(m.root));from win_pipe import API
    previous=P(sys.argv[1])/'Ollama-Vulkan-Acceptance-17-Evidence-20261205-215758-961341.zip'
    prior_pin='bf4719291d6f3f02bf8a1bc1c0729b88b70407c86bd4ed1b5daafedc84622794'
    need(sha(previous)==prior_pin,'Previous compatibility evidence drift')
    with zipfile.ZipFile(previous) as archive:
        checks=json.loads(archive.read('compatibility-checks.json'))
        receipt=json.loads(archive.read('result.json'))
    expected={'arithmetic-1','arithmetic-2','json','stream','cancel','image-after-cancel',
              'tool-call','tool-result','recall-2048','recall-8192'}
    need(checks.keys()==expected and all(x['passed'] is True for x in checks.values())
         and receipt['production_preserved'] is True and receipt['interlock']['closed'] is True,
         'Prior compatibility acceptance is incomplete')
    R['prior_compatibility']={'archive':previous.name,'sha256':prior_pin,'checks':checks}
    no_reparse(BASE);BASE.mkdir(parents=True,exist_ok=True);WORK=BASE/('Run-'+dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'));WORK.mkdir();R['workspace']=str(WORK);R['historical_comparison']=json.loads((m.package/'historical-baseline.json').read_text());R['cpu_container_modified']=False;R['npu_tested']=False;R['production_routing_deployed']=False
    fs=json.loads(m.ps("Get-Volume -DriveLetter D | Select-Object FileSystem,DriveType | ConvertTo-Json -Compress"));need(fs['FileSystem']=='NTFS','Candidate drive must be native NTFS');R['candidate_filesystem']=fs
    need((BASE/ASSET).is_file(),'Existing official runner archive is required')
    required=9
    need(shutil.disk_usage(BASE).free>=required*1024**3,f'At least {required} GiB free staging space required');NV=b.Pcie()
    save_memory_inventory('before-staging')
    with acquire(API(),C.get_last_error,C.c_void_p(-1).value,R.setdefault('interlock',{})):
        CID=m.inspect()['Id'];b.CID=CID;INITIAL_IDENTITIES=m.identities();guard(True);need(not windows_gpu_processes(),'Existing Windows Ollama process')
        R['wsl_config_before_sha256']=sha(P.home()/'.wslconfig') if (P.home()/'.wslconfig').exists() else None
        R['cache_reclaim']={'status':'NOT_ATTEMPTED','reason':'Previous WSL namespace did not expose verified cgroup v2 mount'}
        guard(True);need(m.identities()==INITIAL_IDENTITIES,'Container identity drift after reclaim')
        R['initial_sample']=wait_for_headroom(R, seconds=30)
        runner=get_asset()
        log('[1/5] Authenticated maintenance fence, model unload and protected runtime verified')
        env=trial_env(runner,VULKAN_CASES[0])
        R['backend_sha256']=sha(P(env['GGML_BACKEND_PATH']))
        q=sp.run([str(runner),'--list-devices'],env=env,cwd=str(runner.parent),capture_output=True,timeout=30)
        devices=(q.stdout+q.stderr).decode(errors='replace')
        (OUT/'windows-runner-devices.txt').write_text(devices,encoding='utf-8')
        need(q.returncode==0 and re.search(r'(?m)^\s*Vulkan1:\s+Intel\(R\) Graphics',devices),
             'Vulkan1 does not identify the Intel iGPU')
        log('[2/5] Official Windows runner verified; Vulkan1 identified as Intel graphics')
        models=store_models();guard(True);log('[3/5] 4B manifest, configuration and all referenced blobs verified on Windows NTFS')
        trials=[(models['4b'],c) for c in VULKAN_CASES]
        try:
            for i,(model,case) in enumerate(trials,1):
                guard()
                try:
                    wait_for_headroom({},seconds=30)
                except SafetyBlock as e:
                    R['cases'].append({'case':case[0],'status':'NOT_TESTED_HEADROOM','requests':[],'reason':str(e)})
                    log(f'[{i}/{len(trials)}] {case[0]} skipped: {e}')
                    save_memory_inventory(case[0]+'-prelaunch')
                    continue
                try:
                    trial(runner,model,case,i,len(trials))
                except SafetyBlock as e:
                    if 'dedicated VRAM reserve' not in str(e):raise
                    log('  BLOCKED_SAFETY | '+str(e))
                time.sleep(5)
            log('[4/5] Windows-native iGPU compatibility tests finished')
        finally:
            guard(True);need(m.identities()==INITIAL_IDENTITIES,'Container identity drift');need(not windows_gpu_processes(),'Native runner remains');R['final_sample']={**sample(),**wsl_sample()};R['wsl_config_after_sha256']=sha(P.home()/'.wslconfig') if (P.home()/'.wslconfig').exists() else None;need(R['wsl_config_before_sha256']==R['wsl_config_after_sha256'],'WSL config changed externally');R['production_preserved']=True;log('Post-run production and owned runner cleanup verified')
        measured=sum(c['status']=='MEASURED_VERIFIED' for c in R['cases']);R['result']='VULKAN_FALLBACK_MEASURED_VERIFIED' if measured==len(trials) else 'VULKAN_FALLBACK_NOT_VERIFIED';log('[5/5] Original production runtime and maintenance ownership verified')

if __name__=='__main__':
    try:main()
    except BaseException as e:R['error']=type(e).__name__+': '+str(e)[:700];R['result']='BLOCKED_OR_PARTIAL';log(R['error'])
    finally:
        if NV:NV.close()
        if OUT:
            try:save_memory_inventory('final')
            except Exception as e:R['memory_inventory_error']=str(e)[:200]
            R['elapsed_seconds']=round(time.monotonic()-T,2);R['not_tested']=[x for x in R.get('planned_cases',[]) if x not in {c['case'] for c in R['cases'] if c.get('status')!='NOT_TESTED_HEADROOM'}];dump(OUT/'result.json',R);archive=OUT.with_suffix('.zip')
            with zipfile.ZipFile(archive,'x',zipfile.ZIP_DEFLATED) as z:
                for f in OUT.iterdir():
                    if f.is_file():z.write(f,f.name)
            print('RESULT: '+R['result']);print('REPORT: '+str(archive));print('SHA256: '+sha(archive))
        sys.exit(0 if R['result']=='VULKAN_FALLBACK_MEASURED_VERIFIED' else 2)
