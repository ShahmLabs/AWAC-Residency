"""Guarded live native transition check with production fenced by AWAC."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
import ctypes as C
from ctypes import wintypes
from datetime import datetime
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile

import hybrid as h
import migrate as m
import benchmark as b
from preflight import controller_fence
from control_http import ControlServer
from gateway import Gateway
from interlock import acquire
from native_27b_benchmark import (FIRST_STRICT_CASE, measure_case, preliminary_cases, runner_timings, strict_cases,
                                  validate_first_strict_report)
from native_chat import MODEL_4B
from native_endpoint import NativeChatEndpoints
from native_runner import NativeRunner
from recovery10 import retry_guard
from renewal import Renewal
from residency_client import ResidencyClient
from residency_control import MODEL_27B, ResidencyControl
from residency_journal import ResidencyJournal
from residency_inputs import model_files, protect_inputs, safe_relative, verify_input
from residency_requests import ResidencyRequests
from residency_transition import crashed_backends, handoff_profile, recover_backends, stop_owned, switch_profile


def verified_installed_launcher():
    from activate_native_fenced import (ACCEPTANCE_LEDGER, ACCEPTANCE_READY_PIN, ADAPTER_LEDGER, ADAPTER_READY_PIN,
                                        DASHBOARD_LEDGER, DASHBOARD_READY_PIN,
                                        IMAGE_LEDGER, IMAGE_MANIFEST_PIN, IMAGE_READY_PIN, LEDGER, LIVE, RELAY_PIN, READY_PIN)
    from relay_projection import verify

    benchmark_pin = os.environ.get('AWAC_BENCHMARK_MANIFEST')
    if benchmark_pin:
        receipt = m.pipe('native-benchmark-launcher')
        launcher = receipt.get('launcher_sha256')
        h.need(receipt.get('benchmark_manifest_sha256') == benchmark_pin and h.sha(LIVE).upper() == launcher,
               'Protected benchmark controller identity changed')
        verify(IMAGE_MANIFEST_PIN, native=True, immutable=True)
        return launcher

    for immutable, ledger, launcher, manifest in (
            (True, DASHBOARD_LEDGER, DASHBOARD_READY_PIN, IMAGE_MANIFEST_PIN),
            (True, ADAPTER_LEDGER, ADAPTER_READY_PIN, IMAGE_MANIFEST_PIN),
            (True, ACCEPTANCE_LEDGER, ACCEPTANCE_READY_PIN, IMAGE_MANIFEST_PIN),
            (True, IMAGE_LEDGER, IMAGE_READY_PIN, IMAGE_MANIFEST_PIN),
            (False, LEDGER, READY_PIN, RELAY_PIN)):
        if not ledger.is_file():
            continue
        receipt = json.loads(ledger.read_text(encoding='utf-8'))
        if (receipt['phase'], receipt['ready_launcher'], receipt['manifest']) != ('NativeInstalledFenced', launcher, manifest):
            continue
        if h.sha(LIVE).upper() != launcher:
            continue
        verify(manifest, native=True, immutable=immutable)
        return launcher
    raise RuntimeError('No authenticated fenced launcher deployment matches the installed controller')


def catalog_metadata(manifests):
    conn = http.client.HTTPConnection('127.0.0.1', 11434, timeout=8)
    try:
        conn.request('GET', '/api/tags')
        response = conn.getresponse()
        payload = response.read(65537)
        h.need(response.status == 200 and len(payload) <= 65536, 'Protected catalog did not respond')
    finally:
        conn.close()
    tags = {row['name']:row for row in json.loads(payload)['models']}
    result = {}
    for model, (relative, windows_manifest) in manifests.items():
        installed = json.loads(m.docker('exec', h.CID, 'cat', '/root/.ollama/models/' + relative, timeout=10))
        h.need(installed == windows_manifest, 'Docker catalog does not match approved native manifest')
        row = tags[model]
        # Ollama reports the config blob and content layers, excluding nested manifests.
        model_size = windows_manifest['config']['size'] + sum(
            layer['size'] for layer in windows_manifest['layers']
            if layer['mediaType'] != 'application/vnd.docker.distribution.manifest.v2+json'
        )
        h.need(row['model'] == model and re.fullmatch(r'[a-f0-9]{64}', row['digest'])
               and row['size'] == model_size
               and isinstance(row['details'], dict), 'Protected catalog metadata does not match approved model')
        result[model] = {key:row[key] for key in ('name', 'model', 'size', 'digest', 'details')}
    return result


def private_ports(count):
    listeners = [socket.socket() for _ in range(count)]
    try:
        for listener in listeners:
            listener.bind(('127.0.0.1', 0))
        return [listener.getsockname()[1] for listener in listeners]
    finally:
        for listener in listeners:
            listener.close()


def verify_scheduler_identity():
    rows = json.loads(m.ps(r"""$t=@(Get-ScheduledTask -TaskPath '\' -TaskName 'Custom - AWAC - Controller','Custom - AWAC - Controller Recovery Watchdog' |
    ForEach-Object { [pscustomobject]@{Name=$_.TaskName;Enabled=$_.Settings.Enabled;State=[string]$_.State;
        User=$_.Principal.UserId;RunLevel=[string]$_.Principal.RunLevel;
        Actions=@($_.Actions | Select-Object Execute,Arguments)} })
    ConvertTo-Json -InputObject $t -Depth 5 -Compress"""))
    expected = {
        m.controller: ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File '
                       r'"C:\Program Files\AWAC\Start-AWACController.ps1"', {'Running'}),
        m.watchdog: ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File '
                     r'"C:\Program Files\AWAC-Recovery-V6\Watch-Controller.ps1"', {'Ready','Running'}),
    }
    h.need(len(rows)==len(expected) and {row['Name'] for row in rows}==expected.keys(),
           'AWAC scheduler task inventory mismatch')
    for row in rows:
        args,states=expected[row['Name']]
        h.need(row['Enabled'] is True and row['State'] in states and row['RunLevel']=='Highest'
               and row['User'] in ('SYSTEM',r'NT AUTHORITY\SYSTEM','S-1-5-18')
               and row['Actions']==[{'Execute':r'C:\Program Files\PowerShell\7\pwsh.exe','Arguments':args}],
               'AWAC scheduler identity mismatch: '+row['Name'])
    return rows


def chat(address, model, report, data_key, denied_code=None, timeout=60):
    started = time.monotonic()
    conn = http.client.HTTPConnection(*address, timeout=timeout)
    body = {'model': model, 'messages': [{'role':'user','content':'Count from 1 to 30.'}],
            'stream': False, 'think': False, 'options': {'num_predict': 24, 'temperature': 0}}
    try:
        conn.request('POST', '/api/chat', json.dumps(body),
                     {'Content-Type':'application/json', 'Authorization':'Bearer '+data_key})
        response = conn.getresponse()
        result = json.loads(response.read(65537))
        if denied_code is not None:
            h.need(response.status == 503 and result.get('code') == denied_code,
                   'Native gateway did not return the expected admission denial')
            report.update(status=response.status, code=result['code'])
            return
        report.update(status=response.status, elapsed_seconds=round(time.monotonic()-started,3),
                      model=result.get('model'), done=result.get('done'),
                      content_present=bool(result.get('message',{}).get('content')))
        h.need(response.status == 200 and report['model'] == model and report['done'] is True
               and report['content_present'], 'Native chat acceptance failed')
    finally:
        conn.close()


def stream_4b(address, data_key):
    started = time.monotonic()
    conn = http.client.HTTPConnection(*address, timeout=65)
    body = {'model': MODEL_4B, 'messages': [{'role': 'user', 'content':
             'Write the integers 1 through 300, separated by commas, without any commentary.'}],
            'stream': True, 'think': False, 'options': {'num_predict': 512, 'temperature': 0}}
    try:
        conn.request('POST', '/api/chat', json.dumps(body),
                     {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + data_key})
        response = conn.getresponse()
        h.need(response.status == 200, 'The outgoing RTX 4B stream was denied')
        chunks, done = 0, False
        while line := response.readline(65537):
            frame = json.loads(line)
            h.need(frame.get('model') == MODEL_4B, '4B stream model identity changed')
            chunks += bool(frame.get('message', {}).get('content'))
            done = frame.get('done') is True
            if done:
                break
        h.need(done and chunks > 0, 'The outgoing RTX 4B stream did not finish')
        return {'status': response.status, 'content_chunks': chunks, 'done': done,
                'elapsed_seconds': round(time.monotonic() - started, 3)}
    finally:
        conn.close()


def docker_chat(port, model, report, data_key, container, digest):
    # The existing Docker gateway launches one short-lived client. The private
    # bearer travels in stdin and is absent from command arguments and evidence.
    probe = """
