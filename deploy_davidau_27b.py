"""Stage or install the pinned DavidAU model and the measured pressure recovery policy."""
import argparse
import hashlib
from pathlib import Path

from activate_native_fenced import LIVE, STATE, install_reviewed_controller_sources, prepare_reviewed_controller_sources
from benchmark_quant_candidate import replace_exact
from residency_inputs import no_reparse


LAUNCHER = 'E6777984B367ABB41CE9701FD0F0180240DA8385BAE3B562AB1AA74610142BCD'
DAVIDAU_LAUNCHER = '67EB51742DE6A3D062F8AF76151475F8BD118CE4109452F8E4CF466BFDD168B9'
PRESSURE_ONLY_LAUNCHER = '0D45ED7F8EF6BB8702CB305AC324B6E3992F53E29E186C8AC51A4E0BBCFD1663'
FACTORY_BEFORE = '08EF9973DDAD2AB6A3B7E004B9CD0049D633CC1048DBEA6397AD4067BA8CDC81'
FACTORY_AFTER = '26CD7744245C1C1F1E35597ED7F740EE441287D5C9A0C5BDB713C8CF75D394E7'
STAGING = Path(r'D:\Docker\Maintenance\Ollama-Hybrid-01\benchmark-models\DavidAU-TBrill-ColdFusion-IQ4_XS-c5d70cf08a2b')
WEIGHTS = STAGING / 'Qwen3.8-27B-TBrill-TurboFCFusion-735-882-Here-Uncen-NEO-CODER-MAX-MTP-IQ4_XS.gguf'
PROJECTOR = STAGING / 'mmproj-BF16.gguf'
WEIGHTS_BYTES = 15534067200
PROJECTOR_BYTES = 931145920
WEIGHTS_HASH = 'B0EA21F0484288689102D58E3AC3F45528DD5B42441627B4CAB1DF027D6AA10B'
PROJECTOR_HASH = 'B0D8D89E9C9C90E0FB8CA74742D9D9BD7CC0F966A29B6F8C14227000EA6BD89E'
PRESSURE_SOURCES = (
    ('residency_requests.py', 'F8A6DF85BFA9B17F512475AA7EBA679D39BCFDC7EF86A44507258BDC4FFD8D60',
     'BF5182F1809C5F660023924C3C4CC926D6D326624D65AE6B8A065B5E7C63247F'),
    ('residency_runtime.py', '3B51E9143561881B6AE57F11C012D67C533C7DCF29CF26F4B9D82BCA1C2EDD84',
     '807948D66F725144CF2C2E60453126C50C95B65FEF587A59F0F7D2EE087D975F'),
)


def factory_candidate():
    source = Path(__file__).with_name('production_native_factory.py').read_bytes()
    if hashlib.sha256(source).hexdigest().upper() != FACTORY_BEFORE:
        raise RuntimeError('The reviewed original factory source is required')
    begin = source.index(b'WEIGHTS_27B = Path(')
    end = source.index(b'VRAM_RESERVE_MIB = ', begin)
    constants = (
        f'WEIGHTS_27B = Path({str(WEIGHTS)!r})\n'
        f'WEIGHTS_27B_SHA256 = {WEIGHTS_HASH!r}\n'
        f'PROJECTOR_27B = Path({str(PROJECTOR)!r})\n'
        f'PROJECTOR_27B_SHA256 = {PROJECTOR_HASH!r}\n'
    ).encode('ascii')
    source = source[:begin] + constants + source[end:]
    substitutions = (
        (b'WEIGHTS_27B_SHA256, protect, 15624084384)',
         f'WEIGHTS_27B_SHA256, protect, {WEIGHTS_BYTES})'.encode('ascii')),
        (b"files[MODEL_27B]['weights'] = str(weights_27b)",
         (f"projector_27b = verify_input(PROJECTOR_27B, PROJECTOR_27B_SHA256, protect, {PROJECTOR_BYTES})\n"
          "            original_projector = Path(files[MODEL_27B]['projector'])\n"
          "            files[MODEL_27B]['weights'] = str(weights_27b)\n"
          "            files[MODEL_27B]['projector'] = str(projector_27b)").encode('ascii')),
        (b"weights_27b.stat().st_size - original_weights.stat().st_size",
         b"(weights_27b.stat().st_size - original_weights.stat().st_size\n"
         b"                                     + projector_27b.stat().st_size - original_projector.stat().st_size)"),
        (b"'UD-DW-Q4_K_S'", b"'IQ4_XS'"),
    )
    for current, replacement in substitutions:
        source = replace_exact(source, current, replacement)
    compile(source, 'production_native_factory.py', 'exec')
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check', action='store_true', help='Verify files and prepare the candidate without installing.')
    action.add_argument('--source-hash', action='store_true', help='Verify the candidate factory source fingerprint.')
    action.add_argument('--switch', action='store_true', help='Install the verified candidate in Maintenance.')
    action.add_argument('--restore', action='store_true', help='Restore the previously accepted 27B in Maintenance.')
    args = parser.parse_args()
    factory = STATE / 'code' / 'production_native_factory.py'
    if args.restore:
        backup = STATE / 'rollback' / 'production_native_factory.py.before-davidau-27b'
        no_reparse(backup)
        modules = ((factory, backup.read_bytes(), FACTORY_AFTER, FACTORY_BEFORE, 1),)
        verify_projection(modules, DAVIDAU_LAUNCHER, PRESSURE_ONLY_LAUNCHER)
        apply_sources(modules, DAVIDAU_LAUNCHER, 'restore-davidau-27b')
        return
    source = factory_candidate()
    if hashlib.sha256(source).hexdigest().upper() != FACTORY_AFTER:
        raise RuntimeError('Candidate factory source does not match the reviewed fingerprint')
    if args.source_hash:
        print(FACTORY_AFTER)
        return
    for path, size, expected in ((WEIGHTS, WEIGHTS_BYTES, WEIGHTS_HASH), (PROJECTOR, PROJECTOR_BYTES, PROJECTOR_HASH)):
        no_reparse(path)
        with path.open('rb') as stream:
            if path.stat().st_size != size or hashlib.file_digest(stream, 'sha256').hexdigest().upper() != expected:
                raise RuntimeError(f'Candidate model file does not match publisher: {path.name}')
    modules = ((factory, source, FACTORY_BEFORE, FACTORY_AFTER, 1),) + tuple(
        (STATE / 'code' / name, name, before, after, 1)
        for name, before, after in PRESSURE_SOURCES)
    verify_projection(modules, LAUNCHER, DAVIDAU_LAUNCHER)
    if args.check:
        print('DavidAU candidate files and launcher verified:', DAVIDAU_LAUNCHER)
        return
    apply_sources(modules, LAUNCHER, 'davidau-27b')


def verify_projection(modules, launcher, expected):
    _, updated = prepare_reviewed_controller_sources(modules, launcher)
    if hashlib.sha256(updated[LIVE]).hexdigest().upper() != expected:
        raise RuntimeError('Projected launcher differs from the reviewed fingerprint')


def apply_sources(modules, launcher, change):
    whisper_paused = (STATE.parent / 'gaming-whispersubs-pause.json').is_file()
    print(install_reviewed_controller_sources(
        modules, launcher, change, closed_gates={'photoprism': True, 'hevc': False, 'whisper': whisper_paused}))


if __name__ == '__main__':
    main()
