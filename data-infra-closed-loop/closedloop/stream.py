"""Restart-safe Apache Kafka ingress, durable rejection ledger and governed replay.

The metadata checkpoint is authoritative. Broker offsets are acknowledged only
after all event/sample/job and receipt updates commit in one transaction.
"""
import argparse
import base64
import json
import os
import re
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Optional

from .core import Loop, LoopError, digest, encode, identifier, now, timestamp

MAX_WIRE_BYTES = 2 * 1024 * 1024
MAX_BATCH_BYTES = 16 * 1024 * 1024
MAX_STAGING_WORKERS = 16
DEFAULT_S3_STAGING_WORKERS = 8
STREAM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
TOPIC = re.compile(r"[A-Za-z0-9_.-]{1,249}")


@dataclass(frozen=True)
class Record:
    partition: int
    offset: int
    value: Optional[bytes]
    key: Optional[bytes]
    owner: str


def source(loop, stream_id):
    row = loop.db.execute("SELECT * FROM stream_sources WHERE id=?", (stream_id,)).fetchone()
    if not row:
        raise LoopError("Unknown stream ID")
    return dict(row)


def bind(loop, stream_id, topic, cluster_id, topic_id, allow_retained_start=False):
    if (not isinstance(stream_id, str) or not STREAM_ID.fullmatch(stream_id) or
            not isinstance(topic, str) or not TOPIC.fullmatch(topic) or topic in (".","..") or
            not isinstance(cluster_id, str) or not cluster_id or not isinstance(topic_id, str) or not topic_id or
            type(allow_retained_start) is not bool):
        raise LoopError("Invalid stream identity")
    expected=(topic,cluster_id,topic_id,int(allow_retained_start))
    with loop.transaction():
        old=loop.db.execute("SELECT * FROM stream_sources WHERE id=?",(stream_id,)).fetchone()
        if old:
            if tuple(old[k] for k in ("topic","cluster_id","topic_id","allow_retained_start"))!=expected:
                raise LoopError("Stream ID is bound to another topic epoch or start policy")
        else:
            loop.db.execute("INSERT INTO stream_sources VALUES(?,?,?,?,?,?)",(stream_id,*expected,now()))
            loop.audit("stream_bound",stream_id,{"topic":topic,"cluster_id":cluster_id,"topic_id":topic_id})
    return source(loop,stream_id)


def position(loop, stream_id, partition, for_update=False):
    query="SELECT * FROM stream_partitions WHERE stream_id=? AND partition_id=?"
    if for_update and hasattr(loop.db,"begin_ingress"):
        query+=" FOR UPDATE"
    row=loop.db.execute(query,(stream_id,partition)).fetchone()
    return dict(row) if row else None


def assign(loop, stream_id, partition, low, high):
    if type(partition) is not int or partition<0 or any(type(i) is not int for i in (low,high)) or not 0<=low<=high:
        raise LoopError("Invalid broker watermarks")
    owner=identifier("stream_owner")
    with loop.transaction():
        binding=source(loop,stream_id)
        old=position(loop,stream_id,partition)
        if old:
            offset=old["next_offset"]
            if not low<=offset<=high:
                raise LoopError("Broker retention/truncation conflicts with durable stream checkpoint")
            loop.db.execute("UPDATE stream_partitions SET owner_token=?,updated=? WHERE stream_id=? AND partition_id=?",
                            (owner,now(),stream_id,partition))
        else:
            if low>0 and not binding["allow_retained_start"]:
                raise LoopError("History has expired; explicit retained-start policy on a new stream is required")
            offset=low
            loop.db.execute("INSERT INTO stream_partitions VALUES(?,?,?,?,?,?,?,?,?)",
                            (stream_id,partition,low,low,0,0,0,owner,now()))
            loop.audit("stream_partition_initialized",stream_id,{"partition":partition,"start_offset":low})
    return offset,owner


