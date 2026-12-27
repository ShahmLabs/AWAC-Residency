"""Run the approved screening pilot as one AWAC-owned Windows job."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import time

from benchmark_requests import CASES, OUTCOMES
from native_27b_benchmark import (FIRST_STRICT_CASE, preliminary_cases, strict_cases, strict_report_verified,
                                  validate_first_strict_report)
from native_job import Job
from residency_inputs import no_reparse, protect_inputs, sha, verify_input


PRELIMINARY = frozenset(case['id'] for case in preliminary_cases())
PROFILES = {case['id']: case for case in preliminary_cases() + strict_cases()}
_RUN_PILOT = ('import runpy,sys; from pathlib import Path; '
              'p=Path(sys.argv[1]); sys.path.insert(0,str(p.parent)); '
              'sys.argv=sys.argv[1:]; runpy.run_path(str(p),run_name="__main__")')


def execute(root, api, manifest_sha256, case, run_id, stopping):
    """The controller supplies protected roots and a package pin, never the MCP caller."""
    if case not in CASES or not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise ValueError('Invalid benchmark case or owned run ID')
    if stopping.is_set():
        return 'NOT_RUN'
    root = Path(root)
    package = root / 'state' / 'benchmark-code'
    results = root / 'state' / 'benchmark-results'
    first = results / 'first-strict.json'
    with ExitStack() as stack:
        protect = protect_inputs(api, stack)
        manifest_path = verify_input(package / 'manifest.json', manifest_sha256, protect)
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        files = manifest['files']
        if ('pilot.py' not in files or not all(re.fullmatch(r'[a-zA-Z0-9_-]+\.(?:py|json)', name) for name in files)
                or set(files) | {'manifest.json'} != {entry.name for entry in package.iterdir()}):
            raise RuntimeError('Protected benchmark package contents differ from the approval')
        for name, digest in files.items():
            verify_input(package / name, digest, protect)
        python = verify_input(root / '.venv' / 'Scripts' / 'python.exe', manifest['python_sha256'], protect)
        no_reparse(results)
        if case in PRELIMINARY:
            arguments = ['preliminary-8k', case]
        elif case == FIRST_STRICT_CASE:
            arguments = ['strict-8k']
        else:
            if not first.is_file():
                return 'NOT_RUN'
            protect(first)
            arguments = ['strict-matrix', case, str(first), sha(first)]

        output = results / run_id
        output.mkdir()
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP',
                                  'USERPROFILE', 'PROGRAMDATA', 'APPDATA', 'LOCALAPPDATA'}}
        windows = Path(os.environ['SystemRoot'])
        env['PATH'] = os.pathsep.join((r'C:\Program Files\PowerShell\7',
                                       r'C:\Program Files\Docker\Docker\resources\bin',
                                       str(windows / 'System32'), str(windows)))
        env['DOCKER_CONFIG'] = str(root / 'state' / 'docker')
        env['DOCKER_CONTEXT'] = 'desktop-linux'
        env['AWAC_BENCHMARK_MANIFEST'] = manifest_sha256.upper()
        if stopping.is_set():
            return 'NOT_RUN'
        with (output / 'pilot.log').open('xb') as log:
            job = Job()
            try:
                process = job.launch([str(python), '-I', '-B', '-c', _RUN_PILOT, str(package / 'pilot.py'),
                                      str(output), *arguments], env, log)
                deadline = time.monotonic() + 1800
                while process.poll() is None:
                    if stopping.wait(1) or time.monotonic() >= deadline:
                        return 'FAILED'
            finally:
                job.close()
        return _read_result(output, first, case, process.returncode)


def _read_result(output, first, case, exit_code):
    reports = list(output.glob('AWAC-Native-Residency-Pilot-Evidence-*/result.json'))
    if len(reports) != 1:
        return 'FAILED'
    report_path = reports[0]
    no_reparse(report_path.parent)
    no_reparse(report_path)
    with report_path.open('rb') as stream:
        payload = stream.read(8 * 1024 * 1024 + 1)
    if len(payload) > 8 * 1024 * 1024:
        return 'FAILED'
    report = json.loads(payload)
    state = report.get('benchmark_status')
    if (report.get('selected_case') != PROFILES[case] or state not in OUTCOMES
            or (state == 'MEASURED_VERIFIED') != (exit_code == 0 and report.get('production_preserved') is True)):
        return 'FAILED'
    if case not in PRELIMINARY and state == 'MEASURED_VERIFIED' and not strict_report_verified(report):
        return 'FAILED'
    if case == FIRST_STRICT_CASE and state == 'MEASURED_VERIFIED':
        validate_first_strict_report(report, report['installed_launcher_sha256'],
                                     report['runtime_approval_sha256'], report['model_manifest_digests'])
        pending = output / 'first-strict.json'
        with pending.open('xb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(first)
    return state
