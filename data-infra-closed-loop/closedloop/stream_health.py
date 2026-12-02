"""Read-only reconciliation of Kafka watermarks, group offsets and the database ledger."""
import argparse
import json

from . import stream
from .core import Loop, LoopError, now


def assess(binding, checkpoints, broker, max_lag=None):
    if max_lag is not None and (type(max_lag) is not int or max_lag < 0):
        raise LoopError("Maximum offset lag must be a nonnegative integer")
    database = {row["partition_id"]: row for row in checkpoints}
    reports, alerts = [], []
    for partition in sorted(set(database) | set(broker)):
        state = database.get(partition)
        observation = broker.get(partition)
        report = {"partition": partition, "next_offset": state["next_offset"] if state else None,
                  "accepted": state["accepted_count"] if state else 0,
                  "rejected": state["rejected_count"] if state else 0}
        codes = []
        if observation is None:
            codes.append("missing_broker_partition")
        else:
            report.update(observation)
            first = observation["log_start_offset"]
            end = observation["visible_end_offset"]
            group_offset = observation["group_offset"]
            if first < 0 or end < first:
                raise LoopError("Broker returned inconsistent partition watermarks")
            next_offset = report["next_offset"]
            if next_offset is None:
                codes.append("checkpoint_uninitialized")
                start = first if binding["allow_retained_start"] else 0
            else:
                start = next_offset
            report["retention_gap_offsets"] = max(first - start, 0)
            report["offset_lag"] = max(end - max(first, start), 0)
            report["group_offset_behind"] = None if group_offset is None or next_offset is None else max(next_offset - group_offset, 0)
            if report["retention_gap_offsets"]:
                codes.append("retention_gap")
            if next_offset is not None and next_offset > end:
                codes.append("checkpoint_ahead_of_broker")
            if group_offset is not None and group_offset > start:
                codes.append("group_ahead_of_checkpoint")
            if len(observation["isr"]) < len(observation["replicas"]):
                codes.append("under_replicated")
            if max_lag is not None and report["offset_lag"] > max_lag:
                codes.append("offset_lag_limit")
        report["alerts"] = codes
        reports.append(report)
        alerts.extend({"partition": partition, "code": code} for code in codes)
    return {"stream_id": binding["id"], "topic": binding["topic"], "partitions": reports,
            "total_offset_lag": sum(row.get("offset_lag", 0) for row in reports),
            "alerts": alerts, "ok": not alerts}


def inspect(loop, stream_id, max_lag=None, config=None):
    from confluent_kafka import Consumer, IsolationLevel, KafkaException, TopicPartition
    from confluent_kafka.admin import AdminClient, OffsetSpec

    binding = stream.source(loop, stream_id)
    config = stream.kafka_config() if config is None else config
    admin = AdminClient(config)
    cluster_id, topic_id, topic = stream.describe_topic(config, binding["topic"], admin=admin)
    if (cluster_id, topic_id) != (binding["cluster_id"], binding["topic_id"]):
        raise LoopError("Kafka topic epoch differs from the bound stream")
    partitions = [TopicPartition(binding["topic"], item.id) for item in topic.partitions]
    group_id = "closedloop." + stream_id
    # A passive consumer can read committed offsets without joining the group.
    # Avoid the native AdminClient group-query crash tracked in librdkafka #4605.
    reader = Consumer({**config, "group.id": group_id, "enable.auto.commit": False,
                       "enable.auto.offset.store": False})
    try:
        group_offsets = reader.committed(partitions, timeout=8)
    finally:
        reader.close()
    committed = {}
    for item in group_offsets:
        if item.error:
            raise KafkaException(item.error)
        committed[item.partition] = item.offset if item.offset >= 0 else None

    # Read the ledger after the group and before watermarks. A concurrent
    # normal write cannot manufacture a group-ahead or checkpoint-ahead alert.
    checkpoints = stream.status(loop, stream_id)[0]["partitions"]
    low = admin.list_offsets({part: OffsetSpec.earliest() for part in partitions}, request_timeout=8)
    end = admin.list_offsets({part: OffsetSpec.latest() for part in partitions},
                             isolation_level=IsolationLevel.READ_COMMITTED, request_timeout=8)
    topology = {part.id: part for part in topic.partitions}
    observations = {}
    for part in partitions:
        info = topology[part.partition]
        observations[part.partition] = {
            "log_start_offset": low[part].result(timeout=10).offset,
            "visible_end_offset": end[part].result(timeout=10).offset,
            "group_offset": committed.get(part.partition),
            "leader": info.leader.id if info.leader else None,
            "replicas": sorted(replica.id for replica in info.replicas),
            "isr": sorted(replica.id for replica in info.isr),
        }
    return {**assess(binding, checkpoints, observations, max_lag), "observed_at": now()}


def database_metrics(loop):
    data = loop.db.execute(
        "SELECT stream_id,partition_id,next_offset,accepted_count,rejected_count,gap_offsets "
        "FROM stream_partitions ORDER BY stream_id,partition_id"
    ).fetchall()
    metrics = [
        ("closedloop_stream_next_offset", "gauge", "next_offset"),
        ("closedloop_stream_accepted_total", "counter", "accepted_count"),
        ("closedloop_stream_rejected_total", "counter", "rejected_count"),
        ("closedloop_stream_gap_offsets_total", "counter", "gap_offsets"),
    ]
    lines = []
    for name, metric_type, field in metrics:
        lines.append(f"# TYPE {name} {metric_type}")
        for row in data:
            # Stream IDs are restricted by the registered stream name format.
            if not stream.STREAM_ID.fullmatch(row["stream_id"]):
                raise LoopError("Invalid registered stream identifier")
            labels = f'stream="{row["stream_id"]}",partition="{row["partition_id"]}"'
            lines.append(f'{name}{{{labels}}} {row[field]}')
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="runtime")
    parser.add_argument("stream_id")
    parser.add_argument("--max-lag", type=int)
    args = parser.parse_args()
    loop = Loop(args.root)
    try:
        result = inspect(loop, args.stream_id, args.max_lag)
    finally:
        loop.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
