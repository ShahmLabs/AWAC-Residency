"""Verify and hold the exact Windows files used by native residency."""
from contextlib import contextmanager
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time


# C: and D: share the Fanxiang S880E. WinSAT measured 4491.889 MB/s sequential.
# Keep the existing stricter verifier ceiling even on an otherwise idle disk.
_READ_BUDGET = 4_491_000_000 // 2
_MAX_VERIFY = 256 * 1024**2
_SAMPLE_SECONDS = 0.1
_read_lock = threading.Lock()


class _CounterValue(C.Structure):
    _fields_ = [('status', C.c_uint32), ('value', C.c_double)]


class _DiskReads:
    def __init__(self):
        self.pdh = C.WinDLL('pdh.dll', winmode=0x800)
        self.query = C.c_void_p()
        self.counters = []
        if self.pdh.PdhOpenQueryW(None, 0, C.byref(self.query)):
            raise OSError('Cannot open disk counters')
        try:
            for metric in ('Disk Read Bytes/sec', '% Disk Read Time'):
                counter = C.c_void_p()
                name = '\\PhysicalDisk(0 C: D:)\\' + metric
                if self.pdh.PdhAddEnglishCounterW(self.query, name, 0, C.byref(counter)):
                    raise OSError('Cannot register disk counter')
                self.counters.append(counter)
            self.collect()
        except OSError:
            self.close()
            raise

    def close(self):
        self.pdh.PdhCloseQuery(self.query)

    def collect(self):
        if self.pdh.PdhCollectQueryData(self.query):
            raise OSError('Cannot sample disk counters')

    def sample(self):
        self.collect()
        values = []
        for counter in self.counters:
            value = _CounterValue()
            # PDH_FMT_DOUBLE | PDH_FMT_NOCAP100. Overlapping reads can exceed 100%.
            if (self.pdh.PdhGetFormattedCounterValue(counter, 0x8200, None, C.byref(value))
                    or value.status not in (0, 1)):
                raise OSError('Invalid disk counter sample')
            values.append(value.value)
        return values


def _read_rate(bytes_per_second, read_percent):
    remaining = _READ_BUDGET - bytes_per_second
    # Avoid a long sleep for a single chunk when almost no bandwidth remains.
    if read_percent >= 50 or remaining < 16 * 1024**2:
        return 0
    return min(_MAX_VERIFY, remaining)


@contextmanager
def _read_window(monitor=True):
    with _read_lock:
        disk = None
        if monitor and os.name == 'nt':
            try:
                disk = _DiskReads()
            except OSError:
                pass
        try:
            if disk:
                time.sleep(_SAMPLE_SECONDS)
            yield disk
        finally:
            if disk:
                disk.close()


def _available_rate(disk):
    if not disk:
        return _MAX_VERIFY // 2
    deadline = time.monotonic() + 30
    while True:
        try:
            rate = _read_rate(*disk.sample())
        except OSError:
            return _MAX_VERIFY // 2
        if rate:
            return rate
        if time.monotonic() >= deadline:
            raise TimeoutError('SSD read budget occupied for 30 seconds')
        time.sleep(_SAMPLE_SECONDS)


def wait_for_read_headroom():
    with _read_window() as disk:
        _available_rate(disk)


def sha(path):
    # Serialize verification across runners. Stalls never accumulate burst credit.
    size = path.stat().st_size
    with _read_window(size >= 1024**2) as disk, path.open('rb') as file:
        digest = hashlib.sha256()
        view = memoryview(bytearray(min(1024**2, size or 1)))
        next_sample = 0
        while True:
            if time.monotonic() >= next_sample:
                rate = _available_rate(disk)
                next_sample = time.monotonic() + _SAMPLE_SECONDS
            start = time.monotonic()
            count = file.readinto(view)
            if not count:
                return digest.hexdigest()
            digest.update(view[:count])
            delay = count / rate - (time.monotonic() - start)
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
