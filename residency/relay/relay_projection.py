"""Verify the installed Docker relay or its exact rollback projection."""
import argparse
import os
import hashlib
import json
from pathlib import Path
import subprocess

from residency_inputs import safe_relative


DOCKER_ROOT = Path(os.environ.get('AWAC_DOCKER_ROOT', 'D:/Docker'))
COMPOSE = DOCKER_ROOT / 'Compose/ollama'
STAGE = DOCKER_ROOT / 'Maintenance/AWAC-Native-Relay-20261206'
ORIGINAL = DOCKER_ROOT / 'Maintenance/AWAC-Docker-20261129-022252-666'
BASE_FILES = tuple(COMPOSE / name for name in ('compose.yaml', 'compose.stability.yaml'))
OVERRIDE = STAGE / 'compose.native-relay.yaml'
PROTECTED_STAGE = Path(r'C:\Program Files\AWAC\state\native-residency')
IMAGE_OVERRIDE = PROTECTED_STAGE / 'compose.native-relay-image.yaml'
IMAGE_MANIFEST = PROTECTED_STAGE / 'relay-image-manifest.json'
VOLUME = 'awac-native-relay-key-v1'
PORTS = {f'{port}/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(port)}] for port in (11434, 11435)}


def require(actual, expected, field):
    if actual != expected:
        raise RuntimeError(f'AWAC gateway projection drift: {field}')


def sha(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def docker(*args):
    return subprocess.run(['docker.exe', '--context', 'desktop-linux', *args],
                          check=True, capture_output=True, text=True, timeout=25).stdout


def compose_files(native, *, immutable=False):
    return (*BASE_FILES, IMAGE_OVERRIDE if immutable else OVERRIDE) if native else BASE_FILES


def compose_command(native, *, immutable=False):
    paths = compose_files(native, immutable=immutable)
    return ['compose', '--project-name', 'local-ai', '--project-directory', str(COMPOSE),
            *(item for path in paths for item in ('-f', str(path)))]


def load_manifest(expected_sha256, *, immutable=False):
    raw = (IMAGE_MANIFEST if immutable else STAGE / 'relay-manifest.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest(), expected_sha256.lower(), 'relay manifest fingerprint')
    manifest = json.loads(raw)
    require(set(manifest['rollback_compose']), {str(path) for path in BASE_FILES}, 'rollback paths')
    require(manifest['native_port'], 11437, 'native relay port')
    require(manifest['credential_volume'], VOLUME, 'relay credential volume')
    for path, digest in manifest['rollback_compose'].items():
        require(sha(Path(path)), digest, 'rollback Compose fingerprint')
    require(sha(IMAGE_OVERRIDE if immutable else OVERRIDE), manifest['override'], 'relay Compose override fingerprint')
    if not immutable:
        for name, digest in manifest['runtime'].items():
            require(sha(STAGE / 'runtime' / safe_relative(name)), digest, 'mounted relay source fingerprint')
        require({p.name for p in (STAGE / 'runtime').iterdir()}, set(manifest['runtime']), 'mounted relay inventory')
    return manifest


def windows_path(value):
    return Path(value.replace('/', '\\')).as_posix().casefold()


def verify_container(container, image, volume, native, *, immutable=False):
    cfg, host, network = (container[key] for key in ('Config', 'HostConfig', 'NetworkSettings'))
    labels = cfg['Labels']
    require(container['Name'], '/awac-gateway', 'container name')
    require(container['State']['Running'], True, 'container running')
    require((labels.get('com.docker.compose.project'), labels.get('com.docker.compose.service')),
            ('local-ai', 'awac-gateway'), 'Compose ownership')
    files = compose_files(native, immutable=immutable)
    require([windows_path(path) for path in labels['com.docker.compose.project.config_files'].split(',')],
            [windows_path(str(path)) for path in files], 'Compose sources')
    require(container['Image'], image['Id'], 'pinned image')
    for key in ('Env', 'Entrypoint', 'Healthcheck'):
        require(cfg.get(key), image['Config'].get(key), 'image runtime field ' + key)
    for key in ('User', 'WorkingDir'):
        require(cfg.get(key) or '', image['Config'].get(key) or '', 'image runtime field ' + key)
    command = ['python', '/awac/production_gateway.py']
    if native:
        command += ['--native-port', '11437', '--native-key-file', '/run/native-relay/key']
    require(cfg['Cmd'], command, 'gateway command')
    require(host['ReadonlyRootfs'], True, 'read-only root')
    require(host['Privileged'], False, 'privileged mode')
    require(host.get('CapDrop'), ['ALL'], 'dropped capabilities')
    require(host.get('SecurityOpt'), ['no-new-privileges:true'], 'security options')
    require(host.get('Tempfs') or host.get('Tmpfs'), {'/tmp': ''}, 'tmpfs')
    require(host['RestartPolicy']['Name'], 'unless-stopped', 'restart policy')
    for key in ('DeviceRequests', 'Devices', 'DeviceCgroupRules', 'CapAdd'):
        require(bool(host.get(key)), False, 'unexpected device or capability ' + key)
    require(host['PortBindings'], PORTS, 'loopback bindings')
    require({port: binding for port, binding in network['Ports'].items() if binding}, PORTS, 'published ports')
    private, shared = 'awac-ollama-private', 'local-ai-network'
    require(set(network['Networks']), {private, shared}, 'network membership')
    require(set(network['Networks'][private]['Aliases']), {'awac-gateway'}, 'private alias')
    require(set(network['Networks'][shared]['Aliases']), {'awac-gateway', 'ollama', 'local-ollama'}, 'existing aliases')
    mounts = {mount['Destination']: mount for mount in container['Mounts']}
    expected = {'/run/awac-key': ORIGINAL / 'key.bin'}
    if not immutable or not native:
        expected['/awac'] = STAGE / 'runtime' if native else ORIGINAL / 'runtime'
    require(set(mounts), set(expected) | ({'/run/native-relay'} if native else set()), 'mounted destinations')
    for target, source in expected.items():
        mount = mounts[target]
        require((mount['Type'], mount['RW'], windows_path(mount['Source'])),
                ('bind', False, windows_path(str(source))), 'mounted Windows path ' + target)
    if native:
        require((volume['Name'], volume['Driver'], volume['Scope'], volume['Labels']),
                (VOLUME, 'local', 'local', {'com.awac.purpose': 'native-relay-credential'}), 'credential volume identity')
        mount = mounts['/run/native-relay']
        require((mount['Type'], mount['Name'], mount['RW'], mount['Source']),
                ('volume', VOLUME, False, volume['Mountpoint']), 'credential volume read-only mount')


def verify(expected_sha256, *, native, immutable=False):
    manifest = load_manifest(expected_sha256, immutable=immutable)
    reference = manifest['relay_image'] if native and immutable else manifest['image']
    image, = json.loads(docker('image', 'inspect', reference))
    require(image['Id'], reference.rsplit('@', 1)[-1], 'image immutable digest')
    container, = json.loads(docker('inspect', 'awac-gateway'))
    volume = json.loads(docker('volume', 'inspect', VOLUME))[0] if native else None
    verify_container(container, image, volume, native, immutable=immutable)
    return container['Id']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('projection', choices=('rollback', 'native', 'immutable'))
    parser.add_argument('manifest_sha256')
    args = parser.parse_args()
    try:
        container_id = verify(args.manifest_sha256, native=args.projection != 'rollback',
                              immutable=args.projection == 'immutable')
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit('AWAC gateway projection could not be read: ' + type(exc).__name__) from None
    print(f'Verified {args.projection} gateway projection {container_id}')
