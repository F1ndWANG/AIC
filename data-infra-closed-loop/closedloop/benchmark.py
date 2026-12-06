"""Measure an isolated Kafka-to-quality pipeline with an optional broker-loss exercise."""
import argparse
import json
import math
import os
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock

from . import contracts, stream, stream_health
from .core import Loop, LoopError, digest, encode, now


def percentile_ms(values):
    ordered = sorted(values)
    if not ordered or ordered[0] < 0:
        raise LoopError("Latency observations must be nonnegative and nonempty")
    return {name: round(ordered[math.ceil(fraction * len(ordered)) - 1] / 1_000_000, 3)
            for name, fraction in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("max", 1.0))}


def payload(source, index, size):
    event_id = f"{source}-{index:07d}"
    source_feature = int(digest(source.encode())[:12], 16)
    data = {"event_id": event_id, "group_id": event_id, "source": source, "event_time": now(),
            "usage": "train_eval", "feature_schema": "benchmark_numeric_v1",
            "features": [index, source_feature], "padding": ""}
    padding = size - len(encode(data).encode())
    if padding < 0:
        raise LoopError("Synthetic payload size is below the event envelope size")
    data["padding"] = "x" * padding
    return event_id, encode(data).encode()


def emit(path, value):
    destination = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    try:
        # Readers only see a complete result. Preserve pre-existing reports.
        os.link(temporary, destination)
    finally:
        temporary.unlink()


def wait_for(description, probe, timeout, check=None):
    from confluent_kafka import KafkaError, KafkaException
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if check:
            check()
        try:
            result = probe()
            if result:
                return result
        except (KafkaException, TimeoutError) as exc:
            detail = exc.args[0] if exc.args else None
            last_error = detail.name() if isinstance(detail, KafkaError) else type(exc).__name__
        time.sleep(0.2)
    detail = f" ({last_error})" if last_error else ""
    raise LoopError(f"Timed out waiting for {description}{detail}")


def topic_topology(admin, topic):
    # Cluster metadata is served by any live broker. An all-topic request
    # also avoids the single-topic auto-creation behavior of list_topics.
    metadata = admin.list_topics(timeout=5).topics.get(topic)
    if metadata is None or metadata.error:
        return {}
    return {item.id: {"leader": item.leader, "replicas": sorted(item.replicas), "isr": sorted(item.isrs)}
            for item in metadata.partitions.values() if not item.error}


@contextmanager
def running_pipeline(root, stream_id, topic, consumers, workers, batch_size, staging_workers, row_sql=False):
    from confluent_kafka import KafkaException
    stopped = Event()
    restarts = [[] for _ in range(consumers)]
    assignments = [() for _ in range(consumers)]
    assignment_lock = Lock()
    profile = []
    profile_lock = Lock()

    def on_batch(timing):
        with profile_lock:
            profile.append(timing)

    def batch_timings(start):
        with profile_lock:
            return profile[start:]

    def assigned(index, partitions):
        with assignment_lock:
            assignments[index] = partitions

    def covered(partitions):
        with assignment_lock:
            current = [list(group) for group in assignments]
        coverage = sorted(partition for group in current for partition in group)
        return sorted(current) if all(current) and coverage == list(range(partitions)) else None

    def consume(index):
        while not stopped.is_set():
            loop = Loop(root)
            try:
                stream.consume(loop, stream_id, topic, batch_size=batch_size, stopped=stopped,
                               on_assignment=lambda partitions: assigned(index, partitions),
                               staging_workers=staging_workers, on_batch=on_batch, row_sql=row_sql)
                return
            except (KafkaException, TimeoutError, stream.KafkaAcknowledgementError) as exc:
                restarts[index].append(type(exc).__name__)
                if len(restarts[index]) > 12:
                    raise LoopError("Benchmark consumer exceeded its restart limit") from exc
                stopped.wait(0.4)
            finally:
                loop.close()

    def quality_worker():
        loop = Loop(root)
        try:
            while not stopped.is_set():
                count = loop.work(limit=64)
                if sum(count.values()) < 64:
                    stopped.wait(0.05)
        finally:
            loop.close()

    with ThreadPoolExecutor(max_workers=consumers + workers) as executor:
        tasks = [executor.submit(consume, index) for index in range(consumers)]
        tasks.extend(executor.submit(quality_worker) for _ in range(workers))

        def check():
            for task in tasks:
                if task.done():
                    task.result()
                    if not stopped.is_set():
                        raise LoopError("Benchmark pipeline stopped before completion")

        try:
            yield check, restarts, covered, batch_timings
        finally:
            stopped.set()
    for task in tasks:
        task.result()


