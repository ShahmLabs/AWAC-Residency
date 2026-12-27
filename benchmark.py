"""Bounded private runner diagnostics under the existing native-storage maintenance fence.
No production admission, model deletion, container recreation or maintenance release.
"""
import argparse, ctypes, datetime as dt, hashlib, http.client, io, json, os, pathlib, re, secrets, subprocess as sp, sys, time, zipfile
import migrate as m
import preflight as p
from interlock import acquire
P=pathlib.Path
D=['docker.exe','--context','desktop-linux']
RUNNER='/usr/lib/ollama/llama-server'
BLOB='/root/.ollama/models/blobs/'
WEIGHTS='sha256-6c2c13cef89238c3604d756b07b3ef5fafebbd61095feb8553ff449c95e4c1c6'
PROJECTOR='sha256-c9a09064683620bea3d3bfed5d4462e1a97a7d2fff7e5045d6862a0a85eeb5b5'
# One-factor comparisons; same 8K context, same weights, same 64-token workload.
CASES=[('baseline-mtp-f16-none',True,'none',True,'f16'),('mtp-off-f16-none',False,'none',True,'f16'),('mtp-off-f16-mmap',False,'mmap',True,'f16'),('mtp-off-f16-mmap-no-warmup',False,'mmap',False,'f16'),('mtp-off-q8-mmap',False,'mmap',True,'q8_0'),('mtp-off-q4-mmap',False,'mmap',True,'q4_0')]
START=time.monotonic(); R={'result':'BLOCKED','cases':[],'production_configuration_changed':False,'diagnostic_runner_only':True,'maintenance_released':False,'model_files_deleted':False}; OUT=None; CID=None; NV=None
class TrialFailure(RuntimeError):pass
class Hold(RuntimeError):pass
def req(v,msg):
    if not v:raise Hold(msg)
def dump(path,obj):path.write_text(json.dumps(obj,indent=2,ensure_ascii=False),encoding='utf-8')
def announce(s):print(f'{s} | {time.monotonic()-START:.1f}s',flush=True)
def cmd(args,timeout=20,body=None):
    q=sp.run(args,input=body,capture_output=True,timeout=timeout)
    if q.returncode:raise TrialFailure(f'{args[0]} exited {q.returncode}: '+q.stderr.decode(errors='replace')[-400:])
    return q.stdout.decode(errors='replace').strip()
def dex(*args,timeout=20):return cmd(D+['exec',CID,*args],timeout)
def memory():
    class Mem(ctypes.Structure):
        _fields_=[('length',ctypes.c_ulong),('load',ctypes.c_ulong)]+[(k,ctypes.c_ulonglong) for k in ('total','avail','page','pageavail','virtual','virtualavail','extended')]
    v=Mem();v.length=ctypes.sizeof(v);req(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(v)),'Windows memory query failed')
    return {'host_total_mib':v.total//1048576,'host_available_mib':v.avail//1048576,'host_commit_available_mib':v.pageavail//1048576}
class Pcie:
    def __init__(self):
        self.dll=None;self.handle=ctypes.c_void_p();self.error=None
        try:
            candidates=[P(os.environ.get('SystemRoot',r'C:\Windows'))/'System32'/'nvml.dll',P(os.environ.get('ProgramFiles',r'C:\Program Files'))/'NVIDIA Corporation'/'NVSMI'/'nvml.dll']
            dll=ctypes.WinDLL(str(next(x for x in candidates if x.exists())))
            req(dll.nvmlInit_v2()==0,'NVML initialization failed')
            f=dll.nvmlDeviceGetHandleByIndex_v2;f.argtypes=[ctypes.c_uint,ctypes.POINTER(ctypes.c_void_p)];f.restype=ctypes.c_int
            req(f(0,ctypes.byref(self.handle))==0,'NVML GPU handle unavailable')
            g=dll.nvmlDeviceGetPcieThroughput;g.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.POINTER(ctypes.c_uint)];g.restype=ctypes.c_int
            self.dll=dll
        except Exception as e:self.error=str(e)
    def get(self):
        if self.dll is None:return {'pcie_throughput_unavailable':self.error}
        out={}
        for k,n in [('tx',0),('rx',1)]:
            v=ctypes.c_uint();code=self.dll.nvmlDeviceGetPcieThroughput(self.handle,n,ctypes.byref(v));out['pcie_'+k+'_KBps']=v.value if code==0 else None;out['pcie_'+k+'_nvml_status']=code
        return out
    def close(self):
        if self.dll:self.dll.nvmlShutdown()
