"""Native-08: read-only acceptance prerequisites, exact source export. No mode changes or inference."""
import migrate as m
import datetime, hashlib, json, os, pathlib, re, subprocess, sys, time, traceback, urllib.request, urllib.error, zipfile
P=pathlib.Path
TX='64d38175-9a1b-40b3-a842-4340d58fd36b'
BASELINE='068E14736A3102054B443F6A6AD5F57DA93EC283639C7F8F6BE31D57EE9A38C3'
REVIEWED_NETWORK = (
    '31684CB0C71053B74E0373FE42CE12A3FC665BD48DC483DC7E2CAE1BE698D95F',
    '2DA0106FEE0E2E46DD699A396EF33D67DE1BC1927DED38581BA8AEF0A6C8BA02',
)
REVIEWED_PHOTO = (
    '4614DFBD82ACBA36EFFD5726DAC41FF634E0013E84FBC18D1501F039227A0240',
    'EC2598DAFABA04B0C14DF61757953B378560C0539C6780EA83B43E30C0348A2E',
)
start=time.monotonic(); report={'transaction':TX,'result':'INCOMPLETE','checks':[],'production_mutation':False}; artifacts={}
def check(n,name,fn):
    try:
        result=fn(); report['checks'].append({'name':name,'status':'PASS','evidence':result}); status='PASS'
    except Exception as exc:
        report['checks'].append({'name':name,'status':'BLOCKED','error':str(exc)[:500],'type':type(exc).__name__}); status='BLOCKED'
    print(f'[{n}/9] {status} | {name} | {time.monotonic()-start:.1f}s',flush=True)
def reviewed_approval_digests(entries):
    """Verify the current documents reconstruct the exact approved migration inputs."""
    names = ('manifest.json', 'activation-plan.json', 'activation.json')
    by_name = {entry['name']: entry for entry in entries}
    raw = {name: P(by_name[name]['path']).read_bytes() for name in names}
    current = {name: hashlib.sha256(content).hexdigest().upper() for name, content in raw.items()}
    original = {name: by_name[name]['candidate'] for name in names}
    old_network, new_network = (value.encode('ascii') for value in REVIEWED_NETWORK)
    old_photo, new_photo = (value.encode('ascii') for value in REVIEWED_PHOTO)

    manifest = raw['manifest.json']
    m.require(new_network in manifest, 'Docker manifest lacks the reviewed Network Guard fingerprint')
    original_manifest = manifest.replace(new_network, old_network)
    m.require(hashlib.sha256(original_manifest).hexdigest().upper() == original['manifest.json'],
              'Docker manifest differs beyond the reviewed Network Guard change')

    plan = raw['activation-plan.json']
    manifest_pin = current['manifest.json'].encode('ascii')
    m.require(new_photo in plan and manifest_pin in plan, 'Activation plan lacks the reviewed fingerprints')
    original_plan = (plan.replace(new_photo, old_photo).replace(new_network, old_network)
                     .replace(manifest_pin, original['manifest.json'].encode('ascii')))
    m.require(hashlib.sha256(original_plan).hexdigest().upper() == original['activation-plan.json'],
              'Activation plan differs beyond the reviewed worker changes')

    receipt = raw['activation.json']
    plan_pin = current['activation-plan.json'].encode('ascii')
    m.require(plan_pin in receipt, 'Activation receipt lacks the current plan fingerprint')
    original_receipt = receipt.replace(plan_pin, original['activation-plan.json'].encode('ascii'))
    m.require(hashlib.sha256(original_receipt).hexdigest().upper() == original['activation.json'],
              'Activation receipt differs beyond the reviewed plan fingerprint')
    return current


def ownership(*, verified_launcher_sha256=None, reviewed_workers=False, receipt=None):
    t=json.loads((receipt or m.journal).read_text(encoding='utf-8-sig'))
    m.require(t['transaction']==TX and t['owner']=='AWAC-native-storage' and t['phase']=='AwaitingProductionAcceptance','Unexpected transaction or phase')
    m.require(t['entries']==m.all_entries,'Transaction entry mismatch')
    backup=m.state/('native-storage-backup-'+TX)
    m.require(P(t['backup'])==backup,'Unexpected backup path')
    reviewed = reviewed_approval_digests(m.all_entries) if reviewed_workers else {}
    for e in m.all_entries:
        m.require(m.sha(backup/e['name'])==e['original'],'Backup drift: '+e['name'])
        h=BASELINE if e['name']=='wud-strict-baseline.json' else reviewed.get(e['name'], e['candidate'])
        if verified_launcher_sha256 is not None and P(e['path']) == m.root/'Start-AWACController.ps1':
            m.require(re.fullmatch(r'[A-F0-9]{64}', verified_launcher_sha256) is not None,
                      'Expected a verified successor launcher fingerprint')
            h=verified_launcher_sha256
        m.require(m.sha(P(e['path']))==h,'Protected file drift: '+e['name'])
    for p in m.markers:
        m.require(m.sha(p)==t['marker_sha256'],'Owned marker drift: '+p.name)
        j=json.loads(p.read_text(encoding='utf-8-sig'));m.require(j['owner']==t['owner'] and j['transaction']==TX,'Foreign marker')
    result = {'phase':t['phase'],'verified_files':len(m.all_entries),'verified_markers':len(m.markers),
              'source_model_files':len(t['source_models'])}
    if reviewed:
        result['reviewed_approval_sha256'] = reviewed
    return result
