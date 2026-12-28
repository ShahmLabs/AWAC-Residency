import io
import json
import unittest

from native_27b_benchmark import (FIRST_STRICT_CASE, MODEL_27B, preliminary_cases, read_chat, runner_timings, strict_cases,
                                  summarize_strict_matrix, validate_first_strict_report)


class NativeBenchmarkTests(unittest.TestCase):
    def test_matrix_requires_healthy_first_report_and_accounts_for_every_case(self):
        cases = {case['id']: case for case in strict_cases()}
        timings = dict(generation_duration_ns=400_000_000, generation_tokens=20,
                       ttft_seconds=0.1, wall_seconds=0.5)
        large = dict(profile='large', state='VERIFIED', benchmark_case=FIRST_STRICT_CASE,
                     native_timings={'runner_model_load_seconds': 31.2},
                     requests={MODEL_27B: {'first_prompt': timings, 'repeat_prompt': timings}},
                     committed={'placements': {'intel-4b': {'device': 'Vulkan1', 'ready': True},
                                               'rtx-27b': {'device': 'CUDA0', 'ready': True}}})
        normal = dict(profile='normal', state='VERIFIED')
        identity = dict(installed_launcher_sha256='launcher', runtime_approval_sha256='runtime',
                        model_manifest_digests={MODEL_27B: 'model'})
        first = dict(pilot_mode='strict-8k', selected_case=cases[FIRST_STRICT_CASE], **identity,
                     benchmark_status='MEASURED_VERIFIED', result='PILOT_VERIFIED', production_preserved=True,
                     transitions=[normal, large, normal],
                     resource_samples=[dict(gpu_free_mib=4096, temperature_c=84, windows_low_memory=False)])
        attempt = dict(pilot_mode='strict-matrix', first_strict_report_sha256='first', **identity)
        failed = dict(attempt, selected_case=cases['f16-8192'], benchmark_status='FAILED')
        aborted = dict(attempt, selected_case=cases['f16-16384'], benchmark_status='SAFETY_ABORTED')
        outcomes = summarize_strict_matrix(first, 'first', [failed, aborted])
        self.assertEqual(outcomes['MEASURED_VERIFIED'], [FIRST_STRICT_CASE])
        self.assertEqual(outcomes['FAILED'], ['f16-8192'])
        self.assertEqual(outcomes['SAFETY_ABORTED'], ['f16-16384'])
        self.assertEqual(len(outcomes['NOT_RUN']), 93)
        with self.assertRaisesRegex(ValueError, 'different runtime'):
            summarize_strict_matrix(first, 'first', [dict(failed, runtime_approval_sha256='other')])
        with self.assertRaisesRegex(ValueError, 'lacks verified measurements'):
            summarize_strict_matrix(first, 'first', [dict(failed, benchmark_status='MEASURED_VERIFIED')])
        unsafe = dict(first, resource_samples=[dict(gpu_free_mib=4095, temperature_c=84, windows_low_memory=False)])
        with self.assertRaisesRegex(RuntimeError, 'First strict 8K report'):
            validate_first_strict_report(unsafe, *identity.values())

    def test_runner_counts_only_evaluated_tokens_after_cache_reuse(self):
        log = (
            "0.59.500.000 I srv    load_model: loading model 'weights'\n"
            '1.04.250.000 I srv  server_run_i: model loaded\n'
            'slot   operator(): id  0 | task 0 | new prompt, n_ctx_slot = 8192, task.n_tokens = 1\n'
            'slot print_timing: id  0 | task 0 | prompt eval time = 300.00 ms / 1 tokens\n'
            'slot   operator(): id  0 | task 2 | new prompt, n_ctx_slot = 8192, task.n_tokens = 21\n'
            'slot print_timing: id  0 | task 2 | prompt eval time = 2000.00 ms / 21 tokens\n'
            'slot   operator(): id  0 | task 28 | new prompt, n_ctx_slot = 8192, task.n_tokens = 21\n'
            'slot print_timing: id  0 | task 28 | prompt eval time = 80.00 ms / 4 tokens\n'
        )
        timings = runner_timings(log)
        self.assertEqual(timings['runner_model_load_seconds'], 4.75)
        self.assertEqual(timings['first_prompt']['prompt_tokens_reused'], 0)
        self.assertEqual(timings['repeat_prompt']['prompt_tokens_reused'], 17)
        self.assertEqual(timings['repeat_prompt']['prompt_tokens_per_second'], 50)
        with self.assertRaisesRegex(RuntimeError, 'load interval'):
            runner_timings(log.replace('model loaded', 'model failed'))

    def test_preliminary_and_strict_cases_cover_requested_settings(self):
        preliminary = {(c['load_mode'], c['kv'], c['warmup'], c['mtp']) for c in preliminary_cases()}
        self.assertEqual(preliminary, {
            ('mmap', 'q8_0', True, False), ('mmap', 'q4_0', True, False),
            ('mmap', 'f16', True, False), ('mmap', 'q8_0', False, False),
            ('mmap', 'q8_0', True, True), ('none', 'f16', True, False),
            ('none', 'f16', True, True),
        })
        strict = strict_cases()
        self.assertEqual(len(strict), 96)
        self.assertEqual(len({c['id'] for c in strict}), 96)
        self.assertEqual({(c['kv'], c['context']) for c in strict}, {
            (kv, context) for kv in ('f16', 'q8_0', 'q4_0') for context in range(8192, 262145, 8192)
        })
        self.assertTrue(all(c['strict_weights'] and c['load_mode'] == 'mmap' for c in strict))

    @staticmethod
    def stream(*frames):
        return io.BytesIO(b''.join(json.dumps(dict(model=MODEL_27B, **frame)).encode() + b'\n' for frame in frames))

    def test_timing_uses_first_content_and_final_native_counters(self):
        stream = self.stream({'message':{'thinking':'not the answer'}, 'done':False},
                             {'message':{'content':'9'}, 'done':False},
                             {'message':{'content':'6'}, 'done':False},
                             {'done':True, 'prompt_eval_count':24, 'prompt_eval_duration':200_000_000,
                              'eval_count':4, 'eval_duration':400_000_000})
        elapsed = iter((101.0, 102.5))
        result = read_chat(stream, 100.0, clock=lambda:next(elapsed))
        self.assertEqual(result['text'], '96')
        self.assertEqual(result['ttft_seconds'], 1.0)
        self.assertEqual(result['wall_seconds'], 2.5)
        self.assertEqual(result['prompt_tokens'], 24)
        self.assertEqual(result['generation_tokens_per_second'], 10.0)

    def test_incomplete_stream_or_missing_native_counters_cannot_pass(self):
        for stream in (self.stream({'message':{'content':'96'}, 'done':False}),
                       self.stream({'message':{'content':'96'}, 'done':True})):
            with self.assertRaises(RuntimeError):
                read_chat(stream, 0.0, clock=lambda:1.0)