def sample():
    fields='uuid,memory.free,memory.used,temperature.gpu,pstate,utilization.gpu,utilization.memory,pcie.link.gen.current,pcie.link.width.current,power.draw'
    text=cmd(['nvidia-smi','--query-gpu='+fields,'--format=csv,noheader,nounits'],8)
    req(len(text.splitlines())==1,'Expected exactly one GPU');v=[x.strip() for x in text.split(',')];req(len(v)==10,'GPU output format changed')
    linux=dex('sh','-c','cat /proc/meminfo /proc/pressure/memory /proc/vmstat; for f in memory.max memory.current memory.events; do echo ===$f; cat /sys/fs/cgroup/$f 2>/dev/null || true; done',timeout=8)
    def mem(k):return int(re.search(r'^'+k+r':\s+(\d+)',linux,re.M)[1])//1024
    def count(k):return int(re.search(r'^'+k+r'\s+(\d+)',linux,re.M)[1])
    q={'utc':dt.datetime.now(dt.timezone.utc).isoformat(),'gpu_uuid':v[0],'gpu_free_mib':int(v[1]),'gpu_used_mib':int(v[2]),'temperature_c':float(v[3]),'pstate':v[4],'gpu_util_pct':v[5],'memory_util_pct':v[6],'pcie_gen':v[7],'pcie_width':v[8],'power_w':v[9],'wsl_total_mib':mem('MemTotal'),'wsl_available_mib':mem('MemAvailable'),'swap_used_mib':mem('SwapTotal')-mem('SwapFree'),'psi_full_avg10':float(re.search(r'^full avg10=([\d.]+)',linux,re.M)[1]),'pswpin':count('pswpin'),'pswpout':count('pswpout'),'pgmajfault':count('pgmajfault'),'cgroup_snapshot':linux[linux.index('===memory.max'):],**memory(),**NV.get()}
    return q
def safe(s,base,initial=False):
    if s['gpu_free_mib']<(19000 if initial else 1024):raise TrialFailure('GPU headroom cutoff')
    if s['temperature_c']>=85:raise TrialFailure('GPU temperature cutoff')
    if s['host_available_mib']<(6144 if initial else 4096) or s['host_commit_available_mib']<4096:raise TrialFailure('Windows memory cutoff')
    if s['wsl_available_mib']<(4096 if initial else 1536) or s['psi_full_avg10']>=3 or s['swap_used_mib']>base['swap_used_mib']+512:raise TrialFailure('WSL pressure cutoff')
def guard(full=False):
    req(m.inspect()['Id']==CID,'Ollama container replaced')
    p.controller();req(not dex('ollama','ps').splitlines()[1:],'Production Ollama model loaded unexpectedly')
    if full:p.ownership();p.runtime()
    # Private production backend remains inaccessible through general admission.
    req(not (m.state/'native09-acceptance-recovery').exists(),'Unfinished gateway transaction')
def runner_pids():
    return dex('sh','-c',"for p in /proc/[0-9]*/exe; do x=$(readlink \"$p\" 2>/dev/null) || continue; case \"$x\" in */llama-server) echo \"$p\";; esac; done").splitlines()
