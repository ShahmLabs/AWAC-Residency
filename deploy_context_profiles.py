"""Apply the reviewed 27B context profiles through the fenced AWAC installer."""
import argparse
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from activate_native_fenced import ROOT, STATE, installed
from benchmark_deployment import digest
from benchmark_quant_candidate import LAUNCHER, replace_exact, switch
from residency_inputs import no_reparse


PREDECESSOR = '773F4897CC77AA139264DA12903B823001AE24E29D35B1AF5A1FC6C6EB053405'
OVERLAY = 'state/production_host_acceptance.py'
MODULES = ('native_chat', 'native_runner', 'runner_profile', 'residency_journal',
           'residency_requests', 'residency_runtime', 'production_native_factory')
SOURCES = {f'state/native-residency/code/{name}.py': name for name in MODULES}
PATHS = (LAUNCHER, OVERLAY, *SOURCES)
BACKUP = STATE / 'rollback' / 'before-27b-context-profiles.zip'


def approved_predecessor(files):
    launcher = files[LAUNCHER]
    if digest(launcher) != PREDECESSOR:
        raise RuntimeError('The approved predecessor launcher is required')
    for path, name in SOURCES.items():
        pin = f"'{name}': '{digest(files[path])}'".encode()
        if launcher.count(pin) != 1:
            raise RuntimeError(f'Protected module differs from its launcher pin: {name}')
    if launcher.count(digest(files[OVERLAY]).encode()) != 2:
        raise RuntimeError('Protected production overlay differs from its launcher pin')


def profiles(files, workspace):
    approved_predecessor(files)
    launcher = files[LAUNCHER]
    overlay = files[OVERLAY]
    newline = b'\r\n' if b'\r\n' in overlay else b'\n'
    anchor = b'from storage_acceptance import StorageAcceptance' + newline
    overlay = replace_exact(overlay, anchor, anchor + b'from residency_requests import RESIDENCY_ACTIONS' + newline)
    overlay = replace_exact(overlay, b"if storage_owned and action not in ('status','ai-status','residency-load','residency-unload'):",
                            b"if storage_owned and action not in ('status','ai-status') and action not in RESIDENCY_ACTIONS:")
    overlay = replace_exact(overlay, b"if native is not None and action in ('residency-load','residency-unload'):",
                            b'if native is not None and action in RESIDENCY_ACTIONS:')
    result = {OVERLAY: overlay}
    launcher = launcher.replace(digest(files[OVERLAY]).encode(), digest(overlay).encode())
    for path, name in SOURCES.items():
        result[path] = (workspace / f'{name}.py').read_bytes()
        launcher = replace_exact(launcher, f"'{name}': '{digest(files[path])}'".encode(),
                                 f"'{name}': '{digest(result[path])}'".encode())
    for path, body in result.items():
        compile(body, path, 'exec')
    return {**result, LAUNCHER: launcher}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--restore', action='store_true')
    args = parser.parse_args()
    for path in PATHS:
        no_reparse(ROOT / path)
    no_reparse(BACKUP.parent)
    if BACKUP.exists() or args.restore:
        no_reparse(BACKUP)
        with ZipFile(BACKUP) as archive:
            if sorted(archive.namelist()) != sorted(PATHS):
                raise RuntimeError('Unexpected context profile rollback payload')
            original = {path: archive.read(path) for path in PATHS}
    else:
        original = {path: (ROOT / path).read_bytes() for path in PATHS}
    candidate = profiles(original, Path(__file__).resolve().parent)
    if args.apply:
        if not BACKUP.exists():
            buffer = BytesIO()
            with ZipFile(buffer, 'w', ZIP_DEFLATED) as archive:
                for path, data in original.items():
                    archive.writestr(path, data)
            installed.create(BACKUP, buffer.getvalue())
        switch(original, candidate, verify_candidate=True)
    elif args.restore:
        switch(candidate, original)
    print('27B context launcher SHA256:', digest(candidate[LAUNCHER]))


if __name__ == '__main__':
    main()