def observe(root, source, records, poll_seconds, deadline, cancelled):
    loop = Loop(root)
    accepted, ready = {}, {}
    try:
        while not cancelled.is_set() and time.monotonic() < deadline:
            rows = loop.db.execute("SELECT event_id,status FROM samples WHERE source=?", (source,)).fetchall()
            checked = time.monotonic_ns()
            for row in rows:
                event_id = row["event_id"]
                accepted.setdefault(event_id, checked)
                if row["status"] == "READY":
                    ready.setdefault(event_id, checked)
                elif row["status"] == "QUARANTINED":
                    raise LoopError("Synthetic input was quarantined")
            if len(ready) == records:
                return accepted, ready
            cancelled.wait(poll_seconds)
    finally:
        loop.close()
    raise LoopError("Quality observations did not complete before the phase deadline")


def phase(root, producer, topic, name, source, args, check):
    submitted, callbacks, receipts = {}, {}, {}
    failures = []
    started = time.monotonic_ns()
    deadline = time.monotonic() + args.timeout
    cancelled = Event()

    def callback(event_id, value_sha):
        def on_delivery(error, message):
            if error:
                failures.append(error.code())
            else:
                callbacks[event_id] = time.monotonic_ns()
                receipts[event_id] = (message.partition(), message.offset(), value_sha)
        return on_delivery

    with ThreadPoolExecutor(max_workers=1) as executor:
        seen = executor.submit(observe, root, source, args.records, args.poll_ms / 1000, deadline, cancelled)
        try:
            for index in range(args.records):
                check()
                event_id, value = payload(source, index, args.payload_bytes)
                submitted[event_id] = time.monotonic_ns()
                delivered = callback(event_id, stream.value_digest(value))
                while True:
                    if time.monotonic() >= deadline:
                        raise LoopError("Producer queue deadline exceeded")
                    try:
                        producer.produce(topic, value=value, key=event_id.encode(), partition=index % args.partitions,
                                         on_delivery=delivered)
                        break
                    except BufferError:
                        producer.poll(0.05)
                producer.poll(0)
            if producer.flush(max(0.1, deadline - time.monotonic())) or failures or len(receipts) != args.records:
                raise LoopError("Synthetic producer did not confirm every record at acks=all")
            while not seen.done() and time.monotonic() < deadline:
                check()
                time.sleep(0.05)
            accepted, ready = seen.result(timeout=2)
        finally:
            cancelled.set()

    if set(receipts) != set(accepted) or set(accepted) != set(ready):
        raise LoopError("Producer and observer identities differ")
    elapsed = (max(ready.values()) - started) / 1_000_000_000
    stats = {"phase": name, "records": args.records, "elapsed_seconds": round(elapsed, 3),
             "ready_records_per_second": round(args.records / elapsed, 2),
             "producer_ack_ms": percentile_ms([callbacks[key] - sent for key, sent in submitted.items()]),
             "ledger_visible_ms": percentile_ms([accepted[key] - sent for key, sent in submitted.items()]),
             "quality_ready_ms": percentile_ms([ready[key] - sent for key, sent in submitted.items()])}
    if name == "broker_down":
        first = min(callbacks[key] for key, receipt in receipts.items() if receipt[0] == 0)
        stats["first_partition_zero_ack_from_phase_start_ms"] = round((first - started) / 1_000_000, 3)
    return stats, receipts