def relinquish(loop, stream_id, owners):
    if not owners:
        return
    with loop.transaction():
        for partition,owner in owners.items():
            loop.db.execute("UPDATE stream_partitions SET owner_token=NULL,updated=? WHERE stream_id=? AND partition_id=? AND owner_token=?",
                            (now(),stream_id,partition,owner))


def parse_event(raw):
    def pairs(items):
        found={}
        for key,value in items:
            if key in found:
                raise ValueError("Duplicate JSON key")
            found[key]=value
        return found

    def constant(_value):
        raise ValueError("Non-finite JSON constant")

    return json.loads(raw.decode("utf-8"),object_pairs_hook=pairs,parse_constant=constant)


def value_digest(value):
    # Domain-separate a null Kafka value from an empty byte string.
    return digest(b"\x00" if value is None else b"\x01"+value)


def wire_object(value,key):
    def b64(raw):
        return None if raw is None else base64.b64encode(raw).decode("ascii")
    return {"format":"closedloop_kafka_wire_v1","value_base64":b64(value),"key_base64":b64(key)}


def decode_wire(loop, receipt):
    obj=loop.get(receipt["raw_hash"])
    if obj.get("format")!="closedloop_kafka_wire_v1":
        raise LoopError("Unknown wire archive format")
    value,key=(None if obj[k] is None else base64.b64decode(obj[k],validate=True)
               for k in ("value_base64","key_base64"))
    if value_digest(value)!=receipt["value_sha256"]:
        raise LoopError("Stream archive value digest differs")
    return value,key


def stage(loop, record):
    if (type(record.partition) is not int or record.partition<0 or type(record.offset) is not int or
            not 0<=record.offset<2**63-1 or not record.owner or
            any(v is not None and not isinstance(v,bytes) for v in (record.value,record.key))):
        raise LoopError("Invalid stream record coordinates")
    if sum(len(v) for v in (record.value,record.key) if v is not None)>MAX_WIRE_BYTES:
        # Never acknowledge a payload we cannot archive in full.
        raise LoopError("Wire record exceeds archive limit; partition checkpoint not advanced")
    prepared=None
    rejection=None
    if record.value is None:
        rejection="tombstone"
    else:
        try:
            event=parse_event(record.value)
        except (ValueError,UnicodeError,RecursionError):
            rejection="invalid_json"
        else:
            try:
                prepared=loop.validate_event(event)
            except (ValueError,TypeError,OverflowError,UnicodeError,RecursionError):
                rejection="invalid_event"
            if prepared is not None:
                # Object writes are outside the data-error handler. I/O or
                # integrity failures must fail the batch, not become poison data.
                prepared["object_hash"]=loop.put({"features":event["features"]})
    return (record,prepared,rejection,loop.put(wire_object(record.value,record.key)),value_digest(record.value))


def wire_size(record):
    return len(record.value or b"")+len(record.key or b"")


def bounded_batches(records):
    batch=[]
    size=0
    for record in records:
        row_size=wire_size(record)
        if batch and size+row_size>MAX_BATCH_BYTES:
            yield batch
            batch=[]
            size=0
        batch.append(record)
        size+=row_size
    if batch:
        yield batch


