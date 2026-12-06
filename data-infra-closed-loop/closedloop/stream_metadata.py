"""Transactional SQL writes for staged stream records."""
import os

from . import contracts
from .core import now


RECEIPT_INSERT = ("INSERT INTO stream_records(stream_id,partition_id,record_offset,raw_hash,value_sha256,"
                  "outcome,event_id,sample_id,reject_code,created) VALUES ")


def lock_partitions(db, stream_id, partitions):
    rows = db.execute(
        "SELECT * FROM stream_partitions WHERE stream_id=? AND partition_id=ANY(?::integer[]) "
        "ORDER BY partition_id FOR UPDATE", (stream_id, partitions),
    )
    return {row["partition_id"]: dict(row) for row in rows}


class RowMetadata:
    """Reference writer for SQLite and for PostgreSQL comparisons."""

    def __init__(self, loop, stream_id):
        self.loop = loop
        self.db = loop.db
        self.stream_id = stream_id
        self.strict = os.getenv("CLOSEDLOOP_REQUIRE_CONTRACT") == "1"

    def receipt(self, partition, offset):
        return self.db.execute(
            "SELECT raw_hash,value_sha256 FROM stream_records WHERE stream_id=? AND partition_id=? AND record_offset=?",
            (self.stream_id, partition, offset),
        ).fetchone()

    def accept(self, item):
        event_id, schema = item["event_id"], item["feature_schema"]
        existing = self.db.execute("SELECT digest FROM events WHERE id=?", (event_id,)).fetchone()
        if existing and existing["digest"] != item["digest"]:
            return None, "event_identity_conflict"
        if self.strict and not existing and not self.db.execute(
            "SELECT 1 FROM feature_contracts WHERE name=?", (schema,),
        ).fetchone():
            return None, "unknown_contract"
        return self.loop.save_prepared([item], event_locks_held=True)[0], None

    def add(self, row):
        self.db.execute(RECEIPT_INSERT + "(?,?,?,?,?,?,?,?,?,?)", row)

    def finish(self, states):
        for partition, state in states.items():
            self.db.execute(
                "UPDATE stream_partitions SET next_offset=?,accepted_count=?,rejected_count=?,gap_offsets=?,updated=? "
                "WHERE stream_id=? AND partition_id=?",
                (state["next_offset"], state["accepted_count"], state["rejected_count"], state["gap_offsets"],
                 now(), self.stream_id, partition),
            )


class BatchMetadata:
    """Look up identities in sets and insert each table in dependency order."""

    def __init__(self, loop, stream_id, staged):
        self.loop = loop
        self.db = loop.db
        self.stream_id = stream_id
        self.strict = os.getenv("CLOSEDLOOP_REQUIRE_CONTRACT") == "1"
        self.pending_events = []
        self.pending_receipts = []
        keys = sorted({(record.partition, record.offset) for record, *_ in staged})
        partitions, offsets = map(list, zip(*keys))
        receipts = self.db.execute(
            "SELECT ledger.partition_id,ledger.record_offset,ledger.raw_hash,ledger.value_sha256 "
            "FROM unnest(?::integer[],?::bigint[]) AS incoming(partition_id,record_offset) "
            "JOIN stream_records AS ledger USING (partition_id,record_offset) WHERE ledger.stream_id=?",
            (partitions, offsets, stream_id),
        )
        self.receipts = {(row["partition_id"], row["record_offset"]): row for row in receipts}
        items = [item for _, item, *_ in staged if item is not None]
        ids = sorted({item["event_id"] for item in items})
        self.events = {}
        if ids:
            self.events = {row["id"]: row["digest"] for row in self.db.execute(
                "SELECT id,digest FROM events WHERE id=ANY(?::text[])", (ids,),
            )}
        self.contracts = {}
        self.checked_contracts = set()
        if self.strict:
            names = sorted({item["feature_schema"] for item in items if item["event_id"] not in self.events})
            if names:
                self.contracts = {row["name"]: row for row in self.db.execute(
                    "SELECT * FROM feature_contracts WHERE name=ANY(?::text[])", (names,),
                )}

    def receipt(self, partition, offset):
        return self.receipts.get((partition, offset))

    def accept(self, item):
        event_id, schema = item["event_id"], item["feature_schema"]
        existing = self.events.get(event_id)
        if existing is not None:
            return (item["sid"], None) if existing == item["digest"] else (None, "event_identity_conflict")
        if self.strict and schema not in self.checked_contracts:
            contract = self.contracts.get(schema)
            if contract is None:
                return None, "unknown_contract"
            contracts.decode_registered(schema, contract)
            self.checked_contracts.add(schema)
        self.events[event_id] = item["digest"]
        self.pending_events.append(item)
        return item["sid"], None

    def add(self, row):
        _, partition, offset, raw_hash, value_sha256, *_ = row
        self.receipts[(partition, offset)] = {"raw_hash": raw_hash, "value_sha256": value_sha256}
        self.pending_receipts.append(row)

    def finish(self, states):
        self.loop.insert_new_prepared(self.pending_events, batch=True)
        self.db.insert_values(RECEIPT_INSERT, self.pending_receipts)
        columns = [[state[field] for state in states.values()]
                   for field in ("next_offset", "accepted_count", "rejected_count", "gap_offsets")]
        self.db.execute(
            "UPDATE stream_partitions AS saved SET next_offset=incoming.next_offset, "
            "accepted_count=incoming.accepted_count, rejected_count=incoming.rejected_count, "
            "gap_offsets=incoming.gap_offsets, updated=? "
            "FROM unnest(?::integer[],?::bigint[],?::bigint[],?::bigint[],?::bigint[]) "
            "AS incoming(partition_id,next_offset,accepted_count,rejected_count,gap_offsets) "
            "WHERE saved.stream_id=? AND saved.partition_id=incoming.partition_id",
            (now(), list(states), *columns, self.stream_id),
        )
