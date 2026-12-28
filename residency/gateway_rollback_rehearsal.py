"""Exercise the retained Docker gateway and restore native inference."""
import argparse
import ast
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener

import activate_native_fenced as a

sys.path.insert(0, str(Path(__file__).with_name('mcp')))
import server


LIVE_PIN = '5D09EBF34ADA8D9C26DD23A17042781473521EB175DA20F1C9BC2B75CAF03AC9'
GATES = {'photoprism': True, 'hevc': False, 'whisper': False}
RECOVERY = a.STATE / 'rollback' / 'gateway-rehearsal-active.json'
BACKUP = a.STATE / 'rollback' / f'Start-AWACController.before-gateway-rehearsal-{LIVE_PIN[:12]}.ps1'
RECOVERY_RECORD = json.dumps({'native_launcher_sha256': LIVE_PIN, 'legacy_launcher_sha256': a.ORIGINAL_PIN,
                              'manifest_sha256': a.IMAGE_MANIFEST_PIN}, sort_keys=True).encode()


def run_trial(switch, infer, restore):
    try:
        switch()
        result = infer()
    except BaseException as trial_error:
        try:
            restore()
        except BaseException as restore_error:
            raise BaseExceptionGroup('Native restoration requires reconciliation',
                                     [trial_error, restore_error]) from None
        raise
    restore()
    return result


def ready(mode):
    a.check(a.installed.pipe('status') == {'mode': mode, 'target': None, 'ready': True, 'fault': False},
            f'Controller has not settled in {mode}')


def start_restored_controller():
    a.start_controller()
    try:
        a.wait_for(lambda: ready('maintenance'), 180)
    except RuntimeError:
        if a.installed.task(a.installed.controller) != {'enabled': True, 'state': 'Ready'}:
            raise
        print('Native controller exited before readiness; retrying once', flush=True)
        a.start_controller()
        a.wait_for(lambda: ready('maintenance'), 180)


def preflight():
    for path in (a.LIVE, a.ROLLBACK):
        a.no_reparse(path)
    ready('normal')
    snapshot = server.awac_status()
    a.check(snapshot['launcher_sha256'] == LIVE_PIN and not snapshot['storage']['fenced'],
            'Native production launcher or fence changed')
    a.check(snapshot['residency']['state'] == 'unloaded'
            and snapshot['storage']['gateway']['active'] == 0
            and not any(gate['active'] for gate in snapshot['storage']['gates'].values()),
            'A production inference or producer is active')
    outer_gateway = a.installed.gateway()
    a.check(outer_gateway['admitting'] and outer_gateway['active'] == 0,
            'Public gateway is not idle')
    a.check(a.installed.sha(a.ROLLBACK) == a.ORIGINAL_PIN, 'Protected rollback launcher changed')
    legacy = a.ROLLBACK.read_bytes()
    pins = ast.literal_eval(re.search(r'STAGED_HASHES=(\{[^\r\n]+\})', legacy.decode('utf-8-sig'))[1])
    for name, digest in pins.items():
        a.check(a.installed.sha(a.installed.state / name) == digest, f'Legacy controller dependency changed: {name}')
    manifest = a.load_manifest(a.IMAGE_MANIFEST_PIN, immutable=True)
    a.installed.docker('image', 'inspect', manifest['image'])
    from preflight import runtime as verify_retained_backend
    backend = verify_retained_backend()
    names = {line.split()[0] for line in backend['models'].splitlines()[1:] if line.strip()}
    a.check(names == set(server.MODELS.values()), 'Retained backend catalog differs from the public model IDs')
    a.verify(a.IMAGE_MANIFEST_PIN, native=True, immutable=True)
    a.check(a.installed.task(a.installed.watchdog)['enabled'], 'Controller watchdog is disabled')
    a.check(not RECOVERY.exists(), 'A prior rollback rehearsal requires recovery')
    return legacy


