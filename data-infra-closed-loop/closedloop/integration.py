"""Dedicated backend acceptance. Uses real PG/S3 when configured, synthetic labels."""
import argparse
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from . import contracts, maintenance, snapshot, workflow
from .acceptance import verify
from .core import Loop, LoopError, now
from .video import ingest_video, near_duplicates


def require(condition, message):
    if not condition:
        raise LoopError(message)


def orchestration(loop):
    loop.rollback()
    for i in range(24):
        loop.ingest({"event_id":"integration-candidate-"+str(i), "group_id":"integration-candidate-"+str(i),
                     "source":"synthetic_shift", "event_time":now(), "features":[1.6, .01+i/100000]})
    loop.work()
    row = workflow.create(loop, "integration-workflow", budget=18, voters=["a","b"], reviewer="r",
                          min_accuracy=.8, auto_canary=True, auto_promote=True,
                          experiment={"candidate_bps":5000, "duration_seconds":120, "maturity_seconds":0,
                                      "min_units":10,"min_coverage":1,"feedback_source":"integration_review"})
    for _ in range(10):
        row = workflow.tick(loop, heartbeat=False, poll_seconds=0)
        require(row is not None and row["state"] not in workflow.TERMINAL, "Workflow stopped before annotations")
        if row["stage"] == "WAIT_LABELS":
            break
    require(row["stage"]=="WAIT_LABELS", "Workflow failed to assign candidates")
    for item in row["payload"]["rounds"]:
        if not item.get("annotation_revision_id"):
            for voter in ("a","b"):
                loop.vote(item["sample_id"],item["revision"],voter,1,require_assignment=True)
            loop.review(item["sample_id"],item["revision"],"r",require_assignment=True)
    for _ in range(15):
        row = workflow.tick(loop, heartbeat=False, poll_seconds=0)
        require(row is not None and row["state"] not in workflow.TERMINAL, "Workflow stopped before canary")
        if row["stage"] == "WAIT_CANARY":
            break
    require(row["stage"]=="WAIT_CANARY","Workflow did not reach canary")
    experiment = loop.row("experiments",row["payload"]["experiment"])
    for i in range(80):
        sid = loop.ingest({"event_id":"integration-business-"+str(i),"group_id":"integration-business-"+str(i),
                           "source":"synthetic_business","event_time":now(),"features":[1.6,.1+i/100000]})
        # The normal quality queue processes every new event before serving it.
        loop.work()
        prediction = loop.predict(sid,"integration-request-"+str(i))
        loop.feedback("integration-feedback-"+str(i),prediction["id"],1,"integration_review",now())
    future = datetime.fromisoformat(experiment["end_at"])+timedelta(seconds=1)
    # Advance the decision clock only in this dedicated test. Stored prediction and feedback times are real.
    with patch("closedloop.workflow.time.time",return_value=future.timestamp()), patch("closedloop.canary.now",return_value=future.isoformat()):
        row = workflow.tick(loop,heartbeat=False)
    require(row["stage"]=="PROMOTE","Canary evidence did not pass")
    with patch("closedloop.workflow.time.time",return_value=future.timestamp()):
        row = workflow.tick(loop,heartbeat=False)
    require(row["state"]=="SUCCEEDED" and loop.active()["id"]==row["payload"]["deployment"],"Workflow promotion failed")
    online = loop.get(row["payload"]["online_report_hash"])
    loop.rollback()
    return {"workflow_state":row["state"],"online_delta":online["accuracy_delta"],
            "online_ci95":online["delta_ci95"],"feedback_groups":sum(x["labeled"] for x in online["arms"].values()),
            "observation_clock_simulated":True,"rollback":True}


def media_case(loop, folder):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise LoopError("FFmpeg and FFprobe are required for media integration")
    video = Path(folder)/"fixture.mp4"
    subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=size=96x64:rate=12",
                    "-t","4","-c:v","mpeg4","-pix_fmt","yuv420p",str(video)],check=True,timeout=60)
    contract=contracts.register(loop,{"schema":"video_pts_first_900_packets_v1","producer":"closedloop.video.timing_features/v1",
        "require_media":True,"features":[{"name":"median_fps","unit":"Hz","min":0.01},
        {"name":"relative_gap_mad","min":0},{"name":"long_gap_fraction","min":0,"max":1},
        {"name":"non_positive_gap_fraction","min":0,"max":1}]})
    one = ingest_video(loop,video,"integration-video-1","synthetic","video-1",now(),True,usage="train_eval")
    two = ingest_video(loop,video,"integration-video-2","synthetic","video-2",now(),True,usage="train_eval")
    loop.work()
    require(loop.row("samples",one)["status"]=="READY" and loop.row("samples",two)["status"]=="READY","Video processing failed")
    result = near_duplicates(loop)
    require(any({m["left"],m["right"]}=={one,two} for m in result["matches"]),"Duplicate video not found")
    for sid in (one,two):
        loop.annotate(sid,1,2,"synthetic","reviewer")
    loop.publish("integration-video", [{"sample_id":one,"split":"train"}])
    require(loop.manifest_root("integration-video")["quality"]["contract_sha256"]==contract["sha256"],"Video quality evidence was not pinned")
    try:
        loop.publish("integration-video-conflict",[{"sample_id":two,"split":"test"}])
    except LoopError:
        pass
    else:
        raise LoopError("Same video crossed the train/test boundary")
    return {"decoded_video_samples":2,"duplicate_found":True,"split_protected":True,"media_contract_verified":True}


