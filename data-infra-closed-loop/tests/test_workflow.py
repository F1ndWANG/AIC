import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from closedloop import workflow
from closedloop.core import Loop, LoopError, now
from closedloop.demo import run


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop = Loop(self.temp.name)
        self.addCleanup(self.loop.close)
        self.demo = run(self.loop)
        self.baseline = self.loop.rollback()

    def add(self, prefix, count):
        ids = []
        for i in range(count):
            ids.append(self.loop.ingest({"event_id": prefix + str(i), "group_id": prefix + str(i),
                                         "source": "shifted", "event_time": now(),
                                         "features": [1.60, i/10000 + (0.001 if prefix=="candidate" else .04)]}))
        self.loop.work()
        return ids

    def test_resume_train_and_finish_closed_loop(self):
        self.add("candidate", 24)
        settings = dict(budget=18, min_accuracy=.8, voters=["alice", "bob"], reviewer="carol",
                        experiment={"candidate_bps":5000, "duration_seconds":60, "maturity_seconds":0,
                                    "feedback_source":"trusted", "min_units":10, "min_coverage":1})
        initial = workflow.create(self.loop, "round-1", **settings)
        self.assertEqual(initial, workflow.create(self.loop, "round-1", **settings))
        self.assertEqual(workflow.tick(self.loop, heartbeat=False)["stage"], "ASSIGN")
        assignment = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual(assignment["stage"], "WAIT_LABELS")
        rounds = assignment["payload"]["rounds"]
        self.assertEqual(len(rounds), 18)
        waiting = workflow.tick(self.loop, poll_seconds=0, heartbeat=False)
        self.assertEqual(waiting["state"], "WAITING")
        for item in rounds:
            sid, revision = item["sample_id"], item["revision"]
            for voter in ("alice", "bob"):
                self.loop.vote(sid, revision, voter, 1)
            self.loop.review(sid, revision, "carol")
        self.assertEqual(workflow.tick(self.loop, heartbeat=False)["stage"], "PUBLISH")
        self.assertEqual(workflow.tick(self.loop, heartbeat=False)["stage"], "TRAIN")
        # The operation already committed but the coordinator died before its checkpoint.
        abandoned = workflow.claim(self.loop, lease_seconds=1)
        result = workflow.execute_stage(self.loop, abandoned)
        run_count = self.loop.status()["runs"]
        with self.loop.transaction():
            self.loop.db.execute("UPDATE workflows SET lease_until=0 WHERE id=?", ("round-1",))
        resumed = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual(resumed["stage"], "EVALUATE")
        self.assertEqual(self.loop.status()["runs"], run_count)
        with self.assertRaises(LoopError):
            workflow.checkpoint(self.loop, abandoned, result)
        self.assertEqual(workflow.tick(self.loop, heartbeat=False)["stage"], "COMPARE")
        pending = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual((pending["stage"], pending["state"]), ("APPROVE_CANARY", "WAITING"))
        self.assertIsNone(workflow.tick(self.loop, heartbeat=False))
        workflow.approve(self.loop, "round-1", "canary")
        stage = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual(stage["stage"], "WAIT_CANARY")
        experiment = self.loop.row("experiments", stage["payload"]["experiment"])
        for i, sid in enumerate(self.add("business", 80)):
            pred = self.loop.predict(sid, "business-p-" + str(i))
            self.loop.feedback("business-f-" + str(i), pred["id"], 1, "trusted", now())
        future = datetime.fromisoformat(experiment["end_at"]) + timedelta(seconds=1)
        with patch("closedloop.workflow.time.time", return_value=future.timestamp()), patch("closedloop.canary.now", return_value=future.isoformat()):
            pending = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual(pending["stage"], "APPROVE_PROMOTION")
        workflow.approve(self.loop, "round-1", "promotion")
        completed = workflow.tick(self.loop, heartbeat=False)
        self.assertEqual(completed["state"], "SUCCEEDED")
        self.assertEqual(self.loop.active()["id"], completed["payload"]["deployment"])
        self.assertEqual(self.loop.rollback(), self.baseline)

    def test_cancellation_fences_abandoned_worker(self):
        self.add("candidate", 4)
        workflow.create(self.loop, "cancel", budget=3)
        abandoned = workflow.claim(self.loop)
        workflow.cancel(self.loop, "cancel")
        with self.assertRaises(LoopError):
            workflow.checkpoint(self.loop, abandoned, workflow.result("ASSIGN", {}))
        self.assertEqual(workflow.state(self.loop, "cancel")["state"], "CANCELLED")
