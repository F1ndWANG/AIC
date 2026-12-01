import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from closedloop.bulk import import_jsonl
from closedloop.core import Loop, LoopError, now


class BulkTests(unittest.TestCase):
    def test_checkpoint_resumes_after_failure_and_rejects_changed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"events.jsonl"
            events=[{"event_id":str(i),"source":"fixture","group_id":str(i),"features":[i],"event_time":now()} for i in range(5)]
            path.write_text("\n".join(map(json.dumps,events))+"\n")
            loop=Loop(Path(directory)/"runtime")
            try:
                original=loop.prepare_event
                def flaky(event):
                    if event["event_id"]=="2":
                        raise OSError("simulated store unavailable")
                    return original(event)
                with patch.object(loop,"prepare_event",side_effect=flaky):
                    with self.assertRaises(OSError):
                        import_jsonl(loop,"batch",path,batch_size=2)
                self.assertEqual(loop.row("imports","batch")["event_count"],2)
                self.assertEqual(loop.status()["events"],2)
                imported=import_jsonl(loop,"batch",path,batch_size=2)
                self.assertEqual(imported["state"],"DONE")
                self.assertEqual(imported["event_count"],5)
                self.assertEqual(import_jsonl(loop,"batch",path),imported)
                self.assertEqual(loop.status()["events"],5)
                path.write_text(json.dumps(events[0])+"\n")
                with self.assertRaises(LoopError):
                    import_jsonl(loop,"batch",path)
            finally:
                loop.close()

    def test_batch_conflict_is_atomic(self):
        with tempfile.TemporaryDirectory() as root:
            loop=Loop(root)
            try:
                event={"event_id":"id","source":"test","group_id":"g","features":[1],"event_time":now()}
                loop.ingest(event)
                with self.assertRaises(LoopError):
                    loop.ingest_batch([dict(event,event_id="new"),dict(event,source="changed")])
                self.assertEqual(loop.status()["events"],1)
            finally:
                loop.close()
