"""Construct the native runtime from a launcher-pinned production approval."""
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import os
import re
import subprocess

from native_chat import MODEL_4B
from native_runner import NativeRunner
from runner_profile import CONTEXT_4B
from residency_control import MODEL_27B
from residency_inputs import model_files, protect_inputs, safe_relative, verify_input
from residency_journal import ResidencyJournal
from residency_runtime import NativeResidencyRuntime
from win_pipe import API

WEIGHTS_27B = Path(r'D:\Docker\Maintenance\Ollama-Hybrid-01\benchmark-models'
                  r'\Huihui-Qwen3.8-27B-UD-DW-Q4_K_S-c4b90228246a'
                  r'\Huihui-Qwen3.8-27B-abliterated-UD-DW-Q4_K_S.gguf')
WEIGHTS_27B_SHA256 = 'F10C26C7D07B056BCCC60E09EC427A0861A7DF554519E97FFD115F5F45900176'
VRAM_RESERVE_MIB = 2048


class MemoryStatus(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD),
                ('total_physical', ctypes.c_ulonglong), ('available_physical', ctypes.c_ulonglong),
                ('total_pagefile', ctypes.c_ulonglong), ('available_pagefile', ctypes.c_ulonglong),
                ('total_virtual', ctypes.c_ulonglong), ('available_virtual', ctypes.c_ulonglong),
                ('available_extended_virtual', ctypes.c_ulonglong)]


