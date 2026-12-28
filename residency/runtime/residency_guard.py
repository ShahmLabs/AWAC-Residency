"""Fail closed on legacy residency authorities. No task or service changes."""
import json
import os
from pathlib import Path
EXPECTED={('\\','Custom - Ollama - 4B Residency Guard'),('\\Custom\\Ollama AutoLoad Model\\','NextCloud')}
def evaluate(rows, processes, router_running):
    if router_running: raise RuntimeError('Legacy ollama-router is running; independent large-model priority conflicts with AWAC')
    found=set()
    for r in rows:
        identity=(r['Path'],r['Name'])
        if identity in EXPECTED:
            if identity in found:raise RuntimeError('Duplicate legacy task identity')
            found.add(identity)
        if identity in EXPECTED or r.get('LegacyAction',False):
            if r['Enabled'] is not False or r['State']!='Disabled':raise RuntimeError('Legacy residency task not disabled: '+r['Path']+r['Name'])
    if found!=EXPECTED:raise RuntimeError('Known legacy task identities changed; review required')
    if processes:raise RuntimeError('Legacy loader/guard process active: '+str([p['Id'] for p in processes]))
    return {'disabled_tasks':sorted([p+n for p,n in found]),'legacy_router_running':False,'legacy_processes':0}
def verify(m,sha,full=False,*,verified_launcher_sha256=None):
    # Query actual scheduled-task and process identities, never export command lines.
    code=r'''$rows=@(Get-ScheduledTask | ForEach-Object { $t=$_; $legacy=(@($t.Actions | Where-Object {($_.Execute+' '+$_.Arguments) -match 'OllamaAutoLoad|Protect-Ollama-4B\.ps1'}).Count -gt 0); if($legacy -or $t.TaskName -eq 'Custom - Ollama - 4B Residency Guard' -or ($t.TaskPath -eq '\Custom\Ollama AutoLoad Model\' -and $t.TaskName -eq 'NextCloud')){[pscustomobject]@{Name=[string]$t.TaskName;Path=[string]$t.TaskPath;Enabled=[bool]$t.Settings.Enabled;State=[string]$t.State;LegacyAction=[bool]$legacy}} }); $procs=@(Get-CimInstance Win32_Process -OperationTimeoutSec 10 | Where-Object {$_.ProcessId -ne $PID -and $_.CommandLine -match '(?i)OllamaAutoLoad[\\/](AutoLoad\.ps1|Launch\.vbs)|Protect-Ollama-4B\.ps1' } | ForEach-Object {[pscustomobject]@{Id=[int]$_.ProcessId;Name=[string]$_.Name}}); @{tasks=$rows;processes=$procs} | ConvertTo-Json -Depth 4 -Compress'''
    data=json.loads(m.ps(code));running=m.docker('ps','--format','{{.Names}}').splitlines();result=evaluate(data['tasks'],data['processes'],'ollama-router' in running)
    if full:
        pins=json.loads(Path(__file__).with_name('residency-source-pins.json').read_text());
        for row in pins:
            path=Path(os.path.expandvars(row['path']))
            expected = (verified_launcher_sha256 if verified_launcher_sha256 is not None
                        and path == m.root/'Start-AWACController.ps1' else row['sha256'])
            if not path.is_file() or sha(path).lower()!=expected.lower():raise RuntimeError('Reviewed source fingerprint changed: '+str(path))
        result['reviewed_pins']=len(pins)
    return result
