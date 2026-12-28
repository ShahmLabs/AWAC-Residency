"""Apply the compaction changes only to the reviewed Open WebUI sources."""
import hashlib
import os
from pathlib import Path
import sys


ROOT = Path('/app/backend/open_webui/utils')
PATCH = Path(__file__).parent
FILES = {
    'context_compaction.py': ('77ddfdec3952a720ea5c182a8724062aa4b6b43d0d1d58c42233b24d04aee11e',
                              'b07ed716e66cb63353a98fd578a8ac89489895bd606fd5bd355b23a4a14b3bd9'),
    'middleware.py': ('919b4dc69c6356d65ed1198467710f00933de3b08825f5c5b96a5f3d5f066f7d',
                      '5258ccda8215e8efab723fe13f47a6c6fa04bb22aa890b51b52bf204acd8357b'),
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def apply(root=ROOT, patch=PATCH):
    candidates = {name: (patch / name).read_bytes() for name in FILES}
    current = {name: sha((root / name).read_bytes()) for name in FILES}
    if any(sha(candidates[name]) != pins[1] for name, pins in FILES.items()):
        raise RuntimeError('Open WebUI compaction patch integrity check failed')
    if any(current[name] not in pins for name, pins in FILES.items()):
        print('Open WebUI compaction patch skipped because upstream code changed', flush=True)
        return False
    for name, (_, candidate) in FILES.items():
        if current[name] == candidate:
            continue
        target = root / name
        staging = target.with_suffix('.compaction-stage')
        staging.write_bytes(candidates[name])
        staging.chmod(target.stat().st_mode & 0o777)
        staging.replace(target)
    print('Open WebUI compaction patch verified', flush=True)
    return True


if __name__ == '__main__':
    apply()
    os.execvp(sys.argv[1], sys.argv[1:])
