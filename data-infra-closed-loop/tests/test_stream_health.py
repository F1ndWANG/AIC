import tempfile
import unittest

from closedloop import benchmark, stream, stream_health
from closedloop.core import Loop, LoopError, encode, now


class StreamHealthTests(unittest.TestCase):
    def setUp(self):
        self.binding = {"id": "test", "topic": "source.events", "allow_retained_start": 0}

    def state(self, partition, offset):
        return {"partition_id": partition, "next_offset": offset, "accepted_count": 4, "rejected_count": 1}

    def observed(self, low, end, group, isr=(1, 2, 3)):
        return {"log_start_offset": low, "visible_end_offset": end, "group_offset": group,
                "leader": isr[0], "isr": list(isr), "replicas": [1, 2, 3]}

    def test_offset_lag_lost_history_and_unacknowledged_progress_are_distinct(self):
        result = stream_health.assess(self.binding, [self.state(0, 7)], {0: self.observed(10, 19, 5, (1, 2))}, 8)
        row = result["partitions"][0]
        self.assertEqual((row["retention_gap_offsets"], row["offset_lag"], row["group_offset_behind"]), (3, 9, 2))
        self.assertEqual(set(row["alerts"]), {"retention_gap", "under_replicated", "offset_lag_limit"})
        self.assertFalse(result["ok"])

    def test_rejects_reverse_offsets_and_reports_missing_partitions(self):
        result = stream_health.assess(self.binding, [self.state(0, 5), self.state(1, 4)],
                                      {0: self.observed(0, 4, 6), 2: self.observed(0, 3, None)})
        rows = result["partitions"]
        self.assertEqual(rows[0]["alerts"], ["checkpoint_ahead_of_broker", "group_ahead_of_checkpoint"])
        self.assertEqual(rows[1]["alerts"], ["missing_broker_partition"])
        self.assertEqual(rows[2]["alerts"], ["checkpoint_uninitialized"])
        with self.assertRaises(LoopError):
            stream_health.assess(self.binding, [self.state(0, 5)], {0: self.observed(9, 8, 5)})

    def test_drained_db_progress_can_precede_the_group_acknowledgement(self):
        result = stream_health.assess(self.binding, [self.state(0, 10)], {0: self.observed(0, 10, 8)}, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["total_offset_lag"], 0)
        self.assertEqual(result["partitions"][0]["group_offset_behind"], 2)

    def test_metrics_and_benchmark_reconcile_exact_receipts(self):
        with tempfile.TemporaryDirectory() as root:
            loop = Loop(root)
            try:
                stream.bind(loop, "test", "source.events", "cluster", "topic")
                _, owner = stream.assign(loop, "test", 0, 0, 1)
                value = encode({"event_id": "evt", "group_id": "grp", "source": "fixture",
                                "features": [1, 2], "usage": "train_eval", "event_time": now()}).encode()
                stream.commit_batch(loop, "test", [stream.Record(0, 0, value, b"evt", owner)])
                loop.work()
                benchmark.verify_receipts(loop, "test", {"evt": (0, 0, stream.value_digest(value))})
                with self.assertRaises(LoopError):
                    benchmark.verify_receipts(loop, "test", {"evt": (0, 1, stream.value_digest(value))})
                metrics = "\n".join(stream_health.database_metrics(loop))
                self.assertIn('closedloop_stream_next_offset{stream="test",partition="0"} 1', metrics)
                self.assertIn('closedloop_stream_accepted_total{stream="test",partition="0"} 1', metrics)
                self.assertNotIn(owner, metrics)
            finally:
                loop.close()

    def test_payload_and_percentiles_are_reproducible(self):
        event_id, value = benchmark.payload("bench-baseline", 24, 1024)
        self.assertEqual(len(value), 1024)
        self.assertEqual(stream.parse_event(value)["event_id"], event_id)
        self.assertEqual(benchmark.percentile_ms([1_000_000 * value for value in range(1, 101)]),
                         {"p50": 50.0, "p95": 95.0, "p99": 99.0, "max": 100.0})