# Explicitly identify our own runner by exact executable and unique per-case token.
OWNED='''token=$1; action=$2
for p in /proc/[0-9]*; do
  [ "$(readlink "$p/exe" 2>/dev/null)" = /usr/lib/ollama/llama-server ] || continue
  tr '\\000' '\\n' < "$p/environ" 2>/dev/null | grep -Fxq "AWAC_PERF_RUN=$token" || continue
  if [ "$action" = list ]; then echo "${p##*/}"; else kill -"$action" "${p##*/}" 2>/dev/null || true; fi
done
'''
def owned(token,action='list'):return dex('sh','-c',OWNED,'sh',token,action).splitlines()
def weight_maps(token):
    ids=owned(token)
    if not ids:return 0,0
    req(len(ids)==1,'Private runner identity ambiguous')
    try:maps=dex('sh','-c','cat /proc/"$1"/maps','sh',ids[0])
    except TrialFailure:return 0,0
    matching=[line for line in maps.splitlines() if WEIGHTS in line]
    return len(matching),sum(int(x.split()[0].split('-')[1],16)-int(x.split()[0].split('-')[0],16) for x in matching)
def stop_owned(token,proc):
    # Terminate only our uniquely tagged private runner, never production or unrelated GPU work.
    owned(token,'TERM');end=time.monotonic()+15
    while owned(token) and time.monotonic()<end:time.sleep(1)
    if owned(token):owned(token,'KILL')
    end=time.monotonic()+10
    while owned(token) and time.monotonic()<end:time.sleep(1)
    req(not owned(token),'Private runner cleanup failed; wait for bounded Linux timeout')
    if proc is not None:
        try:proc.wait(timeout=12)
        except sp.TimeoutExpired:proc.kill();proc.wait(timeout=5)
    req(not runner_pids(),'Unexpected llama-server process after trial')
class Sock:
    def __init__(self,data):self.data=data
    def makefile(self,*args,**kwargs):return io.BytesIO(self.data)
def decode_http(data):
    h=http.client.HTTPResponse(Sock(data));h.begin();return h.status,json.loads(h.read())
HTTP=r'''set -eu
port=$1; method=$2; route=$3
body=$(cat)
exec 3<>/dev/tcp/127.0.0.1/"$port"
printf '%s %s HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %s\r\n\r\n%s' "$method" "$route" "${#body}" "$body" >&3
cat <&3
'''
def request(port,method,path,body=None,timeout=5):
    raw=json.dumps(body,ensure_ascii=True,separators=(',',':')).encode() if body is not None else b''
    q=sp.run(D+['exec','-i',CID,'timeout',str(timeout+1),'/bin/bash','-c',HTTP,'bash',str(port),method,path],input=raw,capture_output=True,timeout=timeout+3)
    if q.returncode:raise TrialFailure('Private HTTP transport not ready')
    return decode_http(q.stdout)
def measure_request(port,payload,tag,base,samples,token,proc):
    raw=json.dumps(payload,ensure_ascii=True,separators=(',',':')).encode(); f=OUT/(tag+'.http'); e=OUT/(tag+'.stderr'); started=time.monotonic();last_gate=started
    with f.open('wb') as out,e.open('wb') as err:
        q=sp.Popen(D+['exec','-i',CID,'timeout','190','/bin/bash','-c',HTTP,'bash',str(port),'POST','/completion'],stdin=sp.PIPE,stdout=out,stderr=err)
        try:
            q.stdin.write(raw);q.stdin.close()
            while q.poll() is None:
                s=sample();s.update(phase=tag,elapsed=round(time.monotonic()-started,3));samples.append(s);safe(s,base)
                if proc.poll() is not None:raise TrialFailure('Runner exited during request')
                if time.monotonic()-last_gate>=12:guard();last_gate=time.monotonic()
                if time.monotonic()-started>180:raise TrialFailure('Completion deadline exceeded')
                time.sleep(.7)
            if q.returncode:raise TrialFailure('Completion transport failed')
        finally:
            if q.poll() is None:q.kill();q.wait(timeout=5)
    status,result=decode_http(f.read_bytes())
    if status!=200 or result.get('error'):raise TrialFailure('Runner completion HTTP failure: '+str(result.get('error',status))[:300])
    t=result.get('timings',{})
    if not isinstance(t,dict) or t.get('predicted_n',0)<=0:raise TrialFailure('Runner timing evidence missing')
    return {'phase':tag,'wall_seconds':round(time.monotonic()-started,3),'timings':t,'tokens_predicted':result.get('tokens_predicted'),'tokens_evaluated':result.get('tokens_evaluated'),'content':str(result.get('content',''))[:4096],'http_status':status}