def make_native_factory(approval_sha256):
    """The protected launcher supplies the reviewed approval hash explicitly."""
    def factory(state, *, permitted, transition_scope):
        api = API()
        owner = api.process_sid()
        if owner != 'S-1-5-18':
            raise PermissionError('Native residency requires the SYSTEM controller')
        private = Path(state) / 'native-residency'
        with ExitStack() as inputs:
            protect = protect_inputs(api, inputs)
            approved = verify_input(private / 'approved.json', approval_sha256, protect)
            spec = json.loads(approved.read_text(encoding='utf-8-sig'))
            required = {'runtime_files', 'model_root', 'model_inventory', 'manifests', 'metadata',
                        'gpu_uuid', 'listen_port', 'runner_ports', 'relay_sha256'}
            if not isinstance(spec, dict) or set(spec) != required:
                raise ValueError('Unexpected native residency approval fields')
            if not re.fullmatch(r'GPU-[0-9A-Fa-f-]{36}', spec['gpu_uuid']):
                raise ValueError('An approved NVIDIA GPU UUID is required')
            drivers = {'rtx-4b': 'cuda_v13/ggml-cuda.dll', 'intel-4b': 'vulkan/ggml-vulkan.dll',
                       'rtx-27b': 'cuda_v13/ggml-cuda.dll'}
            ports = spec['runner_ports']
            if set(ports) != set(drivers):
                raise ValueError('An approved private port is required for each native backend')
            all_ports = (*ports.values(), spec['listen_port'])
            if len(set(all_ports)) != 4 or any(type(port) is not int or not 1 <= port <= 65535 for port in all_ports):
                raise ValueError('Native listeners require distinct bounded ports')
            profiles = {MODEL_4B, MODEL_27B}
            if set(spec['manifests']) != profiles or set(spec['metadata']) != profiles:
                raise ValueError('The approved catalog must contain the public 4B and 27B names')

            runtime_dir = private / 'runtime'
            pins = spec['runtime_files']
            if not {'llama-server.exe', *drivers.values()} <= pins.keys():
                raise RuntimeError('Approved runtime binary inventory is incomplete')
            for name, digest in pins.items():
                verify_input(runtime_dir / safe_relative(name), digest, protect)
            binaries = {path.relative_to(runtime_dir).as_posix() for path in runtime_dir.rglob('*')
                        if path.suffix.casefold() in ('.dll', '.exe')}
            if not binaries <= pins.keys():
                raise RuntimeError('Unapproved executable file in native runtime directory')
            executable = runtime_dir / 'llama-server.exe'
            data_key = verify_input(private / 'relay.key', spec['relay_sha256'], protect).read_text(encoding='ascii').strip()

            files = {}
            for model in profiles:
                files[model], manifest = model_files(Path(spec['model_root']), spec['manifests'][model],
                                                     spec['model_inventory'], protect)
                metadata = spec['metadata'][model]
                size = manifest['config']['size'] + sum(layer['size'] for layer in manifest['layers']
                    if layer['mediaType'] != 'application/vnd.docker.distribution.manifest.v2+json')
                if (set(metadata) != {'name', 'model', 'size', 'digest', 'details'} or metadata['name'] != model
                        or metadata['model'] != model or metadata['size'] != size
                        or not re.fullmatch(r'[a-f0-9]{64}', metadata['digest']) or not isinstance(metadata['details'], dict)):
                    raise RuntimeError('Approved model catalog metadata does not match the manifest')

            weights_27b = verify_input(WEIGHTS_27B, WEIGHTS_27B_SHA256, protect, 15624084384)
            original_weights = Path(files[MODEL_27B]['weights'])
            files[MODEL_27B]['weights'] = str(weights_27b)
            metadata_27b = spec['metadata'][MODEL_27B]
            metadata_27b['size'] += weights_27b.stat().st_size - original_weights.stat().st_size
            metadata_27b['digest'] = WEIGHTS_27B_SHA256.lower()
            metadata_27b['details']['quantization_level'] = 'UD-DW-Q4_K_S'

            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            create = kernel.CreateMemoryResourceNotification
            create.argtypes, create.restype = [ctypes.c_int], wintypes.HANDLE
            query = kernel.QueryMemoryResourceNotification
            query.argtypes, query.restype = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL
            close = kernel.CloseHandle
            close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
            memory_notice = create(0)
            if not memory_notice:
                raise ctypes.WinError(ctypes.get_last_error())
            inputs.callback(close, memory_notice)

            smi = Path(os.environ['SystemRoot']) / 'System32' / 'nvidia-smi.exe'
            memory_status = kernel.GlobalMemoryStatusEx
            memory_status.argtypes, memory_status.restype = [ctypes.POINTER(MemoryStatus)], wintypes.BOOL

            def gpu_memory():
                reply = subprocess.run([str(smi), '--id=' + spec['gpu_uuid'],
                                        '--query-gpu=uuid,memory.free,temperature.gpu', '--format=csv,noheader,nounits'],
                                       check=True, capture_output=True, text=True, timeout=8).stdout.strip()
                gpu, free, temperature = (field.strip() for field in reply.split(','))
                if gpu.casefold() != spec['gpu_uuid'].casefold():
                    raise RuntimeError('NVIDIA GPU identity changed')
                return int(free), float(temperature)

            def pressure_probe():
                gpu_mib, _ = gpu_memory()
                memory = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
                if not memory_status(ctypes.byref(memory)):
                    raise ctypes.WinError(ctypes.get_last_error())
                return memory.available_physical // (1024 * 1024), gpu_mib

            def free_vram():
                low_memory = wintypes.BOOL()
                if not query(memory_notice, ctypes.byref(low_memory)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if low_memory.value:
                    raise RuntimeError('Windows signaled low physical memory')
                free_mib, temperature_c = gpu_memory()
                if free_mib < VRAM_RESERVE_MIB:
                    raise RuntimeError(f'NVIDIA free dedicated VRAM {free_mib} MiB is below the {VRAM_RESERVE_MIB} MiB reserve')
                if not 0 < temperature_c < 85:
                    raise RuntimeError(f'NVIDIA temperature {temperature_c} °C is outside the approved range')
                return free_mib

            def runner_processes():
                script = ("$ErrorActionPreference='Stop'; $p=@(Get-CimInstance Win32_Process | Where-Object "
                          "{$_.Name -match '^(ollama|llama-server|ollama app)\\.exe$'} | ForEach-Object {$_.ProcessId});"
                          " ConvertTo-Json -InputObject $p -Compress")
                result = subprocess.run([r'C:\Program Files\PowerShell\7\pwsh.exe', '-NoProfile', '-NonInteractive',
                                         '-Command', script], check=True, capture_output=True, text=True, timeout=12)
                return set(json.loads(result.stdout))

            runners = {name: NativeRunner(executable, runtime_dir / safe_relative(dll), pins['llama-server.exe'],
                                          pins[dll], private) for name, dll in drivers.items()}
            settings = {}
            for backend, port in ports.items():
                large = backend == 'rtx-27b'
                load_mode = 'dio' if large or backend == 'intel-4b' else 'mmap'
                settings[backend] = dict(files[MODEL_27B if large else MODEL_4B], port=port,
                                         context=131072 if large else CONTEXT_4B[backend],
                                         kv='q4_0' if large else 'f16',
                                         load_mode=load_mode, microbatch=64 if large else 512,
                                         strict_weights=large, warmup=True if large else None, check=free_vram)

            def verify_idle():
                free_vram()
                return not runner_processes()

            def verify_release(_, serving):
                expected = serving['placements']
                return (runner_processes() == {proof['pid'] for proof in expected.values()}
                        and all(runners[name].resident_vram(proof) is not None for name, proof in expected.items()))

            journal = ResidencyJournal(private / 'residency.json', str(executable), pins['llama-server.exe'],
                                       vram_reserve_mib=VRAM_RESERVE_MIB)
            runtime = NativeResidencyRuntime(journal, runners, settings, spec['metadata'], owner, data_key=data_key,
                                             listen_port=spec['listen_port'], permitted=permitted,
                                             transition_scope=transition_scope, verify_idle=verify_idle,
                                             verify_release=verify_release, free_vram=free_vram,
                                             pressure_probe=pressure_probe)
            runtime.inputs = inputs.pop_all()
            return runtime

    return factory
