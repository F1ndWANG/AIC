"""Exercise Kafka, PostgreSQL, S3 and Iceberg on disposable CI resources."""
import json
import multiprocessing
import os
import socket
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from . import contracts, lake, maintenance, snapshot, stream
from .core import Loop, LoopError, encode, now
from .stream_metadata import RECEIPT_INSERT


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def event(i):
    return {"event_id": f"scale-event-{i}", "group_id": f"scale-group-{i}",
            "event_time": now(), "source": "scale_fixture", "usage": "train_eval",
            "feature_schema": "scale_features_v1", "features": [float(i % 3) * 10 + i / 1000, i / 100]}


def concurrent_ingress(root):
    barrier = Barrier(2, timeout=20)
    shared = [event(101), event(102)]

    def run(batch):
        loop = Loop(root)
        try:
            barrier.wait()
            return loop.ingest_batch(batch)
        finally:
            loop.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        left = executor.submit(run, shared + [event(103)])
        right = executor.submit(run, [event(104)] + list(reversed(shared)))
        first, second = left.result(timeout=30), right.result(timeout=30)
    require(first[:2] == list(reversed(second[1:])), "Concurrent insertion produced different sample IDs")
    return 4


def prepare_topics(config):
    from confluent_kafka import KafkaException
    from confluent_kafka.admin import AdminClient, NewTopic
    admin = AdminClient(config)
    deadline = time.monotonic() + 60
    while True:
        try:
            admin.list_topics(timeout=3)
            break
        except KafkaException:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    suffix = uuid.uuid4().hex[:10]
    names = [f"closedloop-{name}-{suffix}" for name in ("events", "replay", "compacted")]
    topics = [NewTopic(name, 3, 1, config={"cleanup.policy": "compact" if name == names[2] else "delete"})
              for name in names]
    for future in admin.create_topics(topics, request_timeout=20).values():
        future.result(timeout=22)
    try:
        stream.inspect_topic(config, names[2])
    except LoopError:
        pass
    else:
        raise AssertionError("Compacted topic accepted")
    return names[:2]


def produce_fixture(config, topic, events):
    from confluent_kafka import Producer
    producer = Producer({**config, "enable.idempotence": True, "acks": "all"})
    failure = []

    def delivery(error, _message):
        if error:
            failure.append(error.code())

    for i, payload in enumerate(events):
        producer.produce(topic, value=encode(payload).encode(), key=f"key-{i}".encode(),
                         partition=i % 3, on_delivery=delivery)
    producer.produce(topic, value=encode(events[0]).encode(), key=b"key-0", partition=0, on_delivery=delivery)
    producer.produce(topic, value=encode(dict(events[0], features=[999, 999])).encode(),
                     partition=0, on_delivery=delivery)
    producer.produce(topic, value=b"{broken", partition=1, on_delivery=delivery)
    producer.produce(topic, value=None, key=b"null", partition=1, on_delivery=delivery)
    producer.produce(topic, value=encode(dict(event(200), feature_schema="missing")).encode(),
                     partition=2, on_delivery=delivery)
    require(not producer.flush(30) and not failure, "Kafka fixture could not be produced")
    return len(events) + 5


def crash_consumer(root, topic):
    loop = Loop(root)
    try:
        stream.consume(loop, "scale_ingress", topic, batch_size=1, stop_after=1, idle_timeout=40,
                       after_durable=lambda _report: os._exit(73))
    finally:
        loop.close()


def assert_uncommitted(config, topic):
    from confluent_kafka import Consumer, TopicPartition
    consumer = Consumer({**config, "group.id": "closedloop.scale_ingress", "enable.auto.commit": False})
    try:
        partitions = consumer.committed([TopicPartition(topic, i) for i in range(3)], timeout=10)
        require(all(part.offset < 0 and not part.error for part in partitions), "Kafka offset advanced before acknowledgement")
    finally:
        consumer.close()