def commit_batch(loop, stream_id, records, *, staging_executor=None, timings=None):
    if not isinstance(records,(list,tuple)) or not 1<=len(records)<=1000:
        raise LoopError("Stream batch must contain 1–1000 records")
    if sum(map(wire_size,records))>MAX_BATCH_BYTES:
        raise LoopError("Stream batch exceeds 16 MiB")
    started = time.monotonic_ns()
    if staging_executor is None:
        staged = [stage(loop, record) for record in records]
    else:
        # Threads only validate/hash and write immutable objects. map returns
        # results in input order, regardless of remote PUT completion order.
        staged = list(staging_executor.map(lambda record: stage(loop, record), records))
    prepared_at = time.monotonic_ns()
    summary={"accepted":0,"rejected":0,"replayed_offsets":0,"offsets":{}}
    with loop.transaction(ingress=True):
        source(loop,stream_id)
        states={p:position(loop,stream_id,p,for_update=True) for p in sorted({record.partition for record in records})}
        for record in records:
            state=states[record.partition]
            if not state or state["owner_token"]!=record.owner:
                raise LoopError("Stale stream partition owner")
        if hasattr(loop.db,"lock_events"):
            loop.db.lock_events(item[1]["event_id"] for item in staged if item[1] is not None)
        for record,prepared,rejection,raw_hash,value_sha256 in staged:
            partition=record.partition
            state=states[partition]
            old=loop.db.execute("SELECT * FROM stream_records WHERE stream_id=? AND partition_id=? AND record_offset=?",
                               (stream_id,partition,record.offset)).fetchone()
            if old:
                if old["raw_hash"]!=raw_hash or old["value_sha256"]!=value_sha256 or record.offset>=state["next_offset"]:
                    raise LoopError("Source offset was reused or ledger is inconsistent")
                summary["replayed_offsets"]+=1
                continue
            if record.offset<state["next_offset"]:
                raise LoopError("Unrecorded offset behind the authoritative checkpoint")
            event_id=prepared["event_id"] if prepared else None
            sample_id=None
            if prepared and not rejection:
                existing=loop.db.execute("SELECT digest FROM events WHERE id=?",(event_id,)).fetchone()
                if existing and existing["digest"]!=prepared["digest"]:
                    rejection="event_identity_conflict"
                elif (not existing and os.getenv("CLOSEDLOOP_REQUIRE_CONTRACT")=="1" and
                      not loop.db.execute("SELECT 1 FROM feature_contracts WHERE name=?",(prepared["feature_schema"],)).fetchone()):
                    rejection="unknown_contract"
                else:
                    sample_id=loop.save_prepared([prepared], event_locks_held=True)[0]
            outcome="REJECTED" if rejection else "ACCEPTED"
            if not rejection and sample_id is None:
                raise LoopError("Stream record has no outcome")
            loop.db.execute("INSERT INTO stream_records VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (stream_id,partition,record.offset,raw_hash,value_sha256,outcome,event_id,sample_id,rejection,now()))
            state["gap_offsets"]+=record.offset-state["next_offset"]
            state["next_offset"]=record.offset+1
            counter="rejected" if rejection else "accepted"
            state[counter+"_count"]+=1
            summary[counter]+=1
        for partition,state in states.items():
            loop.db.execute("UPDATE stream_partitions SET next_offset=?,accepted_count=?,rejected_count=?,gap_offsets=?,updated=? "
                            "WHERE stream_id=? AND partition_id=?",
                            (state["next_offset"],state["accepted_count"],state["rejected_count"],state["gap_offsets"],now(),stream_id,partition))
            summary["offsets"][partition]=state["next_offset"]
        loop.audit("stream_batch_committed",stream_id,summary)
    if timings is not None:
        timings["object_staging_ns"] = prepared_at - started
        timings["database_commit_ns"] = time.monotonic_ns() - prepared_at
    return summary


def status(loop, stream_id=None):
    query="SELECT id,topic,cluster_id,topic_id,allow_retained_start,created FROM stream_sources"
    sources=loop.db.execute(query+(" WHERE id=?" if stream_id else " ORDER BY id"),(stream_id,) if stream_id else ()).fetchall()
    return [dict(row,partitions=[dict(part) for part in loop.db.execute(
        "SELECT partition_id,start_offset,next_offset,accepted_count,rejected_count,gap_offsets,updated "
        "FROM stream_partitions WHERE stream_id=? ORDER BY partition_id",(row["id"],))]) for row in sources]


def rejections(loop, stream_id, partition, start=0, limit=100):
    source(loop,stream_id)
    if type(partition) is not int or partition<0 or type(start) is not int or start<0 or not 1<=limit<=1000:
        raise LoopError("Invalid rejection cursor")
    return [dict(row) for row in loop.db.execute(
        "SELECT partition_id,record_offset,value_sha256,event_id,reject_code,created FROM stream_records "
        "WHERE stream_id=? AND partition_id=? AND outcome='REJECTED' AND record_offset>=? ORDER BY record_offset LIMIT ?",
        (stream_id,partition,start,limit))]


def check_ledger(loop):
    issues=[]
    for part in loop.db.execute("SELECT * FROM stream_partitions"):
        totals=loop.db.execute("SELECT COUNT(CASE WHEN outcome='ACCEPTED' THEN 1 END) AS a, "
                               "COUNT(CASE WHEN outcome='REJECTED' THEN 1 END) AS r, COUNT(*) AS n, "
                               "MIN(record_offset) AS first_offset, MAX(record_offset) AS last_offset FROM stream_records "
                               "WHERE stream_id=? AND partition_id=?",(part["stream_id"],part["partition_id"])).fetchone()
        if (totals["a"]!=part["accepted_count"] or totals["r"]!=part["rejected_count"] or totals["n"]!=totals["a"]+totals["r"] or
                part["next_offset"]-part["start_offset"]!=totals["n"]+part["gap_offsets"] or
                part["gap_offsets"]<0 or (totals["n"] and (totals["first_offset"]<part["start_offset"] or
                totals["last_offset"]+1!=part["next_offset"]))):
            issues.append({"stream":part["stream_id"],"partition":part["partition_id"],"reason":"checkpoint_accounting_mismatch"})
    for receipt in loop.db.execute("SELECT * FROM stream_records"):
        try:
            value,_=decode_wire(loop,receipt)
            if receipt["outcome"]=="ACCEPTED":
                event=parse_event(value)
                sample=loop.row("samples",receipt["sample_id"])
                stored=loop.row("events",sample["event_id"])
                if (receipt["reject_code"] is not None or event["event_id"]!=receipt["event_id"] or
                        stored["id"]!=receipt["event_id"] or stored["digest"]!=digest(encode(event).encode())):
                    raise LoopError("Accepted stream event lineage differs")
            elif receipt["outcome"]!="REJECTED" or receipt["sample_id"] is not None or not receipt["reject_code"]:
                raise LoopError("Invalid rejected record")
        except Exception as exc:
            issues.append({"stream":receipt["stream_id"],"partition":receipt["partition_id"],
                           "offset":receipt["record_offset"],"reason":type(exc).__name__})
    return issues


def kafka_config():
    servers=os.getenv("CLOSEDLOOP_KAFKA_BOOTSTRAP")
    if not servers:
        raise LoopError("Configure CLOSEDLOOP_KAFKA_BOOTSTRAP")
    settings=json.loads(os.getenv("CLOSEDLOOP_KAFKA_SECURITY_JSON","{}"))
    allowed={"security.protocol","sasl.mechanisms","sasl.username","sasl.password","ssl.ca.location",
             "ssl.certificate.location","ssl.key.location","ssl.key.password"}
    if not isinstance(settings,dict) or set(settings)-allowed or any(not isinstance(v,str) for v in settings.values()):
        raise LoopError("Only documented Kafka TLS/SASL properties are accepted")
    return {"bootstrap.servers":servers,**settings}


def describe_topic(config, topic, admin=None):
    from confluent_kafka import TopicCollection
    from confluent_kafka.admin import AdminClient, ConfigResource, ResourceType
    if not isinstance(topic,str) or not TOPIC.fullmatch(topic) or topic in (".",".."):
        raise LoopError("Invalid Kafka topic")
    admin=admin or AdminClient(config)
    cluster=admin.describe_cluster(request_timeout=10).result(timeout=12)
    desc=admin.describe_topics(TopicCollection([topic]),request_timeout=10)[topic].result(timeout=12)
    ident=desc.topic_id
    opaque_id="%016x%016x"%(ident.get_most_significant_bits() & (2**64-1),ident.get_least_significant_bits() & (2**64-1))
    resource=ConfigResource(ResourceType.TOPIC,topic)
    settings=admin.describe_configs([resource],request_timeout=10)[resource].result(timeout=12)
    if (not cluster.cluster_id or not int(opaque_id,16) or desc.is_internal or not desc.partitions or
            settings["cleanup.policy"].value.strip()!="delete"):
        raise LoopError("Ingress requires an identified non-compacted, dedicated Kafka topic with cleanup.policy=delete")
    return cluster.cluster_id,opaque_id,desc


def inspect_topic(config, topic):
    cluster_id, topic_id, _ = describe_topic(config, topic)
    return cluster_id, topic_id


class KafkaAcknowledgementError(LoopError):
    """The ledger committed but the consumer group acknowledgement failed."""


def consume(loop,stream_id,topic,batch_size=100,stop_after=None,idle_timeout=None,
            allow_retained_start=False,stopped=None,after_durable=None,on_assignment=None,
            staging_workers=None,on_batch=None):
    from confluent_kafka import Consumer, KafkaException, TopicPartition
    if not 1<=batch_size<=1000 or (stop_after is not None and stop_after<=0) or (idle_timeout is not None and idle_timeout<=0):
        raise LoopError("Invalid consumer batch or termination settings")
    if staging_workers is None:
        staging_workers = DEFAULT_S3_STAGING_WORKERS if loop.remote_objects else 1
    if type(staging_workers) is not int or not 1 <= staging_workers <= MAX_STAGING_WORKERS:
        raise LoopError(f"Staging workers must be between 1 and {MAX_STAGING_WORKERS}")
    config=kafka_config()
    cluster,topic_id=inspect_topic(config,topic)
    bind(loop,stream_id,topic,cluster,topic_id,allow_retained_start)
    group="closedloop."+stream_id
    consumer=Consumer({**config,"group.id":group,"enable.auto.commit":False,"enable.auto.offset.store":False,
                       "auto.offset.reset":"error","isolation.level":"read_committed","partition.assignment.strategy":"range",
                       "allow.auto.create.topics":False,"max.poll.interval.ms":900000,"fetch.max.bytes":16*1024*1024,
                       "session.timeout.ms":15000,"heartbeat.interval.ms":3000,"queued.max.messages.kbytes":65536})
    owners={}
    last_identity=time.monotonic()

    def publish_assignment():
        if on_assignment is not None:
            on_assignment(tuple(sorted(owners)))

    def check_identity():
        nonlocal last_identity
        if inspect_topic(config,topic)!=(cluster,topic_id):
            raise LoopError("Kafka topic epoch changed during ingestion")
        last_identity=time.monotonic()

    def on_assign(client,partitions):
        check_identity()
        assigned=[]
        for part in partitions:
            if part.topic!=topic:
                raise LoopError("Unexpected Kafka topic assignment")
            low,high=client.get_watermark_offsets(part,timeout=10,cached=False)
            offset,owner=assign(loop,stream_id,part.partition,low,high)
            owners[part.partition]=owner
            assigned.append(TopicPartition(topic,part.partition,offset))
        client.assign(assigned)
        publish_assignment()

    def on_revoke(_client,partitions):
        old={p.partition:owners.pop(p.partition) for p in partitions if p.partition in owners}
        relinquish(loop,stream_id,old)
        publish_assignment()

    totals={"records":0,"accepted":0,"rejected":0,"replayed_offsets":0}
    last=time.monotonic()
    stopped=stopped or Event()
    executor = ThreadPoolExecutor(max_workers=staging_workers, thread_name_prefix="stream-object") if staging_workers > 1 else None
    try:
        consumer.subscribe([topic],on_assign=on_assign,on_revoke=on_revoke,on_lost=on_revoke)
        while not stopped.is_set() and (stop_after is None or totals["records"]<stop_after):
            if time.monotonic()-last_identity>=60:
                check_identity()
            count=batch_size if stop_after is None else min(batch_size,stop_after-totals["records"])
            fetch_started = time.monotonic_ns()
            messages=consumer.consume(num_messages=min(count,128),timeout=1.0)
            fetch_ns = time.monotonic_ns() - fetch_started
            if not messages:
                if idle_timeout is not None and time.monotonic()-last>=idle_timeout:
                    break
                continue
            records=[]
            for message in messages:
                if message.error():
                    raise KafkaException(message.error())
                if message.topic()!=topic or message.partition() not in owners:
                    raise LoopError("Kafka record lacks current assignment")
                records.append(Record(message.partition(),message.offset(),message.value(),message.key(),owners[message.partition()]))
            for batch in bounded_batches(records):
                timings = {} if on_batch else None
                report=commit_batch(loop,stream_id,batch,staging_executor=executor,timings=timings)
                if after_durable is not None:
                    after_durable(report)
                offsets=[TopicPartition(topic,p,n) for p,n in report["offsets"].items()]
                ack_started = time.monotonic_ns()
                ack_ok = False
                try:
                    acknowledged=consumer.commit(offsets=offsets,asynchronous=False)
                    if acknowledged is None or any(p.error for p in acknowledged):
                        raise KafkaAcknowledgementError("Kafka acknowledgement failed; durable checkpoint retained")
                    ack_ok = True
                finally:
                    if on_batch:
                        on_batch({**timings, "records": len(batch), "replayed_offsets": report["replayed_offsets"],
                                  "fetch_ns": fetch_ns, "kafka_ack_ns": time.monotonic_ns() - ack_started,
                                  "kafka_ack_ok": ack_ok})
                        fetch_ns = 0
                totals["records"]+=len(batch)
                for key in ("accepted","rejected","replayed_offsets"):
                    totals[key]+=report[key]
            last=time.monotonic()
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        try:
            consumer.close()
        finally:
            try:
                relinquish(loop,stream_id,owners)
            finally:
                owners.clear()
                publish_assignment()
    return totals


def send(config,topic,records):
    from confluent_kafka import Producer
    inspect_topic(config,topic)
    producer=Producer({**config,"enable.idempotence":True,"acks":"all","message.timeout.ms":30000,
                       "queue.buffering.max.messages":1000,"message.max.bytes":MAX_WIRE_BYTES+1024})
    delivered=0
    failures=[]

    def delivery(error,_message):
        nonlocal delivered
        if error:
            failures.append(error.code())
        else:
            delivered+=1

    def checkpoint():
        if producer.flush(35) or failures:
            raise LoopError("Kafka producer did not acknowledge all records; rerun using stable event IDs")

    for i,(value,key) in enumerate(records,1):
        if sum(len(v) for v in (value,key) if v is not None)>MAX_WIRE_BYTES:
            raise LoopError("Record exceeds archive limit")
        while True:
            try:
                producer.produce(topic,value=value,key=key,on_delivery=delivery)
                break
            except BufferError:
                producer.poll(0.1)
        producer.poll(0)
        if i%100==0:
            checkpoint()
    checkpoint()
    return {"acknowledged":delivered}


def file_records(path):
    incoming = nullcontext(sys.stdin.buffer) if path == "-" else Path(path).open("rb")
    with incoming as stream:
        while True:
            line=stream.readline(MAX_WIRE_BYTES+1)
            if not line:
                return
            if len(line)>MAX_WIRE_BYTES:
                raise LoopError("JSONL line exceeds archive limit")
            if not line.strip():
                continue
            event=parse_event(line)
            if not isinstance(event,dict) or not isinstance(event.get("event_id"),str) or not event["event_id"].strip():
                raise LoopError("Expected a JSON event with stable event_id")
            yield line.rstrip(b"\r\n"),event["event_id"].encode()


def replay_records(loop,stream_id,partition,start,end,limit):
    source(loop,stream_id)
    if (type(partition) is not int or partition<0 or type(start) is not int or type(end) is not int or
            not 0<=start<end or not 1<=limit<=10000):
        raise LoopError("Invalid replay interval")
    rows=loop.db.execute("SELECT * FROM stream_records WHERE stream_id=? AND partition_id=? AND record_offset>=? AND record_offset<? "
                         "AND outcome='ACCEPTED' ORDER BY record_offset LIMIT ?",(stream_id,partition,start,end,limit+1)).fetchall()
    if len(rows)>limit:
        raise LoopError("Replay range exceeds limit; select a smaller interval")

    def verify_policy(row):
        policy=loop.check_policy(row["sample_id"],"train")
        event=json.loads(loop.row("events",row["event_id"])["payload"])
        expiry=timestamp(event["expires_at"]) if event.get("expires_at") is not None else None
        if policy["usage"]!=event.get("usage","train_eval") or policy["expires_at"]!=expiry:
            raise LoopError("Exact replay would weaken current data usage policy")

    for row in rows:
        verify_policy(row)
    for row in rows:
        verify_policy(row)
        yield decode_wire(loop,row)


def replay(loop,stream_id,partition,start,end,topic,limit=1000):
    config=kafka_config()
    bound=source(loop,stream_id)
    if inspect_topic(config,topic)==(bound["cluster_id"],bound["topic_id"]):
        raise LoopError("Replay destination must be a different topic epoch")
    report=send(config,topic,replay_records(loop,stream_id,partition,start,end,limit))
    with loop.transaction():
        loop.audit("stream_replayed",stream_id,{"partition":partition,"start":start,"end":end,"destination_topic":topic,**report})
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",default="runtime")
    sub=parser.add_subparsers(dest="command",required=True)
    c=sub.add_parser("consume")
    c.add_argument("--stream-id",required=True);c.add_argument("--topic",required=True)
    c.add_argument("--batch-size",type=int,default=100);c.add_argument("--idle-timeout",type=float)
    c.add_argument("--staging-workers", type=int, help="Concurrent object writers (S3 default: 8; filesystem default: 1)")
    c.add_argument("--allow-retained-start",action="store_true")
    c=sub.add_parser("publish-jsonl");c.add_argument("--topic",required=True);c.add_argument("file")
    c=sub.add_parser("status");c.add_argument("--stream-id")
    c=sub.add_parser("rejections");c.add_argument("stream_id");c.add_argument("--partition",type=int,required=True)
    c.add_argument("--start",type=int,default=0);c.add_argument("--limit",type=int,default=100)
    c=sub.add_parser("replay");c.add_argument("stream_id");c.add_argument("--partition",type=int,required=True)
    c.add_argument("--start",type=int,required=True);c.add_argument("--end",type=int,required=True)
    c.add_argument("--to-topic",required=True);c.add_argument("--limit",type=int,default=1000)
    args=parser.parse_args()
    if args.command=="publish-jsonl":
        result=send(kafka_config(),args.topic,file_records(args.file))
    else:
        loop=Loop(args.root)
        try:
            if args.command=="consume":
                stopped=Event()
                for sig in (signal.SIGINT,signal.SIGTERM):
                    signal.signal(sig,lambda *_:stopped.set())
                result=consume(loop,args.stream_id,args.topic,args.batch_size,idle_timeout=args.idle_timeout,
                               allow_retained_start=args.allow_retained_start,stopped=stopped,
                               staging_workers=args.staging_workers)
            elif args.command=="status": result=status(loop,args.stream_id)
            elif args.command=="rejections": result=rejections(loop,args.stream_id,args.partition,args.start,args.limit)
            else: result=replay(loop,args.stream_id,args.partition,args.start,args.end,args.to_topic,args.limit)
        finally:
            loop.close()
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
