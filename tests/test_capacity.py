import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from factory.board import Board
from factory.capacity import available_mib, capacity
from factory.worker import work


class CapacityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @patch("factory.capacity.shutil.disk_usage")
    @patch("factory.capacity.available_mib")
    def test_thresholds_and_maintenance(self, memory, disk):
        disk.return_value.free = 6144 * 1024**2
        memory.return_value = 2560
        self.assertTrue(capacity(self.root, 2560, 6144)["ready"])
        self.assertEqual(capacity(self.root, 2561, 6145)["reasons"], ["memory", "disk"])
        (self.root / "pause").touch()
        self.assertEqual(capacity(self.root, 2560, 6144)["reasons"], ["maintenance"])
        memory.side_effect = OSError()
        self.assertIn("measurement_unavailable", capacity(self.root, 2560, 6144)["reasons"])

    def test_linux_available_memory(self):
        with patch.object(Path, "read_text", return_value="MemFree: 32 kB\nMemAvailable: 3145728 kB\n"):
            self.assertEqual(available_mib(), 3072)

    def test_wait_does_not_consume_attempt(self):
        board = Board(self.root / "state.db")
        ticket = board.submit("dev", "Change", ["Check"], "first")["id"]
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        gate = Mock(side_effect=[{"ready": False}, {"ready": True}])
        states = []
        stop.wait.side_effect = lambda _: states.append(board.status(ticket)["state"])
        with patch("factory.worker.execute") as execute:
            work(board, {"dev": {}}, self.root, stop, gate)
        self.assertEqual(states, ["queued"])
        execute.assert_called_once()
        self.assertEqual(board.status(ticket)["attempt"], 1)
