"""Project and deploy only the Open WebUI compaction patch."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import time

from apply import FILES, sha

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), r'C:\Program Files\AWAC']
from migrate import atomic, create, docker, identities, pipe, require, wud_lock


PROJECT = Path(r'D:\Docker\Compose\open-webui')
SERVICE = 'open-webui'
SOURCE = PROJECT / 'compose.yaml'
PATCH = PROJECT / 'compaction-patch'
PACKAGED = Path(__file__).parent
ORIGINAL_COMMAND = ['bash', 'start.sh']
PATCH_COMMAND = ['python', '-B', '/app/local-compaction/apply.py', *ORIGINAL_COMMAND]
PATCH_TARGET = '/app/local-compaction'
ENTRY_HASH = '0a652f667a1eec14cb7af860037c459f985ed13c2d3f06d2b9866ed3bfbd52e8'


def inspect():
    return json.loads(docker('inspect', SERVICE))[0]


def compose_args(container, base):
    labels = container['Config']['Labels']
    paths = [Path(path) for path in labels['com.docker.compose.project.config_files'].split(',')]
    require(paths[0] == SOURCE and labels['com.docker.compose.project'] == 'local-webui'
            and labels['com.docker.compose.service'] == SERVICE, 'Unexpected Open WebUI Compose identity')
    args = ['compose', '--project-directory', str(PROJECT), '--project-name', 'local-webui']
    for path in [base, *paths[1:]]:
        args += ['-f', str(path)]
    return args


def projection(container, base):
    return json.loads(docker(*compose_args(container, base), 'config', '--format', 'json'))


def healthy(container, expected_hashes):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        current = inspect()
        if current['State'].get('Health', {}).get('Status') == 'healthy':
            require(current['Image'] == container['Image'], 'Open WebUI image changed')
            require(sorted(current['Config']['Env']) == sorted(container['Config']['Env']), 'Open WebUI environment changed')
            files = ['sha256sum', *('/app/backend/open_webui/utils/' + name for name in FILES)]
            hashes = [line.split()[0] for line in docker('exec', SERVICE, *files).splitlines()]
            require(hashes == expected_hashes, 'Open WebUI runtime source verification failed')
            return
        time.sleep(2)
    raise RuntimeError('Open WebUI did not become healthy')


def main(apply_live):
    container = inspect()
    require(container['Config']['Cmd'] == ORIGINAL_COMMAND and container['Config']['Entrypoint'] is None,
            'Unexpected Open WebUI launch command')
    require(container['State']['Health']['Status'] == 'healthy', 'Open WebUI is not healthy')
    original = SOURCE.read_bytes()
    newline = b'\r\n' if b'      - D:/Docker/Volumes/open-webui:/app/backend/data\r\n' in original else b'\n'
    anchor = b'      - D:/Docker/Volumes/open-webui:/app/backend/data' + newline
    require(original.count(anchor) == 1 and b'    command:' not in original, 'Unexpected Compose source')
    mount = ('      - ' + PATCH.as_posix() + ':' + PATCH_TARGET + ':ro').encode() + newline
    projected = original.replace(anchor, anchor + mount)
    projected = projected.replace(b'    volumes:' + newline,
                                  b'    command: ' + json.dumps(PATCH_COMMAND).encode() + newline + b'    volumes:' + newline, 1)
    preview = PACKAGED / 'compose.preview.yaml'
    create(preview, projected)
    try:
        before = projection(container, SOURCE)
        after = projection(container, preview)
        expected = deepcopy(before)
        service = expected['services'][SERVICE]
        service['command'] = PATCH_COMMAND
        actual = after['services'][SERVICE]
        extra = [item for item in actual.get('volumes', []) if item['target'] == PATCH_TARGET]
        require(len(extra) == 1 and extra[0]['source'].replace('\\', '/').casefold() == PATCH.as_posix().casefold()
                and extra[0]['type'] == 'bind' and extra[0]['read_only'] is True, 'Unexpected patch mount')
        service['volumes'].append(extra[0])
        require(before['services'][SERVICE]['image'] == container['Config']['Image'] and expected == after,
                'Compose projection changed outside the compaction command and mount')
    finally:
        preview.unlink()
    if not apply_live:
        print('PASS: exact running image and only the reviewed command and read-only patch mount change')
        return

    with wud_lock():
        require(inspect()['Id'] == container['Id'] and SOURCE.read_bytes() == original,
                'Open WebUI changed after preflight')
        others = {name: data for name, data in identities().items() if name != SERVICE}
        PATCH.mkdir(exist_ok=True)
        for name, digest in {'apply.py': ENTRY_HASH, **{name: pins[1] for name, pins in FILES.items()}}.items():
            data = (PACKAGED / name).read_bytes()
            require(sha(data) == digest, 'Reviewed compaction file changed: ' + name)
            target = PATCH / name
            if not target.exists():
                create(target, data)
            require(target.read_bytes() == data, 'Protected patch file changed: ' + name)
        backup = PROJECT / 'compose.yaml.before-compaction-speed'
        if not backup.exists():
            create(backup, original)
        require(backup.read_bytes() == original, 'Open WebUI Compose backup changed')
        args = [*compose_args(container, SOURCE), 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                '--force-recreate', SERVICE]
        require(pipe('native-storage-status')['gateway']['active'] == 0,
                'An inference request is active. Keep Open WebUI available until it finishes.')
        try:
            atomic(SOURCE, projected)
            docker(*args)
            healthy(container, [pins[1] for pins in FILES.values()])
        except Exception:
            if SOURCE.read_bytes() == projected:
                atomic(SOURCE, original)
                docker(*args)
                healthy(container, [pins[0] for pins in FILES.values()])
            raise
        require({name: data for name, data in identities().items() if name != SERVICE} == others,
                'An unrelated container changed during Open WebUI deployment')
    print('PASS: patched Open WebUI is healthy, image and environment preserved')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    try:
        main(parser.parse_args().apply)
    except subprocess.CalledProcessError as error:
        sys.exit(f'Open WebUI Compose command failed with exit code {error.returncode}')
