"""Verify and hold the exact Windows files used by native residency."""
import ctypes as C
import hashlib
import json
from pathlib import Path
import re
import time


def sha(path):
    with path.open('rb') as file:
        if path.stat().st_size < 16 * 1024**2:
            return hashlib.file_digest(file, 'sha256').hexdigest()
        # Pace each chunk independently so stalls never accumulate burst credit.
        digest = hashlib.sha256()
        buffer = bytearray(2 * 1024**2)
        view = memoryview(buffer)
        while True:
            start = time.monotonic()
            count = file.readinto(buffer)
            if not count:
                return digest.hexdigest()
            digest.update(view[:count])
            delay = count / (256 * 1024**2) - (time.monotonic() - start)
            if delay > 0:
                time.sleep(delay)


def no_reparse(path):
    if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
        raise RuntimeError('Native residency path was redirected')


def safe_relative(name):
    if not isinstance(name, str) or '\\' in name or ':' in name:
        raise ValueError('Expected a canonical relative input path')
    parts = name.split('/')
    if any(part in ('', '.', '..') or part.endswith(('.', ' ')) or re.match(
            r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', part, re.I) for part in parts):
        raise ValueError('Unsafe native residency input path')
    return Path(*parts)


def protect_inputs(api, stack):
    locked = set()
    invalid = C.c_void_p(-1).value

    def hold(path, directory):
        if path in locked or (directory and path == path.parent):
            return
        if not path.is_absolute() or not re.fullmatch(r'[A-Za-z]:', path.drive):
            raise ValueError('Native inference requires absolute local drive paths')
        hold(path.parent, True)
        no_reparse(path)
        # Parent handles deny rename. File handles also deny writes for the runtime lifetime.
        access, share, flags = (0x80, 3, 0x02200000) if directory else (0x80000000, 1, 0x00200000)
        handle = api.CreateFileW(str(path), access, share, None, 3, flags, None)
        if handle is None or handle == invalid:
            raise C.WinError(C.get_last_error())
        stack.callback(api.CloseHandle, handle)
        no_reparse(path)
        locked.add(path)

    return lambda path: hold(path, False)


def verify_input(path, expected, protect, size=None, *, pending=None):
    if not isinstance(expected, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', expected):
        raise ValueError('Native input SHA256 is required')
    protect(path)
    no_reparse(path)
    if not path.is_file() or (size is not None and path.stat().st_size != size):
        raise RuntimeError('Approved native input size changed')
    if pending is not None:
        pending[path] = expected
    elif sha(path) != expected.lower():
        raise RuntimeError('Approved native input fingerprint changed')
    return path


def model_files(root, manifest, inventory, protect, *, pending=None):
    def verify(relative, size=None):
        return verify_input(root / safe_relative(relative), inventory[relative], protect, size,
                            pending=pending if size is not None else None)

    config = json.loads(verify(manifest).read_text(encoding='utf-8-sig'))
    paths = {}
    for label in ('model', 'projector'):
        matches = [row for row in config['layers'] if row['mediaType'] == 'application/vnd.ollama.image.' + label]
        if len(matches) != 1:
            raise RuntimeError('Model manifest has an ambiguous weight or projector')
        blob = matches[0]
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', blob['digest']):
            raise ValueError('Invalid model blob digest')
        digest = blob['digest'][7:]
        relative = 'blobs/sha256-' + digest
        if inventory.get(relative) != digest:
            raise RuntimeError('Manifest references an unapproved model blob')
        paths['weights' if label == 'model' else label] = str(verify(relative, blob['size']))
    return paths, config
