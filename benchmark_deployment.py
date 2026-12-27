"""Offline preflight for the separately staged AWAC benchmark deployment."""
import argparse
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile


PACKAGE_SHA256 = '3E3CF3A5D3EAE704B7AFF9E9DD2D874C8EB11151EBF9D8545212B223711574BF'
RECOVERY_LAUNCHER = 'E2C2F78916B0A17E4071E2CE531C8421EB03B2A7BAA8E988F762925E6C271E1A'
READY_LAUNCHER = '04538E6D9444FBEEAF37916312E85807191D7B03BC284460DD0DF4164B252CCA'


def digest(raw):
    return hashlib.sha256(raw).hexdigest().upper()


def read_package(path):
    raw = path.read_bytes()
    if digest(raw) != PACKAGE_SHA256:
        raise RuntimeError('Benchmark package does not match the reviewed archive')
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        fingerprints = json.loads(package.read('deployment-fingerprints.json'))
        declared = fingerprints['files']
        if (set(package.namelist()) != set(declared) | {'deployment-fingerprints.json'}
                or len(package.namelist()) != len(declared) + 1
                or fingerprints['required_recovery_launcher_sha256'] != RECOVERY_LAUNCHER
                or declared.get('Start-AWACController.ps1') != READY_LAUNCHER):
            raise RuntimeError('Benchmark package file list or launcher pins changed')
        files = {name: package.read(name) for name in declared}
    if any(digest(raw) != declared[name] for name, raw in files.items()):
        raise RuntimeError('Benchmark payload fingerprint changed')
    return files, fingerprints


def verify_recovery_receipt(receipt):
    controller = receipt['maintenance']['controller']
    storage = receipt['maintenance']['storage']
    closed = {'closed': True, 'active': 0}
    expected_gates = dict.fromkeys(('photoprism', 'hevc', 'whisper'), closed)
    startup = receipt['startup']
    recoveries = receipt['recoveries']
    if (receipt['launcher_sha256'] != RECOVERY_LAUNCHER
            or receipt['finish'] != {'mode': 'maintenance', 'acceptance': 'finished'}
            or controller != {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False}
            or storage['fenced'] is not True or storage['mode'] != 'maintenance' or storage['gates'] != expected_gates
            or storage['gateway'] != {'admitting': False, 'active': 0, 'drained': True}
            or startup['profile'] != 'normal' or startup['unlimited_lease'] is not False
            or set(startup['placements']) != {'rtx-4b'} or startup['placements']['rtx-4b']['device'] != 'CUDA0'
            or [item['backend'] for item in recoveries] != ['rtx-27b', 'intel-4b', 'rtx-4b']):
        raise RuntimeError('Expected verified recovery of all three runners and restored Maintenance')

    previous_epoch = startup['epoch']
    for item in recoveries:
        backend, exit_proof = item['backend'], item['exit']
        replacement, probe, epoch = item['replacement'], item['https'], item['recovered_epoch']
        device = replacement['device']
        expected_device = re.fullmatch(r'Vulkan[0-9]+', device) if backend == 'intel-4b' else device == 'CUDA0'
        if (exit_proof['backend'] != backend or not previous_epoch <= exit_proof['epoch'] < epoch
                or type(replacement['pid']) is not int or replacement['pid'] <= 0
                or replacement['pid'] == exit_proof['exited_pid'] or not expected_device
                or probe['epoch'] != epoch or probe['device'] != device or probe['model'] != replacement['model']
                or probe['result'] != 'READY'):
            raise RuntimeError(f'Runner replacement and HTTPS proof did not verify for {backend}')
        if backend != 'rtx-4b':
            survivor = item['survivor_https']
            if (survivor['epoch'] != epoch or survivor['result'] != 'READY'
                    or survivor['model'] == probe['model'] or survivor['device'] == probe['device']):
                raise RuntimeError(f'Surviving model did not verify after {backend} recovery')
        previous_epoch = epoch

    unloaded = receipt.get('after_unload') or {}
    request = receipt.get('request_after_unload') or {}
    if (unloaded.get('state') != 'unloaded' or unloaded.get('desired') is not False
            or type(request.get('epoch')) is not int or request['epoch'] <= previous_epoch
            or request.get('model') != recoveries[0]['replacement']['model']
            or request.get('device') != 'CUDA0'
            or request.get('4b_device') != recoveries[1]['replacement']['device']
            or request.get('4b_context') != 32768
            or request.get('expires_at') != '9999-12-31T23:59:59Z' or request.get('result') != 'READY'):
        raise RuntimeError('Deliberate 27B unload and fresh request-driven split residency did not verify')