def arguments(case,port):
    name,mtp,mode,warm,kv=case
    a=[RUNNER,'--model',BLOB+WEIGHTS,'--mmproj',BLOB+PROJECTOR,'--port',str(port),'--host','127.0.0.1','--no-webui','--offline','-c','8192','-np','1','--log-verbosity','4','--no-jinja','--chat-template','chatml','--load-mode',mode,'--cache-type-k',kv,'--cache-type-v',kv,'--flash-attn','on','-b','512','-ub','512','-ngl','999','--cache-ram','2048','--spec-type','draft-mtp' if mtp else 'none']
    if mtp:a+=['--spec-draft-n-max','4','--spec-draft-backend-sampling']
    if not warm:a+=['--no-warmup']
    return a

def trial(case,idx,total):
    name,mtp,mode,warm,kv=case;rec={'case':name,'mtp_requested':mtp,'load_mode_requested':mode,'warmup_requested':warm,'kv_requested':kv,'status':'FAILED','requests':[]};R['cases'].append(rec);samples=[];proc=None;token=secrets.token_hex(20);logfile=OUT/(name+'.log');tag=name;port=38000+secrets.randbelow(10000);launched=False;dmon=None;dmon_file=None
    announce(f'[{idx}/{total}] {name}')
    try:
        guard();req(not runner_pids(),'Existing llama-server process');base=sample();rec['baseline']=base;safe(base,base,True)
        # Check port before launch, never attach to an existing service.
        q=sp.run(D+['exec',CID,'env','LC_ALL=C','timeout','2','/bin/bash','-c','exec 3<>/dev/tcp/127.0.0.1/"$1"','bash',str(port)],capture_output=True,timeout=6)
        req(q.returncode==1 and b'Connection refused' in q.stderr,'Loopback port is occupied or cannot be proven free')
        a=arguments(case,port);rec['arguments']=a;started=time.monotonic();last_gate=started
        with logfile.open('wb') as f:
            dmon_file=(OUT/(name+'-pcie-dmon.txt')).open('wb')
            try:dmon=sp.Popen(['nvidia-smi','dmon','-s','t','-d','1'],stdout=dmon_file,stderr=sp.STDOUT)
            except OSError as e:rec['dmon_error']=str(e)
            # Linux timeout limits lifetime even if this Windows process is killed.
            proc=sp.Popen(D+['exec','-e','AWAC_PERF_RUN='+token,CID,'timeout','-k','10','720',*a],stdout=f,stderr=sp.STDOUT);launched=True
            while True:
                if proc.poll() is not None:raise TrialFailure('Runner exited before readiness; inspect case log')
                s=sample();s.update(phase='loading',elapsed=round(time.monotonic()-started,3));samples.append(s);safe(s,base)
                s['weight_mapping_count'],s['weight_mapped_bytes']=weight_maps(token)
                if time.monotonic()-last_gate>=12:guard();last_gate=time.monotonic()
                try:status,h=request(port,'GET','/health',timeout=2)
                except (TrialFailure,sp.TimeoutExpired,ValueError,OSError,http.client.HTTPException):status=0;h={}
                if status==200 and h.get('status')=='ok':break
                if time.monotonic()-started>180:raise TrialFailure('Runner readiness deadline exceeded')
                time.sleep(.7)
            ids=owned(token);req(len(ids)==1,'Private runner identity not proven');rec['ready_seconds']=round(time.monotonic()-started,3)
            rec['weight_mapping_count'],rec['weight_mapped_bytes']=weight_maps(token);rec['peak_sampled_weight_mapped_bytes']=max([rec['weight_mapped_bytes']]+[x.get('weight_mapped_bytes',0) for x in samples]);rec['weight_mapping_verified']=(bool(rec['peak_sampled_weight_mapped_bytes'])==(mode=='mmap'))
            prompt='List the integers from 1 through 100 in ascending order, separated by spaces. Answer: '
            fresh='Write the lowercase letters of the English alphabet repeatedly in alphabetical order, separated by spaces. Answer: '
            payload={'prompt':prompt,'n_predict':64,'temperature':0,'seed':42,'stream':False,'cache_prompt':True,'ignore_eos':True}
            for suffix,body in [('cold-first',payload),('warm-repeat',payload),('warm-fresh',dict(payload,prompt=fresh,cache_prompt=False))]:
                guard();announce('  '+suffix);rec['requests'].append(measure_request(port,body,tag+'-'+suffix,base,samples,token,proc))
            rec['status']='MEASURED'
    except (TrialFailure,sp.TimeoutExpired,ValueError,OSError,http.client.HTTPException) as e:rec['reason']=str(e)[:500]
    except BaseException as e:rec['status']='ABORTED';rec['reason']=str(e)[:500];raise
    finally:
        try:
            if dmon is not None and dmon.poll() is None:dmon.terminate();dmon.wait(timeout=5)
            if dmon_file is not None:dmon_file.close()
        except Exception as e:rec['dmon_cleanup_error']=str(e)
        try:
            if launched:stop_owned(token,proc)
        except Exception as e:rec['status']='CLEANUP_REQUIRED';rec['cleanup_error']=str(e);raise
        finally:
            if samples:
                rec['minimum_free_vram_mib']=min(x['gpu_free_mib'] for x in samples);rec['minimum_host_available_mib']=min(x['host_available_mib'] for x in samples);rec['minimum_wsl_available_mib']=min(x['wsl_available_mib'] for x in samples);rec['maximum_swap_mib']=max(x['swap_used_mib'] for x in samples);rec['maximum_psi_full_avg10']=max(x['psi_full_avg10'] for x in samples);rec['headroom_4096_pass']=rec['minimum_free_vram_mib']>=4096
                for field in ('pcie_tx_KBps','pcie_rx_KBps'):
                    vals=[x[field] for x in samples if x.get(field) is not None];rec['peak_'+field]=max(vals) if vals else None
            if logfile.exists():
                text=logfile.read_text(encoding='utf-8',errors='replace');off=re.findall(r'offloaded\s+(\d+)/(\d+)\s+layers to GPU',text,re.I);rec['all_layers_gpu_verified']=bool(off and all(a==b for a,b in off));rec['actual_kv_verified']=all(re.search(r'\btype_'+k+r'\s*=\s*[\'\"]?'+kv+r'\b',text,re.I) for k in ('k','v')) or bool(re.search(r'\bK\s*\('+kv+r'\).*\bV\s*\('+kv+r'\)',text,re.I));rec['mtp_log_observed']=bool(re.search(r"adding speculative implementation ['\"]draft-mtp|creating MTP draft context",text,re.I));rec['warmup_log_observed']=bool(re.search(r'warming up the model with an empty run',text,re.I));rec['mmap_log_lines']=[l for l in text.splitlines() if re.search(r'\bmmap\b|load.mode|memory.map',l,re.I)][:40]
                rec['mode_evidence_complete']=rec.get('weight_mapping_verified',False) and rec['all_layers_gpu_verified'] and rec['actual_kv_verified'] and rec['mtp_log_observed']==mtp and rec['warmup_log_observed']==warm
                if rec['status']=='MEASURED':rec['status']='MEASURED_VERIFIED' if rec['mode_evidence_complete'] else 'MEASURED_REVIEW_LOGS'
            dump(OUT/(name+'-samples.json'),samples);dump(OUT/(name+'-result.json'),rec);dump(OUT/'result.json',R)
    announce('  '+rec['status']+(' | '+rec.get('reason','') if rec.get('reason') else ''))

