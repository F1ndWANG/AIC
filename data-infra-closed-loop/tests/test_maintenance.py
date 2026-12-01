import tempfile
import unittest
from pathlib import Path

from closedloop import maintenance
from closedloop.core import Loop, LoopError
from closedloop.demo import run


class MaintenanceTests(unittest.TestCase):
    def test_snapshot_restore_and_corruption_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loop = Loop(root/"source")
            try:
                demo = run(loop)
                expected = loop.lineage("request-0")
                self.assertTrue(maintenance.integrity(loop)["passed"])
                snapshot = maintenance.backup(loop, root/"snapshot")
                self.assertGreater(snapshot["files"], 1)
                maintenance.restore(root/"snapshot", root/"restored")
                restored = Loop(root/"restored")
                try:
                    self.assertEqual(restored.lineage("request-0"), expected)
                    self.assertEqual(restored.active(), loop.active())
                finally:
                    restored.close()
                item = next((root/"snapshot"/"objects").iterdir())
                item.write_text("{}")
                with self.assertRaises(LoopError):
                    maintenance.restore(root/"snapshot", root/"bad")
                self.assertFalse((root/"bad").exists())
            finally:
                loop.close()
