"""Publish the DavidAU model ID using the existing protected controller installer."""
import argparse
import hashlib
from pathlib import Path

from activate_native_fenced import LIVE, STATE, prepare_reviewed_controller_sources
from benchmark_quant_candidate import replace_exact
from deploy_davidau_27b import DAVIDAU_LAUNCHER, FACTORY_AFTER, apply_sources, factory_candidate


CONTROL_BEFORE = '61F5F7CAFB61792E88D5413819300DA9E4099094E6447774A8388ED7978C4CA5'
CONTROL_LONG_ID = 'EDC7C2EBE6BE3CFAF4536AF6A54C0660BED18F67389DCFCB885F0288670E2A73'
CONTROL_AFTER = '12699FA4856E5B30EAF2D0BD002FB981FC2984A9B08629BB0FD060AE33264CEA'
FACTORY_RENAMED = 'E6854D20E59450361144436165C154671B70D2E2EEB877D40902AEA835389106'
LAUNCHER_LONG_ID = 'ACCACFB758AF25226B01393BEFFBA673CA4804CEE6EC68AAE3BCDA836D44FE89'


def sources():
    control = Path(__file__).with_name('residency_control.py').read_bytes()
    factory = replace_exact(
        factory_candidate(),
        b'            profiles = {MODEL_4B, MODEL_27B}\n',
        b"""            profiles = {MODEL_4B, MODEL_27B}
            # The signed storage receipt still identifies the original model manifest.
            original_id = 'huihui_ai/Qwen3.8-abliterated:latest'
            spec['manifests'][MODEL_27B] = spec['manifests'].pop(original_id)
            metadata = spec['metadata'].pop(original_id)
            if metadata['name'] != original_id or metadata['model'] != original_id:
                raise ValueError('The signed 27B metadata does not match the original model ID')
            spec['metadata'][MODEL_27B] = dict(metadata, name=MODEL_27B, model=MODEL_27B)
""",
    )
    return tuple(
        (STATE / 'code' / name, data, before, after, 1)
        for name, data, before, after in (
            ('residency_control.py', control, CONTROL_BEFORE, CONTROL_AFTER),
            ('production_native_factory.py', factory, FACTORY_AFTER, FACTORY_RENAMED),
        )
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    prior_launcher = hashlib.sha256(LIVE.read_bytes()).hexdigest().upper()
    if prior_launcher == LAUNCHER_LONG_ID:
        module, data, _, after, count = sources()[0]
        modules = ((module, data, CONTROL_LONG_ID, after, count),)
        change = 'davidau-short-model-id'
    else:
        prior_launcher = DAVIDAU_LAUNCHER
        modules = sources()
        change = 'davidau-model-id'
    if args.apply:
        apply_sources(modules, prior_launcher, change)
    else:
        _, projected = prepare_reviewed_controller_sources(modules, prior_launcher)
        for path, data in projected.items():
            print(path.name, hashlib.sha256(data).hexdigest().upper())
