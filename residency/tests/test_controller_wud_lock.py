import ast
from pathlib import Path
import tempfile
import threading
import time
import unittest

import activate_native_fenced as activation
from activate_native_fenced import API


class ControllerWudLockTests(unittest.TestCase):
    def test_residency_worker_uses_the_bounded_sharing_wait(self):
        source = Path(__file__).resolve().parents[1].joinpath('production_host_release_candidate.py').read_bytes()
        revised = activation.project_residency_wud_wait(source)
        tree = ast.parse(revised)
        scope = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef) and node.name == 'transition_scope')
        call = next(node for node in ast.walk(scope) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == 'WudLock')
        self.assertEqual([(kw.arg, ast.literal_eval(kw.value)) for kw in call.keywords], [('timeout', 15)])

    def test_residency_controller_gives_both_gateways_time_to_drain(self):
        source = Path(__file__).resolve().parents[1].joinpath('production_host_release_candidate.py').read_bytes()
        revised = activation.project_residency_wud_wait(source)
        tree = ast.parse(revised)
        drain = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == 'drain')
        seen = []

        class Lock:
            def __init__(self, timeout):
                self.timeout = timeout

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        namespace = {'WudLock': Lock, 'original_drain': lambda wait: seen.append(('public', wait)),
                     'native': type('Native', (), {'pause': lambda _, wait: seen.append(('native', wait))})()}
        exec(compile(ast.Module(body=[drain], type_ignores=[]), '<AWAC drain>', 'exec'), namespace)
        namespace['drain'](5)
        self.assertEqual(seen, [('public', 45), ('native', 45)])

    def test_bounded_acquisition_waits_for_real_windows_sharing_conflict(self):
        source = Path(__file__).resolve().parents[1].joinpath('production_host_release_candidate.py')
        tree = ast.parse(source.read_bytes())
        lock_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'WudLock')
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'managed-update.lock')
            namespace = {'API': API, 'WUD_LOCK': path, 'threading': threading, 'time': time}
            exec(compile(ast.Module(body=[lock_class], type_ignores=[]), str(source), 'exec'), namespace)
            lock = namespace['WudLock']
            busy = threading.Event()

            def hold():
                with lock():
                    busy.set()
                    time.sleep(0.4)

            holder = threading.Thread(target=hold)
            holder.start()
            try:
                self.assertTrue(busy.wait(2))
                with self.assertRaisesRegex(RuntimeError, 'interlock occupied'):
                    with lock():
                        self.fail('An immediate acquisition took an owned lock')
                with lock(timeout=2):
                    with lock():
                        self.assertEqual(lock._owner.depth, 2)
            finally:
                holder.join(3)
