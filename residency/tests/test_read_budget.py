import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import residency_inputs as inputs


class ReadBudgetTests(unittest.TestCase):
    def test_capacity_and_busy_time_are_independent(self):
        self.assertLessEqual(inputs._READ_BUDGET, 4_491_889_380 / 2)
        self.assertEqual(inputs._read_rate(0, 0), 256 * 1024**2)
        self.assertEqual(inputs._read_rate(inputs._READ_BUDGET - 32 * 1024**2, 40), 32 * 1024**2)
        self.assertEqual(inputs._read_rate(inputs._READ_BUDGET - 1, 10), 0)
        self.assertEqual(inputs._read_rate(inputs._READ_BUDGET, 10), 0)
        self.assertEqual(inputs._read_rate(1, 50), 0)
        self.assertEqual(inputs._read_rate(1, 140), 0)

    def test_busy_disk_yields_until_headroom_returns(self):
        disk = Mock()
        disk.sample.side_effect = [(0, 65), (inputs._READ_BUDGET, 0), (0, 3)]
        with patch.object(inputs.time, 'sleep') as sleep:
            self.assertEqual(inputs._available_rate(disk), inputs._MAX_VERIFY)
        self.assertEqual(sleep.call_count, 2)

    def test_busy_disk_cannot_block_forever(self):
        disk = Mock()
        disk.sample.return_value = (0, 80)
        with patch.object(inputs.time, 'monotonic', side_effect=[0, 31]):
            with self.assertRaisesRegex(TimeoutError, 'SSD read budget'):
                inputs._available_rate(disk)

    def test_counter_unavailable_still_paces_reads(self):
        disk = Mock()
        disk.sample.side_effect = OSError
        self.assertEqual(inputs._available_rate(disk), 128 * 1024**2)
        self.assertEqual(inputs._available_rate(None), 128 * 1024**2)

    def test_partial_chunk_and_corruption(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'weights'
            data = b'x' * (1024**2 + 19)
            path.write_bytes(data)
            expected = hashlib.sha256(data).hexdigest()
            self.assertEqual(inputs.sha(path), expected)
            with self.assertRaisesRegex(RuntimeError, 'fingerprint changed'):
                inputs.verify_input(path, '0' * 64, lambda _: None)
