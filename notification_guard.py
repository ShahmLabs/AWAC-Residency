"""Attribute the pinned notification worker without exempting other HEVC work."""
from datetime import datetime
import json
import ntpath
from pathlib import Path
import shlex


ROOT = r'D:\Docker\Automation\Media-HEVC-Worker'
TASK = r'\Custom - Media - HEVC Discord Notifications'
SUPERVISOR = ROOT + r'\HEVC-BackgroundSupervisor.exe'
CONFIG = ROOT + r'\BackgroundTasks\HEVC-Discord-Notifications.xml'
WRAPPER = ROOT + r'\Invoke-HEVC-Notifications-Logged.ps1'
BRIDGE = ROOT + r'\Invoke-HEVC-ServiceAPI-Notifications.ps1'
POWERSHELL = r'C:\Program Files\PowerShell\7\pwsh.exe'
PINS = {
    SUPERVISOR: '8ABB287C7D2D66EE0835A64866801E142847EB3F27FEEAA8EFF3447FC95C82B6',
    CONFIG: 'C2310DAB25A39BDCC34C9ACCD934769760174DC654C6EEBCF521D0F652BCA3CB',
    WRAPPER: '7E58CB4A3E70BD9D5AD9571ACF7E48DAB0886BBFDFCC783E9FB055666C25FEAA',
    BRIDGE: '00EA71DFE4A79951903E70B9F7D204B99BCF7A236233331689AF35FC98C2297D',
}


def _path(value):
    return ntpath.normcase(value or '')


def _argv(row):
    try:
        return [part.strip('"').casefold() for part in shlex.split(row.get('CommandLine') or '', posix=False)]
    except ValueError:
        return []


def _created(row):
    return datetime.fromisoformat(row['CreationDate'])


def _supervisor(row):
    return _path(row.get('ExecutablePath')) == _path(SUPERVISOR) and _argv(row) == [
        SUPERVISOR.casefold(), '--config', CONFIG.casefold()]


def _shell(row, script, suffix):
    if _path(row.get('ExecutablePath')) != _path(POWERSHELL):
        return False
    args = _argv(row)
    if '-file' not in args or args[0] != POWERSHELL.casefold():
        return False
    index = args.index('-file')
    switches = [value for value in args[1:index] if value != '-nologo']
    return (switches[-2:] == ['-executionpolicy', 'bypass']
            and sorted(switches[:-2]) == ['-noninteractive', '-noprofile']
            and args[index+1:] == [script.casefold(), *suffix])


def notification_snapshot_pending(rows, pid):
    """Allow a fresh snapshot while notifier process or scheduler data is arriving."""
    def shell_pending(row, script, suffix):
        path = row.get('ExecutablePath')
        return ((row.get('Name') or '').casefold() == 'pwsh.exe'
                and _path(path) in ('', _path(POWERSHELL))
                and (not row.get('CommandLine') or _shell(dict(row, ExecutablePath=path or POWERSHELL),
                                                         script, suffix)))

    root = next((row for row in rows if row['ProcessId'] == pid), None)
    if root is None or not (_supervisor(root) or (
            _path(root.get('ExecutablePath')) == _path(SUPERVISOR) and not root.get('CommandLine'))):
        return False
    wrappers = [row for row in rows if row['ParentProcessId'] == pid and row['ProcessId'] != pid]
    if len(wrappers) != 1 or not shell_pending(wrappers[0], WRAPPER, []):
        return False
    children = [row for row in rows if row['ParentProcessId'] == wrappers[0]['ProcessId']
                and row['ProcessId'] != wrappers[0]['ProcessId']]
    return (len(children) <= 1 and all(shell_pending(child, BRIDGE, ['-mode', 'run'])
            and not any(row['ParentProcessId'] == child['ProcessId'] for row in rows)
            for child in children))


def notification_proofs(rows, ps, sha, no_reparse):
    roots = [row for row in rows if _supervisor(row)]
    if not roots:
        return []
    try:
        for name, expected in PINS.items():
            path = Path(name)
            no_reparse(path)
            if sha(path).upper() != expected:
                return []
    except (OSError, RuntimeError):
        return []
    events = ps(r"""$ErrorActionPreference='Stop'
$events=@(Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-TaskScheduler/Operational';Id=129;StartTime=(Get-Date).AddMinutes(-3)} -ErrorAction SilentlyContinue | ForEach-Object {
  $data=@{}; foreach($field in ([xml]$_.ToXml()).Event.EventData.Data){$data[$field.Name]=$field.'#text'}
  if($data['TaskName'] -ceq '\Custom - Media - HEVC Discord Notifications') {
    [pscustomobject]@{Task=$data['TaskName'];Path=$data['Path'];Pid=[int]$data['ProcessID'];Time=$_.TimeCreated.ToUniversalTime().ToString('o');EventId=$_.RecordId}
  }
})
ConvertTo-Json -InputObject $events -Compress
""")
    return _match_notifications(rows, roots, json.loads(events))


def _match_notifications(rows, roots, events):
    def children(pid):
        return [row for row in rows if row['ParentProcessId'] == pid and row['ProcessId'] != pid]

    verified = []
    for root in roots:
        try:
            pid, created = root['ProcessId'], _created(root)
            matching = [
                event for event in events if event['Task'] == TASK and event['Pid'] == pid
                and _path(event['Path']) == _path(SUPERVISOR)
                and abs((datetime.fromisoformat(event['Time']) - created).total_seconds()) <= 3
            ]
            if len(matching) != 1:
                continue
            wrappers = children(pid)
            if len(wrappers) > 1 or any(_created(row) < created or not _shell(row, WRAPPER, []) for row in wrappers):
                continue
            if wrappers:
                leaf = children(wrappers[0]['ProcessId'])
                if len(leaf) > 1 or any(_created(row) < _created(wrappers[0])
                                       or not _shell(row, BRIDGE, ['-mode', 'run'])
                                       or children(row['ProcessId']) for row in leaf):
                    continue
            verified.append({'pid': pid, 'created': root['CreationDate'],
                             'task_scheduler_record_id': matching[0]['EventId']})
        except (KeyError, TypeError, ValueError):
            continue
    return verified
