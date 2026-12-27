import unittest

from native_chat import MODEL_4B
from native_27b_benchmark import preliminary_cases
from residency_control import MODEL_27B
from runner_profile import runner_arguments, select_native_device, verify_screening_profile


class RunnerProfileTests(unittest.TestCase):
    def test_seven_preliminary_profiles_preserve_their_controls(self):
        common = (r'D:\native\llama-server.exe', r'D:\models\weights',
                  r'D:\models\projector', 11440, r'D:\native\runner.key')
        for case in preliminary_cases():
            with self.subTest(case=case['id']):
                settings = {key: value for key, value in case.items() if key != 'id'}
                args = runner_arguments('rtx-27b', *common, **settings)
                self.assertEqual(args[args.index('--load-mode') + 1], case['load_mode'])
                self.assertEqual(args[args.index('--cache-type-k') + 1], case['kv'])
                self.assertEqual('--no-warmup' in args, not case['warmup'])
                self.assertEqual(args[args.index('--spec-type') + 1], 'draft-mtp' if case['mtp'] else 'none')
                self.assertEqual('--spec-draft-backend-sampling' in args, case['mtp'])
                self.assertNotIn('--override-tensor', args)
        with self.assertRaises(ValueError):
            runner_arguments('rtx-4b', *common, 32768, 'f16', mtp=True)
        with self.assertRaises(ValueError):
            runner_arguments('rtx-27b', *common, 8192, 'f16', strict_weights=True, load_mode='none')

    def test_screening_rejects_silent_model_load_and_speculation_fallbacks(self):
        mapped = 'load_tensors: loading model tensors (load_mode = mmap)\n'
        warmed = 'common_init_: warming up the model with an empty run\n'
        draft = "spec common_specu: adding speculative implementation 'draft-mtp'\n"
        verify_screening_profile(mapped + warmed + draft, 'mmap', True, True)
        verify_screening_profile(mapped, 'mmap', False, False)
        for mode, warmup, mtp, cause in (('none', True, True, 'load mode'),
                                          ('mmap', False, True, 'warmup'),
                                          ('mmap', True, False, 'MTP')):
            with self.subTest(cause=cause), self.assertRaisesRegex(RuntimeError, cause):
                verify_screening_profile(mapped + warmed + draft, mode, warmup, mtp)

    def test_strict_27b_uses_only_the_reviewed_embedding_override(self):
        common = (r'D:\native\llama-server.exe', r'D:\models\weights',
                  r'D:\models\projector', 11440, r'D:\native\runner.key')
        args = runner_arguments('rtx-27b', *common, 8192, 'q4_0', strict_weights=True)
        self.assertEqual(args[args.index('--override-tensor') + 1], r'^token_embd\.weight$=CUDA0')
        self.assertNotIn('--override-tensor', runner_arguments('rtx-27b', *common, 8192, 'q4_0'))
        with self.assertRaisesRegex(ValueError, '27B'):
            runner_arguments('rtx-4b', *common, 32768, 'f16', strict_weights=True)

    def test_intel_is_selected_by_identity_in_both_windows_sessions(self):
        system = 'Available devices:\n  Vulkan0: Intel(R) Graphics (18365 MiB)\n  Vulkan1: NVIDIA GeForce RTX 3090 (24540 MiB)\n'
        desktop = system.replace('Vulkan0', 'DesktopIntel').replace('Vulkan1', 'Vulkan0').replace('DesktopIntel', 'Vulkan1')
        self.assertEqual(select_native_device('intel-4b', system), 'Vulkan0')
        self.assertEqual(select_native_device('intel-4b', desktop), 'Vulkan1')
        with self.assertRaises(RuntimeError):
            select_native_device('intel-4b', system.replace('Intel(R) Graphics', 'Unknown Graphics'))
        with self.assertRaises(RuntimeError):
            select_native_device('intel-4b', system.replace('Intel(R) Graphics', 'Intel(R) Graphics 770'))
        with self.assertRaises(RuntimeError):
            select_native_device('intel-4b', system.replace('NVIDIA GeForce RTX 3090', 'Intel(R) Graphics'))

    def test_uses_native_devices_and_preserves_model_alias(self):
        for backend, model, device, context, kv in (
                ('intel-4b', MODEL_4B, 'Vulkan0', 16384, 'f16'),
                ('rtx-4b', MODEL_4B, 'CUDA0', 32768, 'f16'),
                ('rtx-27b', MODEL_27B, 'CUDA0', 8192, 'q8_0')):
            args = runner_arguments(backend, r'D:\native\llama-server.exe',
                                    r'D:\models\weights', r'D:\models\projector', 11440,
                                    r'D:\native\runner.key', context, kv, device=device)
            for flag, value in {'--alias': model, '--device': device, '--mmproj-device': device,
                                '--host': '127.0.0.1', '--cache-ram': '2048',
                                '--load-mode': 'mmap', '--cache-type-k': kv,
                                '--log-verbosity': '4'}.items():
                self.assertEqual(args[args.index(flag)+1], value)

    def test_rejects_wsl_paths_and_4b_context_changes(self):
        executable, weights = r'D:\native\llama-server.exe', r'D:\models\weights'
        projector, key = r'D:\models\projector', r'D:\native\runner.key'
        with self.assertRaisesRegex(ValueError, 'local drive'):
            runner_arguments('intel-4b', executable, r'\\wsl.localhost\distro\model',
                             projector, 11440, key, 32768, 'f16', device='Vulkan1')
        with self.assertRaisesRegex(ValueError, 'Context'):
            runner_arguments('intel-4b', executable, weights, projector, 11440, key, 8192, 'f16', device='Vulkan1')
        with self.assertRaisesRegex(ValueError, 'Context'):
            runner_arguments('intel-4b', executable, weights, projector, 11440, key, 32768, 'f16', device='Vulkan1')
        with self.assertRaisesRegex(ValueError, 'Context'):
            runner_arguments('rtx-4b', executable, weights, projector, 11440, key, 16384, 'f16')
        args = runner_arguments('rtx-27b', executable, weights, projector, 11440, key, 8192, 'q4_0',
                                load_mode='dio', microbatch=128)
        self.assertEqual(args[args.index('--load-mode') + 1], 'dio')
        self.assertEqual(args[args.index('-ub') + 1], '128')
        self.assertIn('--no-host', args)
        intel = runner_arguments('intel-4b', executable, weights, projector, 11440, key,
                                 16384, 'f16', device='Vulkan1', load_mode='dio')
        self.assertEqual(intel[intel.index('--load-mode') + 1], 'dio')
        self.assertEqual(intel[intel.index('-c') + 1], '16384')
        self.assertEqual(intel[intel.index('--cache-type-k') + 1], 'f16')
        self.assertIn('--no-host', intel)
        with self.assertRaisesRegex(ValueError, 'load mode'):
            runner_arguments('rtx-4b', executable, weights, projector, 11440, key,
                             32768, 'f16', load_mode='dio')
        with self.assertRaisesRegex(ValueError, 'microbatch'):
            runner_arguments('intel-4b', executable, weights, projector, 11440, key,
                             16384, 'f16', device='Vulkan1', microbatch=128)

    def test_27b_reduced_microbatch_preserves_both_context_profiles(self):
        executable, weights = r'D:\native\llama-server.exe', r'D:\models\weights'
        projector, key = r'D:\models\projector', r'D:\native\runner.key'
        for context in (65536, 131072):
            args = runner_arguments('rtx-27b', executable, weights, projector, 11440, key,
                                    context, 'q4_0', load_mode='dio', microbatch=64,
                                    strict_weights=True)
            self.assertEqual(args[args.index('-c') + 1], str(context))
            self.assertEqual(args[args.index('-ub') + 1], '64')
            self.assertEqual(args[args.index('--cache-type-k') + 1], 'q4_0')
        with self.assertRaisesRegex(ValueError, 'microbatch'):
            runner_arguments('rtx-4b', executable, weights, projector, 11438, key,
                             32768, 'f16', microbatch=64)