def config_read(path):
    raw=path.read_bytes();text=raw.decode('utf-8-sig');section='';hits=[]
    for line in text.splitlines():
        mo=re.match(r'^\s*\[([^]]+)\]\s*$',line)
        if mo:section=mo[1].lower()
        if section=='wsl2' and re.match(r'^\s*memory\s*=',line,re.I):
            mo=re.match(r'^\s*memory\s*=\s*(\d+)\s*GB\s*(?:[#;].*)?$',line,re.I)
            req(mo is not None,'Unsupported WSL memory syntax');hits.append(int(mo[1]))
    req(len(hits)==1 and hits[0] in (12,16,20),'Expected one supported [wsl2] memory value (12/16/20GB)');return raw,text,hits[0]
def config_change(raw,text,target):
    lines=text.splitlines(keepends=True);section='';count=0
    for i,line in enumerate(lines):
        mo=re.match(r'^\s*\[([^]]+)\]\s*$',line.strip())
        if mo:section=mo[1].lower()
        if section=='wsl2':
            new,n=re.subn(r'^(\s*memory\s*=\s*)\d+(\s*GB\b)',lambda x:x[1]+str(target)+x[2],line,flags=re.I);lines[i]=new;count+=n
    req(count==1,'Ambiguous config replacement');return (b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b'')+''.join(lines).encode()