def controller_fence(*, storage_fenced=True, closed_gates=None):
    m.coord()
    q=m.pipe('native-storage-status')
    m.require(q['fenced'] is storage_fenced and q['mode']=='maintenance','Unexpected storage fence state')
    m.require(q['gateway']=={'admitting':False,'active':0,'drained':True},'Gateway not drained')
    expected = dict.fromkeys(m.producers, True) if closed_gates is None else closed_gates
    m.require(q['gates']=={name:{'closed':closed,'active':0} for name,closed in expected.items()},'Gate state differs')
    return q

def controller(require_idle=True):
    q=controller_fence()
    if require_idle:m.check_processes()
    return {'authenticated':q,'controller_task':m.task(m.controller),'watchdog_task':m.task(m.watchdog),'producer_tasks':{n:m.task(n) for n in m.tasks}}
def runtime():
    for n,h in {**json.loads((m.package/'dependency-pins.json').read_text()),**json.loads((m.package/'runtime-pins.json').read_text())}.items():m.require(m.sha(m.root/n)==h,'Dependency drift: '+n)
    from wud_strict import verify
    c=m.inspect(); b=m.state/'wud-strict-baseline.json';m.require(m.sha(b)==BASELINE,'Baseline drift');verify(c,json.loads(b.read_text(encoding='utf-8-sig'))['ollama'])
    m.require(c['State']['Health']['Status']=='healthy','Backend unhealthy')
    mounts=[v for v in c['Mounts'] if v['Destination']=='/root/.ollama/models'];m.require(len(mounts)==1 and mounts[0]['Type']=='volume' and mounts[0]['Name']=='ollama-native-models-v1','Wrong model mount')
    env=dict(e.split('=',1) for e in c['Config']['Env']); keys={'OLLAMA_CONTEXT_LENGTH':'32768','LLAMA_ARG_CACHE_RAM':'2048','OLLAMA_KV_CACHE_TYPE':'f16','OLLAMA_NUM_PARALLEL':'1','OLLAMA_FLASH_ATTENTION':'1'}
    m.require(all(env.get(k)==v for k,v in keys.items()),'Model runtime setting drift')
    fs=m.docker('exec','ollama','sh','-c','df -T /root/.ollama/models; grep " /root/.ollama/models " /proc/self/mountinfo');m.require('ext4' in fs,'Native ext4 not proven')
    return {'id':c['Id'],'image':c['Image'],'settings':keys,'filesystem':fs,'models':m.docker('exec','ollama','ollama','list'),'loaded':m.docker('exec','ollama','ollama','ps')}
def references():
    old=P(r'D:\Docker\Volumes\ollama\models'); rows=[]
    for p in old.rglob('*'):
        if p.is_file():rows.append({'relative':str(p.relative_to(old)),'bytes':p.stat().st_size,'modified_ns':p.stat().st_mtime_ns})
    ids=m.docker('ps','-aq','--no-trunc').splitlines(); matches=[]
    if ids:
        for c in json.loads(m.docker('inspect',*ids,timeout=90)):
            for v in c.get('Mounts',[]):
                src=v.get('Source',''); norm=src.replace('\\','/').lower()
                if 'docker/volumes/ollama' in norm or 'ollama-native-models-v1' in norm:matches.append({'container':c['Name'],'type':v['Type'],'source':src,'target':v['Destination'],'rw':v['RW']})
    tasks=json.loads(m.ps("$r=@(Get-ScheduledTask | ForEach-Object { $t=$_; foreach($a in $t.Actions){if(($a.Execute+' '+$a.Arguments) -match 'ollama|awac|benchmark|context.matrix|model.store'){[pscustomobject]@{Name=$t.TaskName;Path=$t.TaskPath;State=[string]$t.State;Execute=$a.Execute;DirectOldStore=($a.Arguments -match 'Docker[\\/]Volumes[\\/]ollama')}}}}); ConvertTo-Json -InputObject $r -Compress -Depth 4"))
    return {'old_file_inventory':rows,'matching_mounts':matches,'matching_tasks':tasks,'cleanup_authorized_by_this_report':False}
def http_checks():
    output=[]
    for base in ('http://127.0.0.1:11434','http://ollama.lab.home.arpa'):
        for route in ('/api/version','/api/tags','/api/ps'):
            try:
                with urllib.request.urlopen(base+route,timeout=8) as r: output.append({'base':base,'route':route,'status':r.status,'body':r.read(8192).decode(errors='replace')})
            except urllib.error.HTTPError as e: output.append({'base':base,'route':route,'status':e.code,'body':e.read(2048).decode(errors='replace')})
            except Exception as e:output.append({'base':base,'route':route,'error':str(e)[:300]})
    return {'observations':output,'inference_tested':False}
