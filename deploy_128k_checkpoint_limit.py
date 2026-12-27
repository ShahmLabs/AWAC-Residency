"""Cap 128K 27B checkpoints through the AWAC maintenance installer."""

import argparse
import ctypes
from hashlib import sha256

from activate_native_fenced import (
    STATE, install_reviewed_controller_sources, installed,
    prepare_reviewed_controller_sources, wait_for,
)
from win_pipe import client


LAUNCHER = '3FD4F4F1284EC4F691AC272F33EAFE4813658C6E3D218BE372E0EF905C9F5069'
RUNNER = 'B6BD698B4AF31D94CB0690AC99AB46FD23054D0BD7546BB0D139705A06970CC8'


def require_mode(mode):
    if installed.pipe('status') != {'mode': mode, 'target': None, 'ready': True, 'fault': False}:
        raise RuntimeError(f'AWAC has not committed {mode}')


def change_mode(mode):
    try:
        reply = client('AWAC-Production', {'action': mode}, timeout=180)
    except TimeoutError:
        pass
    else:
        if reply.get('ok') is not True:
            raise RuntimeError(f'AWAC rejected {mode}: {reply}')
    wait_for(lambda: require_mode(mode), 150)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()

    module = STATE / 'code' / 'runner_profile.py'
    original = module.read_bytes()
    newline = b'\r\n' if b'\r\n' in original else b'\n'
    anchor = b'    if not warmup:' + newline
    if original.count(anchor) != 1:
        raise RuntimeError('The 27B runner profile changed')
    change = newline.join((
        b"    if backend == 'rtx-27b' and context == 131072:",
        b"        args.extend(('--ctx-checkpoints', '8'))",
        b'',
    ))
    updated = original.replace(anchor, change + anchor)
    sources = ((module, updated, RUNNER, sha256(updated).hexdigest().upper(), 1),)
    _, projected = prepare_reviewed_controller_sources(sources, LAUNCHER)
    if not args.apply:
        print('Verified 128K checkpoint candidate:', sha256(projected[module]).hexdigest().upper())
        return

    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError('Run --apply from an administrator PowerShell')
    mode = installed.pipe('status')['mode']
    require_mode(mode)
    if mode not in ('normal', 'maintenance'):
        raise RuntimeError('AWAC must be ready in Normal or Maintenance')
    if mode == 'normal':
        change_mode('maintenance')
    try:
        gates = {name: state['closed'] for name, state in installed.pipe('native-storage-status')['gates'].items()}
        print(install_reviewed_controller_sources(sources, LAUNCHER, '128k-checkpoint-limit',
                                                  closed_gates=gates), flush=True)
    finally:
        if mode == 'normal':
            wait_for(lambda: require_mode('maintenance'), 150)
            change_mode('normal')


if __name__ == '__main__':
    main()