def read_recovery_receipt(path, expected):
    raw = path.read_bytes()
    if digest(raw) != expected.upper():
        raise RuntimeError('Recovery receipt fingerprint changed')
    receipt = json.loads(raw)
    verify_recovery_receipt(receipt)
    return receipt


def install(files, fingerprints, receipt_sha256):
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError('Protected benchmark installation requires an authorized administrator')
    from activate_native_fenced import (DASHBOARD_LEDGER, IMAGE_MANIFEST_PIN, LIVE, ROOT, STATE, check,
                                        installed, native_fence, ownership, start_controller, stop_controller, wait_for)
    from residency_inputs import no_reparse, safe_relative

    ledger = STATE / 'fenced-benchmark.json'
    overlay = installed.state / 'production_host_acceptance.py'
    benchmark_code = installed.state / 'benchmark-code'
    benchmark_results = installed.state / 'benchmark-results'
    targets = {ROOT / safe_relative(name): data for name, data in files.items()}
    extra = {path: data for path, data in targets.items() if path not in (LIVE, overlay)}
    directories = (benchmark_code, benchmark_results)
    code_directory = STATE / 'code'
    check(all(path.parent in (benchmark_code, code_directory) for path in extra), 'Unexpected benchmark target')
    for path in (ROOT, installed.state, STATE, code_directory, STATE / 'rollback', LIVE, overlay):
        no_reparse(path)
    # New package and result files inherit the already restricted AWAC state ACL.
    for directory in (installed.state, STATE, code_directory, STATE / 'rollback'):
        check(directory.is_dir(), 'AWAC deployment directory is missing')
        literal = str(directory).replace("'", "''")
        permissions = json.loads(installed.ps(
            f"$a=Get-Acl -LiteralPath '{literal}'; $owners=@('S-1-5-18','S-1-5-32-544'); "
            "$write=[Security.AccessControl.FileSystemRights]'Write, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'; "
            "$r=@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | Where-Object { "
            "$_.AccessControlType -eq 'Allow' -and ($_.FileSystemRights -band $write) -and "
            "$_.IdentityReference.Value -notin $owners } | ForEach-Object { $_.IdentityReference.Value }); "
            "$owner=$a.GetOwner([Security.Principal.SecurityIdentifier]).Value; "
            'ConvertTo-Json -InputObject @{TrustedOwner=($owner -in $owners);UnexpectedWriters=$r} -Compress'))
        check(permissions == {'TrustedOwner': True, 'UnexpectedWriters': []},
              'AWAC deployment directory grants unexpected write access')

    initial = {}
    created = []
    made_directories = []
    mutated = False
    docker_before = None

    def publish_new(path, data):
        fd, temporary = tempfile.mkstemp(prefix='.benchmark-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.rename(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def record(phase):
        data = (json.dumps({'phase': phase, 'launcher': READY_LAUNCHER, 'previous': RECOVERY_LAUNCHER,
                            'recovery_receipt': receipt_sha256.upper(), 'package': PACKAGE_SHA256}, indent=2) + '\n').encode()
        (installed.atomic if ledger.exists() else publish_new)(ledger, data)

    def fenced():
        native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN)
        check(installed.identities() == docker_before, 'Unrelated Docker container changed')
        check(installed.pipe('status') == {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False},
              'Controller is not ready in Maintenance')

    def benchmark_ready():
        fenced()
        check(digest(LIVE.read_bytes()) == READY_LAUNCHER and overlay.read_bytes() == targets[overlay],
              'Benchmark launcher or overlay changed during startup')
        check(installed.pipe('native-benchmark-status') == {'state': 'IDLE'}, 'Benchmark endpoint did not start idle')

    try:
        with installed.wud_lock():
            check(not ledger.exists() and all(not path.exists() and not path.is_symlink() for path in (*directories, *extra)),
                  'A benchmark deployment or path already exists and needs reconciliation')
            receipt = json.loads(DASHBOARD_LEDGER.read_bytes())
            check((receipt['phase'], receipt['ready_launcher'], receipt['manifest']) ==
                  ('NativeInstalledFenced', RECOVERY_LAUNCHER, IMAGE_MANIFEST_PIN), 'Recovery deployment receipt changed')
            ownership(verified_launcher_sha256=RECOVERY_LAUNCHER)
            initial = {path: path.read_bytes() for path in (LIVE, overlay)}
            check(digest(initial[LIVE]) == RECOVERY_LAUNCHER
                  and digest(initial[overlay]) == fingerprints['required_recovery_overlay_sha256'],
                  'Protected recovery launcher or overlay changed')
            docker_before = installed.identities()
            fenced()
            check(installed.task(installed.controller) == {'enabled': True, 'state': 'Running'}
                  and installed.task(installed.watchdog)['enabled'], 'AWAC scheduler identity changed')
            for path, data in initial.items():
                backup = STATE / 'rollback' / (path.name + '.before-benchmark')
                if not backup.exists():
                    publish_new(backup, data)
                no_reparse(backup)
                check(backup.read_bytes() == data, 'Benchmark rollback source changed')
            record('Prepared')
            mutated = True
            stop_controller()
            for directory in directories:
                directory.mkdir()
                made_directories.append(directory)
            for path, data in extra.items():
                publish_new(path, data)
                created.append(path)
            for path in (overlay, LIVE):
                check(path.read_bytes() == initial[path], 'Protected source changed during installation')
                installed.atomic(path, targets[path])
            check(all(path.read_bytes() == data for path, data in targets.items()), 'Benchmark payload readback failed')
        start_controller()
        wait_for(benchmark_ready, 150)
        installed.task_set(installed.watchdog, True)
        record('NativeInstalledFenced')
    except Exception as error:
        if mutated:
            try:
                with installed.wud_lock():
                    installed.coord()
                    stop_controller()
                    for path in (overlay, LIVE):
                        no_reparse(path)
                        check(path.read_bytes() in (initial[path], targets[path]), 'Protected source drift during rollback')
                        installed.atomic(path, initial[path])
                    check(all(path.read_bytes() == data for path, data in initial.items()), 'Recovery rollback readback failed')
                start_controller()
                wait_for(fenced, 150)
                installed.task_set(installed.watchdog, True)
                for path in reversed(created):
                    no_reparse(path)
                    check(path.read_bytes() == extra[path], 'New benchmark file drift during rollback')
                    path.unlink()
                for directory in reversed(made_directories):
                    no_reparse(directory)
                    directory.rmdir()
                record('RolledBack')
            except Exception as rollback:
                error.add_note('Benchmark rollback requires reconciliation: ' + str(rollback))
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--receipt-sha256')
    parser.add_argument('--install', action='store_true', help='Install the pinned benchmark package in fenced Maintenance')
    args = parser.parse_args()
    if (args.receipt is None) != (args.receipt_sha256 is None):
        parser.error('--receipt and --receipt-sha256 are required together')
    if args.install and args.receipt is None:
        parser.error('--install requires a verified recovery receipt')
    files, fingerprints = read_package(Path(__file__).with_name('AWAC-Benchmark-Candidate.zip'))
    print('Benchmark package and launcher pins verified.')
    if args.receipt is not None:
        read_recovery_receipt(args.receipt, args.receipt_sha256)
        print('Recovery receipt and final Maintenance proof verified.')
    if args.install:
        install(files, fingerprints, args.receipt_sha256)
        print('Benchmark controller installed and verified in fenced Maintenance.')
