"""Classify a single Windows process snapshot without terminating any process."""
import ntpath,re
SUPERVISOR=r'D:\Docker\Automation\Media-HEVC-Worker\HEVC-BackgroundSupervisor.exe'
SHELL=re.compile(r'^(pwsh|powershell|wscript|cscript)\.exe$',re.I)
WORK=re.compile(r'Invoke-Media-HEVC-(Unattended|Coordinator)|Media-HEVC-Validation-Worker|OneWay-HEVC-Watcher',re.I)

def classify(rows, notifications=()):
    if not isinstance(rows,list) or not rows:raise RuntimeError('Process inventory unavailable')
    pids={int(r['ProcessId']):r for r in rows}
    if len(pids)!=len(rows):raise RuntimeError('Duplicate process identity')
    def clean(r):return {k:r.get(k) for k in ('ProcessId','ParentProcessId','Name','CreationDate','ExecutablePath')}
    notified={(row['pid'],row['created']):row for row in notifications}
    blockers=[];supervisors=[]
    for pid,r in pids.items():
        name=(r.get('Name') or '').lower(); path=r.get('ExecutablePath') or '';cmd=r.get('CommandLine') or ''
        if name=='hevc-backgroundsupervisor.exe':
            if ntpath.normcase(ntpath.normpath(path))!=ntpath.normcase(SUPERVISOR) or not r.get('CreationDate'):
                blockers.append(dict(clean(r),reason='Unverified supervisor identity'));continue
            # Any live child is a blocker, even if its name is not known.
            children=[clean(c) for c in rows if int(c['ParentProcessId'])==pid and int(c['ProcessId'])!=pid]
            evidence=notified.get((pid,r['CreationDate']))
            if evidence:
                supervisors.append(dict(clean(r),classification='Verified HEVC Discord notification task',
                                        scheduler_record_id=evidence['task_scheduler_record_id']))
            elif children: blockers.append(dict(clean(r),reason='Supervisor has live children',children=children))
            else: supervisors.append(dict(clean(r),classification='Resident supervisor without observed children; admission gates checked independently'))
        elif name in ('ffmpeg.exe','ffprobe.exe') or (SHELL.fullmatch(name) and WORK.search(cmd)):
            blockers.append(dict(clean(r),reason='Encoder, probe or HEVC worker'))
    return blockers,supervisors
