"""27B screening cases and measurements through a verified native AWAC gateway."""
import argparse
import hashlib
import http.client
import json
import math
from pathlib import Path
import re
import time

from residency_control import MODEL_27B

FIRST_STRICT_CASE = 'q4_0-8192'


def preliminary_cases():
    settings = (
        ('mapped-q8_0', 'mmap', 'q8_0', True, False),
        ('mapped-q4_0', 'mmap', 'q4_0', True, False),
        ('mapped-f16', 'mmap', 'f16', True, False),
        ('mapped-q8_0-no-warmup', 'mmap', 'q8_0', False, False),
        ('mapped-q8_0-mtp', 'mmap', 'q8_0', True, True),
        ('unmapped-f16', 'none', 'f16', True, False),
        ('unmapped-f16-mtp', 'none', 'f16', True, True),
    )
    return [dict(id=name, context=8192, kv=kv, load_mode=mode, warmup=warmup, mtp=mtp,
                 microbatch=128, strict_weights=False) for name,mode,kv,warmup,mtp in settings]


def strict_cases():
    return [dict(id=f'{kv}-{context}', context=context, kv=kv, load_mode='mmap',
                 warmup=True, mtp=False, microbatch=128, strict_weights=True)
            for kv in ('f16', 'q8_0', 'q4_0') for context in range(8192, 262145, 8192)]


def runner_timings(log):
    clock = r'^(\d+)\.([0-5]\d)\.(\d{3})\.(\d{3}) I srv\s+'
    start = re.findall(clock + r"load_model: loading model '", log, re.M)
    ready = re.findall(clock + r'server_run_i: model loaded\s*$', log, re.M)
    if len(start) != 1 or len(ready) != 1:
        raise RuntimeError('Benchmark runner did not log one model load interval')

    def micros(value):
        minutes, seconds, millis, microseconds = map(int, value)
        return (60 * minutes + seconds) * 1_000_000 + 1_000 * millis + microseconds

    elapsed = micros(ready[0]) - micros(start[0])
    if elapsed <= 0:
        raise RuntimeError('Benchmark runner load timestamps are out of order')
    totals = dict(re.findall(r'\btask (\d+) \| new prompt, [^\n]*\btask\.n_tokens = (\d+)\b', log))
    evaluated = re.findall(r'\btask (\d+) \| prompt eval time =\s*([\d.]+) ms /\s*(\d+) tokens\b', log)[-2:]
    if len(evaluated) != 2 or evaluated[0][0] == evaluated[1][0]:
        raise RuntimeError('Benchmark runner did not log two independent prompt evaluations')
    result = {'runner_model_load_seconds': elapsed / 1_000_000}
    for label, (task, duration, count) in zip(('first_prompt', 'repeat_prompt'), evaluated):
        evaluated_tokens = int(count)
        total = int(totals.get(task, '0'))
        duration_ns = round(float(duration) * 1_000_000)
        if total <= 0 or not 0 <= evaluated_tokens <= total or (label == 'first_prompt' and not evaluated_tokens):
            raise RuntimeError('Benchmark runner prompt log is missing token counts')
        result[label] = {'prompt_tokens_total': total, 'prompt_tokens_evaluated': evaluated_tokens,
                         'prompt_tokens_reused': total - evaluated_tokens, 'prompt_duration_ns': duration_ns,
                         'prompt_tokens_per_second': evaluated_tokens * 1_000_000_000 / duration_ns if duration_ns else None}
    if result['first_prompt']['prompt_tokens_total'] != result['repeat_prompt']['prompt_tokens_total']:
        raise RuntimeError('Benchmark runner prompt sizes changed between requests')
    return result


def strict_report_verified(report):
    if (report.get('benchmark_status') != 'MEASURED_VERIFIED' or report.get('result') != 'PILOT_VERIFIED'
            or report.get('production_preserved') is not True):
        return False
    transitions = report.get('transitions', [])
    if [item.get('profile') for item in transitions] != ['normal', 'large', 'normal']:
        return False
    if any(item.get('state') != 'VERIFIED' for item in transitions):
        return False
    large = transitions[1]
    placements = large.get('committed', {}).get('placements', {})
    if (large.get('benchmark_case') != report.get('selected_case', {}).get('id')
            or set(placements) != {'intel-4b', 'rtx-27b'}
            or any(proof.get('ready') is not True for proof in placements.values())
            or placements['rtx-27b'].get('device') != 'CUDA0'
            or not str(placements['intel-4b'].get('device', '')).startswith('Vulkan')):
        return False
    samples = report.get('resource_samples', [])
    if not samples or any(s.get('windows_low_memory') is not False or s.get('gpu_free_mib', -1) < 4096
                          or not s.get('temperature_c', math.inf) < 85 for s in samples):
        return False
    if not 0 < large.get('native_timings', {}).get('runner_model_load_seconds', 0) < math.inf:
        return False
    prompts = large.get('requests', {}).get(MODEL_27B, {})
    return all(prompts.get(label, {}).get('generation_duration_ns', 0) > 0
               and prompts[label].get('generation_tokens', 0) > 0
               and 0 < prompts[label].get('ttft_seconds', 0) <= prompts[label].get('wall_seconds', 0) < math.inf
               for label in ('first_prompt', 'repeat_prompt'))