import http.client, json, sys, time
spec = json.load(sys.stdin)
model = spec['model']
prompt = 'Reply with exactly the word READY.'
messages = [{'role': 'user', 'content': prompt}]
raw = 'A common greeting is hello. Another common greeting is'
tests = [
    ('/v1/chat/completions', {'messages': messages}, False, 401),
    ('/api/chat', {'messages': messages, 'think': False, 'options': {'temperature': 0, 'num_predict': 20}}, True, 200),
    ('/api/generate', {'prompt': prompt, 'think': False, 'options': {'temperature': 0, 'num_predict': 20}}, True, 200),
    ('/api/generate', {'prompt': raw, 'raw': True, 'options': {'temperature': 0, 'num_predict': 20}}, True, 200),
    ('/api/generate', {'prompt': raw, 'raw': True, 'stream': True, 'options': {'temperature': 0, 'num_predict': 20}}, True, 200),
    ('/v1/completions', {'prompt': raw, 'temperature': 0, 'max_tokens': 20}, True, 200),
    ('/v1/chat/completions', {'messages': messages, 'temperature': 0, 'max_tokens': 512}, True, 200),
    ('/v1/chat/completions', {'messages': messages, 'temperature': 0, 'max_tokens': 512, 'stream': True}, True, 200),
    ('/api/ps', {}, True, 200),
    ('/api/embed', {'input': 'hello'}, True, 400),
]
result = []
for path, fields, authorized, expected in tests:
    conn = http.client.HTTPConnection('host.docker.internal', spec['port'], timeout=65)
    headers = {'Content-Type': 'application/json'}
    if authorized:
        headers['Authorization'] = 'Bearer ' + spec['key']
    body = dict({'model': model, 'stream': False}, **fields)
    start = time.monotonic()
    try:
        conn.request('GET' if path == '/api/ps' else 'POST', path,
                     None if path == '/api/ps' else json.dumps(body), headers)
        response = conn.getresponse()
        item = {'route': path, 'authenticated': authorized, 'status': response.status,
                'stream': body['stream'], 'elapsed_seconds': round(time.monotonic() - start, 3)}
        if response.status == 200 and path == '/api/ps':
            payload = json.loads(response.read(1048576))
            row, = payload['models']
            item.update(model_alias=row['model'] == model, digest_matches=row['digest'] == spec['digest'],
                        context_length=row['context_length'], size_vram=row['size_vram'])
            valid = item['model_alias'] and item['digest_matches'] and row['context_length'] == 32768 and row['size_vram'] > 0
        elif response.status == 200 and body['stream']:
            content, models, done = False, set(), False
            while line := response.readline(1048576):
                if path == '/api/generate':
                    frame = json.loads(line)
                    models.add(frame['model'])
                    content |= bool(frame['response'])
                    done |= frame['done'] is True
                    continue
                if not line.startswith(b'data: '):
                    continue
                data = line[6:].strip()
                if data == b'[DONE]':
                    done = True
                    break
                frame = json.loads(data)
                if 'model' in frame:
                    models.add(frame['model'])
                content |= any(bool(choice.get('delta', {}).get('content')) for choice in frame.get('choices', []))
            item.update(model_alias=models == {model}, content_present=content, done=done)
            valid = all(item[k] is True for k in ('model_alias', 'content_present', 'done'))
        else:
            payload = json.loads(response.read(1048576))
            if response.status == 200:
                choice = (payload.get('choices') or [{}])[0]
                content = payload.get('response') or payload.get('message', {}).get('content') or choice.get('message', {}).get('content') or choice.get('text')
                item.update(model_alias=payload.get('model') == model, content_present=bool(content),
                            done=payload.get('done') is True or bool(choice.get('finish_reason')))
                valid = all(item[k] is True for k in ('model_alias', 'content_present', 'done'))
            else:
                item['code'] = payload.get('code')
                valid = item['code'] == ('EMBEDDING_UNSUPPORTED' if authorized else 'AUTH_REQUIRED')
        item['verified'] = response.status == expected and valid
        result.append(item)
    finally:
        conn.close()
