import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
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

    def test_parallel_stage_keeps_partition_order_and_identity_policy(self):
        second_staged = Event()
        original_stage = stream.stage

        def out_of_order(loop, record):
            if record.offset == 0 and not second_staged.wait(5):
                raise AssertionError("Records were not staged concurrently")
            result = original_stage(loop, record)
            if record.offset == 1:
                second_staged.set()
            return result

        timings = {}
        with ThreadPoolExecutor(max_workers=2) as executor, patch.object(stream, "stage", side_effect=out_of_order):
            result = stream.commit_batch(self.loop, "ingress", [
                self.record(0, self.event), self.record(1, dict(self.event, features=[9, 8])),
            ], staging_executor=executor, timings=timings)
        self.assertEqual((result["accepted"], result["rejected"], result["offsets"]), (1, 1, {0: 2}))
        self.assertEqual(stream.rejections(self.loop, "ingress", 0)[0]["record_offset"], 1)
        self.assertEqual(self.loop.row("events", self.event["event_id"])["payload"], encode(self.event))
        self.assertEqual(set(timings), {"object_staging_ns", "database_commit_ns"})

    def test_partial_parallel_object_write_can_retry_without_advancing_offset(self):
        gate = Barrier(2, timeout=5)
        written = Event()
        original_put = self.loop.put

        def fail_one_write(value):
            if "features" in value:
                gate.wait()
                if value["features"] == [9, 8]:
                    if not written.wait(5):
                        raise AssertionError("Successful object did not persist")
                    raise OSError("test object write failed")
                key = original_put(value)
                written.set()
                return key
            return original_put(value)

        batch = [self.record(0, self.event),
                 self.record(1, dict(self.event, event_id="next", features=[9, 8]))]
        with ThreadPoolExecutor(max_workers=2) as executor, patch.object(self.loop, "put", side_effect=fail_one_write):
            with self.assertRaisesRegex(OSError, "test object write failed"):
                stream.commit_batch(self.loop, "ingress", batch, staging_executor=executor)
        self.assertTrue(written.is_set())
        self.assertEqual(stream.position(self.loop, "ingress", 0)["next_offset"], 0)
        self.assertEqual(self.loop.status()["stream_records"], 0)
        self.assertEqual(self.loop.status()["events"], 0)
        with ThreadPoolExecutor(max_workers=2) as executor:
            result = stream.commit_batch(self.loop, "ingress", batch, staging_executor=executor)
        self.assertEqual((result["accepted"], result["offsets"]), (2, {0: 2}))
        self.assertTrue(maintenance.integrity(self.loop)["passed"])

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