def contract_case(loop):
    contract=contracts.register(loop,{"schema":"integration_contract_v1","producer":"synthetic_fixture",
         "features":[{"name":"measurement","min":0,"max":10},{"name":"signal","min":0,"max":1,"on_violation":"warning"}],
         "required_fields":["device_family"]})
    with patch.dict(os.environ,{"CLOSEDLOOP_REQUIRE_CONTRACT":"1"}):
        common={"source":"fixture","event_time":now(),"feature_schema":contract["schema"],"device_family":"synthetic"}
        valid=loop.ingest(dict(common,event_id="contract-pass",group_id="contract-pass",features=[5.5,1.5]))
        invalid=loop.ingest(dict(common,event_id="contract-fail",group_id="contract-fail",features=[-5.5,.5]))
        try:
            loop.ingest(dict(common,event_id="contract-unknown",group_id="contract-unknown",feature_schema="unregistered",features=[1]))
        except LoopError:
            pass
        else:
            raise LoopError("Strict ingestion accepted an unknown contract")
    result=loop.work()
    require(result=={"READY":1,"QUARANTINED":1},"Contract outcomes do not match fixture")
    passed=contracts.history(loop,valid)["checks"][0]
    failed=contracts.history(loop,invalid)["checks"][0]
    require(passed["warnings"]==[{"code":"out_of_range","field":"signal"}] and failed["errors"]==[{"code":"out_of_range","field":"measurement"}],"Quality reasons differ")
    loop.annotate(valid,1,1,"fixture","reviewer")
    loop.publish("integration-quality-release",[{"sample_id":valid,"split":"train"}])
    manifest=loop.manifest_root("integration-quality-release")
    require(manifest["quality"]["warning_samples"]==1 and manifest["members"][0]["quality_report_sha256"]==passed["report_sha256"],"Release quality binding failed")
    return {"strict_ingress_verified":True,"warning_sample_ready":True,"invalid_sample_quarantined":True,"release_quality_pinned":True}


def remote_contract():
    """Verify that the configured disposable S3 service honors conditional PUT."""
    import boto3
    from botocore.exceptions import ClientError
    client = boto3.client("s3", endpoint_url=os.getenv("CLOSEDLOOP_S3_ENDPOINT") or None)
    bucket = os.environ["CLOSEDLOOP_S3_BUCKET"]
    prefix = os.getenv("CLOSEDLOOP_S3_PREFIX", "closedloop").strip("/")
    import uuid
    key = prefix + "/integration-conditional-" + uuid.uuid4().hex
    client.put_object(Bucket=bucket, Key=key, Body=b"original", IfNoneMatch="*")
    try:
        client.put_object(Bucket=bucket, Key=key, Body=b"changed", IfNoneMatch="*")
    except ClientError as exc:
        require(exc.response["Error"]["Code"] in ("PreconditionFailed", "412"), "Unexpected conditional PUT status")
    else:
        raise LoopError("S3 backend did not enforce If-None-Match")
    response = client.get_object(Bucket=bucket, Key=key)
    with response["Body"] as body:
        require(body.read() == b"original", "S3 conditional write modified existing content")
    return True