def read_speed():
    # Bounded 1 GiB direct read. Never clear caches or change storage configuration.
    m.all_drained()
    t=time.monotonic(); out=m.docker('exec','ollama','sh','-c','dd if=/root/.ollama/models/blobs/sha256-6c2c13cef89238c3604d756b07b3ef5fafebbd61095feb8553ff449c95e4c1c6 of=/dev/null bs=4M count=256 iflag=direct 2>&1',timeout=60)
    elapsed=time.monotonic()-t
    return {'bytes_requested':1073741824,'wall_seconds':round(elapsed,3),'wall_MiB_per_second':round(1024/elapsed,2),'dd_output':out,'not_model_load_time':True}
def source_export():
    paths={P(x) for x in json.loads((m.package/'source-paths.json').read_text())}
    for root in (m.root,m.state,P(r'D:\Docker\Maintenance\AWAC-Docker-20261129-022252-666\runtime')):
        for p in root.iterdir():
            if p.is_file() and p.suffix.lower() in ('.py','.ps1','.js','.cs'):paths.add(p)
    # Source only, no credential/config/state databases, keys, or environment dumps.
    result=[]
    secret=re.compile(r'''(?im)^\s*[\w.]*?(?:password|passwd|api[_-]?key|access[_-]?token|secret|webhook(?:_url)?)[\w.]*\s*(?:=|:)\s*["'][^"'\r\n]{12,}["']''')
    for p in sorted(paths,key=lambda p:str(p).lower()):
        try:
            if not p.is_file():result.append({'path':str(p),'status':'missing'});continue
            if p.stat().st_size>2_000_000:result.append({'path':str(p),'status':'oversize'});continue
            raw=p.read_bytes(); h=hashlib.sha256(raw).hexdigest().upper()
            if secret.search(raw.decode('utf-8-sig',errors='replace')):result.append({'path':str(p),'sha256':h,'status':'withheld_possible_literal_secret'});continue
            name=f'source/{len(result):04d}-{p.name}';artifacts[name]=raw;result.append({'path':str(p),'sha256':h,'entry':name,'status':'exported'})
        except OSError as e:result.append({'path':str(p),'status':'read_error','error':str(e)[:200]})
    return {'index':result,'exported':sum(x['status']=='exported' for x in result),'redaction':'Source-only selection and heuristic literal-secret exclusion; review before sharing.'}
def benchmark_discovery():
    roots=[P.home()/'Downloads',P.home()/'Desktop',m.state,P(r'D:\Docker\Maintenance'),P(r'D:\Scripts\Docker')]; result=[]; visited=0
    pat=re.compile(r'benchmark|context[-_ ]?matrix|lease[-_ ]?v18|training[-_ ]?lease|network[-_ ]?guard',re.I)
    for root in roots:
        if not root.is_dir():continue
        for folder,dirs,files in os.walk(root):
            visited+=1
            if visited>12000:return {'matches':result,'truncated':True,'directories':visited}
            dirs[:]=[d for d in dirs if d.lower() not in ('.git','.venv','node_modules','site-packages','__pycache__','repositories')]
            rel=P(folder).relative_to(root)
            if len(rel.parts)>5:dirs[:]=[];continue
            for name in files:
                p=P(folder)/name
                if p.suffix.lower() not in ('.py','.ps1','.zip','.md'):continue
                if not pat.search(str(rel/name)):continue
                try:result.append({'path':str(p),'bytes':p.stat().st_size})
                except OSError:continue
                if len(result)>=1000:return {'matches':result,'truncated':True,'directories':visited}
                if p.suffix.lower() in ('.py','.ps1') and p.stat().st_size<500000:
                    raw=p.read_bytes();text=raw.decode('utf-8-sig',errors='replace')
                    if re.search(r'(?i)(OLLAMA_KV_CACHE_TYPE|num_ctx|lease_intent|AWAC-Production|network.guard)',text) and not re.search(r'(?im)(password|api[_-]?key|secret|webhook|access[_-]?token)\s*[:=]\s*["\'][^"\'\r\n]{12,}',text):
                        entry=f'benchmark/{len(result):04d}-{p.name}';artifacts[entry]=raw;result[-1]['entry']=entry;result[-1]['sha256']=hashlib.sha256(raw).hexdigest().upper()
    return {'matches':result,'truncated':False,'directories':visited}
def gpu():
    return {'gpu':m.run(['nvidia-smi','--query-gpu=name,pstate,memory.total,memory.used,memory.free,temperature.gpu,power.draw','--format=csv,noheader'],15),'pressure':m.docker('exec','ollama','sh','-c','cat /proc/pressure/memory /proc/pressure/io; cat /proc/meminfo | head -12')}

# Imported compatibility helpers only.
