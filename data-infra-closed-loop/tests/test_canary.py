import json
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from closedloop import canary
from closedloop.core import Loop, LoopError, now
from closedloop.demo import run


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop = Loop(self.temp.name)
        self.addCleanup(self.loop.close)
        self.demo = run(self.loop)
        self.baseline = self.loop.rollback()
        self.gate = self.loop.evaluate(self.demo["updated_run"], min_accuracy=.8)["evaluation_id"]

    def test_shadowed_holdout_sticky_canary_and_promotion(self):
        experiment = canary.start(self.loop, "exp", self.gate, candidate_bps=5000,
                                  duration_seconds=120, maturity_seconds=60,
                                  feedback_source="trusted", min_units=10, min_coverage=1)
        self.assertEqual(experiment, canary.start(self.loop, "exp", self.gate, candidate_bps=5000,
                                                 duration_seconds=120, maturity_seconds=60,
                                                 feedback_source="trusted", min_units=10, min_coverage=1))
        with self.assertRaises(LoopError):
            canary.finish(self.loop, "exp")
        with self.assertRaises(LoopError):
            self.loop.deploy(self.gate)
        samples = []
        for i in range(80):
            samples.append(self.loop.ingest({"event_id": "canary-" + str(i), "source": "device",
                                             "group_id": "unit-" + str(i), "event_time": now(),
                                             "features": [1.6, i / 1000000]}))
        self.loop.work()
        for i, sid in enumerate(samples):
            request = "canary-p-" + str(i)
            pred = self.loop.predict(sid, request)
            self.loop.feedback("canary-f-" + str(i), request, 1, "trusted", now())
            replay = self.loop.predict(sid, request)
            self.assertEqual(pred, replay)
            if i == 0:
                second = self.loop.predict(sid, "repeated-unit")
                self.assertEqual(pred["deployment_id"], second["deployment_id"])
        test_member = self.loop.manifest("dataset_initial")["members"]
        sid = next(m["sample_id"] for m in test_member if m["split"] == "test")
        held = self.loop.predict(sid, "holdout")
        self.assertEqual(held["deployment_id"], self.baseline)
        self.assertIsNone(self.loop.lineage("holdout")["experiment_allocation"])
        after = (datetime.fromisoformat(experiment["end_at"]) + timedelta(seconds=61)).isoformat()
        with patch("closedloop.canary.now", return_value=after):
            report = canary.finish(self.loop, "exp")
        self.assertEqual(report["status"], "PASSED")
        self.assertEqual(sum(a["units"] for a in report["arms"].values()), 80)
        self.assertGreater(report["delta_ci95"][0], 0)
        self.assertEqual(report, canary.finish(self.loop, "exp"))
        self.assertEqual(canary.promote(self.loop, "exp"), experiment["candidate_id"])
        self.assertEqual(self.loop.rollback(), self.baseline)

    def test_missing_feedback_cannot_promote(self):
        exp = canary.start(self.loop, "missing", self.gate, duration_seconds=1, maturity_seconds=0,
                           min_units=1)
        after = (datetime.fromisoformat(exp["end_at"]) + timedelta(seconds=1)).isoformat()
        with patch("closedloop.canary.now", return_value=after):
            self.assertEqual(canary.finish(self.loop, "missing")["reason"], "insufficient_data")
        with self.assertRaises(LoopError):
            canary.promote(self.loop, "missing")
        self.assertEqual(self.loop.active()["id"], self.baseline)

    def test_cancel_canary_via_rollback(self):
        exp = canary.start(self.loop, "cancel", self.gate)
        self.assertEqual(self.loop.rollback(), self.baseline)
        self.assertEqual(self.loop.row("experiments", exp["id"])["state"], "CANCELLED")