def stage_next(path,raw,text,cap,base):
    if cap==20:return
    target=16 if cap==12 else 20
    req(base['host_total_mib']-target*1024>=10240,'Insufficient nominal Windows reservation for next cap')
    req(base['host_available_mib']>=6144,'Windows headroom not recovered; do not increase cap yet')
    req(path.read_bytes()==raw,'WSL configuration changed during tests')
    backup=path.with_name('.wslconfig.awac-performance-backup-'+dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'));m.create(backup,raw)
    new=config_change(raw,text,target);m.atomic(path,new);req(path.read_bytes()==new,'WSL memory configuration readback mismatch')
    R['wsl_config_change']={'from_gib':cap,'to_gib':target,'backup':str(backup),'original_sha256':hashlib.sha256(raw).hexdigest().upper(),'new_sha256':hashlib.sha256(new).hexdigest().upper(),'restart_required':True,'restart_performed':False};R['result']='PHASE_COMPLETE_RESTART_REQUIRED';announce(f'Staged {target}GB WSL cap; restart WSL/Docker normally and rerun this package')
def initial_pressure_stage(cfg,raw,text,cap,base,no_stage):
    # Only the WSL pressure condition may trigger staging. All other safety gates stay intact.
    try: safe(base,base,True)
    except TrialFailure as e:
        if str(e)!='WSL pressure cutoff': raise
        R['initial_pressure_blocked']=True
        R['initial_pressure_reason']=str(e)
        if no_stage or cap>=20: raise
        guard(True);req(not runner_pids(),'Private runner remains')
        fresh=sample();R['pre_stage_sample']=fresh
        # Validate non-WSL safety conditions independently without launching workloads.
        req(fresh['gpu_free_mib']>=19000 and fresh['temperature_c']<85,'GPU not ready for staging')
        req(fresh['host_available_mib']>=6144 and fresh['host_commit_available_mib']>=4096,'Windows headroom insufficient for staging')
        # A config-only change does not allocate memory until restart. Preserve pressure evidence.
        stage_next(cfg,raw,text,cap,fresh)
        R['result']='PHASE_SKIPPED_PRESSURE_RESTART_REQUIRED'
        return True
    return False

def main():
    global OUT,CID,NV
    parser=argparse.ArgumentParser();parser.add_argument('desktop');parser.add_argument('--no-stage-next',action='store_true');args=parser.parse_args()
    OUT=P(args.desktop)/('Ollama-Performance-03-Evidence-'+dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'));OUT.mkdir();req(os.name=='nt' and ctypes.windll.shell32.IsUserAnAdmin(),'Run elevated');sys.path.insert(0,str(m.root))
    from win_pipe import API
    NV=Pcie()
    with acquire(API(),ctypes.get_last_error,ctypes.c_void_p(-1).value,R.setdefault('interlock',{})):
        CID=m.inspect()['Id'];guard(True);req(not runner_pids(),'Existing runner detected');c=m.inspect();R['container_id']=CID;R['image_id']=c['Image'];R['docker_memory_bytes']=c['HostConfig']['Memory'];req(c['HostConfig']['Memory']==0,'Unexpected Docker memory limit; protected configuration not modified')
        inventory=m.model_inventory();req(inventory==json.loads(m.journal.read_text(encoding='utf-8-sig'))['source_models'],'Native model inventory differs');req(inventory.get('blobs/'+WEIGHTS)==WEIGHTS[7:] and inventory.get('blobs/'+PROJECTOR)==PROJECTOR[7:],'Expected 27B files not verified');announce('Native model digests and maintenance fence verified')
        cfg=P.home()/'.wslconfig';raw,text,cap=config_read(cfg);base=sample();R['configured_wsl_gib']=cap;R['initial_sample']=base;req(re.search(r'===memory.max\nmax(?:\n|$)',base['cgroup_snapshot']),'Unexpected effective cgroup memory cap');req((cap-1.5)*1024<=base['wsl_total_mib']<=cap*1024+256,'WSL limit is not active; restart WSL/Docker before testing')
        req(base['host_total_mib']>=30*1024,'Unexpected physical RAM')
        if initial_pressure_stage(cfg,raw,text,cap,base,args.no_stage_next):return
        # Local binary is authoritative. Do not assume upstream flags are supported.
        helptext=dex('sh','-c',RUNNER+' --help 2>&1',timeout=35);(OUT/'runner-help.txt').write_text(helptext,encoding='utf-8');req(all(flag in helptext for flag in ('--load-mode','--spec-type','--no-warmup','--cache-type-k','--cache-type-v','--cache-ram','--offline','--spec-draft-n-max','--spec-draft-backend-sampling')),'Installed runner flags differ; no experiment launched')
        dex('sh','-c','command -v timeout; command -v bash; timeout -k 1 2 true');announce(f'Active WSL memory {base["wsl_total_mib"]} MiB; running {len(CASES)} matched comparisons')
        for i,case in enumerate(CASES,1):
            trial(case,i,len(CASES));time.sleep(4)
        guard(True);req(not runner_pids(),'Private runner remains');R['final_sample']=sample();safe(R['final_sample'],base,True)
        R['result']='PHASE_COMPLETE' if all(x['status']=='MEASURED_VERIFIED' for x in R['cases']) else ('PHASE_COMPLETE_WITH_FAILED_OR_UNVERIFIED_CASES' if any(x['status'].startswith('MEASURED') for x in R['cases']) else 'NO_SUCCESSFUL_MEASUREMENTS')
        # Stage only after a measurement or a demonstrated WSL pressure cutoff, with verified cleanup and recovered safety margins.
        if not args.no_stage_next and cap<20 and any(x['status'].startswith('MEASURED') or 'WSL pressure cutoff' in x.get('reason','') for x in R['cases']):stage_next(cfg,raw,text,cap,R['final_sample'])
        R['strict_matrix_acceptance']=False

# Imported compatibility helpers only.
