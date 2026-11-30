import tempfile
import unittest

from closedloop.core import Loop, LoopError, now


class AssignmentTests(unittest.TestCase):
    def test_assigned_round_requires_all_votes(self):
        with tempfile.TemporaryDirectory() as root:
            loop = Loop(root)
            try:
                sample = loop.ingest({"event_id": "1", "group_id": "1", "source": "test",
                                      "event_time": now(), "features": [1]})
                loop.work()
                loop.assign_annotation(sample, 1, ["a", "b", "c"], "r")
                loop.assign_annotation(sample, 1, ["a", "b", "c"], "r")
                self.assertEqual(len(loop.annotation_tasks("a", "annotator")), 1)
                with self.assertRaises(LoopError):
                    loop.vote(sample, 1, "outside", 1)
                for voter in ("a", "b"):
                    loop.vote(sample, 1, voter, 1)
                with self.assertRaises(LoopError):
                    loop.review(sample, 1, "r")
                loop.vote(sample, 1, "c", 1)
                self.assertEqual(loop.annotation_tasks("a", "annotator"), [])
                with self.assertRaises(LoopError):
                    loop.review(sample, 1, "other")
                loop.review(sample, 1, "r")
                self.assertEqual(loop.annotation_tasks("r", "reviewer"), [])
            finally:
                loop.close()
