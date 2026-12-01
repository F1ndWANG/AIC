import json
import tempfile
import unittest
from pathlib import Path

from closedloop import snapshot, workflow
from closedloop.core import Loop, LoopError, now
from closedloop.demo import run


class SnapshotTests(unittest.TestCase):
    def test_portable_snapshot_preserves_lineage_and_fences_old_leases(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=Loop(root/"source")
            target=Loop(root/"target")
            try:
                run(source)
                sid=source.ingest({"event_id":"in-flight","source":"test","group_id":"in-flight",
                                   "features":[1,2],"event_time":now()})
                abandoned=source.claim()
                workflow.create(source,"in-flight-workflow",budget=3)
                abandoned_flow=workflow.claim(source)
                expected=source.lineage("request-0")
                snapshot.export_snapshot(source,root/"snapshot")
                result=snapshot.restore_snapshot(target,root/"snapshot")
                self.assertTrue(result["integrity"]["passed"])
                self.assertEqual(target.lineage("request-0"),expected)
                self.assertEqual(target.active(),source.active())
                resumed_flow=workflow.claim(target)
                self.assertEqual(resumed_flow["id"],abandoned_flow["id"])
                self.assertNotEqual(resumed_flow["token"],abandoned_flow["token"])
                with self.assertRaises(LoopError):
                    workflow.checkpoint(target,abandoned_flow,workflow.result("ASSIGN",{}))
                workflow.cancel(target,resumed_flow["id"])
                job=target.claim()
                self.assertEqual(job["sample_id"],sid)
                self.assertNotEqual(job["token"],abandoned["token"])
                with self.assertRaises(LoopError):
                    target.complete(abandoned)
                self.assertEqual(target.complete(job),"READY")
                with self.assertRaises(LoopError):
                    snapshot.restore_snapshot(target,root/"snapshot")
                path=root/"snapshot"/"metadata"/"samples.jsonl"
                path.write_bytes(path.read_bytes()+b"{}")
                empty=Loop(root/"empty")
                try:
                    with self.assertRaises(LoopError):
                        snapshot.restore_snapshot(empty,root/"snapshot")
                    self.assertEqual(empty.status()["events"],0)
                finally:
                    empty.close()
            finally:
                source.close()
                target.close()

    def test_inventory_drift_is_not_silently_omitted(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=Loop(root/"source")
            try:
                source.db.execute("CREATE TABLE new_domain_data(value TEXT)")
                with self.assertRaises(LoopError):
                    snapshot.export_snapshot(source,root/"snapshot")
                self.assertTrue((root/"snapshot"/".incomplete").exists())
            finally:
                source.close()

    def test_missing_referenced_object_rolls_back_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=Loop(root/"source")
            target=Loop(root/"target")
            try:
                run(source)
                snapshot.export_snapshot(source,root/"snapshot")
                path=root/"snapshot"/"snapshot.json"
                manifest=json.loads(path.read_text())
                missing=next(entry for entry in manifest["files"] if entry["path"].startswith("objects/"))
                manifest["files"].remove(missing)
                path.write_text(json.dumps(manifest))
                with self.assertRaises(LoopError):
                    snapshot.restore_snapshot(target,root/"snapshot")
                self.assertEqual(target.status()["events"],0)
                self.assertIsNone(target.active())
            finally:
                source.close()
                target.close()