def reject_unavailable_store(loop, root, topic, config):
    """Give the real S3 SDK a reserved loopback port without a listening service."""
    from botocore.exceptions import EndpointConnectionError

    before = loop.status()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved_port:
        reserved_port.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{reserved_port.getsockname()[1]}"
        with patch.dict(os.environ, {"CLOSEDLOOP_S3_ENDPOINT": endpoint}):
            broken = Loop(root)
            try:
                stream.consume(broken, "scale_ingress", topic, batch_size=4, stop_after=4,
                               idle_timeout=30, staging_workers=4)
            except EndpointConnectionError:
                pass
            else:
                raise AssertionError("Unavailable S3 endpoint did not block ingestion")
            finally:
                broken.close()
    after = loop.status()
    require(all(after[name] == before[name] for name in ("stream_records", "events", "samples", "jobs")),
            "Object failure committed a receipt, sample or quality job")
    positions = stream.status(loop, "scale_ingress")[0]["partitions"]
    require(len(positions) == 3 and all(row["next_offset"] == row["start_offset"] == 0 for row in positions),
            "Object failure advanced the database checkpoint")
    assert_uncommitted(config, topic)


def stream_case(loop, root, events):
    config = stream.kafka_config()
    topic, replay_topic = prepare_topics(config)
    sent = produce_fixture(config, topic, events)
    reject_unavailable_store(loop, root, topic, config)
    process = multiprocessing.get_context("spawn").Process(target=crash_consumer, args=(root, topic))
    process.start()
    process.join(65)
    if process.is_alive():
        process.terminate()
        process.join(10)
    require(process.exitcode == 73, "Consumer did not terminate in the commit/ack window")
    require(loop.status()["stream_records"] == 1, "Database receipt did not survive consumer crash")
    assert_uncommitted(config, topic)
    resumed = stream.consume(loop, "scale_ingress", topic, batch_size=12, stop_after=sent - 1, idle_timeout=40)
    require(resumed == {"records": sent - 1, "accepted": len(events), "rejected": 4, "replayed_offsets": 0},
            "Database checkpoint did not resume all partitions")
    state = stream.status(loop, "scale_ingress")[0]["partitions"]
    require(len(state) == 3 and sum(p["next_offset"] for p in state) == sent, "Offset totals differ")
    codes = {r["reject_code"] for p in range(3) for r in stream.rejections(loop, "scale_ingress", p)}
    require(codes == {"invalid_json", "event_identity_conflict", "tombstone", "unknown_contract"}, "Rejection ledger differs")
    count_before = loop.status()["events"]
    require(stream.replay(loop, "scale_ingress", 0, 0, 3, replay_topic) == {"acknowledged": 3}, "Replay failed")
    replayed = stream.consume(loop, "scale_replay", replay_topic, stop_after=3, idle_timeout=30)
    require(replayed["accepted"] == 3 and loop.status()["events"] == count_before, "Replay duplicated samples")
    expected = loop.db.execute("SELECT raw_hash FROM stream_records WHERE stream_id='scale_ingress' AND partition_id=0 AND record_offset<3").fetchall()
    actual = loop.db.execute("SELECT raw_hash FROM stream_records WHERE stream_id='scale_replay'").fetchall()
    require(sorted(r["raw_hash"] for r in actual) == sorted(r["raw_hash"] for r in expected), "Replay altered Kafka key/value bytes")
    return {"partitions": len(state), "source_records": sent, "unique_events": len(events), "rejected": 4,
            "crash_after_database_commit_verified": True, "checkpoint_resume_verified": True,
            "compacted_topic_rejected": True, "exact_replayed_records": 3,
            "object_write_failure": {"s3_error": "EndpointConnectionError", "checkpoint_unchanged": True,
                                     "broker_offset_unchanged": True, "same_records_recovered": True}}


def build_release(loop, events):
    completed = loop.work()
    require(completed.get("READY") == len(events) + 4, "Quality Worker did not process stream data")
    members = []
    for i, item in enumerate(events):
        sample = loop.db.execute("SELECT id FROM samples WHERE event_id=?", (item["event_id"],)).fetchone()["id"]
        annotation = loop.annotate(sample, 1, i % 3, "annotation_fixture", "review_fixture")
        split = "train" if i < 18 else "validation" if i < 24 else "test"
        members.append({"sample_id": sample, "split": split, "annotation_revision_id": annotation})
    release_id = loop.publish("scale-fixture-release", members, shard_size=8)
    trained = loop.train(release_id)
    require(loop.evaluate(trained, min_accuracy=0.9)["passed"], "Stream release could not train a model")
    return release_id, members[0]["sample_id"]


