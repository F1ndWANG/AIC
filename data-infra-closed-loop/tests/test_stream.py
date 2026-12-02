import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from closedloop import maintenance, snapshot, stream
from closedloop.core import Loop, LoopError, encode, now


class StreamLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.loop = Loop(Path(self.temporary.name) / "source")
        self.addCleanup(self.loop.close)
        stream.bind(self.loop, "ingress", "events", "cluster-a", "topic-a")
        _, self.owner = stream.assign(self.loop, "ingress", 0, 0, 20)
        self.event = {"event_id": "fixture", "group_id": "fixture", "source": "test",
                      "event_time": now(), "usage": "train_eval", "features": [1.0, 2.0]}

    def record(self, offset, payload, owner=None, key=b"key"):
        value = encode(payload).encode() if isinstance(payload, dict) else payload
        return stream.Record(0, offset, value, key, owner or self.owner)

    def test_rejections_duplicates_and_gaps_are_durable(self):
        result = stream.commit_batch(self.loop, "ingress", [
            self.record(0, self.event), self.record(1, b"{"), self.record(2, self.event),
            self.record(3, dict(self.event, features=[9])), self.record(5, None),
        ])
        self.assertEqual(result, {"accepted": 2, "rejected": 3, "replayed_offsets": 0, "offsets": {0: 6}})
        self.assertEqual(self.loop.status()["events"], 1)
        self.assertEqual(stream.position(self.loop, "ingress", 0)["gap_offsets"], 1)
        self.assertEqual([r["reject_code"] for r in stream.rejections(self.loop, "ingress", 0)],
                         ["invalid_json", "event_identity_conflict", "tombstone"])
        self.assertEqual(stream.commit_batch(self.loop, "ingress", [self.record(0, self.event)])["replayed_offsets"], 1)
        self.assertTrue(maintenance.integrity(self.loop)["passed"])

    def test_owner_and_topic_epoch_fence_and_batch_rollback(self):
        stream.commit_batch(self.loop, "ingress", [self.record(0, self.event)])
        with self.assertRaisesRegex(LoopError, "retention"):
            stream.assign(self.loop, "ingress", 0, 2, 20)
        with self.assertRaisesRegex(LoopError, "epoch"):
            stream.bind(self.loop, "ingress", "events", "cluster-a", "recreated")
        start, owner = stream.assign(self.loop, "ingress", 0, 0, 20)
        self.assertEqual(start, 1)
        with self.assertRaisesRegex(LoopError, "Stale"):
            stream.commit_batch(self.loop, "ingress", [self.record(1, self.event)])
        with self.assertRaisesRegex(LoopError, "reused"):
            stream.commit_batch(self.loop, "ingress", [
                self.record(1, dict(self.event, event_id="new"), owner), self.record(0, self.event, owner, key=b"different"),
            ])
        self.assertEqual(self.loop.status()["events"], 1)
        self.assertEqual(stream.position(self.loop, "ingress", 0)["next_offset"], 1)

    def test_infrastructure_error_keeps_offset_and_contract_rejection_commits(self):
        with patch.object(self.loop, "put", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                stream.commit_batch(self.loop, "ingress", [self.record(0, self.event)])
        self.assertEqual(stream.position(self.loop, "ingress", 0)["next_offset"], 0)
        with patch.dict(os.environ, {"CLOSEDLOOP_REQUIRE_CONTRACT": "1"}):
            stream.commit_batch(self.loop, "ingress", [self.record(0, self.event)])
        self.assertEqual(stream.rejections(self.loop, "ingress", 0)[0]["reject_code"], "unknown_contract")
        with self.assertRaisesRegex(LoopError, "archive limit"):
            stream.commit_batch(self.loop, "ingress", [self.record(1, b"x" * (stream.MAX_WIRE_BYTES + 1))])
        self.assertEqual(stream.position(self.loop, "ingress", 0)["next_offset"], 1)

    def test_snapshot_restores_wire_bytes_fences_owners_and_enforces_replay_policy(self):
        payload = (" " + encode(self.event) + "\n").encode()
        stream.commit_batch(self.loop, "ingress", [self.record(0, payload), self.record(1, b"bad")])
        root = Path(self.temporary.name)
        snapshot.export_snapshot(self.loop, root / "snapshot")
        target = Loop(root / "target")
        self.addCleanup(target.close)
        self.assertTrue(snapshot.restore_snapshot(target, root / "snapshot")["integrity"]["passed"])
        self.assertIsNone(stream.position(target, "ingress", 0)["owner_token"])
        self.assertEqual(list(stream.replay_records(target, "ingress", 0, 0, 2, 10)), [(payload, b"key")])
        row = target.db.execute("SELECT sample_id FROM stream_records WHERE outcome='ACCEPTED'").fetchone()
        target.restrict(row["sample_id"], "revoked", "fixture restriction")
        with self.assertRaises(LoopError):
            list(stream.replay_records(target, "ingress", 0, 0, 2, 10))

    def test_local_backup_also_fences_stream_owner(self):
        stream.commit_batch(self.loop, "ingress", [self.record(0, self.event)])
        root = Path(self.temporary.name)
        maintenance.backup(self.loop, root / "backup")
        self.assertTrue(maintenance.restore(root / "backup", root / "restored")["integrity"]["passed"])
        target = Loop(root / "restored")
        self.addCleanup(target.close)
        self.assertIsNone(stream.position(target, "ingress", 0)["owner_token"])
        self.assertEqual(stream.position(target, "ingress", 0)["next_offset"], 1)