def verify_receipts(loop, stream_id, expected):
    rows = loop.db.execute(
        "SELECT r.event_id,r.partition_id,r.record_offset,r.value_sha256,r.outcome,s.status,j.state "
        "FROM stream_records r LEFT JOIN samples s ON s.id=r.sample_id LEFT JOIN jobs j ON j.sample_id=s.id "
        "WHERE r.stream_id=?", (stream_id,)
    )
    matched = set()
    for row in rows:
        event_id = row["event_id"]
        receipt = (row["partition_id"], row["record_offset"], row["value_sha256"])
        if (event_id in matched or expected.get(event_id) != receipt or row["outcome"] != "ACCEPTED"
                or row["status"] != "READY" or row["state"] != "SUCCEEDED"):
            raise LoopError("Durable receipt or quality job differs from a producer acknowledgement")
        matched.add(event_id)
    counts = loop.status()
    if len(matched) != len(expected) or any(counts[key] != len(expected) for key in ("events", "samples", "stream_records")):
        raise LoopError("Benchmark record totals differ")


def summarize_batches(batches):
    domains = ("fetch_ns", "object_staging_ns", "database_commit_ns", "kafka_ack_ns")
    statements = [batch["database_statements"] for batch in batches]
    return {"batches": len(batches), "ack_failures": sum(not batch["kafka_ack_ok"] for batch in batches),
            "database_statements": sum(statements), "max_statements_per_batch": max(statements),
            "cumulative_stage_ms": {field.removesuffix("_ns"): round(sum(batch[field] for batch in batches) / 1_000_000, 3)
                                    for field in domains},
            "batch_p95_stage_ms": {field.removesuffix("_ns"): percentile_ms([batch[field] for batch in batches])["p95"]
                                    for field in domains}}


