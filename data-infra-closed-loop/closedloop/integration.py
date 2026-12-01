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

from . import maintenance, workflow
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
    one = ingest_video(loop,video,"integration-video-1","synthetic","video-1",now(),True,usage="train_eval")
    two = ingest_video(loop,video,"integration-video-2","synthetic","video-2",now(),True,usage="train_eval")
    loop.work()
    require(loop.row("samples",one)["status"]=="READY" and loop.row("samples",two)["status"]=="READY","Video processing failed")
    result = near_duplicates(loop)
    require(any({m["left"],m["right"]}=={one,two} for m in result["matches"]),"Duplicate video not found")
    for sid in (one,two):
        loop.annotate(sid,1,2,"synthetic","reviewer")
    loop.publish("integration-video", [{"sample_id":one,"split":"train"}])
    try:
        loop.publish("integration-video-conflict",[{"sample_id":two,"split":"test"}])
    except LoopError:
        pass
    else:
        raise LoopError("Same video crossed the train/test boundary")
    return {"decoded_video_samples":2,"duplicate_found":True,"split_protected":True}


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
    require(1<=args.events<=10000,"Invalid fixture size")
    with tempfile.TemporaryDirectory() as temporary:
        root=Path(temporary)/"runtime"
        result=verify(root,4,args.events)
        if args.external:
            result["conditional_put_verified"]=remote_contract()
        loop=Loop(root)
        try:
            result["orchestration"]=orchestration(loop)
            if not args.skip_video:
                result["media"]=media_case(loop,temporary)
            result["integrity"]=maintenance.integrity(loop)
            require(result["integrity"]["passed"],"Integrity verification failed")
        finally:
            loop.close()
        print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
