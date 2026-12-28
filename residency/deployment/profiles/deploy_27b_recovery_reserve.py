"""Deploy the reviewed 2 GiB recovery reserve from AWAC Maintenance."""

import argparse
import ctypes
from hashlib import sha256
from pathlib import Path

from activate_native_fenced import (
    LIVE, STATE, install_reviewed_controller_sources, installed,
    prepare_reviewed_controller_sources, wait_for,
)
from win_pipe import client


LAUNCHER = '5D09EBF34ADA8D9C26DD23A17042781473521EB175DA20F1C9BC2B75CAF03AC9'
BEFORE = 'BF5182F1809C5F660023924C3C4CC926D6D326624D65AE6B8A065B5E7C63247F'
AFTER = '6D459A4476F041299524B8542A720E832F7B120B9F7AF685083C7BB5BE00DB86'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Apply from administrator-run Maintenance.')
    parser.add_argument('--maintenance-cycle', action='store_true',
                        help='Enter Maintenance from Normal and restore Normal after applying.')
    args = parser.parse_args()
    if args.maintenance_cycle and not args.apply:
        parser.error('--maintenance-cycle requires --apply')

    source = Path(__file__).with_name('residency_requests.py').read_bytes()
    if sha256(source).hexdigest().upper() != AFTER:
        raise RuntimeError('Recovery reserve candidate changed')
    launcher = LIVE.read_bytes()
    if sha256(launcher).hexdigest().upper() != LAUNCHER or launcher.count(BEFORE.encode()) != 1:
        raise RuntimeError('Installed launcher differs from the reviewed predecessor')

    if not args.apply:
        projected = launcher.replace(BEFORE.encode(), AFTER.encode())
        print('Candidate launcher SHA256:', sha256(projected).hexdigest().upper())
        return

    module = STATE / 'code' / 'residency_requests.py'
    whisper_paused = (STATE.parent / 'gaming-whispersubs-pause.json').is_file()
    sources = ((module, source, BEFORE, AFTER, 1),)
    gates = {'photoprism': True, 'hevc': False, 'whisper': whisper_paused}
    if not args.maintenance_cycle:
        print(install_reviewed_controller_sources(sources, LAUNCHER, '27b-recovery-2gib',
                                                  closed_gates=gates))
        return

    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError('An administrator PowerShell is required')
    prepare_reviewed_controller_sources(sources, LAUNCHER)

    def committed_mode(mode):
        return {'mode': mode, 'target': None, 'ready': True, 'fault': False}

    def require_mode(mode):
        if installed.pipe('status') != committed_mode(mode):
            raise RuntimeError(f'AWAC has not committed {mode}')

    def change_mode(mode):
        try:
            reply = client('AWAC-Production', {'action': mode}, timeout=180)
        except TimeoutError:
            # The controller can finish after the requesting connection closes.
            pass
        else:
            if reply.get('ok') is not True:
                raise RuntimeError(f'AWAC rejected {mode}: {reply}')
        wait_for(lambda: require_mode(mode), 150)

    current = installed.pipe('status')
    if current == committed_mode('normal'):
        change_mode('maintenance')
    elif current != committed_mode('maintenance'):
        raise RuntimeError('AWAC must be ready in Normal or Maintenance')
    try:
        print(install_reviewed_controller_sources(sources, LAUNCHER, '27b-recovery-2gib',
                                                  closed_gates=gates), flush=True)
    finally:
        wait_for(lambda: require_mode('maintenance'), 150)
        change_mode('normal')
        print('AWAC Normal mode verified', flush=True)


if __name__ == '__main__':
    main()