def snapshot_case(loop, folder, environment):
    """Exercise portable recovery with actual durable artifacts and in-flight work."""
    root = Path(folder)
    sid = loop.ingest({"event_id":"integration-snapshot-in-flight","group_id":"snapshot-in-flight",
                       "source":"synthetic","event_time":now(),"features":[1,2]})
    abandoned = loop.claim(lease_seconds=1800)
    require(abandoned and abandoned["sample_id"]==sid,"Snapshot fixture did not acquire lease")
    expected = {key:loop.lineage(key) for key in ("request-0","integration-request-0")}
    expected_contract=contracts.get(loop,"integration_contract_v1")
    expected_quality=loop.manifest_root("integration-quality-release")
    active = loop.active()
    report = snapshot.export_snapshot(loop,root/"source-snapshot")

    def check(target):
        require(target.active()==active,"Restored active deployment differs")
        require(all(target.lineage(key)==value for key,value in expected.items()),"Restored lineage differs")
        require(contracts.get(target,"integration_contract_v1")==expected_contract and
                target.manifest_root("integration-quality-release")==expected_quality,"Restored contract or quality evidence differs")
        list(target.iter_dataset("integration-quality-release","train"))
        require(target.row("jobs",abandoned["id"])["state"]=="RUNNING","Missing unfinished work")

    def resume(target):
        job = target.claim()
        require(job and job["sample_id"]==sid and job["token"]!=abandoned["token"],"Restore did not fence old lease")
        try:
            target.complete(abandoned)
        except LoopError:
            pass
        else:
            raise LoopError("Restored backend accepted stale worker token")
        require(target.complete(job)=="READY","Restored backend could not finish work")

    # The first destination uses SQLite + files even when the source is PG/S3.
    # If a second external destination was configured, export the restored local
    # database back to PG/S3, thereby testing both portability directions.
    with patch.dict(os.environ,{"CLOSEDLOOP_POSTGRES_DSN":"","CLOSEDLOOP_S3_BUCKET":""}):
        local=Loop(root/"restored-local")
        try:
            restored=snapshot.restore_snapshot(local,root/"source-snapshot")
            check(local)
            if environment:
                snapshot.export_snapshot(local,root/"local-snapshot")
            resume(local)
            require(maintenance.integrity(local)["passed"],"Restored local integrity failed")
        finally:
            local.close()
    result={"exported_files":report["files"],"exported_bytes":report["bytes"],
            "metadata_tables":restored["metadata_tables"],"local_restore_verified":True,
            "lineage_verified":True,"lease_recovery_verified":True,
            "quality_evidence_preserved":True,
            "media_objects":report["media"]}
    if environment:
        with patch.dict(os.environ,environment):
            target=Loop(root/"restored-external")
            try:
                recovered=snapshot.restore_snapshot(target,root/"local-snapshot")
                check(target)
                resume(target)
                # PostgreSQL sequence must advance after imported audit IDs.
                before=target.db.execute("SELECT MAX(seq) AS seq FROM audit").fetchone()["seq"]
                with target.transaction():
                    target.audit("snapshot_acceptance","integration",{})
                after=target.db.execute("SELECT MAX(seq) AS seq FROM audit").fetchone()["seq"]
                require(after>before,"Audit identity did not advance after restore")
                require(maintenance.integrity(target)["passed"],"Restored external integrity failed")
                result.update({"external_restore_verified":True,"audit_sequence_verified":True,
                               "external_integrity":recovered["integrity"]["passed"]})
            finally:
                target.close()
    # The original source is still independent and can complete its own lease.
    require(loop.complete(abandoned)=="READY","Source changed during snapshot round trip")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--external",action="store_true")
    parser.add_argument("--events",type=int,default=100)
    parser.add_argument("--skip-video",action="store_true")
    args=parser.parse_args()
    pg, s3 = bool(os.getenv("CLOSEDLOOP_POSTGRES_DSN")), bool(os.getenv("CLOSEDLOOP_S3_BUCKET"))
    if args.external:
        require(pg and s3,"External integration requires configured PostgreSQL and S3")
    elif pg or s3:
        raise LoopError("Explicit --external required for dedicated backend writes")
    restore_dsn=os.getenv("CLOSEDLOOP_RESTORE_DSN")
    restore_prefix=os.getenv("CLOSEDLOOP_RESTORE_S3_PREFIX")
    environment=None
    if restore_dsn or restore_prefix:
        source_prefix=os.getenv("CLOSEDLOOP_S3_PREFIX","closedloop").strip("/")
        require(args.external and bool(restore_dsn) and bool(restore_prefix),
                "External restore requires a dedicated destination DSN and S3 prefix")
        require(restore_dsn!=os.getenv("CLOSEDLOOP_POSTGRES_DSN") and restore_prefix.strip("/")
                and restore_prefix.strip("/")!=source_prefix,"Restore destination must differ from source")
        environment={"CLOSEDLOOP_POSTGRES_DSN":restore_dsn,"CLOSEDLOOP_S3_PREFIX":restore_prefix}
    require(1<=args.events<=10000,"Invalid fixture size")
    with tempfile.TemporaryDirectory() as temporary:
        root=Path(temporary)/"runtime"
        result=verify(root,4,args.events)
        if args.external:
            result["conditional_put_verified"]=remote_contract()
        loop=Loop(root)
        try:
            result["orchestration"]=orchestration(loop)
            result["data_contract"]=contract_case(loop)
            if not args.skip_video:
                result["media"]=media_case(loop,temporary)
            result["snapshot"]=snapshot_case(loop,temporary,environment)
            result["integrity"]=maintenance.integrity(loop)
            require(result["integrity"]["passed"],"Integrity verification failed")
        finally:
            loop.close()
        print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
