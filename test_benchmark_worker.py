import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from benchmark_worker import PROFILES, _read_result


class BenchmarkWorkerTests(unittest.TestCase):
    def test_requires_the_exact_case_and_clean_child_exit(self):
        with TemporaryDirectory() as temp:
            output = Path(temp)
            receipt = output / 'AWAC-Native-Residency-Pilot-Evidence-20261206-test' / 'result.json'
            receipt.parent.mkdir()
            first = output / 'first-strict.json'
            case = 'mapped-q4_0'
            report = {'selected_case': PROFILES[case], 'benchmark_status': 'MEASURED_VERIFIED',
                      'production_preserved': True}

            receipt.write_text(json.dumps(report), encoding='utf-8')
            self.assertEqual(_read_result(output, first, case, 0), 'MEASURED_VERIFIED')
            self.assertEqual(_read_result(output, first, case, 2), 'FAILED')
            self.assertEqual(_read_result(output, first, 'mapped-f16', 0), 'FAILED')

            report['production_preserved'] = False
            receipt.write_text(json.dumps(report), encoding='utf-8')
            self.assertEqual(_read_result(output, first, case, 0), 'FAILED')
            self.assertFalse(first.exists())