def external_catalog():
    from pyiceberg.catalog import load_catalog
    return load_catalog(
        "scale_ci", type="sql", uri=os.environ["CLOSEDLOOP_ICEBERG_CATALOG_URI"],
        warehouse="s3://" + os.environ["CLOSEDLOOP_S3_BUCKET"] + "/scale-iceberg",
        **{"s3.endpoint": os.environ["CLOSEDLOOP_S3_ENDPOINT"], "s3.region": os.environ["AWS_DEFAULT_REGION"],
           "s3.access-key-id": os.environ["AWS_ACCESS_KEY_ID"], "s3.secret-access-key": os.environ["AWS_SECRET_ACCESS_KEY"],
           "s3.force-virtual-addressing": "false"},
    )


class ReceiptInterrupted(RuntimeError):
    pass


def lake_case(loop, release_id, catalog):
    with patch("closedloop.lake.register_report", side_effect=ReceiptInterrupted):
        try:
            lake.publish(loop, release_id, catalog, "scale_ci", batch_rows=4)
        except ReceiptInterrupted:
            pass
        else:
            raise AssertionError("Iceberg receipt failure injection did not run")
    require(loop.status()["lake_publications"] == 0, "Interrupted publication wrote a receipt")
    report = lake.publish(loop, release_id, catalog, "scale_ci", batch_rows=4)
    require(lake.publish(loop, release_id, catalog, "scale_ci") == report, "Publication created a duplicate snapshot")
    verified = lake.verify(loop, release_id, catalog, "scale_ci")
    require(report["row_counts"] == {"train": 18, "validation": 6}, "Reserved test data leaked to Iceberg")
    require(bool(report["contract_sha256"]) and verified["parquet_files"] >= 2, "Partitioned contract evidence missing")
    table = catalog.load_table(report["table_name"])
    tasks = list(table.scan(snapshot_id=report["snapshot_id"]).plan_files())
    require(all(task.file.file_path.startswith("s3://") and task.file.file_format.value == "PARQUET" for task in tasks),
            "Real S3 Parquet data files not found")
    return {"parquet_files": verified["parquet_files"], "row_counts": report["row_counts"],
            "snapshot_id": report["snapshot_id"], "sql_catalog": "postgresql", "file_store": "s3",
            "interrupted_receipt_reconciled": True, "idempotent_publication": True,
            "row_content_verified": True, "holdout_isolation_verified": True}


def restore_case(loop, folder, release, catalog):
    target_dir = Path(folder) / "scale-snapshot"
    manifest = snapshot.export_snapshot(loop, target_dir)
    with patch.dict(os.environ, {"CLOSEDLOOP_POSTGRES_DSN": "", "CLOSEDLOOP_S3_BUCKET": ""}):
        target = Loop(Path(folder) / "restored-local")
        try:
            restored = snapshot.restore_snapshot(target, target_dir)
            require(target.status()["stream_records"] == loop.status()["stream_records"], "Restored Kafka ledger differs")
            require(lake.verify(target, release, catalog, "scale_ci")["verified"], "Restored Iceberg receipt was unusable")
        finally:
            target.close()
    return {"tables": restored["metadata_tables"], "snapshot_files": manifest["files"],
            "receipt_integrity": restored["integrity"]["passed"]}


