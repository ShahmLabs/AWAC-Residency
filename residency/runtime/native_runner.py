"""Own one authenticated Windows runner and its complete process tree."""
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import tempfile
import time
import warnings

from native_endpoint import NativeEndpoint
from native_job import Job
from runner_profile import is_vulkan_device, runner_arguments, select_native_device, verify_screening_profile


def _process_creation(process):
    get_times = ctypes.WinDLL('kernel32', use_last_error=True).GetProcessTimes
    filetime = ctypes.POINTER(wintypes.FILETIME)
    get_times.argtypes = [wintypes.HANDLE, filetime, filetime, filetime, filetime]
    get_times.restype = wintypes.BOOL
    values = [wintypes.FILETIME() for _ in range(4)]
    if not get_times(int(process._handle), *(ctypes.byref(value) for value in values)):
        raise ctypes.WinError(ctypes.get_last_error())
    created = values[0].dwHighDateTime << 32 | values[0].dwLowDateTime
    return (datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=created//10)).isoformat()


def _rtx_luid():
    dll = Path(os.environ['SystemRoot']) / 'System32' / 'nvcuda.dll'
    driver = ctypes.WinDLL(str(dll))
    count, device = ctypes.c_int(), ctypes.c_int()
    if (driver.cuInit(0) or driver.cuDeviceGetCount(ctypes.byref(count))
            or count.value != 1 or driver.cuDeviceGet(ctypes.byref(device),0)):
        raise RuntimeError('CUDA0 physical adapter identity unavailable')
    name = ctypes.create_string_buffer(96)
    luid = ctypes.create_string_buffer(8)
    node_mask = ctypes.c_uint()
    if (driver.cuDeviceGetName(name,ctypes.sizeof(name),device)
            or name.value != b'NVIDIA GeForce RTX 3090'
            or driver.cuDeviceGetLuid(luid,ctypes.byref(node_mask),device)
            or node_mask.value != 1):
        raise RuntimeError('CUDA0 Windows adapter LUID unavailable')
    low,high = struct.unpack('<II',luid.raw)
    return f'luid_0x{high:08x}_0x{low:08x}_phys_0'


class NativeRunner:
    def __init__(self, executable, backend_dll, executable_sha256, backend_sha256, state_dir):
        self.executable = Path(executable)
        self.dll = Path(backend_dll)
        self.state_dir = Path(state_dir)
        from residency_inputs import sha
        for path, expected in ((self.executable, executable_sha256), (self.dll, backend_sha256)):
            if path.is_symlink() or not path.is_file():
                raise RuntimeError('Approved native binary missing or redirected')
            if sha(path).upper() != expected.upper():
                raise RuntimeError('Approved native binary fingerprint changed')
        if self.executable.parent not in self.dll.parents:
            raise RuntimeError('Native backend DLL is outside the approved runtime')
        self.sha256 = executable_sha256.upper()
        self.job = None
        self.key_file = None
        self._live = None
        self._dedicated_vram = None

    def _http(self, endpoint, path, payload=None, authenticated=True, timeout=3):
        conn = http.client.HTTPConnection('127.0.0.1', endpoint.port, timeout=timeout)
        try:
            headers = {'Content-Type': 'application/json'}
            if authenticated:
                headers['Authorization'] = 'Bearer ' + endpoint.token
            conn.request('GET' if payload is None else 'POST', path,
                         None if payload is None else json.dumps(payload), headers)
            response = conn.getresponse()
            return response.status
        finally:
            conn.close()

    def _verify_listener(self, port, pid):
        script = (f"$x=@(Get-NetTCPConnection -State Listen -LocalPort {port} | "
                  "Select-Object LocalAddress,OwningProcess); ConvertTo-Json -InputObject $x -Compress")
        rows = json.loads(subprocess.run(
            [r'C:\Program Files\PowerShell\7\pwsh.exe', '-NoProfile', '-NonInteractive', '-Command', script],
            check=True, capture_output=True, text=True, timeout=10).stdout)
        if rows != [{'LocalAddress': '127.0.0.1', 'OwningProcess': pid}]:
            raise RuntimeError('Native runner listener ownership mismatch')

    def _environment(self, backend):
        allowed = {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'USERPROFILE', 'PROGRAMDATA'}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env.update(PATH=os.pathsep.join((str(self.executable.parent), str(self.dll.parent),
                                       str(Path(os.environ['SystemRoot']) / 'System32'))),
                   GGML_BACKEND_PATH=str(self.dll),
                   CUDA_VISIBLE_DEVICES='-1' if backend == 'intel-4b' else '0')
        if backend == 'rtx-27b':
            cache = self.state_dir / 'cuda-cache-27b'
            cache.mkdir(exist_ok=True)
            env.update(CUDA_CACHE_PATH=str(cache), CUDA_CACHE_MAXSIZE='1073741824')
        return env

    def start(self, backend, weights, projector, port, context, kv, timeout=120, check=None, *,
              load_mode='mmap', microbatch=512, strict_weights=False, warmup=None, mtp=False):
        if self.job is not None:
            raise RuntimeError('Native runner already owns a process')
        endpoint = NativeEndpoint(port, secrets.token_hex(32), context)
        temp = tempfile.NamedTemporaryFile(delete=False, dir=self.state_dir, prefix='runner-', suffix='.key')
        self.key_file = Path(temp.name)
        try:
            with temp:
                temp.write((endpoint.token + '\n').encode('ascii'))
            intel_backend = backend == 'intel-4b'
            expected_dll = self.executable.parent / (
                'vulkan/ggml-vulkan.dll' if intel_backend else 'cuda_v13/ggml-cuda.dll')
            if self.dll != expected_dll:
                raise RuntimeError('Native backend DLL does not match the authorized device')
            env = self._environment(backend)
            devices = subprocess.run([str(self.executable), '--list-devices'], env=env,
                                     cwd=self.executable.parent, capture_output=True,
                                     text=True, check=True, timeout=15)
            device = select_native_device(backend, devices.stdout + '\n' + devices.stderr)
            args = runner_arguments(backend, self.executable, weights, projector, port,
                                    self.key_file, context, kv, device=device,
                                    load_mode=load_mode, microbatch=microbatch, strict_weights=strict_weights,
                                    warmup=warmup is not False, mtp=mtp)
            model = args[args.index('--alias')+1]
            from residency_inputs import wait_for_read_headroom
            wait_for_read_headroom()
            self.job = Job()
            log = self.key_file.with_suffix('.log')
            with log.open('xb') as output:
                process = self.job.launch(args, env, output)
                created = _process_creation(process)
                deadline = time.monotonic() + timeout
                while process.poll() is None and time.monotonic() < deadline:
                    if check is not None:
                        check()
                    try:
                        if self._http(endpoint, '/health') == 200:
                            break
                    except OSError:
                        pass
                    time.sleep(.5)
                else:
                    raise RuntimeError('Native runner exited or startup timed out')
                self._verify_listener(port, process.pid)
                probe = {'prompt': 'health', 'n_predict': 0}
                if self._http(endpoint, '/completion', probe, authenticated=False) not in (401,403):
                    raise RuntimeError('Native runner accepted an unauthenticated request')
                if self._http(endpoint, '/completion', probe, timeout=15) != 200:
                    raise RuntimeError('Native runner rejected authenticated health probe')
            identity = {'pid':process.pid, 'created_utc':created, 'executable':str(self.executable),
                        'sha256':self.sha256, 'model':model, 'device':device}
            self._live = (process, endpoint, identity, log, kv, args[args.index('--model')+1],
                          load_mode, microbatch, strict_weights, warmup, mtp)
            return endpoint, identity, log
        except BaseException:
            self.stop()
            raise

    def placement(self):
        if self._live is None:
            raise RuntimeError('Native runner has no owned process')
        process, endpoint, identity, log, kv, weights, load_mode, microbatch, strict_weights, warmup, mtp = self._live
        if process.poll() is not None or _process_creation(process) != identity['created_utc']:
            raise RuntimeError('Native runner process identity changed')
        self._verify_listener(endpoint.port, process.pid)
        if self._http(endpoint, '/health') != 200:
            raise RuntimeError('Native runner failed its health check')
        script = (f"$x=@(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory"
                  f" -Filter \"Name LIKE 'pid_{process.pid}_%'\" | Select-Object Name,DedicatedUsage,SharedUsage,TotalCommitted);"
                  " ConvertTo-Json -InputObject $x -Compress")
        rows = json.loads(subprocess.run(
            [r'C:\Program Files\PowerShell\7\pwsh.exe', '-NoProfile', '-NonInteractive', '-Command', script],
            check=True, capture_output=True, text=True, timeout=12).stdout)
        text = log.read_text(encoding='utf-8', errors='replace')
        if warmup is not None:
            verify_screening_profile(text, load_mode, warmup, mtp)
        if load_mode == 'dio' and not re.search(
                rf"\bfile '{re.escape(weights)}' opened with unbuffered I/O", text, re.I):
            raise RuntimeError('Requested direct I/O was not corroborated for the approved weight file')
        nvidia_pid = None
        luid = None
        if identity['device'] == 'CUDA0':
            smi = Path(os.environ['SystemRoot']) / 'System32' / 'nvidia-smi.exe'
            result = subprocess.run([str(smi), '--query-compute-apps=pid', '--format=csv,noheader,nounits'],
                                    capture_output=True,text=True,check=True,timeout=8)
            nvidia_pid = str(process.pid) in {line.strip() for line in result.stdout.splitlines()}
            luid = _rtx_luid()
        log.with_suffix('.gpu.json').write_text(json.dumps(
            {'pid':process.pid,'device':identity['device'],'windows_gpu_process_memory':rows,
             'nvidia_compute_pid_confirmed':nvidia_pid,'cuda_adapter_luid':luid},
            indent=2),encoding='utf-8')
        _verify_placement(identity['device'], text, rows, nvidia_pid, luid,
                          no_host=load_mode == 'dio', strict_weights=strict_weights)
        if not re.search(rf'\bn_ctx_slot\s*=\s*{endpoint.context}\b', text):
            raise RuntimeError('Native runner context differs from the approved profile')
        if not re.search(rf'\bn_ubatch\s*=\s*{microbatch}\b', text):
            raise RuntimeError('Native runner microbatch differs from the approved profile')
        if not re.search(rf'\bK \({kv}\):[^\n]+\bV \({kv}\):', text):
            raise RuntimeError('Native runner KV precision differs from the approved profile')
        if not re.search(r'prompt cache is enabled, size limit: 2048 MiB', text):
            raise RuntimeError('Native runner prompt cache differs from the approved profile')
        self._dedicated_vram = sum(int(row['DedicatedUsage']) for row in rows)
        return dict(identity, ready=True)

    def resident_vram(self, committed_identity):
        live = self._live
        if live is None:
            return None
        process, _, identity, *_ = live
        if process.poll() is not None or dict(identity, ready=True) != committed_identity:
            return None
        allocated = self._dedicated_vram
        return allocated if self._live is live else None

    def exited(self, committed_identity):
        live = self._live
        if live is None:
            return False
        process, _, identity, *_ = live
        return dict(identity, ready=True) == committed_identity and process.poll() is not None

    def stop(self):
        if self.job is not None:
            self.job.close()
            self.job = None
            self._live = None
            self._dedicated_vram = None
        if self.key_file is not None:
            self.key_file.unlink(missing_ok=True)
            self.key_file = None


def _verify_placement(device, text, rows, nvidia_pid=None, luid=None, *, no_host=False, strict_weights=False):
    layers = re.findall(r'offloaded\s+(\d+)/(\d+)\s+layers to GPU', text)
    if not layers or any(loaded == '0' or loaded != total for loaded,total in layers):
        raise RuntimeError('Full native GPU layer placement is unverified')
    for resource in ('model', 'KV'):
        if not re.search(rf'\b{re.escape(device)}\s+{resource} buffer size\b', text):
            raise RuntimeError('Native GPU model or KV placement is unverified')
    if not re.search(rf'mtmd_subcontext: using {re.escape(device)} backend\b', text):
        raise RuntimeError('Native projector placement is unverified')
    if not rows:
        raise RuntimeError('Windows GPU process memory telemetry unavailable')
    dedicated = sum(int(row['DedicatedUsage']) for row in rows)
    shared = sum(int(row['SharedUsage']) for row in rows)
    if is_vulkan_device(device):
        if strict_weights:
            raise RuntimeError('Strict weight placement requires the 27B CUDA device')
        if shared <= 0 or dedicated > 64 * 1024**2:
            raise RuntimeError('Windows GPU counters do not corroborate Intel iGPU placement')
        return
    if device != 'CUDA0':
        raise RuntimeError('Unapproved device in native placement proof')
    assigned = [row for row in rows if luid and row.get('Name','').casefold().endswith('_'+luid)]
    if (nvidia_pid is not True or len(assigned)!=1 or int(assigned[0]['DedicatedUsage'])!=dedicated
            or dedicated<=0):
        raise RuntimeError('Independent RTX process identity or dedicated allocation is unverified')
    cuda, host = [], []
    labels = set()
    for line in text.splitlines():
        if not re.search(r'\b(?:CUDA\d+|CPU(?:_Mapped)?|CUDA_Host)\s+\w+ buffer size',line):
            continue
        allocation = re.search(r'\b(CUDA0|CPU(?:_Mapped)?|CUDA_Host)\s+'
                               r'(model|KV|RS|rotation|compute|output) buffer size\s*=\s*([0-9.]+) MiB\s*$',line)
        if not allocation:
            raise RuntimeError('Native runner reported an unrecognized buffer allocation')
        owner,kind,size = allocation.groups()
        if owner != 'CUDA0' and kind in ('KV','RS','rotation'):
            raise RuntimeError('Native attention or recurrent state appears on the host')
        if strict_weights and owner != 'CUDA0' and kind == 'model':
            raise RuntimeError('Strict 27B model weights appear on the host')
        labels.add((owner,kind))
        (cuda if owner=='CUDA0' else host).append(float(size))
    needed = {('CUDA0',kind) for kind in ('model','KV','RS','compute')}
    needed.update({('CUDA_Host','output'),('CUDA_Host','compute'),('CPU','compute')})
    if no_host and not strict_weights and (('CPU','model') not in labels or ('CUDA_Host','model') in labels):
        raise RuntimeError('27B model pages still use a pinned CUDA host buffer or lack CPU buffer evidence')
    if not needed <= labels or (not strict_weights and not {('CPU','model'),('CPU_Mapped','model')} & labels):
        raise RuntimeError('Native runner buffer accounting is incomplete')
    projector = re.findall(r'\bload_hparams:\s+model size:\s*([0-9.]+) MiB',text)
    if len(projector)!=1:
        raise RuntimeError('Native projector allocation size is unverified')
    cuda.append(float(projector[0]))
    mib = 1024**2
    # The runner prints buffer sizes rounded to 0.01 MiB.
    required = sum(cuda) - .005*len(cuda)
    explained = sum(host) + .005*len(host)
    # The strict direct-I/O benchmark independently verifies that weights and state live on CUDA.
    shared_overhead = 64 if strict_weights and no_host else 0
    if dedicated/mib < required or shared/mib > explained + shared_overhead:
        raise RuntimeError('Windows GPU counters do not corroborate logged RTX and host allocations '
                           f'(dedicated={dedicated/mib:.1f}/{required:.1f} MiB, '
                           f'shared={shared/mib:.1f}/{explained:.1f} MiB)')
    if shared/mib > explained:
        warnings.warn(f'{shared/mib - explained:.1f} MiB of unexplained shared GPU memory', RuntimeWarning)
