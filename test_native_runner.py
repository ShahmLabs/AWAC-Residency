import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from native_runner import NativeRunner, _verify_placement


class NativePlacementTests(unittest.TestCase):
    def test_27b_uses_a_persistent_private_cuda_cache(self):
        with TemporaryDirectory() as directory:
            runner = object.__new__(NativeRunner)
            runner.state_dir = Path(directory)
            runner.executable = runner.state_dir / 'runtime' / 'llama-server.exe'
            runner.dll = runner.executable.parent / 'cuda_v13' / 'ggml-cuda.dll'
            first = runner._environment('rtx-27b')
            cache = runner.state_dir / 'cuda-cache-27b'
            self.assertTrue(cache.is_dir())
            self.assertEqual(first['CUDA_CACHE_PATH'], str(cache))
            self.assertEqual(first['CUDA_CACHE_MAXSIZE'], '1073741824')
            self.assertEqual(runner._environment('rtx-27b'), first)
            self.assertNotIn('CUDA_CACHE_PATH', runner._environment('rtx-4b'))
            self.assertNotIn('CUDA_CACHE_PATH', runner._environment('intel-4b'))

    def test_full_intel_placement_requires_independent_shared_memory(self):
        log = ('offloaded 33/33 layers to GPU\n'
               'Vulkan1 model buffer size = 2515 MiB\nVulkan1 KV buffer size = 1024 MiB\n'
               'mtmd_subcontext: using Vulkan1 backend\n')
        memory = [{'DedicatedUsage': 0, 'SharedUsage': 4 * 1024**3}]
        _verify_placement('Vulkan1', log, memory)
        _verify_placement('Vulkan0', log.replace('Vulkan1', 'Vulkan0'), memory)
        with self.assertRaisesRegex(RuntimeError, 'placement'):
            _verify_placement('Vulkan0', log, memory)
        with self.assertRaisesRegex(RuntimeError, 'telemetry'):
            _verify_placement('Vulkan1', log, [])
        with self.assertRaisesRegex(RuntimeError, 'layer placement'):
            _verify_placement('Vulkan1', log.replace('33/33', '29/33'), memory)

    def test_rtx_layer_log_does_not_override_shared_memory_spill(self):
        log = ('offloaded 65/65 layers to GPU\n'
               'CUDA0 model buffer size = 16000 MiB\nCUDA0 KV buffer size = 512 MiB\n'
               'CUDA0 compute buffer size = 100 MiB\nCUDA0 RS buffer size = 40 MiB\n'
               'CPU_Mapped model buffer size = 200 MiB\nCPU compute buffer size = 24 MiB\n'
               'CUDA_Host output buffer size = 1 MiB\nCUDA_Host compute buffer size = 50 MiB\n'
               'load_hparams: model size: 400 MiB\n'
               'mtmd_subcontext: using CUDA0 backend\n')
        luid = 'luid_0x00000000_0x00012eed_phys_0'
        memory = [{'Name':'pid_12_'+luid,'DedicatedUsage': 17 * 1024**3, 'SharedUsage': 134 * 1024**2}]
        _verify_placement('CUDA0', log, memory, True, luid)
        direct = log.replace('CPU_Mapped model', 'CPU model')
        _verify_placement('CUDA0', direct, memory, True, luid, no_host=True)
        for candidate in (log, direct, direct.replace('CPU model', 'CUDA_Host model')):
            with self.assertRaisesRegex(RuntimeError, 'weights appear on the host'):
                _verify_placement('CUDA0', candidate, memory, True, luid, strict_weights=True)
        strict = log.replace('CPU_Mapped model buffer size = 200 MiB\n', '')
        strict_memory = [dict(memory[0], SharedUsage=64 * 1024**2)]
        _verify_placement('CUDA0', strict, strict_memory, True, luid, no_host=True, strict_weights=True)
        overhead_memory = [dict(memory[0], SharedUsage=130 * 1024**2)]
        with self.assertWarnsRegex(RuntimeWarning, 'unexplained shared GPU memory'):
            _verify_placement('CUDA0', strict, overhead_memory, True, luid, no_host=True, strict_weights=True)
        with self.assertRaisesRegex(RuntimeError, 'allocations'):
            _verify_placement('CUDA0', strict, overhead_memory, True, luid, strict_weights=True)
        overflow_memory = [dict(memory[0], SharedUsage=160 * 1024**2)]
        with self.assertRaisesRegex(RuntimeError, 'allocations'):
            _verify_placement('CUDA0', strict, overflow_memory, True, luid, no_host=True, strict_weights=True)
        with self.assertRaisesRegex(RuntimeError, 'allocations'):
            _verify_placement('CUDA0', strict, memory, True, luid, strict_weights=True)
        with self.assertRaisesRegex(RuntimeError, 'pinned CUDA host buffer'):
            _verify_placement('CUDA0', direct.replace('CPU model', 'CUDA_Host model'),
                              memory, True, luid, no_host=True)
        rotation = 'init_rotation: CUDA0 rotation buffer size = 4.25 MiB\n'
        _verify_placement('CUDA0', log + rotation, memory, True, luid)
        with self.assertRaisesRegex(RuntimeError, 'state appears on the host'):
            _verify_placement('CUDA0', log + rotation.replace('CUDA0', 'CUDA_Host'), memory, True, luid)
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            _verify_placement('CUDA0', log.replace('CUDA0 compute buffer size = 100 MiB\n',''), memory, True, luid)
        with self.assertRaisesRegex(RuntimeError, 'process identity'):
            _verify_placement('CUDA0', log, memory, True, luid.replace('12eed','12eef'))
        memory[0]['SharedUsage'] = 2 * 1024**3
        with self.assertRaisesRegex(RuntimeError, 'allocations'):
            _verify_placement('CUDA0', log, memory, True, luid)
        memory[0]['SharedUsage'] = 0
        memory[0]['DedicatedUsage'] = 16 * 1024**3
        with self.assertRaisesRegex(RuntimeError, 'allocations'):
            _verify_placement('CUDA0', log, memory, True, luid)
        with self.assertRaisesRegex(RuntimeError, 'process identity'):
            _verify_placement('CUDA0', log, memory, False, luid)