def run(loop, args, fault_dir):
    from confluent_kafka import Producer
    from confluent_kafka.admin import AdminClient, NewTopic

    if any(loop.status()[key] for key in ("events", "stream_sources", "stream_records")):
        raise LoopError("Benchmark requires a dedicated empty metadata database")
    config = stream.kafka_config()
    admin = AdminClient(config)
    run_id = uuid.uuid4().hex[:12]
    stream_id = "bench_" + run_id
    topic = "closedloop-bench-" + run_id

    def brokers_ready():
        nodes = admin.describe_cluster(request_timeout=4).result(timeout=6).nodes
        return nodes if len(nodes) >= args.replicas else None

    brokers = wait_for("Kafka brokers", brokers_ready, args.timeout)
    if fault_dir and len(brokers) != 3:
        raise LoopError("Fault exercise requires exactly three lab brokers")
    spec = NewTopic(topic, args.partitions, args.replicas,
                    config={"cleanup.policy": "delete", "min.insync.replicas": str(args.min_isr)})
    admin.create_topics([spec], request_timeout=15)[topic].result(timeout=17)
    contracts.register(loop, {"schema": "benchmark_numeric_v1", "producer": "benchmark",
                              "features": [{"name": "index"}, {"name": "source_fingerprint"}]})
    producer = Producer({**config, "enable.idempotence": True, "acks": "all", "linger.ms": 5,
                         "compression.type": "none", "message.timeout.ms": args.timeout * 1000,
                         "queue.buffering.max.messages": 10000})

    def fully_replicated(observer=admin):
        topology = topic_topology(observer, topic)
        return topology if (len(topology) == args.partitions and all(
            len(item["replicas"]) == args.replicas and item["replicas"] == item["isr"] and item["leader"] >= 0
            for item in topology.values())) else None

    report = {"stream_id": stream_id, "topic": topic, "metadata_backend": "postgresql",
              "object_backend": "s3" if loop.remote_objects else "filesystem",
              "settings": {"partitions": args.partitions, "replicas": args.replicas, "min_isr": args.min_isr,
                           "consumers": args.consumers, "quality_workers": args.workers,
                           "consumer_batch_size": args.batch_size, "payload_bytes": args.payload_bytes,
                           "observer_poll_ms": args.poll_ms, "staging_workers_per_consumer": args.staging_workers,
                           "serial_reference": args.serial_reference, "row_sql_reference": args.row_sql_reference}, "phases": []}
    expected = {}
    wait_for("full replica synchronization", fully_replicated, args.timeout)

    def run_phase(name, check, batch_timings, start_index, staging_workers, row_sql=False):
        result, receipts = phase(loop.root, producer, topic, name, f"{stream_id}_{name}", args, check)
        expected.update(receipts)
        verify_receipts(loop, stream_id, expected)

        def logged():
            batches = batch_timings(start_index)
            return batches if sum(batch["records"] - batch["replayed_offsets"] for batch in batches) >= args.records else None

        batches = wait_for("batch timing observations", logged, args.timeout, check)
        result.update(staging_workers=staging_workers, sql_mode="row" if row_sql else "batched",
                      consumer_batch_timings=summarize_batches(batches))
        report["phases"].append(result)
        print(json.dumps({"benchmark_phase_complete": name, "verified_records": len(expected),
                          "measurements": result}), file=sys.stderr, flush=True)
        return start_index + len(batches)

    if args.serial_reference or args.row_sql_reference:
        reference_name = "row_sql_reference" if args.row_sql_reference else "serial_reference"
        reference_workers = args.staging_workers if args.row_sql_reference else 1
        with running_pipeline(loop.root, stream_id, topic, args.consumers, args.workers, args.batch_size,
                              reference_workers, row_sql=args.row_sql_reference) as reference:
            check, _, covered, batch_timings = reference
            wait_for("reference consumer group assignment", lambda: covered(args.partitions), args.timeout, check)
            run_phase(reference_name, check, batch_timings, 0, reference_workers, row_sql=args.row_sql_reference)

    with running_pipeline(loop.root, stream_id, topic, args.consumers, args.workers, args.batch_size, args.staging_workers) as pipeline:
        check, restarts, covered, batch_timings = pipeline
        report["initial_assignments"] = wait_for(
            "consumer group assignment", lambda: covered(args.partitions), args.timeout, check)
        timing_cursor = 0

        def execute(name):
            nonlocal timing_cursor
            timing_cursor = run_phase(name, check, batch_timings, timing_cursor, args.staging_workers)

        execute("baseline")
        observation_config = config
        if fault_dir:
            before = wait_for("healthy pre-fault topology", fully_replicated, args.timeout, check)
            leader_before = before[0]["leader"]
            survivors = [node for node in brokers if node.id != leader_before]
            if len(survivors) != 2:
                raise LoopError("Partition leader does not match the three lab brokers")
            emit(fault_dir / "fault-ready.json", {"broker_id": leader_before, "partition": 0})
            wait_for("broker stopped marker", (fault_dir / "broker-stopped").is_file, args.timeout, check)
            execute("broker_down")

            # Observe from the surviving advertised listeners. Producer and
            # consumers retain their original configuration during failover.
            addresses = [f"[{node.host}]:{node.port}" if ":" in node.host else f"{node.host}:{node.port}"
                         for node in survivors]
            observation_config = {**config, "bootstrap.servers": ",".join(addresses)}
            observer = AdminClient(observation_config)

            def changed_leader():
                chosen = topic_topology(observer, topic).get(0)
                if not chosen:
                    return None
                if chosen["leader"] not in (-1, leader_before) and len(chosen["isr"]) == 2 and leader_before not in chosen["isr"]:
                    return chosen
                return None

            degraded = wait_for("new leader and two ISR replicas", changed_leader, args.timeout, check)

            def inspect_degraded():
                status = stream_health.inspect(loop, stream_id, max_lag=0, config=observation_config)
                codes = {alert["code"] for alert in status["alerts"]}
                return status if status["total_offset_lag"] == 0 and codes == {"under_replicated"} else None

            degraded_monitor = wait_for("drained but under-replicated partitions", inspect_degraded, args.timeout, check)
            report["fault"] = {"stopped_broker": leader_before, "partition": 0,
                               "leader_during_outage": degraded["leader"], "outage_isr": degraded["isr"],
                               "degraded_alerts": degraded_monitor["alerts"]}
            emit(fault_dir / "restart-ready.json", report["fault"])
            wait_for("broker restarted marker", (fault_dir / "broker-restarted").is_file, args.timeout, check)
            restored = wait_for("restored three-replica ISR", lambda: fully_replicated(observer), args.timeout, check)
            report["fault"]["restored_isr"] = restored[0]["isr"]
            execute("recovered")

        def reconciled():
            status = stream_health.inspect(loop, stream_id, max_lag=0, config=observation_config)
            return status if status["ok"] and all(
                item["group_offset"] == item["next_offset"] for item in status["partitions"]
            ) else None

        report["reconciliation"] = wait_for("lag and group-offset reconciliation", reconciled, args.timeout, check)
        report["consumer_restarts"] = [len(errors) for errors in restarts]
    report["verified_unique_events"] = len(expected)
    report["producer_receipts_match_database"] = True
    if args.serial_reference or args.row_sql_reference:
        reference, candidate = report["phases"][:2]
        reference_profile, candidate_profile = [phase["consumer_batch_timings"] for phase in (reference, candidate)]
        report["comparison"] = {
            "reference_phase": reference["phase"],
            "ready_throughput_ratio": round(candidate["ready_records_per_second"] / reference["ready_records_per_second"], 3),
            "ledger_p95_change_ms": round(candidate["ledger_visible_ms"]["p95"] - reference["ledger_visible_ms"]["p95"], 3),
            "quality_p95_change_ms": round(candidate["quality_ready_ms"]["p95"] - reference["quality_ready_ms"]["p95"], 3),
            "database_statements_saved": reference_profile["database_statements"] - candidate_profile["database_statements"],
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--external", action="store_true", help="Use dedicated test Kafka, PostgreSQL and object resources")
    parser.add_argument("--records", type=int, default=1000, help="Synthetic records per phase")
    parser.add_argument("--partitions", type=int, default=6)
    parser.add_argument("--replicas", type=int, default=1)
    parser.add_argument("--min-isr", type=int, default=1)
    parser.add_argument("--consumers", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--staging-workers", type=int, default=stream.DEFAULT_S3_STAGING_WORKERS)
    reference = parser.add_mutually_exclusive_group()
    reference.add_argument("--serial-reference", action="store_true", help="Compare a serial object staging phase")
    reference.add_argument("--row-sql-reference", action="store_true", help="Compare row-wise SQL with batched SQL at the same object concurrency")
    parser.add_argument("--payload-bytes", type=int, default=1024)
    parser.add_argument("--poll-ms", type=int, default=100)
    parser.add_argument("--timeout", type=int, default=90, help="Deadline in seconds for each phase or wait")
    parser.add_argument("--fault-dir", help="Exchange broker-stop and restart markers with an isolated lab runner")
    parser.add_argument("--output", help="Write a new JSON report")
    args = parser.parse_args()
    required = ("CLOSEDLOOP_POSTGRES_DSN", "CLOSEDLOOP_S3_BUCKET", "CLOSEDLOOP_S3_PREFIX", "CLOSEDLOOP_KAFKA_BOOTSTRAP")
    if not args.external or not all(os.getenv(key) for key in required):
        parser.error("Specify --external with dedicated Kafka, PostgreSQL and S3 settings")
    if not (1 <= args.consumers <= min(args.partitions, 12) and 1 <= args.partitions <= 48
            and args.partitions <= args.records <= 50000 and 1 <= args.min_isr <= args.replicas <= 5
            and 1 <= args.workers <= 32 and 1 <= args.batch_size <= 128
            and 1 <= args.staging_workers <= stream.MAX_STAGING_WORKERS
            and 512 <= args.payload_bytes <= 262144 and 20 <= args.poll_ms <= 1000 and 20 <= args.timeout <= 600):
        parser.error("Invalid record, replica, concurrency or timeout configuration")
    if args.fault_dir and (args.replicas, args.min_isr) != (3, 2):
        parser.error("Fault exercise requires --replicas 3 --min-isr 2")
    if args.serial_reference and args.staging_workers == 1:
        parser.error("Serial comparison requires more than one staging worker")
    fault_dir = Path(args.fault_dir) if args.fault_dir else None
    if fault_dir:
        fault_dir.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as root:
        loop = Loop(root)
        try:
            report = run(loop, args, fault_dir)
        finally:
            loop.close()
    if args.output:
        emit(args.output, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
