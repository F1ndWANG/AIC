import tempfile
import unittest
from unittest.mock import patch

from closedloop.core import Loop, LoopError, now
from closedloop.demo import run


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop = Loop(self.temp.name)
        self.addCleanup(self.loop.close)

    def ingest(self, name, **fields):
        sid = self.loop.ingest(dict(event_id=name, source="source", group_id=name,
                                    event_time=now(), features=[1, 2], **fields))
        self.loop.work()
        self.loop.annotate(sid, 1, 0, "human", "reviewer")
        return sid

    def test_schema_and_rights(self):
        one = self.ingest("one", feature_schema="v1")
        two = self.ingest("two", feature_schema="v2")
        with self.assertRaises(LoopError):
            self.loop.publish("bad", [{"sample_id": i, "split": "train"} for i in (one, two)])
        limited = self.ingest("limited", usage="eval_only")
        with self.assertRaises(LoopError):
            self.loop.publish("train", [{"sample_id": limited, "split": "train"}])
        self.loop.publish("test", [{"sample_id": limited, "split": "test"}])
        self.loop.restrict(limited, "revoked", "source withdrawn")
        with self.assertRaises(LoopError):
            self.loop.dataset("test")
        with self.assertRaises(LoopError):
            self.loop.restrict(limited, "train_eval", "invalid relaxation")

    def test_training_does_not_read_test_features_and_revoked_training_blocks_prediction(self):
        demo = run(self.loop)
        manifest = self.loop.manifest("dataset_initial")
        test_hashes = {m["object_hash"] for m in manifest["members"] if m["split"] == "test"}
        original = self.loop.get

        def get(key):
            if key in test_hashes:
                raise AssertionError("holdout features must not be loaded during training")
            return original(key)

        with patch.object(self.loop, "get", side_effect=get):
            self.loop.train("dataset_initial")
        training_sample = next(m["sample_id"] for m in manifest["members"] if m["split"] == "train")
        self.loop.restrict(training_sample, "revoked", "withdrawn")
        with self.assertRaises(LoopError):
            self.loop.train("dataset_initial")
        with self.assertRaises(LoopError):
            self.loop.predict(self.loop.lineage("request-0")["input_sample"]["id"], "new-request")
