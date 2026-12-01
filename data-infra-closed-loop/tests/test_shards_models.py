import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from closedloop import models
from closedloop.core import Loop, LoopError
from closedloop.demo import run


class DatasetModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop = Loop(self.temp.name)
        self.addCleanup(self.loop.close)
        self.demo = run(self.loop)

    def test_sharded_release_replay_and_streamed_training(self):
        source = self.loop.manifest("dataset_initial")
        self.loop.publish("shards", iter(source["members"]), shard_size=8)
        root = self.loop.manifest_root("shards")
        self.assertEqual(root["schema_version"], 3)
        self.assertEqual(root["member_count"], len(source["members"]))
        self.assertEqual(list(self.loop.iter_members("shards")), source["members"])
        self.assertEqual(self.loop.publish("shards", reversed(source["members"]), shard_size=8), "shards")
        trained = self.loop.train("shards")
        self.assertEqual(self.loop.row("runs", trained)["release_id"], "shards")
        shard = root["shards"][0]["object_hash"]
        (self.loop.objects/shard).unlink()
        with self.assertRaises(LoopError):
            list(self.loop.iter_members("shards"))

    def test_export_and_register_safe_linear_artifact(self):
        destination = Path(self.temp.name)/"export.jsonl"
        report = models.export_dataset(self.loop, "dataset_initial", "train", destination)
        self.assertEqual(report["count"], 24)
        self.assertTrue(all(json.loads(line)["split"] == "train" for line in destination.read_text().splitlines()))
        with self.assertRaises(LoopError):
            models.export_dataset(self.loop, "dataset_initial", "test", destination.with_name("test.jsonl"))
        artifact = {"algorithm":"linear_softmax_v1","manifest_hash":report["manifest_hash"],
                    "feature_schema":report["feature_schema"],"weights":[[-1,0],[0,0],[1,0]],
                    "bias":[0,1.9,0], "provenance":{"code_ref":"synthetic-fixture","environment":"test",
                                                    "configuration":{}}}
        self.assertEqual(models.register_linear(self.loop, "external", "dataset_initial", artifact), "external")
        self.assertEqual(models.register_linear(self.loop, "external", "dataset_initial", artifact), "external")
        with self.assertRaises(LoopError):
            models.register_linear(self.loop, "other", "dataset_initial", dict(artifact, manifest_hash="bad"))
        self.assertTrue(self.loop.evaluate("external", min_accuracy=.8)["passed"])
