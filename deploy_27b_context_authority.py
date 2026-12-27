"""Install a reviewed AWAC context policy from Maintenance."""
import argparse
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from activate_native_fenced import (LIVE, ROOT, STATE, installed, install_reviewed_controller_sources,
                                    prepare_reviewed_controller_sources)
from benchmark_deployment import digest
from benchmark_quant_candidate import LAUNCHER, replace_exact, switch
from residency_inputs import no_reparse


PREDECESSOR = 'E264A1403A52734E2C67E2544767E5A438C3D4EEBFDEDEEA08F560025DA20448'
MODULES = ('native_chat', 'production_native_factory')
BACKUP = STATE / 'rollback' / 'before-27b-context-authority.zip'
SPLIT_4B_PREDECESSOR = '56AFA35F2361F547EC0AEBE88B44E940580F1035F05E02240A2341CDA7462597'


def install(predecessor, modules, backup, *, check_only=False):
    paths = {f'state/native-residency/code/{name}.py': name for name in modules}
    for path in (LIVE, backup.parent, *(ROOT / key for key in paths)):
        no_reparse(path)
    launcher = LIVE.read_bytes()
    if digest(launcher) != predecessor:
        raise RuntimeError('The reviewed AWAC launcher is required')
    before, after = {LAUNCHER: launcher}, {}
    for path, name in paths.items():
        before[path] = (ROOT / path).read_bytes()
        after[path] = Path(__file__).with_name(name + '.py').read_bytes()
        compile(after[path], path, 'exec')
        launcher = replace_exact(launcher, f"'{name}': '{digest(before[path])}'".encode(),
                                 f"'{name}': '{digest(after[path])}'".encode())
    after[LAUNCHER] = launcher
    if check_only:
        print('Verified context policy candidate launcher SHA256:', digest(launcher))
        return
    if backup.exists():
        no_reparse(backup)
        with ZipFile(backup) as archive:
            if sorted(archive.namelist()) != sorted(before) or any(
                archive.read(path) != data for path, data in before.items()
            ):
                raise RuntimeError('The saved context authority rollback payload differs')
    else:
        raw = BytesIO()
        with ZipFile(raw, 'w', ZIP_DEFLATED) as archive:
            for path, data in before.items():
                archive.writestr(path, data)
        installed.create(backup, raw.getvalue())
    switch(before, after)
    print('AWAC context policy launcher SHA256:', digest(launcher))


def install_split_4b(*, check_only):
    pins = (
        ('native_chat', '9778918CF0E002E9D2114FCF99F4E50B62A0E307D70E25294802CC82A2145CFF',
         '228EBADA47E94A171D734F85411D7C29CB3DEC5D9D9F900DDF915754BE8D1F85'),
        ('production_native_factory', '460F1A74E356F85202AABC167D659DC4A2F0B8872C4562F65E29380A97DCB6EF',
         'F8D935EB680F5D852E18A0B7E6904E59B3966B592A03CE30268F44154C8791F9'),
        ('runner_profile', 'E9A0182A5393CE024DB7B2082E05CAB25005E8EA52B488862B3DFADA34BE1942',
         '046F15B83F7A9108C4A768A57697755202E18E7FDA0DED0A8BCAD6789C84B6BE'),
    )
    sources = tuple((STATE / 'code' / (name + '.py'), name + '.py', before, after, 1)
                    for name, before, after in pins)
    if check_only:
        _, candidate = prepare_reviewed_controller_sources(sources, SPLIT_4B_PREDECESSOR)
        print('Verified context policy candidate launcher SHA256:', digest(candidate[LIVE]))
        return
    whisper_paused = (STATE.parent / 'gaming-whispersubs-pause.json').is_file()
    result = install_reviewed_controller_sources(
        sources, SPLIT_4B_PREDECESSOR, 'split-4b-context',
        closed_gates={'photoprism': True, 'hevc': False, 'whisper': whisper_paused})
    print('AWAC context policy launcher SHA256:', result['launcher_sha256'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--split-4b', action='store_true')
    parser.add_argument('--check', action='store_true', help='Verify the candidate without installing it.')
    args = parser.parse_args()
    if args.split_4b:
        install_split_4b(check_only=args.check)
    else:
        install(PREDECESSOR, MODULES, BACKUP, check_only=args.check)
