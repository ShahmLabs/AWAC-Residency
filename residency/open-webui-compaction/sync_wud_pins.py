"""Reconcile WUD's protected inputs with the reviewed Open WebUI compaction patch."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from deploy import ENTRY_HASH, FILES, PATCH, PATCH_COMMAND, PROJECT, SOURCE, atomic, create, docker, inspect, require, sha, wud_lock
from residency_inputs import no_reparse


PACKAGE = Path(r'D:\Docker\Maintenance\WUD-Custom-Updates\V19-Automatic')
BASELINE = 'V19Baseline.json'
CONTRACT = 'V18Contract.ps1'
MANIFEST = 'PackageHashes.json'
PREVIOUS = {
    BASELINE: '2537e46fbe8c9253075271481d1df1fffb6bcbfe6c225999037b143fa8917ee2',
    CONTRACT: 'c51d0435d144fec63e45e0da52a6d0f893a927cc1b5a022dc25e9139c0f413d2',
    MANIFEST: '7a5b6cd4d641043475ea038af87be2ef26fdf16e807b28f9f8f043fb416c4cc4',
}
COMPOSE_BEFORE = 'fc7a37454d374b8b855620b8efb7ab193e44167d8cbb3b470086b34b5165ce88'
COMPOSE_AFTER = '5279c077fb0ac89823e93f32fa8a6b96414b0fec19ddd34625a39ddb51f585ca'
FIXTURES = 'Test-V18Contract.ps1'
PWSH = r'C:\Program Files\PowerShell\7\pwsh.exe'


def verify_open_webui():
    backup = PROJECT / 'compose.yaml.before-compaction-speed'
    for path in (backup, SOURCE, PATCH):
        no_reparse(path)
    original, current = backup.read_bytes(), SOURCE.read_bytes()
    require(sha(original) == COMPOSE_BEFORE and sha(current) == COMPOSE_AFTER, 'Unexpected Compose baseline')
    mount_line = b'      - D:/Docker/Volumes/open-webui:/app/backend/data'
    nl = b'\r\n' if mount_line + b'\r\n' in original else b'\n'
    anchor = mount_line + nl
    require(original.count(anchor) == 1 and b'    command:' not in original, 'Unexpected original Compose structure')
    mount = f'      - {PATCH.as_posix()}:/app/local-compaction:ro'.encode() + nl
    projected = original.replace(anchor, anchor + mount)
    projected = projected.replace(b'    volumes:' + nl, b'    command: ' + json.dumps(PATCH_COMMAND).encode()
                                  + nl + b'    volumes:' + nl, 1)
    require(projected == current, 'Compose differs beyond the reviewed command and mount')
    pins = {'apply.py': ENTRY_HASH, **{name: checks[1] for name, checks in FILES.items()}}
    entries = []
    for name, expected in pins.items():
        path = PATCH / name
        no_reparse(path)
        require(sha(path.read_bytes()) == expected, f'Compaction file differs: {name}')
        entries.append({'Path': str(path), 'SHA256': expected.upper()})
    container = inspect()
    require(container['State']['Health']['Status'] == 'healthy' and container['Config']['Cmd'] == PATCH_COMMAND,
            'Live Open WebUI is not running the reviewed command')
    patch_mount = [row for row in container['Mounts'] if row['Destination'] == '/app/local-compaction']
    require(len(patch_mount) == 1 and patch_mount[0]['Type'] == 'bind' and not patch_mount[0]['RW']
            and Path(patch_mount[0]['Source']) == PATCH, 'Live Open WebUI patch mount differs')
    paths = [f'/app/backend/open_webui/utils/{name}' for name in FILES]
    hashes = [line.split()[0] for line in docker('exec', 'open-webui', 'sha256sum', *paths).splitlines()]
    require(hashes == [checks[1] for checks in FILES.values()], 'Live Open WebUI patch hashes differ')
    return entries


def project(entries):
    before = {}
    for name, expected in PREVIOUS.items():
        path = PACKAGE / name
        no_reparse(path)
        before[name] = path.read_bytes()
        require(sha(before[name]) == expected, f'Unexpected WUD package predecessor: {name}')
    pins = json.loads(before[MANIFEST])
    for name, expected in pins.items():
        no_reparse(PACKAGE / name)
        require(sha((PACKAGE / name).read_bytes()).upper() == expected, f'WUD package input drift: {name}')
    value = json.loads(before[BASELINE])
    rows = [entry for entry in value['Files'] if Path(entry['Path']) == SOURCE]
    require(len(rows) == 1 and rows[0]['SHA256'] == COMPOSE_BEFORE.upper()
            and 'AuxiliaryFiles' not in value, 'Unexpected Compose pin layout')
    rows[0].update(Bytes=SOURCE.stat().st_size, SHA256=COMPOSE_AFTER.upper())
    value['AuxiliaryFiles'] = entries
    scan = b'    foreach ($entry in @($pins.Files)+@($pins.BaselineReceipt)) {'
    replacement = (
        b'    $protectedInputs = @($pins.Files)+@($pins.BaselineReceipt)\n'
        b"    if ($pins.ContainsKey('AuxiliaryFiles')) { $protectedInputs += @($pins.AuxiliaryFiles) }\n"
        b'    foreach ($entry in $protectedInputs) {'
    )
    contract = before[CONTRACT]
    require(contract.count(scan) == 1, 'WUD protected-input loop changed')
    if b'\r\n' in contract:
        replacement = replacement.replace(b'\n', b'\r\n')
    after = {BASELINE: (json.dumps(value, indent=2) + '\n').encode(),
             CONTRACT: contract.replace(scan, replacement)}
    pins.update({name: sha(data).upper() for name, data in after.items()})
    after[MANIFEST] = (json.dumps(pins, indent=2) + '\n').encode()
    return before, after


def verify_contract(directory):
    subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-File', str(directory / FIXTURES)], check=True)
    env = {**os.environ, 'AWAC_WUD_COMPACTION_CHECK_ROOT': str(directory)}
    command = (
        "$ErrorActionPreference='Stop';Set-StrictMode -Version Latest;"
        ". (Join-Path $env:AWAC_WUD_COMPACTION_CHECK_ROOT 'V18Contract.ps1');"
        "Assert-V18CanonicalInputs | Out-Null;"
        "$live=@(docker inspect open-webui | ConvertFrom-Json -AsHashtable)[0];"
        "if($LASTEXITCODE){throw 'Open WebUI inspect failed'};Assert-V18LiveContract $live;"
        "'PASS: WUD protected inputs and live Open WebUI contract'"
    )
    subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-Command', command], env=env, check=True)


def main(apply_live):
    entries = verify_open_webui()
    before, after = project(entries)
    with TemporaryDirectory(prefix='wud-compaction-', dir=Path(__file__).parent) as temp:
        directory = Path(temp)
        for name, data in after.items():
            (directory / name).write_bytes(data)
        (directory / FIXTURES).write_bytes((PACKAGE / FIXTURES).read_bytes())
        verify_contract(directory)
    if not apply_live:
        return
    with wud_lock(PACKAGE.parent / 'v19-automatic-runner.lock'), wud_lock():
        require(verify_open_webui() == entries and project(entries) == (before, after), 'Baseline changed after review')
        for name, data in before.items():
            backup = PACKAGE / (name + '.before-compaction-pins')
            if not backup.exists():
                create(backup, data)
            require(backup.read_bytes() == data, f'WUD rollback input differs: {name}')
        changed = []
        try:
            for name, data in after.items():
                atomic(PACKAGE / name, data)
                changed.append(name)
            require(all((PACKAGE / name).read_bytes() == data for name, data in after.items()),
                    'Installed WUD package readback failed')
            verify_contract(PACKAGE)
        except Exception:
            for name in reversed(changed):
                atomic(PACKAGE / name, before[name])
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    main(parser.parse_args().apply)