print(json.dumps(result))
"""
    h.need(re.fullmatch(r'[a-f0-9]{64}', container) is not None, 'Docker gateway identity missing')
    result = subprocess.run(['docker.exe', '--context', 'desktop-linux', 'exec', '-i', container,
                             'python', '-c', probe],
                            input=json.dumps({'port': port, 'model': model, 'key': data_key, 'digest':digest}),
                            capture_output=True, check=True, text=True, timeout=280)
    report['container'] = container
    report['checks'] = json.loads(result.stdout)
    h.need(len(report['checks']) == 10 and all(test['verified'] for test in report['checks']),
           'Docker gateway native API compatibility check failed')


@contextmanager
def windows_memory_pressure():
    kernel = C.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateMemoryResourceNotification
    create.argtypes, create.restype = [C.c_int], wintypes.HANDLE
    query = kernel.QueryMemoryResourceNotification
    query.argtypes, query.restype = [wintypes.HANDLE, C.POINTER(wintypes.BOOL)], wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
    handle = create(0)  # LowMemoryResourceNotification
    if not handle:
        raise C.WinError(C.get_last_error())

    def low():
        pressure = wintypes.BOOL()
        if not query(handle, C.byref(pressure)):
            raise C.WinError(C.get_last_error())
        return bool(pressure.value)

    try:
        yield low
    finally:
        close(handle)


def exercise(out, private, executable, files, owner, mode, gateway_container, metadata,
             benchmark_case=None, low_memory=None):
    watch = mode == 'watch-dio'
    direct_io = mode in ('transition-dio', 'watch-dio')
    if direct_io or benchmark_case is not None:
        mode = 'transition'
    key = secrets.token_bytes(32)
    data_key = secrets.token_hex(32)
    control = ResidencyControl(key)
    hash_exe = h.sha(executable)
    journal = ResidencyJournal(private / 'residency.json', str(executable), hash_exe)
    runners = {}
    endpoints = NativeChatEndpoints(control, {}, timeout=240 if benchmark_case is not None else 60, large_requested=lambda: journal.large_requested(),
                                    snapshot=lambda: journal.active(), runners=runners, metadata=metadata)
    api = Gateway(control.gate, ('127.0.0.1', 1), native_chat=endpoints, data_key=data_key)
    commands = ControlServer(control)
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (api,commands)]
    renewal = Renewal(ResidencyClient(commands.server_address, key), lambda: True)
    requests = None
    stream_pool = ThreadPoolExecutor(max_workers=1) if watch else None
    last_guard = 0.0

    def check(force=False):
        nonlocal last_guard
        sample = h.sample()
        record_sample(sample)
        if force or time.monotonic() - last_guard >= 15:
            if benchmark_case is None:
                h.require_case_headroom({**sample, **h.wsl_sample()})
            h.guard()
            last_guard = time.monotonic()
            sample = h.sample()
            record_sample(sample)
        return sample['gpu_free_mib']

    def record_sample(sample):
        row = {'elapsed_seconds': round(time.monotonic() - h.T, 3),
               **{key: sample[key] for key in ('gpu_free_mib', 'temperature_c', 'host_available_mib',
                                              'host_commit_available_mib')}}
        if low_memory is not None:
            row.update({key: value for key, value in sample.items() if key.startswith('pcie_')})
            row['windows_low_memory'] = low_memory()
        h.R.setdefault('resource_samples', []).append(row)
        h.safety(sample)
        if row.get('windows_low_memory'):
            raise h.SafetyBlock('Windows signaled low physical memory')

    baseline = retry_guard(lambda: check(True), controller_fence, h.log)

    def verify_idle():
        retry_guard(lambda: check(True), controller_fence, h.log)
        return not h.windows_gpu_processes() and all(
            check() >= baseline - 512 for _ in range(3))

    def verify_release(retired, serving):
        retry_guard(lambda: check(True), controller_fence, h.log)
        placements = serving['placements']
        expected_pids = {proof['pid'] for proof in placements.values()}
        if {row['ProcessId'] for row in h.windows_gpu_processes()} != expected_pids:
            return False
        if any(runners[backend].resident_vram(proof) is None for backend,proof in placements.items()):
            return False
        return not retired.startswith('rtx-') or all(check() >= baseline - 512 for _ in range(3))

    try:
        settings = {}
        for backend,port in zip(('rtx-4b','intel-4b','rtx-27b'),private_ports(3)):
            intel = backend == 'intel-4b'
            dll = executable.parent / ('vulkan/ggml-vulkan.dll' if intel else 'cuda_v13/ggml-cuda.dll')
            h.no_reparse(dll)
            runners[backend] = NativeRunner(executable, dll, hash_exe, h.sha(dll), private)
            large = backend == 'rtx-27b'
            settings[backend] = {**files['27b' if large else '4b'], 'port':port,
                                 'context':8192 if large else 32768, 'kv':'q4_0' if large else 'f16',
                                 'load_mode':'dio' if large and direct_io else 'mmap',
                                 'microbatch':128 if large and watch else 512,
                                 'check':check}
            if large and benchmark_case is not None:
                settings[backend].update({key: value for key, value in benchmark_case.items() if key != 'id'})
        for thread in threads:
            thread.start()
        renewal.start()

        def switch(profile, correlation_id, lease_seconds=None, *, restart=False):
            return switch_profile(journal, renewal, endpoints, runners, settings, profile,
                                  owner, correlation_id, verify_idle, check, lease_seconds=lease_seconds,
                                  recovery=restart)

        def verify_recovery(backend, pool):
            previous = journal.active()
            placements = previous['placements']
            model = placements[backend]['model']
            entry = {'backend': backend, 'old_pid': placements[backend]['pid'], 'stages': []}
            h.R.setdefault('runner_recovery', []).append(entry)
            h.log(f'  verifying owned runner recovery: {backend}')
            process = runners[backend].job.proc
            h.need(process.pid == entry['old_pid'] and process.poll() is None,
                   'Crash simulation requires a committed live pilot job handle')
            process.kill()
            process.wait(timeout=10)

            def recover(desired, report):
                def observe(stage):
                    report(stage)
                    h.need(renewal.client.command('status')['admitting'], 'Gateway admission closed during recovery')
                    entry['stages'].append(stage)
                    h.dump(out/'progress.json', h.R)

                return recover_backends(journal, renewal, endpoints, runners, settings, desired,
                                        verify_release, check, observe)

            operation = requests.watch(lambda desired: crashed_backends(journal.active(), endpoints, runners, desired),
                                       recover)
            h.need(operation is not None, 'AWAC did not queue an owned runner recovery')
            unaffected = [proof['model'] for name, proof in placements.items() if name != backend]
            if unaffected:
                entry['unaffected'] = {}
                surviving_call = pool.submit(chat, api.server_address, unaffected[0], entry['unaffected'], data_key)
            current = operation.result(170)
            entry['new_pid'] = current['placements'][backend]['pid']
            h.need(current['placements'][backend] != placements[backend] and current['profile'] == previous['profile']
                   and current.get('leases') == previous.get('leases')
                   and all(proof == current['placements'][name] for name, proof in placements.items() if name != backend),
                   'Runner recovery changed the surviving placement or authorized lease')
            if unaffected:
                surviving_call.result(65)
            entry['restored'] = {}
            chat(api.server_address, model, entry['restored'], data_key)
            entry['verified'] = True
            h.dump(out/'progress.json', h.R)

        normal = ('normal', (MODEL_4B,))
        stages = {'transition':[normal, ('large', (MODEL_4B, MODEL_27B)), normal],
                  'recovery':[normal, normal], 'gateway':[normal]}[mode]
        for index,(profile, models) in enumerate(stages,1):
            item = {'profile':profile,'state':'STARTED','requests':{}}
            h.R.setdefault('transitions', []).append(item)
            h.log(f'[{index}/{len(stages)}] Guarded native {profile} transition')
            h.dump(out/'progress.json', h.R)
            if mode == 'recovery' and index == 2:
                h.need(renewal.close(), 'The prior native gateway did not drain')
                item['interrupted_epoch'] = journal.begin('large', owner, 'interrupted')
                stop_owned(runners.values())
                journal = ResidencyJournal(journal.path, str(executable), hash_exe)
                h.need(journal.active() is None, 'Reloaded journal trusted stale readiness')
                item['recovery_fence'] = {}
                chat(api.server_address, MODEL_4B, item['recovery_fence'], data_key, 'AI_MAINTENANCE')
                item['committed'] = switch('normal', 'restart-recovery', restart=True)
                h.need(item['committed']['recovered_epoch'] == item['interrupted_epoch'],
                       'Restart recovery did not supersede the interrupted epoch')
            elif mode == 'transition' and index > 1:
                item['trigger'] = 'authorized 27B inference request' if profile == 'large' else '27B unload command'
                item['handoff'] = []
                outgoing_stream = None

                def run_handoff(target, report_stage):
                    return handoff_profile(journal, renewal, endpoints, runners, settings,
                                           target, owner, f'pilot-{index}', verify_release,
                                           check, progress=lambda stage: progress(stage, report_stage))

                def progress(stage, report_stage):
                    nonlocal outgoing_stream
                    report_stage(stage)
                    if watch and profile == 'large' and stage == 'route:intel':
                        outgoing_stream = stream_pool.submit(stream_4b, api.server_address, data_key)
                        deadline = time.monotonic() + 8
                        while not endpoints._inflight['rtx-4b']:
                            h.need(time.monotonic() < deadline and not outgoing_stream.done(),
                                   'No active RTX 4B stream was observed before the Intel commit')
                            time.sleep(.02)
                    if outgoing_stream is not None and stage == 'drain:rtx-4b':
                        h.need(endpoints._inflight['rtx-4b'] > 0, 'The RTX 4B stream did not span the route commit')
                    if outgoing_stream is not None and stage == 'release:rtx-4b':
                        item['outgoing_4b_stream'] = outgoing_stream.result(timeout=5)
                    status = renewal.client.command('status')
                    h.need(status['admitting'], '4B admission closed during the ordered handoff')
                    h.log(f'  {stage}')
                    entry = {'stage':stage, 'admitting':status['admitting'],
                             'active':status['active'], 'elapsed_seconds':round(time.monotonic()-h.T,3)}
                    if stage.startswith('route:'):
                        entry['native_pids'] = [p['ProcessId'] for p in h.windows_gpu_processes()]
                    item['handoff'].append(entry)
                    h.dump(out/'progress.json', h.R)

                if requests is None:
                    requests = ResidencyRequests(run_handoff, lambda: control.permits() and journal.active() is not None)
                    endpoints.requests = requests
                    endpoints.large_context = settings['rtx-27b']['context']
                else:
                    item['command_receipt'] = requests.command('residency-unload')
                    requests.future.result(timeout=180)
                    item['committed'] = journal.active()
                    item['unloaded_status'] = requests.status()
                    h.need(not item['unloaded_status']['desired'] and item['unloaded_status']['state'] == 'unloaded'
                           and not journal.large_requested(), '27B was not deliberately unloaded')
            else:
                item['committed'] = switch(profile, f'pilot-{index}')
            max_active = 0
            with ThreadPoolExecutor(max_workers=len(models)) as pool:
                for model in models:
                    item['requests'][model] = {}
                if mode == 'gateway':
                    pending = [pool.submit(docker_chat, api.server_port, MODEL_4B, item['requests'][MODEL_4B],
                                           data_key, gateway_container, metadata[MODEL_4B]['digest'])]
                elif mode == 'transition' and profile == 'large':
                    if benchmark_case is None:
                        large_call = pool.submit(chat, api.server_address, MODEL_27B, item['requests'][MODEL_27B],
                                                 data_key, timeout=230)
                    else:
                        # This executor is sampled by the existing guarded request loop.
                        large_call = pool.submit(measure_case, api.server_address, data_key, benchmark_case, timeout=300)
                    deadline = time.monotonic() + 185
                    while requests.status()['state'] != 'loaded':
                        if benchmark_case is not None and requests.status()['state'] == 'failed':
                            requests.future.result(timeout=5)
                        if large_call.done():
                            large_call.result()
                            raise RuntimeError('The first 27B chat finished without committing residency')
                        h.need(time.monotonic() < deadline, 'Waiting for request-driven residency timed out')
                        time.sleep(.1)
                    item['committed'] = journal.active()
                    h.need(item['committed']['leases'][f'pilot-{index}']['expires'] is None,
                           '27B residency unexpectedly has a timeout')
                    pending = [large_call, pool.submit(chat, api.server_address, MODEL_4B,
                                                       item['requests'][MODEL_4B], data_key)]
                else:
                    pending = [pool.submit(chat,api.server_address,model,item['requests'][model],data_key)
                               for model in models]
                try:
                    while not all(future.done() for future in pending):
                        max_active = max(max_active,renewal.client.command('status')['active'])
                        check()
                        time.sleep(.15)
                    for future in pending: future.result()
                    if benchmark_case is not None and profile == 'large':
                        runner = runners['rtx-27b']
                        h.need(runner.placement() == item['committed']['placements']['rtx-27b'],
                               'Post-request 27B benchmark placement changed')
                        item['benchmark_case'] = benchmark_case['id']
                        item['first_prompt_includes_residency_load'] = True
                        log = runner.key_file.with_suffix('.log').read_text(encoding='utf-8', errors='replace')
                        item['native_timings'] = runner_timings(log)
                        item['requests'][MODEL_27B].update(large_call.result())
                except BaseException as exc:
                    # Stop owned compute before executor shutdown waits for the HTTP requests.
                    renewal.stop.set()
                    try:
                        try:
                            renewal.close()
                        finally:
                            with control.lock:
                                control.enabled = False
                                control.expires = 0
                                control.gate.drain(0)
                            stop_owned(runners.values())
                    except Exception as recovery:
                        exc.add_note('Emergency native cleanup requires reconciliation: ' + type(recovery).__name__)
                    raise
            item['max_active'] = max_active
            h.need(max_active >= len(models),'Expected native request overlap not observed')
            item['state'] = 'VERIFIED'
            h.dump(out/'progress.json', h.R)
            if watch and index in (2, 3):
                with ThreadPoolExecutor(max_workers=1) as recovery_clients:
                    for backend in (('rtx-27b', 'intel-4b') if index == 2 else ('rtx-4b',)):
                        verify_recovery(backend, recovery_clients)
    finally:
        # The local gate also covers cleanup if a signed control reply was lost.
        try:
            if requests is not None:
                requests.close()
            if stream_pool is not None:
                stream_pool.shutdown(wait=True, cancel_futures=True)
            if renewal.thread is not None:
                renewal.shutdown()
        finally:
            try:
                with control.lock:
                    control.enabled = False
                    control.expires = 0
                h.need(control.gate.drain(75), 'Pilot shutdown timed out waiting for active requests')
                for server,thread in zip((api,commands),threads):
                    if thread.is_alive(): server.shutdown()
                    server.server_close()
                    if thread.is_alive(): thread.join(5)
            finally:
                stop_owned(runners.values())


def main():
    mode = sys.argv[2] if len(sys.argv) > 2 else 'transition'
    h.need(mode in ('recovery', 'transition', 'transition-dio', 'watch-dio', 'gateway',
                    'strict-8k', 'strict-matrix', 'preliminary-8k'),
           'Unknown native residency pilot mode')
    benchmark_case = None
    catalogue = []
    if mode in ('preliminary-8k', 'strict-8k', 'strict-matrix'):
        catalogue = preliminary_cases() if mode == 'preliminary-8k' else strict_cases()
        if mode == 'strict-matrix':
            h.need(len(sys.argv) == 6 and re.fullmatch(r'[a-fA-F0-9]{64}', sys.argv[5]),
                   'Strict matrix needs a case ID, first strict 8K result file and its SHA256')
            case_id = sys.argv[3]
            h.need(case_id != FIRST_STRICT_CASE, 'Use strict-8k for the initial placement check')
        elif mode == 'strict-8k':
            h.need(len(sys.argv) == 3, 'Strict 8K uses the initial Q4_0 profile')
            case_id = FIRST_STRICT_CASE
        else:
            h.need(len(sys.argv) == 4, 'Preliminary screening needs one exact case ID')
            case_id = sys.argv[3]
        benchmark_case = next((case for case in catalogue if case['id'] == case_id), None)
        h.need(benchmark_case is not None, 'Select an approved benchmark case')
    out=Path(sys.argv[1])/('AWAC-Native-Residency-Pilot-Evidence-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    out.mkdir()
    h.OUT=out
    h.R['pilot']=True
    h.R['pilot_mode']=mode
    h.R['regular_27b_benchmark'] = benchmark_case is not None
    if benchmark_case is not None:
        h.R['planned_cases'] = [case['id'] for case in catalogue]
        h.R['selected_case'] = benchmark_case
        h.R['benchmark_status'] = 'NOT_RUN'
    try:
        h.need(C.windll.shell32.IsUserAnAdmin(),'Run from the elevated PowerShell session')
        sys.path.insert(0,str(m.root))
        from win_pipe import API
        api=API()
        h.no_reparse(h.BASE)
        private=m.state/out.name
        h.no_reparse(private)
        h.NV=b.Pcie()
        with acquire(api,C.get_last_error,C.c_void_p(-1).value,h.R.setdefault('interlock',{})):
            h.CID=m.inspect()['Id']
            b.CID=h.CID
            original=m.identities()
            launcher_sha = verified_installed_launcher()
            h.R['installed_launcher_sha256'] = launcher_sha
            if benchmark_case is not None and not os.environ.get('AWAC_BENCHMARK_MANIFEST'):
                from activate_native_fenced import DASHBOARD_READY_PIN
                h.need(launcher_sha == DASHBOARD_READY_PIN,
                       'Native screening requires the reviewed recovery-capable launcher')
            retry_guard(lambda: h.guard(True, verified_launcher_sha256=launcher_sha), controller_fence, h.log)
            h.R['scheduler_before']=verify_scheduler_identity()
            h.need(not h.windows_gpu_processes(),'Existing Windows Ollama process')
            config=Path.home()/'.wslconfig'
            before=h.sha(config) if config.is_file() else None
            try:
                private.mkdir()
                rules=json.loads(m.ps(
                    r"$a=Get-Acl -LiteralPath '"+str(private).replace("'","''")+
                    r"';$r=@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | "
                    r"ForEach-Object {$_.IdentityReference.Value}); ConvertTo-Json -InputObject $r -Compress"))
                h.need(len(rules)==2 and set(rules)=={'S-1-5-18','S-1-5-32-544'},
                       'Pilot credentials directory is not restricted to SYSTEM and administrators')
                if benchmark_case is None:
                    h.wait_for_headroom(h.R,seconds=30)
                h.log('Read-locking the approved shared native runtime and verifying model inputs')
                with ExitStack() as model_locks:
                    protect=protect_inputs(api,model_locks)
                    launcher=m.root/'Start-AWACController.ps1'
                    protect(launcher)
                    pins=re.findall(r"(?m)^    native_approval = '([A-F0-9]{64})'\s*$",
                                    launcher.read_text(encoding='utf-8-sig'))
                    h.need(len(pins)==1,'Installed launcher does not pin a native runtime approval')
                    approved=m.state/'native-residency'
                    approval=verify_input(approved/'approved.json',pins[0],protect)
                    runtime_files=json.loads(approval.read_text(encoding='utf-8'))['runtime_files']
                    runtime=approved/'runtime'
                    for name,digest in runtime_files.items():
                        verify_input(runtime/safe_relative(name),digest,protect)
                    executable=runtime/'llama-server.exe'
                    h.R['runtime_approval_sha256']=pins[0]
                    inventory=json.loads(m.journal.read_text(encoding='utf-8-sig'))['source_models']
                    prefix='manifests/registry.ollama.ai/'
                    files, manifests = {}, {}
                    for size, model, tag in [('4b',MODEL_4B,'library/qwen3.5/4b-q4_K_M'),
                                             ('27b',MODEL_27B,'huihui_ai/Qwen3.8-abliterated/latest')]:
                        relative = prefix + tag
                        files[size], manifest = model_files(h.BASE / 'models', relative, inventory, protect)
                        manifests[model] = relative, manifest
                    metadata = catalog_metadata(manifests)
                    if benchmark_case is not None:
                        digests = {model: metadata[model]['digest'] for model in manifests}
                        h.R['model_manifest_digests'] = digests
                        if mode == 'strict-matrix':
                            with Path(sys.argv[4]).open('rb') as input_file:
                                proof = input_file.read(8 * 1024 * 1024 + 1)
                            digest = hashlib.sha256(proof).hexdigest()
                            h.need(len(proof) <= 8 * 1024 * 1024 and digest == sys.argv[5].lower(),
                                   'First strict 8K result file failed its pinned digest or size check')
                            validate_first_strict_report(json.loads(proof), launcher_sha, pins[0], digests)
                            h.R['first_strict_report_sha256'] = digest
                        h.R['benchmark_status'] = 'STARTED'
                    pressure = windows_memory_pressure() if benchmark_case is not None else nullcontext()
                    with pressure as low_memory:
                        exercise(out,private,executable,files,api.process_sid(),mode,original['awac-gateway'],metadata,
                                 benchmark_case, low_memory)
                h.R['result']='PILOT_VERIFIED'
            finally:
                for index,log in enumerate(sorted(private.glob('runner-*.log')),1):
                    raw=log.read_text(encoding='utf-8',errors='replace')
                    redacted=re.sub(r'(?i)(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])','[redacted]',raw)
                    (out/f'runner-{index}.log').write_text(redacted,encoding='utf-8')
                    counters=log.with_suffix('.gpu.json')
                    if counters.is_file():
                        shutil.copyfile(counters,out/f'runner-{index}.gpu.json')
                retry_guard(lambda: h.guard(True, verified_launcher_sha256=launcher_sha), controller_fence, h.log)
                h.R['scheduler_after']=verify_scheduler_identity()
                h.need(m.identities()==original,'Production container identity drift')
                h.need(not h.windows_gpu_processes(),'Owned runner cleanup could not be verified')
                h.need((h.sha(config) if config.is_file() else None)==before,'WSL config changed externally')
                h.R['production_preserved']=True
                if h.R['result'] == 'PILOT_VERIFIED' and benchmark_case is not None:
                    h.R['benchmark_status'] = 'MEASURED_VERIFIED'
    except BaseException as exc:
        h.R['result']='BLOCKED_OR_PARTIAL'
        h.R['error']=type(exc).__name__+': '+str(exc)[:900]
        if h.R.get('benchmark_status') == 'STARTED':
            h.R['benchmark_status'] = 'SAFETY_ABORTED' if isinstance(exc, h.SafetyBlock) else 'FAILED'
        h.log(h.R['error'])
    finally:
        if h.NV: h.NV.close()
        h.R['elapsed_seconds']=round(time.monotonic()-h.T,2)
        h.dump(out/'result.json',h.R)
        archive=out.with_suffix('.zip')
        with zipfile.ZipFile(archive,'x',zipfile.ZIP_DEFLATED) as bundle:
            for file in out.iterdir():
                if file.is_file(): bundle.write(file,file.name)
        print('RESULT: '+h.R['result'],flush=True)
        print('REPORT: '+str(archive),flush=True)
        print('SHA256: '+h.sha(archive),flush=True)
    return 0 if h.R['result']=='PILOT_VERIFIED' else 2


if __name__ == '__main__':
    sys.exit(main())