def validate_first_strict_report(report, launcher, runtime_approval, model_manifest_digests):
    expected = next(case for case in strict_cases() if case['id'] == FIRST_STRICT_CASE)
    if (report.get('pilot_mode') != 'strict-8k' or report.get('selected_case') != expected
            or report.get('installed_launcher_sha256') != launcher
            or report.get('runtime_approval_sha256') != runtime_approval
            or report.get('model_manifest_digests') != model_manifest_digests
            or not strict_report_verified(report)):
        raise RuntimeError('First strict 8K report does not verify this launcher, runtime, models, and placement')


def summarize_strict_matrix(first_report, first_digest, reports):
    identity = ('installed_launcher_sha256', 'runtime_approval_sha256', 'model_manifest_digests')
    fingerprints = {key: first_report[key] for key in identity}
    validate_first_strict_report(first_report, *fingerprints.values())
    cases = {case['id']: case for case in strict_cases()}
    outcomes = {key: 'NOT_RUN' for key in cases}
    outcomes[FIRST_STRICT_CASE] = 'MEASURED_VERIFIED'
    for report in reports:
        if report.get('pilot_mode') != 'strict-matrix' or report.get('first_strict_report_sha256') != first_digest:
            continue
        case = report.get('selected_case', {})
        key = case.get('id')
        if key not in cases or key == FIRST_STRICT_CASE or case != cases[key]:
            raise ValueError('Matrix report identifies an invalid strict profile')
        if any(report.get(field) != value for field, value in fingerprints.items()):
            raise ValueError(f'Matrix report for {key} uses different runtime or model inputs')
        state = report.get('benchmark_status')
        if state == 'MEASURED_VERIFIED' and not strict_report_verified(report):
            raise ValueError(f'Matrix report for {key} lacks verified measurements')
        if state not in ('FAILED', 'SAFETY_ABORTED', 'MEASURED_VERIFIED'):
            raise ValueError(f'Matrix report for {key} has an invalid terminal state')
        if outcomes[key] != 'NOT_RUN':
            raise ValueError(f'Supply one selected terminal report for {key}')
        outcomes[key] = state
    return {state: [key for key, outcome in outcomes.items() if outcome == state]
            for state in ('MEASURED_VERIFIED', 'FAILED', 'SAFETY_ABORTED', 'NOT_RUN')}


def read_chat(response, started, *, clock=time.monotonic):
    """Measure first visible content and read the runner's final native counters."""
    first_token = None
    fragments = []
    for _ in range(2048):
        line = response.readline(131073)
        if not line:
            break
        if len(line) > 131072:
            raise RuntimeError('Benchmark stream frame exceeded its size limit')
        frame = json.loads(line)
        if frame.get('model') != MODEL_27B or frame.get('error'):
            raise RuntimeError('Benchmark stream did not come from the approved 27B model')
        fragment = frame.get('message', {}).get('content', '')
        if not isinstance(fragment, str):
            raise RuntimeError('Benchmark stream returned invalid content')
        if fragment:
            if first_token is None:
                first_token = clock() - started
            fragments.append(fragment)
        if frame.get('done') is True:
            elapsed = clock() - started
            prompt = frame.get('prompt_eval_count')
            prompt_ns = frame.get('prompt_eval_duration')
            generated = frame.get('eval_count')
            generated_ns = frame.get('eval_duration')
            if (first_token is None or type(prompt) is not int or prompt < 0
                    or type(prompt_ns) is not int or prompt_ns < 0
                    or type(generated) is not int or generated <= 0
                    or type(generated_ns) is not int or generated_ns <= 0):
                raise RuntimeError('Benchmark completion lacks native token counts or timings')
            return {'text': ''.join(fragments), 'ttft_seconds': first_token, 'wall_seconds': elapsed,
                    'prompt_tokens': prompt, 'prompt_duration_ns': prompt_ns,
                    'generation_tokens': generated, 'generation_duration_ns': generated_ns,
                    'generation_tokens_per_second': generated * 1_000_000_000 / generated_ns}
    raise RuntimeError('Benchmark stream ended without a native completion receipt')


def measure_case(address, data_key, case, *, timeout=180):
    """Measure the same prompt twice while the caller monitors GPU and ownership guards."""
    if address[0] != '127.0.0.1':
        raise ValueError('Native screening needs the private AWAC gateway')
    body = {'model':MODEL_27B, 'stream':True, 'think':False,
            'messages':[{'role':'user', 'content':'Count from 1 to 100, using only numerals separated by commas.'}],
            'options':{'num_ctx':case['context'], 'num_predict':96, 'temperature':0, 'seed':42}}
    encoded = json.dumps(body).encode()

    def measure():
        started = time.monotonic()
        conn = http.client.HTTPConnection(*address, timeout=timeout)
        try:
            conn.request('POST', '/api/chat', encoded, {'Authorization':'Bearer ' + data_key,
                                                       'Content-Type':'application/json'})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f'Native benchmark chat returned HTTP {response.status}')
                return read_chat(response, started)
        finally:
            conn.close()

    first = measure()
    if first['prompt_tokens'] <= 0 or first['prompt_duration_ns'] <= 0:
        raise RuntimeError('First benchmark request has no measured prompt evaluation')
    return {'first_prompt': first, 'repeat_prompt': measure()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Summarize strict matrix outcomes from selected pilot result files.')
    parser.add_argument('first_result', type=Path)
    parser.add_argument('matrix_results', type=Path, nargs='*')
    args = parser.parse_args()
    first = args.first_result.read_bytes()
    reports = (json.loads(path.read_bytes()) for path in args.matrix_results)
    outcomes = summarize_strict_matrix(json.loads(first), hashlib.sha256(first).hexdigest(), reports)
    print(json.dumps(outcomes, indent=2))
