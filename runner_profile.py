"""Build the native Windows launch command for an approved runner identity."""
from pathlib import PureWindowsPath
import re

from native_chat import MODEL_4B
from residency_control import MODEL_27B


_MODELS = {'rtx-4b': MODEL_4B, 'intel-4b': MODEL_4B, 'rtx-27b': MODEL_27B}
CONTEXT_4B = {'rtx-4b': 32768, 'intel-4b': 16384}


def is_vulkan_device(device):
    return isinstance(device, str) and re.fullmatch(r'Vulkan[0-9]+', device) is not None


def select_native_device(backend, enumeration):
    if backend not in _MODELS:
        raise ValueError('Unknown native runner backend')
    expected = (r'(Vulkan[0-9]+):[ \t]*Intel\(R\) Graphics' if backend == 'intel-4b' else
                r'(CUDA0):[ \t]*NVIDIA GeForce RTX 3090')
    matches = re.findall(r'^[ \t]*' + expected + r'(?=[ \t]*(?:\([0-9]+ MiB|\r?$))', enumeration, re.MULTILINE)
    if len(matches) != 1:
        raise RuntimeError('Native device enumeration did not match exactly one approved adapter')
    return matches[0]


def runner_arguments(backend, executable, weights, projector, port, key_file, context, kv, *,
                     device='CUDA0', load_mode='mmap', microbatch=512, strict_weights=False,
                     warmup=True, mtp=False):
    model = _MODELS[backend]
    if not (is_vulkan_device(device) if backend == 'intel-4b' else device == 'CUDA0'):
        raise ValueError('Native device does not match the approved backend')
    paths = [str(PureWindowsPath(value)) for value in (executable, weights, projector, key_file)]
    if any(not PureWindowsPath(value).drive.rstrip(':').isalpha()
           or not PureWindowsPath(value).is_absolute()
           or '..' in PureWindowsPath(value).parts for value in paths):
        raise ValueError('Approved native runner paths must use absolute local drive paths')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid private runner port')
    if (type(context) is not int or context <= 0 or context > 262144
            or kv not in ('f16', 'q8_0', 'q4_0')
            or (backend in CONTEXT_4B and (context != CONTEXT_4B[backend] or kv != 'f16'))):
        raise ValueError('Context or KV does not match the approved native profile')
    if (load_mode not in ('mmap', 'dio', 'none')
            or (load_mode == 'none' and backend != 'rtx-27b')
            or (load_mode == 'dio' and backend == 'rtx-4b')):
        raise ValueError('Unapproved native load mode')
    if (load_mode == 'none' or not warmup or mtp) and (
            backend != 'rtx-27b' or context != 8192 or strict_weights or load_mode == 'dio'):
        raise ValueError('Unmapped loading, no warmup, and MTP are limited to preliminary 27B screening')
    if type(microbatch) is not int or (microbatch != 512 and (backend != 'rtx-27b' or microbatch not in (64, 128))):
        raise ValueError('Unapproved native microbatch size')
    if strict_weights and backend != 'rtx-27b':
        raise ValueError('Strict weight placement is reserved for 27B screening')
    args = [
        paths[0], '--model', paths[1], '--mmproj', paths[2], '--alias', model,
        '--host', '127.0.0.1', '--port', str(port), '--api-key-file', paths[3],
        '--offline', '--no-webui', '--jinja', '--no-context-shift',
        '--device', device, '--mmproj-device', device, '-ngl', '999', '-np', '1',
        '--log-verbosity', '4',
        '-c', str(context), '--load-mode', load_mode, '--flash-attn', 'on',
        '--cache-type-k', kv, '--cache-type-v', kv, '--cache-ram', '2048',
        '-b', '512', '-ub', str(microbatch), '--spec-type', 'draft-mtp' if mtp else 'none',
    ]
    if not warmup:
        args.append('--no-warmup')
    if mtp:
        args.extend(('--spec-draft-n-max', '4', '--spec-draft-backend-sampling'))
    if load_mode == 'dio':
        args.append('--no-host')
    if strict_weights:
        args.extend(('--override-tensor', r'^token_embd\.weight$=CUDA0'))
    return args


def verify_screening_profile(log, load_mode, warmup, mtp):
    if f'(load_mode = {load_mode})' not in log:
        raise RuntimeError('Native runner did not log the requested model load mode')
    if ('warming up the model with an empty run' in log) != warmup:
        raise RuntimeError('Native runner warmup differs from the requested screening profile')
    if ("adding speculative implementation 'draft-mtp'" in log) != mtp:
        raise RuntimeError('Native runner MTP differs from the requested screening profile')
