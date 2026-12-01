import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from closedloop import contracts, maintenance
from closedloop.core import Loop, LoopError, now


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.loop=Loop(self.temp.name)
        self.addCleanup(self.loop.close)
        self.definition={"schema":"measurements_v1","producer":"fixture/v1",
                         "features":[{"name":"speed","unit":"Hz","min":0,"max":120},
                                     {"name":"ratio","min":0,"max":1,"on_violation":"warning"}],
                         "required_fields":["device"]}

    def event(self,eid,vector,**kwargs):
        return dict({"event_id":eid,"source":"fixture","group_id":eid,"event_time":now(),
                     "feature_schema":"measurements_v1","features":vector,"device":"lab"},**kwargs)

    def test_register_is_immutable_and_strict_ingress_is_atomic(self):
        row=contracts.register(self.loop,self.definition)
        self.assertEqual(row,contracts.register(self.loop,self.definition))
        with self.assertRaises(LoopError):
            contracts.register(self.loop,dict(self.definition,producer="fixture/v2"))
        bad=self.event("unknown",[1,0],feature_schema="unknown_v1")
        with patch.dict(os.environ,{"CLOSEDLOOP_REQUIRE_CONTRACT":"1"}):
            with self.assertRaises(LoopError):
                self.loop.ingest_batch([self.event("good",[30,.1]),bad])
            self.assertEqual(self.loop.status()["events"],0)
            self.loop.ingest(self.event("good",[30,.1]))
        with self.assertRaises(LoopError):
            contracts.register(self.loop,dict(self.definition,features=[{"name":"x","min":2,"max":1}]))

    def test_late_registration_cannot_reinterpret_existing_data(self):
        self.loop.ingest(self.event("legacy",[30,.2]))
        with self.assertRaises(LoopError):
            contracts.register(self.loop,self.definition)

    def test_warnings_and_quarantine_have_versioned_evidence(self):
        contract=contracts.register(self.loop,self.definition)
        good=self.loop.ingest(self.event("good",[30,1.2]))
        bad=self.loop.ingest(self.event("bad",[-3,.2],device=None))
        shape=self.loop.ingest(self.event("shape",[32]))
        self.assertEqual(self.loop.work(),{"READY":1,"QUARANTINED":2})
        report=contracts.history(self.loop,good)["checks"][0]
        self.assertEqual(report["contract_sha256"],contract["sha256"])
        self.assertEqual(report["warnings"],[{"code":"out_of_range","field":"ratio"}])
        self.assertEqual({x["code"] for x in contracts.history(self.loop,bad)["checks"][0]["errors"]},
                         {"out_of_range","missing_metadata"})
        self.assertEqual(contracts.history(self.loop,shape)["checks"][0]["errors"],[{"code":"dimension_mismatch"}])
        self.loop.retry(bad)
        self.loop.work()
        self.assertEqual([r["attempt"] for r in contracts.history(self.loop,bad)["checks"]],[2,1])
        self.loop.annotate(good,1,0,"annotator","reviewer")
        release=self.loop.publish("verified",[{"sample_id":good,"split":"train"}])
        manifest=self.loop.manifest_root(release)
        self.assertEqual(manifest["quality"],dict(contract_sha256=contract["sha256"],checked_samples=1,warning_samples=1))
        self.assertEqual(manifest["members"][0]["quality_report_sha256"],report["report_sha256"])
        self.assertTrue(maintenance.integrity(self.loop)["passed"])
        with self.loop.transaction():
            self.loop.db.execute("DELETE FROM quality_checks WHERE sample_id=?",(good,))
        self.assertFalse(maintenance.integrity(self.loop)["passed"])
        with self.assertRaises(LoopError):
            list(self.loop.iter_dataset(release))
        with self.assertRaises(LoopError):
            self.loop.publish("other",[{"sample_id":good,"split":"train"}])

    def test_contract_requires_verified_original_bytes(self):
        contracts.register(self.loop,dict(self.definition,require_media=True))
        blob=b"fixture-original"; key=hashlib.sha256(blob).hexdigest()
        media=Path(self.temp.name)/"media";media.mkdir()
        (media/key).write_bytes(blob)
        ok=self.loop.ingest(self.event("valid",[30,.2],media_sha256=key))
        absent=self.loop.ingest(self.event("absent",[31,.2],media_sha256="a"*64))
        invalid=self.loop.ingest(self.event("invalid",[32,.2]))
        self.assertEqual(self.loop.work(),{"READY":1,"QUARANTINED":2})
        self.assertEqual(contracts.history(self.loop,ok)["status"],"READY")
        self.assertEqual(contracts.history(self.loop,absent)["checks"][0]["errors"],[{"code":"missing_or_corrupt_media"}])
        self.assertEqual(contracts.history(self.loop,invalid)["checks"][0]["errors"],[{"code":"invalid_media_reference"}])

    def test_expired_lease_does_not_write_duplicate_quality_report(self):
        contracts.register(self.loop,self.definition)
        sid=self.loop.ingest(self.event("lease",[30,.2]))
        old=self.loop.claim()
        with self.loop.transaction():
            self.loop.db.execute("UPDATE jobs SET lease_until=0 WHERE id=?",(old["id"],))
        new=self.loop.claim()
        with self.assertRaises(LoopError):
            self.loop.complete(old)
        self.assertEqual(self.loop.complete(new),"READY")
        self.assertEqual([r["attempt"] for r in contracts.history(self.loop,sid)["checks"]],[2])