def main(apply, restore_only):
    a.no_reparse(BACKUP.parent)
    if restore_only:
        for path in (RECOVERY, BACKUP, a.ROLLBACK, a.LIVE):
            a.no_reparse(path)
        a.check(RECOVERY.read_bytes() == RECOVERY_RECORD, 'Unexpected rehearsal recovery record')
        native, legacy = BACKUP.read_bytes(), a.ROLLBACK.read_bytes()
        a.check(hashlib.sha256(native).hexdigest().upper() == LIVE_PIN
                and hashlib.sha256(legacy).hexdigest().upper() == a.ORIGINAL_PIN, 'Recovery launcher backup changed')
    else:
        legacy = preflight()
        if not apply:
            print('PASS: protected legacy launcher, dependencies, image, current projection and idle Normal')
            return
        native = a.LIVE.read_bytes()
    before = a.installed.identities()
    output = Path(__file__).with_name('evidence') / f'AWAC-Gateway-Rollback-Rehearsal-{time.strftime("%Y%m%d-%H%M%S")}.json'
    report = {'before_launcher_sha256': LIVE_PIN, 'before_gateway': before['awac-gateway']}
    opener = build_opener(ProxyHandler({}), server.NoRedirect)
    changed = restore_only

    def switch():
        nonlocal changed
        server.awac_finish_acceptance()
        with ExitStack() as locks:
            a.wait_for(lambda: locks.enter_context(a.installed.wud_lock()), 20)
            a.native_fence(immutable=True, manifest=a.IMAGE_MANIFEST_PIN, storage_fenced=False, closed_gates=GATES)
            a.check(len(a.installed.docker('exec', 'ollama', 'ollama', 'ps').splitlines()) == 1,
                    'Legacy backend has a resident model before the switch')
            a.check(a.LIVE.read_bytes() == native and a.ROLLBACK.read_bytes() == legacy, 'Launcher changed')
            if not BACKUP.exists():
                a.installed.create(BACKUP, native)
            a.no_reparse(BACKUP)
            a.check(BACKUP.read_bytes() == native, 'Native restoration backup changed')
            a.installed.create(RECOVERY, RECOVERY_RECORD)
            changed = True
            a.stop_controller()
            a.recreate_gateway(False, before, immutable=True, manifest=a.IMAGE_MANIFEST_PIN)
            a.installed.atomic(a.LIVE, legacy)
            a.check(a.installed.sha(a.LIVE) == a.ORIGINAL_PIN, 'Legacy launcher readback failed')
        a.start_controller()
        a.wait_for(lambda: ready('maintenance'), 180)
        server._request('AWAC-Production', 'normal', timeout=180)
        ready('normal')

    def infer():
        report['rollback_gateway'] = a.verify(a.IMAGE_MANIFEST_PIN, native=False, immutable=True)
        with opener.open(server.OLLAMA_HTTPS + '/api/tags', timeout=15) as response:
            names = {model['name'] for model in json.load(response)['models']}
        a.check(names == set(server.MODELS.values()), 'Rollback lost a public Ollama model name')
        model = server.MODELS['4b']
        payload = {'model': model, 'messages': [{'role': 'user', 'content': 'Reply with exactly READY.'}],
                   'keep_alive': 0, 'stream': False, 'think': False, 'options': {'temperature': 0, 'num_predict': 12}}
        request = Request(server.OLLAMA_HTTPS + '/api/chat', data=json.dumps(payload).encode(),
                          headers={'Content-Type': 'application/json'})
        started = time.monotonic()
        with opener.open(request, timeout=140) as response:
            result = json.load(response)
        a.check(result['done'] is True and result['model'] == model
                and result['message']['content'].strip().rstrip('.') == 'READY', 'Rollback 4B inference failed')
        report['legacy_inference'] = {'model': model, 'result': 'READY', 'seconds': round(time.monotonic() - started, 3)}

    def restore():
        if not changed:
            status = a.installed.pipe('status')
            if status == {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False}:
                server._request('AWAC-Production', 'normal', timeout=180)
            ready('normal')
            return
        if a.installed.task(a.installed.controller)['state'] == 'Running':
            try:
                status = a.installed.pipe('status')
            except (OSError, RuntimeError):
                a.installed.coord()
            else:
                if status['mode'] == 'normal':
                    def legacy_idle():
                        snapshot = a.installed.pipe('native-storage-status')
                        a.check(snapshot['gateway']['active'] == 0
                                and not any(gate['active'] for gate in snapshot['gates'].values()),
                                'Legacy gateway or producer is still active')
                    a.wait_for(legacy_idle, 60)
                    server.awac_finish_acceptance()
        with ExitStack() as locks:
            a.wait_for(lambda: locks.enter_context(a.installed.wud_lock()), 20)
            a.installed.coord()
            a.installed.drained()
            a.check(len(a.installed.docker('exec', 'ollama', 'ollama', 'ps').splitlines()) == 1,
                    'Legacy backend still has a resident model')
            a.check(a.LIVE.read_bytes() in (native, legacy), 'Unexpected launcher during restoration')
            a.check(RECOVERY.read_bytes() == RECOVERY_RECORD and BACKUP.read_bytes() == native,
                    'Native restoration backup or marker changed')
            a.stop_controller()
            a.installed.atomic(a.LIVE, native)
            restoring = a.installed.identities()
            try:
                a.recreate_gateway(True, restoring, immutable=True, manifest=a.IMAGE_MANIFEST_PIN)
            except RuntimeError as error:
                if str(error) != 'An unrelated Docker container changed':
                    raise
                a.verify(a.IMAGE_MANIFEST_PIN, native=True, immutable=True)
                a.installed.drained()
        start_restored_controller()
        a.installed.task_set(a.installed.watchdog, True)
        server._request('AWAC-Production', 'normal', timeout=180)
        ready('normal')
        report['restored_native_inference'] = server.awac_probe_https('4b')
        report['restored_gateway'] = a.verify(a.IMAGE_MANIFEST_PIN, native=True, immutable=True)
        report['restored_launcher_sha256'] = a.installed.sha(a.LIVE)
        a.check(report['restored_launcher_sha256'] == LIVE_PIN and RECOVERY.read_bytes() == RECOVERY_RECORD,
                'Native launcher or recovery marker changed')
        RECOVERY.unlink()

    try:
        if restore_only:
            restore()
        else:
            run_trial(switch, infer, restore)
    finally:
        with output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--restore', action='store_true')
    args = parser.parse_args()
    main(args.apply, args.restore)
