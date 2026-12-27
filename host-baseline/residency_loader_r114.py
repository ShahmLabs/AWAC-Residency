"""R11.4: request the existing residency guard after AI restoration or boot.
No scheduler policy mutation, no direct model generation, no new admission.
Caller serializes with the existing host lock and WUD interlock.
"""
import subprocess
import time

GUARD = 'Custom - Ollama - 4B Residency Guard'
MODEL = 'qwen3.5:4b-q4_K_M'

class RetryLoader(RuntimeError):
    pass

# Fixed identity, no command interpolation or user-supplied executable.
_START = r"""$ErrorActionPreference='Stop'
$t=@(Get-ScheduledTask -TaskPath '\' -TaskName 'Custom - Ollama - 4B Residency Guard' | Where-Object { $_.TaskName -ceq 'Custom - Ollama - 4B Residency Guard' -and $_.TaskPath -ceq '\' })
if($t.Count -ne 1){throw 'Residency guard identity unavailable'}
if(-not $t[0].Settings.Enabled){Write-Output 'Disabled';exit 0}
if($t[0].State -in @('Running','Queued')){Write-Output 'Already scheduled';exit 0}
if($t[0].State -ne 'Ready'){throw 'Residency guard state unavailable'}
$s=New-Object -ComObject 'Schedule.Service';$s.Connect()
$r=$s.GetFolder('\').GetTask($t[0].TaskName)
if(-not $r.Enabled){Write-Output 'Disabled';exit 0}
if($r.GetInstances(0).Count -gt 0){Write-Output 'Already scheduled';exit 0}
Start-ScheduledTask -InputObject $t[0]
Write-Output 'Requested'
"""

def launch_guard(runner=subprocess.run):
    r=runner(['pwsh.exe','-NoProfile','-NonInteractive','-Command',_START],
             capture_output=True,text=True,check=True,timeout=20)
    value=r.stdout.strip()
    if value not in ('Requested','Already scheduled','Disabled'):
        raise RuntimeError('Residency request outcome unknown')
    return value

class Loader:
    def __init__(self,clock=time.monotonic,log=print):
        self.clock,self.log=clock,log
        self.pending=False;self.attempts=0;self.next=0;self.status='Idle';self.reason=None
    def request(self,reason):
        self.reason=reason;self.pending=True;self.attempts=0;self.next=self.clock()
        self.status='Pending: '+reason
    def finish(self,status):
        self.pending=False;self.status=status
        self.log('AWAC residency loader: '+status)
    def retry(self):
        self.attempts+=1
        if self.attempts>=5:self.finish('Deferred to normal residency schedule');return
        self.next=self.clock()+10;self.status='Waiting for readiness or WUD interlock'
    def due(self):return self.pending and self.clock()>=self.next
    def attempt(self,*,enabled,normal,ready,task,inventory,allowed,check,gateway,launch):
        if not self.due():return
        if not enabled() or not normal():self.finish('Suppressed by AI or mode policy');return
        if not ready():raise RetryLoader('Not ready')
        if MODEL not in allowed:self.finish('Configured model not authorized');return
        evidence=task()
        if type(evidence.get('enabled')) is not bool:raise RuntimeError('Invalid task evidence')
        if not evidence['enabled']:self.finish('Residency guard intentionally disabled');return
        if evidence['state'] in ('Running','Queued'):self.finish('Residency guard already scheduled');return
        if evidence['state']!='Ready':raise RetryLoader('Guard not ready')
        check()
        models=inventory()
        if not isinstance(models,list) or not set(models)<=set(allowed):raise RuntimeError('Unexpected model inventory')
        if MODEL in models:self.finish('Model already resident');return
        if not enabled() or not normal() or not ready() or gateway().get('admitting') is not True:
            raise RetryLoader('Admission not verified')
        # Once launch has been attempted, do not blindly retry an ambiguous result.
        self.pending=False
        try: outcome=launch()
        except Exception as exc:
            self.finish('Request outcome unconfirmed: '+type(exc).__name__);return
        self.finish('Residency guard '+outcome.lower()+' after '+self.reason)