def postgres_batch_case(loop, root):
    from psycopg.errors import ForeignKeyViolation

    stream_id = "scale_postgres_batch"
    stream.bind(loop, stream_id, "batch-fixture", "fixture-cluster", "fixture-topic")
    owners = [stream.assign(loop, stream_id, partition, 0, 10)[1] for partition in (0, 1)]
    shared = event(1000)

    def record(partition, offset, payload):
        return stream.Record(partition, offset, encode(payload).encode(), b"batch-key", owners[partition])

    first = record(0, 0, shared)
    before = loop.status()
    insert_values = loop.db.insert_values

    def reject_receipt(prefix, rows):
        if prefix == RECEIPT_INSERT:
            rows = [row[:7] + ("absent-fixture-sample",) + row[8:] for row in rows]
        return insert_values(prefix, rows)

    # Make the real PostgreSQL receipt INSERT fail after all event metadata INSERTs.
    with patch.object(loop.db, "insert_values", side_effect=reject_receipt):
        try:
            stream.commit_batch(loop, stream_id, [first])
        except ForeignKeyViolation:
            pass
        else:
            raise AssertionError("Database did not reject the invalid receipt")
    after = loop.status()
    require(all(before[key] == after[key] for key in ("events", "samples", "jobs", "stream_records", "audit")),
            "Receipt failure left partially committed metadata")
    require(stream.position(loop, stream_id, 0)["next_offset"] == 0, "Receipt failure advanced the checkpoint")

    other = event(1001)
    third = event(1002)
    gate = Barrier(2, timeout=20)

    def concurrent_batch(records):
        client = Loop(root)
        try:
            gate.wait()
            timings = {}
            result = stream.commit_batch(client, stream_id, records, timings=timings)
            return result, timings["database_statements"]
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        left = executor.submit(concurrent_batch, [first, first, record(0, 1, other)])
        right = executor.submit(concurrent_batch, [record(1, 0, other), record(1, 1, shared), record(1, 2, third)])
        first_report, first_statements = left.result(timeout=30)
        second_report, second_statements = right.result(timeout=30)
    require(first_report == {"accepted": 2, "rejected": 0, "replayed_offsets": 1, "offsets": {0: 2}} and
            second_report == {"accepted": 3, "rejected": 0, "replayed_offsets": 0, "offsets": {1: 3}},
            "The concurrent grouped receipts differ from their partition order")
    require(loop.status()["events"] - before["events"] == 3, "Overlapping PostgreSQL batches registered duplicate events")
    require(max(first_statements, second_statements) <= 17, "Batch registration used unexpected extra statements")
    return {"foreign_key_rollback_verified": True, "overlapping_partitions_verified": True,
            "unique_events": 3, "record_receipts": 5, "statements_per_batch": [first_statements, second_statements]}


def main():
    required = ("CLOSEDLOOP_POSTGRES_DSN", "CLOSEDLOOP_S3_BUCKET", "CLOSEDLOOP_KAFKA_BOOTSTRAP", "CLOSEDLOOP_ICEBERG_CATALOG_URI")
    require(all(os.getenv(name) for name in required), "Configure isolated external test resources")
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CLOSEDLOOP_REQUIRE_CONTRACT": "1"}):
        root = str(Path(folder) / "runtime")
        loop = Loop(root)
        try:
            require(not any(loop.status()[key] for key in ("events", "stream_sources", "lake_publications")),
                    "Scale acceptance requires an empty metadata database")
            contracts.register(loop, {"schema": "scale_features_v1", "producer": "ci_fixture",
                                      "features": [{"name": "x"}, {"name": "y"}]})
            count = concurrent_ingress(root)
            require(loop.status()["events"] == count, "Concurrent PostgreSQL ingress lost or duplicated records")
            events = [event(i) for i in range(30)]
            kafka = stream_case(loop, root, events)
            require(loop.status()["events"] == count + len(events), "Kafka idempotency accounting mismatch")
            release, restricted_sample = build_release(loop, events)
            catalog = external_catalog()
            iceberg = lake_case(loop, release, catalog)
            restored = restore_case(loop, folder, release, catalog)
            loop.restrict(restricted_sample, "revoked", "ci_fixture")
            for read in (lambda: lake.verify(loop, release, catalog, "scale_ci"),
                         lambda: list(stream.replay_records(loop, "scale_ingress", 0, 0, 1, 10))):
                try:
                    read()
                except LoopError:
                    pass
                else:
                    raise AssertionError("Revoked data remained readable through a governed entry point")
            grouped_metadata = postgres_batch_case(loop, root)
            integrity = maintenance.integrity(loop)
            require(integrity["passed"], "Stream/lake ledger integrity failed")
            print(json.dumps({"postgres_concurrent_unique_events": count, "kafka": kafka, "iceberg": iceberg,
                              "postgresql_batch_commit": grouped_metadata, "restore": restored,
                              "revocation_verified": True, "integrity": integrity}, indent=2))
        finally:
            loop.close()


if __name__ == "__main__":
    main()
