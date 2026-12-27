"""Install solo RTX Q8 using AWAC's reviewed maintenance installer. Default: verify only."""
import argparse
import hashlib
import activate_native_fenced as installer
from pathlib import Path

from activate_native_fenced import STATE, install_reviewed_controller_sources, prepare_reviewed_controller_sources
from residency_inputs import verify_input, protect_inputs
from contextlib import ExitStack
from win_pipe import API

launcher = '278B8ACC5343BBC5D7480E4A80A6AE1F224F72D6582EA6012578C3A4F7F511DD'
candidate = Path(__file__).with_name('gemma12')
code = STATE / 'code-rp-gemma4-12b-v1'
sources = (
    (code / 'production_native_factory.py', (candidate / 'production_native_factory.py').read_bytes(),
     'ACEB1D17C27964358EC344F2F0E45868B0F8D63CB98BCB32CB702C8D93E2C886',
     '993F49E1A6C25EF39999450DF4621CA96F175489930E9B6A37B4AA34B3F9B6A9', 1),
    (code / 'native_endpoint.py', (candidate / 'native_endpoint.py').read_bytes(),
     '784CD8E13D631B453804C05EDD8F158268C1790B7334D2F7F33332617C81A2D7',
     'A1DC634594CE510BFD8EE2F0705688D052C8E3D36601EF3F329ADC35AE280CAA', 1),
)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    prepare_reviewed_controller_sources(sources, launcher)
    with ExitStack() as held:
        verify_input(Path(r'D:\AI\Models\Qwen3.5-4B\Qwen3.5-4B-Q8_0.gguf'),
                     '50CE062DBE80B319B83B6ABE505EF551632F48FA242C826ABE8C4C994B14CC07',
                     protect_inputs(API(), held), 4482403136)
        print('Verified controller, candidate modules and solo Q8 weights.', flush=True)
        if args.apply:
            # Use the installed launcher’s relay release and its Docker Desktop path handling.
            relay = (code / 'relay_projection_image.py').read_bytes()
            if hashlib.sha256(relay).hexdigest().upper() != '4C3232EA55F46DE14DC33C7B946EC8B2E9800F7119FDDC56F765C10514BDAE75':
                raise RuntimeError('Unexpected relay verifier')
            scope = {'__name__': 'relay_projection_image'}
            exec(compile(relay, 'relay_projection_image.py', 'exec'), scope)
            installer.verify = scope['verify']
            installer.IMAGE_MANIFEST_PIN = '0EAC0D59947299289BEEB25C28ECE90C73778198A19B299F654692B85C4DB08C'
            paused = (STATE.parent / 'gaming-whispersubs-pause.json').is_file()
            print(install_reviewed_controller_sources(sources, launcher, 'solo-4b-q8',
                  closed_gates={'photoprism': True, 'hevc': False, 'whisper': paused}))
