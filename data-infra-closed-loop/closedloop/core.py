"""Python 3.9+, standard library only. Local reference, not a production service."""
import hashlib
import json
import math
import os
import sqlite3
import time
import tempfile
import uuid
from itertools import zip_longest
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path


class LoopError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identifier(prefix):
    return prefix + "_" + uuid.uuid4().hex


def features(value):
    if not isinstance(value, list) or not value or any(
        isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v)
        for v in value
    ):
        raise LoopError("features 必须为非空、有限数值数组")
    return [float(v) for v in value]


USAGE = {"train_eval": 3, "eval_only": 2, "analysis_only": 1, "revoked": 0}
DEFAULT_FEATURE_SCHEMA = "numeric_v1"


def feature_schema(event):
    name = event.get("feature_schema", DEFAULT_FEATURE_SCHEMA)
    if not isinstance(name, str) or not name.strip() or len(name) > 160:
        raise LoopError("Invalid feature schema")
    return name


def label(value):
    if type(value) is not int or value not in (0, 1, 2):
        raise LoopError("本参考任务标签仅接受整数 0/1/2")
    return value


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, AttributeError, TypeError):
        raise LoopError("时间必须为带时区的 ISO 8601 字符串")


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS imports(
    id TEXT PRIMARY KEY, file_hash TEXT NOT NULL, file_size BIGINT NOT NULL,
    byte_offset BIGINT NOT NULL, line_count BIGINT NOT NULL, event_count BIGINT NOT NULL,
    state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS samples(id TEXT PRIMARY KEY, event_id TEXT UNIQUE REFERENCES events(id), source TEXT NOT NULL, group_id TEXT NOT NULL, object_hash TEXT NOT NULL, event_time TEXT NOT NULL, status TEXT NOT NULL, error TEXT);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, sample_id TEXT UNIQUE REFERENCES samples(id), state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, lease_until REAL, token TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS annotations(id TEXT PRIMARY KEY, sample_id TEXT REFERENCES samples(id), revision INTEGER NOT NULL, label INTEGER NOT NULL, author TEXT NOT NULL, reviewer TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(sample_id, revision));
CREATE TABLE IF NOT EXISTS releases(id TEXT PRIMARY KEY, manifest_hash TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS split_groups(kind TEXT NOT NULL, value TEXT NOT NULL, split TEXT NOT NULL, PRIMARY KEY(kind,value));
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, release_id TEXT REFERENCES releases(id), artifact_hash TEXT NOT NULL, report_hash TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evaluations(id TEXT PRIMARY KEY, run_id TEXT REFERENCES runs(id), incumbent_id TEXT, report_hash TEXT NOT NULL, passed INTEGER NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deployments(id TEXT PRIMARY KEY, run_id TEXT REFERENCES runs(id), evaluation_id TEXT REFERENCES evaluations(id), previous_id TEXT, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS active(slot TEXT PRIMARY KEY, deployment_id TEXT REFERENCES deployments(id));
CREATE TABLE IF NOT EXISTS predictions(id TEXT PRIMARY KEY, sample_id TEXT REFERENCES samples(id), deployment_id TEXT REFERENCES deployments(id), label INTEGER NOT NULL, probabilities TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feedback(id TEXT PRIMARY KEY, prediction_id TEXT REFERENCES predictions(id), label INTEGER NOT NULL, source TEXT NOT NULL, available_at TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, payload TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS iterations(id TEXT PRIMARY KEY, batch_id TEXT REFERENCES batches(id), release_id TEXT REFERENCES releases(id), run_id TEXT REFERENCES runs(id), baseline_id TEXT, payload TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, entity TEXT NOT NULL, payload TEXT NOT NULL, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS predictions_sample_time ON predictions(sample_id,created DESC,id DESC);
CREATE INDEX IF NOT EXISTS feedback_prediction_time ON feedback(prediction_id,available_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS jobs_state_lease ON jobs(state,lease_until);
CREATE TABLE IF NOT EXISTS votes(
    sample_id TEXT NOT NULL REFERENCES samples(id),
    revision INTEGER NOT NULL, voter TEXT NOT NULL, label INTEGER NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY(sample_id,revision,voter)
);
CREATE TABLE IF NOT EXISTS vote_metadata(
    sample_id TEXT NOT NULL, revision INTEGER NOT NULL, voter TEXT NOT NULL,
    reason TEXT, confidence REAL,
    PRIMARY KEY(sample_id,revision,voter),
    FOREIGN KEY(sample_id,revision,voter) REFERENCES votes(sample_id,revision,voter)
);
CREATE TABLE IF NOT EXISTS annotation_exclusions(
    sample_id TEXT NOT NULL REFERENCES samples(id), revision INTEGER NOT NULL,
    reviewer TEXT NOT NULL, reason TEXT NOT NULL, created TEXT NOT NULL,
    PRIMARY KEY(sample_id,revision)
);
CREATE TABLE IF NOT EXISTS annotation_assignments(
    sample_id TEXT NOT NULL REFERENCES samples(id), revision INTEGER NOT NULL,
    actor TEXT NOT NULL, role TEXT NOT NULL, created TEXT NOT NULL,
    PRIMARY KEY(sample_id,revision,actor)
);
CREATE INDEX IF NOT EXISTS assignments_actor ON annotation_assignments(actor,role);
CREATE TABLE IF NOT EXISTS sample_policies(
    sample_id TEXT PRIMARY KEY REFERENCES samples(id), feature_schema TEXT NOT NULL,
    usage TEXT NOT NULL, expires_at TEXT, reason TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS release_members(
    release_id TEXT NOT NULL REFERENCES releases(id), sample_id TEXT NOT NULL REFERENCES samples(id),
    split TEXT NOT NULL, annotation_id TEXT NOT NULL REFERENCES annotations(id),
    object_hash TEXT NOT NULL, PRIMARY KEY(release_id,sample_id)
);
CREATE INDEX IF NOT EXISTS release_members_sample ON release_members(sample_id,release_id);
CREATE INDEX IF NOT EXISTS samples_ready_time ON samples(status,event_time,id);
CREATE TABLE IF NOT EXISTS experiments(
    id TEXT PRIMARY KEY, evaluation_id TEXT NOT NULL REFERENCES evaluations(id),
    baseline_id TEXT NOT NULL REFERENCES deployments(id), candidate_id TEXT NOT NULL REFERENCES deployments(id),
    configuration TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL,
    state TEXT NOT NULL, report_hash TEXT, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_slot(
    slot TEXT PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES experiments(id)
);
CREATE TABLE IF NOT EXISTS experiment_predictions(
    prediction_id TEXT PRIMARY KEY REFERENCES predictions(id), experiment_id TEXT NOT NULL REFERENCES experiments(id),
    arm TEXT NOT NULL, unit_id TEXT NOT NULL, latency_ms REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS experiment_predictions_units ON experiment_predictions(experiment_id,unit_id,prediction_id);
CREATE TABLE IF NOT EXISTS workflows(
    id TEXT PRIMARY KEY, configuration TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
    payload TEXT NOT NULL, attempts INTEGER NOT NULL, lease_until REAL, token TEXT, next_at REAL NOT NULL,
    error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS workflows_schedule ON workflows(state,next_at,lease_until);
CREATE TABLE IF NOT EXISTS holdout_reports(run_id TEXT PRIMARY KEY REFERENCES runs(id), report_hash TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feature_contracts(name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, definition TEXT NOT NULL, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sample_policies_schema ON sample_policies(feature_schema);
CREATE TABLE IF NOT EXISTS quality_checks(
    sample_id TEXT NOT NULL REFERENCES samples(id), attempt INTEGER NOT NULL, contract_sha256 TEXT,
    outcome TEXT NOT NULL, report_sha256 TEXT NOT NULL, report TEXT NOT NULL, created TEXT NOT NULL,
    PRIMARY KEY(sample_id,attempt)
);
CREATE TABLE IF NOT EXISTS stream_sources(
    id TEXT PRIMARY KEY, topic TEXT NOT NULL, cluster_id TEXT NOT NULL, topic_id TEXT NOT NULL,
    allow_retained_start INTEGER NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stream_partitions(
    stream_id TEXT NOT NULL REFERENCES stream_sources(id), partition_id INTEGER NOT NULL,
    start_offset BIGINT NOT NULL, next_offset BIGINT NOT NULL,
    accepted_count BIGINT NOT NULL, rejected_count BIGINT NOT NULL, gap_offsets BIGINT NOT NULL,
    owner_token TEXT, updated TEXT NOT NULL, PRIMARY KEY(stream_id,partition_id)
);
CREATE TABLE IF NOT EXISTS stream_records(
    stream_id TEXT NOT NULL, partition_id INTEGER NOT NULL, record_offset BIGINT NOT NULL,
    raw_hash TEXT NOT NULL, value_sha256 TEXT NOT NULL, outcome TEXT NOT NULL, event_id TEXT,
    sample_id TEXT REFERENCES samples(id), reject_code TEXT, created TEXT NOT NULL,
    PRIMARY KEY(stream_id,partition_id,record_offset),
    FOREIGN KEY(stream_id,partition_id) REFERENCES stream_partitions(stream_id,partition_id)
);
CREATE INDEX IF NOT EXISTS stream_records_outcome ON stream_records(stream_id,outcome,partition_id,record_offset);
CREATE TABLE IF NOT EXISTS lake_publications(
    id TEXT PRIMARY KEY, release_id TEXT NOT NULL REFERENCES releases(id), catalog_id TEXT NOT NULL,
    table_name TEXT NOT NULL, table_uuid TEXT NOT NULL, snapshot_id BIGINT NOT NULL,
    report_hash TEXT NOT NULL, created TEXT NOT NULL
);

"""


EVENT_REGISTRATION_INSERTS = (
    "INSERT INTO events(id,digest,payload,created) VALUES ",
    "INSERT INTO samples(id,event_id,source,group_id,object_hash,event_time,status,error) VALUES ",
    "INSERT INTO sample_policies(sample_id,feature_schema,usage,expires_at,reason,updated) VALUES ",
    "INSERT INTO jobs(id,sample_id,state) VALUES ",
    "INSERT INTO audit(action,entity,payload,created) VALUES ",
)


def event_registration_rows(item):
    sid, event_id = item["sid"], item["event_id"]
    created = now()
    return (
        (event_id, item["digest"], item["raw"], created),
        (sid, event_id, item["source"], item["group_id"], item["object_hash"], item["event_time"], "PENDING", None),
        (sid, item["feature_schema"], item["usage"], item["expires_at"], "ingestion", created),
        ("j_" + sid, sid, "PENDING"),
        ("ingest", sid, encode({"event_id": event_id}), created),
    )


class Loop:
    def __init__(self, root="runtime"):
        self.root = Path(root).resolve()
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)
        from .storage import Postgres, S3Objects

        bucket = os.environ.get("CLOSEDLOOP_S3_BUCKET")
        self.remote_objects = S3Objects(bucket) if bucket else None
        dsn = os.environ.get("CLOSEDLOOP_POSTGRES_DSN")
        if dsn:
            self.db = Postgres(dsn, SCHEMA)
        else:
            self.db = sqlite3.connect(str(self.root / "metadata.sqlite"), timeout=30)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, queue=False, ingress=False):
        """Start the write transaction before read/modify/write checks."""
        if ingress and hasattr(self.db, "begin_ingress"):
            self.db.begin_ingress()
        elif queue and hasattr(self.db, "begin_queue"):
            self.db.begin_queue()
        else:
            self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            try:
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def audit(self, action, entity, payload=None):
        self.db.execute("INSERT INTO audit(action,entity,payload,created) VALUES(?,?,?,?)",
                        (action, entity, encode(payload or {}), now()))

    def row(self, table, key):
        allowed = {"samples", "jobs", "events", "releases", "runs", "evaluations", "deployments", "predictions", "feedback", "batches", "iterations", "experiments", "workflows", "imports"}
        if table not in allowed:
            raise LoopError("未知实体")
        found = self.db.execute("SELECT * FROM " + table + " WHERE id=?", (key,)).fetchone()
        if found is None:
            raise LoopError(table + " 不存在: " + key)
        return dict(found)

    def put(self, value):
        raw = encode(value).encode("utf-8")
        key = digest(raw)
        if self.remote_objects:
            self.remote_objects.write(key, raw)
            return key
        target = self.objects / key
        temp = self.objects / ("staging-" + uuid.uuid4().hex)
        try:
            with temp.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            # A hard link publishes a complete file without replacing an existing object.
            try:
                os.link(str(temp), str(target))
            except FileExistsError:
                if target.read_bytes() != raw:
                    raise LoopError("对象摘要冲突或已被篡改")
        finally:
            temp.unlink(missing_ok=True)
        return key

    def get(self, key):
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise LoopError("无效对象摘要")
        try:
            raw = self.remote_objects.read(key) if self.remote_objects else (self.objects / key).read_bytes()
        except FileNotFoundError:
            raise LoopError("对象缺失: " + key)
        if digest(raw) != key:
            raise LoopError("对象摘要校验失败: " + key)
        return json.loads(raw)

    def validate_event(self, event):
        """Pure validation and canonical metadata; no object or database write."""
        if not isinstance(event, dict):
            raise LoopError("事件必须为对象")
        for field in ("event_id", "source", "group_id", "event_time", "features"):
            if field not in event:
                raise LoopError("缺少字段 " + field)
        for field in ("event_id", "source", "group_id"):
            if not isinstance(event[field], str) or not event[field].strip():
                raise LoopError(field + " 不能为空")
        schema = feature_schema(event)
        usage = event.get("usage", "train_eval")
        if not isinstance(usage, str) or usage not in USAGE:
            raise LoopError("Invalid data usage policy")
        if os.getenv("CLOSEDLOOP_REQUIRE_POLICY") == "1" and "usage" not in event:
            raise LoopError("Explicit data usage policy is required")
        expires = timestamp(event["expires_at"]) if event.get("expires_at") is not None else None
        event_time = timestamp(event["event_time"])
        raw = encode(event)
        key = digest(raw.encode())
        sid = "s_" + digest(event["event_id"].encode())[:24]
        return {"sid": sid, "event_id": event["event_id"], "digest": key, "raw": raw,
                "source": event["source"], "group_id": event["group_id"],
                "event_time": event_time, "feature_schema": schema, "usage": usage, "expires_at": expires}

    def prepare_event(self, event):
        item = self.validate_event(event)
        return dict(item, object_hash=self.put({"features": event["features"]}))

    def insert_new_prepared(self, items, *, batch=False):
        """Write new events after the caller has checked identity and contract under lock."""
        if batch:
            rows = zip(*(event_registration_rows(item) for item in items))
            for prefix, table_rows in zip(EVENT_REGISTRATION_INSERTS, rows):
                self.db.insert_values(prefix, table_rows)
        else:
            for item in items:
                for prefix, row in zip(EVENT_REGISTRATION_INSERTS, event_registration_rows(item)):
                    placeholders = "(" + ",".join("?" for _ in row) + ")"
                    self.db.execute(prefix + placeholders, row)

    def save_prepared(self, prepared, event_locks_held=False):
        """Register prepared immutable objects inside the caller's write transaction."""
        from .contracts import require_registration
        # Acquire per-event locks in a stable order, including overlapping batches.
        if not event_locks_held and hasattr(self.db,"lock_events"):
            prepared = list(prepared)
            self.db.lock_events(item["event_id"] for item in prepared)
        ids = []
        for item in prepared:
            sid = item["sid"]
            old = self.db.execute("SELECT digest FROM events WHERE id=?", (item["event_id"],)).fetchone()
            if old:
                if old["digest"] != item["digest"]:
                    raise LoopError("event_id 已存在且内容不同")
            else:
                require_registration(self,item["feature_schema"])
                self.insert_new_prepared([item])
            ids.append(sid)
        return ids

    def ingest_batch(self, events):
        if not isinstance(events, list) or not 1 <= len(events) <= 1000:
            raise LoopError("Batch requires 1–1000 events")
        prepared = [self.prepare_event(event) for event in events]
        with self.transaction(ingress=True):
            return self.save_prepared(prepared)

    def ingest(self, event):
        return self.ingest_batch([event])[0]

    def policy(self, sample_id):
        row = self.db.execute("SELECT * FROM sample_policies WHERE sample_id=?", (sample_id,)).fetchone()
        if row:
            return dict(row)
        # Legacy rows: derive the original declared schema and policy from the immutable event.
        sample = self.row("samples", sample_id)
        event = json.loads(self.row("events", sample["event_id"])["payload"])
        usage = event.get("usage", "train_eval")
        if usage not in USAGE:
            raise LoopError("Invalid legacy data usage policy")
        expires = timestamp(event["expires_at"]) if event.get("expires_at") is not None else None
        return {"sample_id": sample_id, "feature_schema": feature_schema(event),
                "usage": usage, "expires_at": expires, "reason": "legacy", "updated": None}

    def check_policy(self, sample_id, purpose, at=None):
        policy = self.policy(sample_id)
        minimum = {"train": 3, "eval": 2, "inference": 2, "analysis": 1}[purpose]
        if USAGE[policy["usage"]] < minimum or (policy["expires_at"] and policy["expires_at"] <= (at or now())):
            raise LoopError("Data usage is restricted or expired: " + sample_id)
        return policy

    def restrict(self, sample_id, usage, reason, expires_at=None):
        if usage not in USAGE or not isinstance(reason, str) or not reason.strip():
            raise LoopError("A valid restriction and reason are required")
        expires = timestamp(expires_at) if expires_at is not None else None
        with self.transaction():
            policy = self.policy(sample_id)
            old_expiry = policy["expires_at"]
            expires = expires if expires is not None else old_expiry
            if USAGE[usage] > USAGE[policy["usage"]] or (old_expiry and expires and expires > old_expiry):
                raise LoopError("Restrictions cannot be relaxed through this interface")
            self.db.execute(
                "INSERT INTO sample_policies VALUES(?,?,?,?,?,?) ON CONFLICT(sample_id) DO UPDATE "
                "SET usage=excluded.usage,expires_at=excluded.expires_at,reason=excluded.reason,updated=excluded.updated",
                (sample_id, policy["feature_schema"], usage, expires, reason, now()))
            self.audit("data_restricted", sample_id, {"usage": usage, "expires_at": expires, "reason": reason})
        return self.policy(sample_id)

    def claim(self, lease_seconds=60):
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise LoopError("租约时间必须为正数")
        with self.transaction(queue=True):
            sql = "SELECT * FROM jobs WHERE state='PENDING' OR (state='RUNNING' AND lease_until<=?) ORDER BY id LIMIT 1"
            if hasattr(self.db, "begin_queue"):
                sql += " FOR UPDATE SKIP LOCKED"
            row = self.db.execute(sql, (time.time(),)).fetchone()
            if not row:
                return None
            token = identifier("lease")
            deadline = time.time() + lease_seconds
            self.db.execute("UPDATE jobs SET state='RUNNING',attempts=attempts+1,lease_until=?,token=? WHERE id=?",
                            (deadline, token, row["id"]))
            self.audit("claim", row["id"], {"token": token})
            return dict(row, token=token, lease_until=deadline, attempts=row["attempts"] + 1)

    def complete(self, job):
        from . import contracts
        sample = self.row("samples", job["sample_id"])
        report = contracts.inspect(self,sample)
        status = report["outcome"]
        error = encode(report["errors"]) if report["errors"] else None
        with self.transaction(queue=True):
            cursor = self.db.execute("UPDATE jobs SET state=?,error=?,lease_until=NULL WHERE id=? AND state='RUNNING' AND token=? AND attempts=? AND lease_until>?",
                                     ("SUCCEEDED" if status == "READY" else status, error,
                                      job["id"], job["token"], job["attempts"], time.time()))
            if cursor.rowcount != 1:
                raise LoopError("租约失效，禁止旧 Worker 提交")
            evidence = contracts.record(self,job,report)
            self.db.execute("UPDATE samples SET status=?,error=? WHERE id=?", (status, error, sample["id"]))
            self.audit("quality", sample["id"], {"status": status, "error": error,"quality_report_sha256":evidence})
        return status

    def work(self, limit=None, lease_seconds=60):
        counts = {}
        while limit is None or sum(counts.values()) < limit:
            job = self.claim(lease_seconds)
            if job is None:
                return counts
            state = self.complete(job)
            counts[state] = counts.get(state, 0) + 1
        return counts

    def retry(self, sample_id):
        with self.transaction():
            sample = self.row("samples", sample_id)
            if sample["status"] != "QUARANTINED":
                raise LoopError("仅可重试隔离样本；修复应导入新事件保留原始记录")
            self.db.execute("UPDATE jobs SET state='PENDING',error=NULL WHERE sample_id=?", (sample_id,))
            self.db.execute("UPDATE samples SET status='PENDING',error=NULL WHERE id=?", (sample_id,))
            self.audit("retry", sample_id)

    def annotate(self, sample_id, revision, value, author, reviewer):
        label(value)
        if type(revision) is not int or revision < 1 or not author or not reviewer or author == reviewer:
            raise LoopError("需要正整数修订号及不同的标注者/复核者")
        aid = sample_id + ":" + str(revision)
        with self.transaction():
            if self.row("samples", sample_id)["status"] != "READY":
                raise LoopError("样本尚未通过质检")
            old = self.db.execute("SELECT * FROM annotations WHERE id=?", (aid,)).fetchone()
            if old:
                if (old["label"], old["author"], old["reviewer"]) != (value, author, reviewer):
                    raise LoopError("同一标签修订禁止覆盖")
                return aid
            if self.db.execute("SELECT 1 FROM annotation_exclusions WHERE sample_id=? AND revision=?",
                               (sample_id, revision)).fetchone():
                raise LoopError("Annotation round was excluded")
            if self.db.execute("SELECT 1 FROM annotation_assignments WHERE sample_id=? AND revision=?",
                               (sample_id, revision)).fetchone():
                raise LoopError("Assigned rounds must be finalized by independent review")
            self.db.execute("INSERT INTO annotations VALUES(?,?,?,?,?,?,?)", (aid, sample_id, revision, value, author, reviewer, now()))
            self.audit("annotation_verified", aid)
        return aid

    def assign_annotation(self, sample_id, revision, voters, reviewer):
        if type(revision) is not int or revision < 1 or not isinstance(voters, list):
            raise LoopError("Invalid annotation round")
        if not all(isinstance(v, str) and v.strip() for v in voters + [reviewer]):
            raise LoopError("Invalid annotation identity")
        if len(voters) < 2 or len(set(voters)) != len(voters) or reviewer in voters:
            raise LoopError("At least two distinct voters and an independent reviewer required")
        assignments = {(v, "annotator") for v in voters} | {(reviewer, "reviewer")}
        with self.transaction():
            if self.row("samples", sample_id)["status"] != "READY":
                raise LoopError("Sample not ready")
            existing = self.db.execute(
                "SELECT actor,role FROM annotation_assignments WHERE sample_id=? AND revision=?",
                (sample_id, revision)).fetchall()
            if existing:
                if {(r["actor"], r["role"]) for r in existing} != assignments:
                    raise LoopError("Assignments already frozen")
                return
            for table in ("votes", "annotations", "annotation_exclusions"):
                if self.db.execute("SELECT 1 FROM " + table + " WHERE sample_id=? AND revision=?",
                                   (sample_id, revision)).fetchone():
                    raise LoopError("Cannot assign an annotation round already started")
            for actor, role in sorted(assignments):
                self.db.execute("INSERT INTO annotation_assignments VALUES(?,?,?,?,?)",
                                (sample_id, revision, actor, role, now()))
            self.audit("annotation_assigned", sample_id, {"revision": revision,
                       "voters": voters, "reviewer": reviewer})

    def annotation_tasks(self, actor, role):
        rows = self.db.execute(
            "SELECT a.sample_id,a.revision,a.created FROM annotation_assignments a "
            "WHERE a.actor=? AND a.role=? AND NOT EXISTS "
            "(SELECT 1 FROM annotations n WHERE n.sample_id=a.sample_id AND n.revision=a.revision) "
            "AND NOT EXISTS (SELECT 1 FROM annotation_exclusions x WHERE x.sample_id=a.sample_id AND x.revision=a.revision) "
            "AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.sample_id=a.sample_id "
            "AND v.revision=a.revision AND v.voter=a.actor) "
            "ORDER BY a.created,a.sample_id LIMIT 100", (actor, role))
        tasks = []
        for row in rows:
            item = dict(row)
            total = self.db.execute("SELECT COUNT(*) AS n FROM annotation_assignments WHERE sample_id=? AND revision=? AND role='annotator'",
                                    (item["sample_id"], item["revision"])).fetchone()["n"]
            received = self.db.execute("SELECT COUNT(*) AS n FROM votes WHERE sample_id=? AND revision=?",
                                       (item["sample_id"], item["revision"])).fetchone()["n"]
            item.update(votes_required=total, votes_received=received, ready_to_review=total >= 2 and received == total)
            tasks.append(item)
        return tasks

    def check_assignment(self, sample_id, revision, actor, role, required):
        rows = self.db.execute(
            "SELECT actor,role FROM annotation_assignments WHERE sample_id=? AND revision=?",
            (sample_id, revision)).fetchall()
        if (required or rows) and (actor, role) not in {(r["actor"], r["role"]) for r in rows}:
            raise LoopError("Annotation round is not assigned to this identity")
        return rows

    def vote(self, sample_id, revision, voter, value, require_assignment=False, reason=None, confidence=None):
        if value is None:
            if not isinstance(reason, str) or not reason.strip():
                raise LoopError("Abstaining requires a reason")
            value = -1
        else:
            label(value)
        if confidence is not None and (isinstance(confidence, bool) or not isinstance(confidence, (float,int))
                                       or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            raise LoopError("Confidence must be in [0,1]")
        if type(revision) is not int or revision < 1 or not voter.strip():
            raise LoopError("需要正整数修订号和投票人")
        with self.transaction():
            if self.row("samples", sample_id)["status"] != "READY":
                raise LoopError("样本尚未通过质检")
            self.check_assignment(sample_id, revision, voter, "annotator", require_assignment)
            old = self.db.execute(
                "SELECT label FROM votes WHERE sample_id=? AND revision=? AND voter=?",
                (sample_id, revision, voter),
            ).fetchone()
            if old:
                if old["label"] != value:
                    raise LoopError("同一轮投票禁止覆盖")
                return
            if self.db.execute("SELECT 1 FROM annotations WHERE sample_id=? AND revision=?",
                               (sample_id, revision)).fetchone() or self.db.execute(
                                   "SELECT 1 FROM annotation_exclusions WHERE sample_id=? AND revision=?",
                                   (sample_id, revision)).fetchone():
                raise LoopError("标注轮次已冻结")
            self.db.execute("INSERT INTO votes VALUES(?,?,?,?,?)",
                            (sample_id, revision, voter, value, now()))
            self.db.execute("INSERT INTO vote_metadata VALUES(?,?,?,?,?)",
                            (sample_id, revision, voter, reason, confidence))
            self.audit("annotation_vote", sample_id, {"revision": revision, "voter": voter,
                      "abstained": value == -1, "reason": reason, "confidence": confidence})

    def review(self, sample_id, revision, reviewer, arbitration=None, reason=None, require_assignment=False, unresolved=False):
        with self.transaction():
            assignments = self.check_assignment(sample_id, revision, reviewer, "reviewer", require_assignment)
            votes = self.db.execute(
                "SELECT voter,label FROM votes WHERE sample_id=? AND revision=? ORDER BY voter",
                (sample_id, revision),
            ).fetchall()
            if len(votes) < 2 or not reviewer.strip() or reviewer in {v["voter"] for v in votes}:
                raise LoopError("需要至少两名投票人和独立复核人")
            expected = {r["actor"] for r in assignments if r["role"] == "annotator"}
            if expected and expected != {v["voter"] for v in votes}:
                raise LoopError("Assigned votes are incomplete")
            aid = sample_id + ":" + str(revision)
            finalized = self.db.execute("SELECT * FROM annotations WHERE id=?", (aid,)).fetchone()
            excluded = self.db.execute("SELECT * FROM annotation_exclusions WHERE sample_id=? AND revision=?",
                                       (sample_id, revision)).fetchone()
            if excluded:
                if unresolved and excluded["reviewer"] == reviewer and excluded["reason"] == reason:
                    return None
                raise LoopError("Annotation round is excluded")
            if type(unresolved) is not bool:
                raise LoopError("Invalid review outcome")
            if unresolved:
                if finalized or not isinstance(reason, str) or not reason.strip() or arbitration is not None:
                    raise LoopError("Unresolved review requires reason and no label")
                self.db.execute("INSERT INTO annotation_exclusions VALUES(?,?,?,?,?)",
                                (sample_id, revision, reviewer, reason, now()))
                self.audit("annotation_unresolved", aid, {"reviewer": reviewer, "reason": reason})
                return None
            labels = {v["label"] for v in votes}
            if len(labels) == 1 and -1 not in labels:
                if arbitration is not None:
                    raise LoopError("一致投票无需仲裁")
                value = votes[0]["label"]
            else:
                if arbitration is None or not reason or not reason.strip():
                    raise LoopError("投票冲突，需要仲裁标签和理由")
                value = label(arbitration)
            if finalized:
                if finalized["reviewer"] == reviewer and finalized["label"] == value:
                    return aid
                raise LoopError("标注轮次已冻结")
            self.db.execute("INSERT INTO annotations VALUES(?,?,?,?,?,?,?)",
                            (aid, sample_id, revision, value, votes[0]["voter"], reviewer, now()))
            self.audit("annotation_review", aid, {
                "votes": [dict(v) for v in votes], "reviewer": reviewer,
                "arbitration_reason": reason, "label": value,
            })
            return aid

    def publish(self, release_id, members, shard_size=1000):
        """Prepare a sorted manifest in a disk spool, then atomically publish its references."""
        from . import contracts
        if not isinstance(release_id, str) or not release_id.strip() or type(shard_size) is not int or not 1 <= shard_size <= 10000:
            raise LoopError("Invalid release ID or shard size")
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            spool = sqlite3.connect(str(Path(directory) / "manifest.sqlite"))
            spool.row_factory = sqlite3.Row
            try:
                spool.executescript("""
                CREATE TABLE members(id TEXT PRIMARY KEY, payload TEXT NOT NULL, split TEXT NOT NULL);
                CREATE TABLE keys(kind TEXT NOT NULL, value TEXT NOT NULL, split TEXT NOT NULL, PRIMARY KEY(kind,value));
                """)
                count, dimension, schema = 0, None, None
                contract = None
                warnings = 0
                split_counts = {"train": 0, "validation": 0, "test": 0}
                with spool:
                    for member in members:
                        sid, split = member["sample_id"], member["split"]
                        if split not in split_counts:
                            raise LoopError("Invalid split")
                        sample = self.row("samples", sid)
                        if sample["status"] != "READY":
                            raise LoopError("发布含未通过质检的样本")
                        policy = self.check_policy(sid, "train" if split == "train" else "eval")
                        vector = features(self.get(sample["object_hash"])["features"])
                        if dimension is None:
                            dimension, schema = len(vector), policy["feature_schema"]
                            contract = contracts.get(self,schema,False)
                        if len(vector) != dimension or policy["feature_schema"] != schema:
                            raise LoopError("Feature dimensions or schemas cannot be mixed")
                        if member.get("annotation_revision_id") is not None:
                            annotation = self.db.execute("SELECT * FROM annotations WHERE id=? AND sample_id=?",
                                                         (member["annotation_revision_id"], sid)).fetchone()
                        else:
                            annotation = self.db.execute("SELECT * FROM annotations WHERE sample_id=? ORDER BY revision DESC LIMIT 1",
                                                         (sid,)).fetchone()
                        if annotation is None:
                            raise LoopError("缺少复核标签: " + sid)
                        if member.get("annotation_revision_id") is None and self.db.execute(
                            "SELECT 1 FROM annotation_exclusions WHERE sample_id=? AND revision>?",
                            (sid, annotation["revision"])).fetchone():
                            raise LoopError("Latest annotation round was unresolved: " + sid)
                        event = json.loads(self.row("events", sample["event_id"])["payload"])
                        media = event.get("media_sha256")
                        if not isinstance(media, str) or len(media) != 64 or any(c not in "0123456789abcdef" for c in media):
                            media = None
                        keys = [("group", sample["group_id"]), ("hash", sample["object_hash"])]
                        if media:
                            keys.append(("media", media))
                        for kind, value in keys:
                            existing = spool.execute("SELECT split FROM keys WHERE kind=? AND value=?", (kind, value)).fetchone()
                            if existing and existing["split"] != split:
                                raise LoopError("同源或重复内容跨划分: " + value)
                            spool.execute("INSERT INTO keys VALUES(?,?,?) ON CONFLICT DO NOTHING", (kind, value, split))
                        frozen = {"sample_id": sid, "split": split, "object_hash": sample["object_hash"],
                                  "group_id": sample["group_id"], "source": sample["source"],
                                  "annotation_revision_id": annotation["id"], "label": annotation["label"],
                                  "dimension": dimension, "feature_schema": schema, "media_sha256": media}
                        if contract:
                            evidence=contracts.evidence(self,sid,contract)
                            frozen.update(quality_attempt=evidence["attempt"],quality_report_sha256=evidence["report_sha256"])
                            warnings += int(bool(evidence["warnings"]))
                        try:
                            spool.execute("INSERT INTO members VALUES(?,?,?)", (sid, encode(frozen), split))
                        except sqlite3.IntegrityError as exc:
                            raise LoopError("Duplicate release member: " + sid) from exc
                        count += 1
                        split_counts[split] += 1
                if not count:
                    raise LoopError("不允许发布空数据集")
                cursor = spool.execute("SELECT payload FROM members ORDER BY id")
                # Preserve the small-release format. Large releases have independent immutable pages.
                if count <= shard_size:
                    manifest = {"schema_version": 2, "task": "three_class_numeric_features",
                                "feature_schema": schema, "members": [json.loads(r["payload"]) for r in cursor]}
                else:
                    shards = []
                    while True:
                        page = [json.loads(r["payload"]) for r in cursor.fetchmany(shard_size)]
                        if not page:
                            break
                        shards.append({"object_hash": self.put({"members": page}), "count": len(page),
                                       "first_sample_id": page[0]["sample_id"], "last_sample_id": page[-1]["sample_id"]})
                    manifest = {"schema_version": 3, "task": "three_class_numeric_features",
                                "feature_schema": schema, "dimension": dimension, "member_count": count,
                                "split_counts": split_counts, "shards": shards}
                if contract:
                    manifest["quality"]=dict(contract_sha256=contract["sha256"],checked_samples=count,warning_samples=warnings)
                key = self.put(manifest)
                with self.transaction():
                    old = self.db.execute("SELECT manifest_hash FROM releases WHERE id=?", (release_id,)).fetchone()
                    if old:
                        if old["manifest_hash"] != key:
                            # Old releases remain replayable using the same frozen membership.
                            prior = self.get(old["manifest_hash"])
                            old_members = self._members(prior)
                            fresh = (json.loads(r["payload"]) for r in spool.execute("SELECT payload FROM members ORDER BY id"))
                            for historical, submitted in zip_longest(old_members, fresh):
                                if historical is None or submitted is None or any(submitted.get(k) != v for k, v in historical.items()):
                                    raise LoopError("发布 ID 已存在，禁止覆盖")
                        return release_id
                    # Metadata and split protection publish together. All object IO above occurs outside the write lock.
                    for group in spool.execute("SELECT * FROM keys"):
                        existing = self.db.execute("SELECT split FROM split_groups WHERE kind=? AND value=?",
                                                   (group["kind"], group["value"])).fetchone()
                        if existing and existing["split"] != group["split"]:
                            raise LoopError("同源或重复内容跨划分: " + group["value"])
                        self.db.execute("INSERT INTO split_groups VALUES(?,?,?) ON CONFLICT DO NOTHING",
                                        (group["kind"], group["value"], group["split"]))
                    self.db.execute("INSERT INTO releases VALUES(?,?,?)", (release_id, key, now()))
                    for row in spool.execute("SELECT payload FROM members ORDER BY id"):
                        member = json.loads(row["payload"])
                        sid = member["sample_id"]
                        current = self.row("samples", sid)
                        if current["status"] != "READY" or current["object_hash"] != member["object_hash"]:
                            raise LoopError("Sample changed during release preparation")
                        policy = self.check_policy(sid, "train" if member["split"] == "train" else "eval")
                        if policy["feature_schema"] != member["feature_schema"]:
                            raise LoopError("Feature schema changed during release preparation")
                        self.db.execute("INSERT INTO sample_policies VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                                        (sid, policy["feature_schema"], policy["usage"], policy["expires_at"],
                                         policy["reason"], policy["updated"] or now()))
                        self.db.execute("INSERT INTO release_members VALUES(?,?,?,?,?)",
                                        (release_id, sid, member["split"], member["annotation_revision_id"], member["object_hash"]))
                    self.audit("release_ready", release_id, {"manifest_hash": key, "count": count, "split_counts": split_counts})
                return release_id
            finally:
                spool.close()

    def manifest_root(self, release_id):
        return self.get(self.row("releases", release_id)["manifest_hash"])

    def _members(self, manifest):
        if "members" in manifest:
            yield from manifest["members"]
            return
        if manifest.get("schema_version") != 3:
            raise LoopError("Unknown release manifest format")
        total, previous = 0, ""
        for shard in manifest["shards"]:
            members = self.get(shard["object_hash"])["members"]
            if not members or len(members) != shard["count"] or members[0]["sample_id"] != shard["first_sample_id"] or members[-1]["sample_id"] != shard["last_sample_id"]:
                raise LoopError("Manifest shard metadata mismatch")
            for member in members:
                if member["sample_id"] <= previous:
                    raise LoopError("Manifest shards are not sorted or contain duplicate IDs")
                previous = member["sample_id"]
                total += 1
                yield member
        if total != manifest["member_count"]:
            raise LoopError("Manifest member count mismatch")

    def iter_members(self, release_id, split=None):
        for member in self._members(self.manifest_root(release_id)):
            if split is None or member["split"] == split:
                yield member

    def release_feature_schema(self, release_id):
        manifest = self.manifest_root(release_id)
        if manifest.get("feature_schema"):
            return manifest["feature_schema"]
        schemas = {self.policy(m["sample_id"])["feature_schema"] for m in self._members(manifest)}
        if len(schemas) != 1:
            raise LoopError("Legacy release has mixed feature schemas; publish a corrected version")
        return next(iter(schemas))

    def manifest(self, release_id):
        manifest = self.manifest_root(release_id)
        if "members" not in manifest:
            manifest = dict(manifest, members=list(self._members(manifest)))
        return manifest

    def iter_dataset(self, release_id, split=None):
        from . import contracts
        manifest = self.manifest_root(release_id)
        contract = contracts.release_contract(self,manifest)
        for member in self._members(manifest):
            if split is not None and member["split"]!=split:
                continue
            self.check_policy(member["sample_id"], "train" if member["split"] == "train" else "eval")
            if contract:
                contracts.member_evidence(self,member,contract)
            yield dict(member, features=features(self.get(member["object_hash"])["features"]))

    def dataset(self, release_id):
        return list(self.iter_dataset(release_id))

    def check_release_access(self, release_id):
        # New manifests have a relational membership index; old ones take the legacy path.
        indexed = self.db.execute("SELECT 1 FROM release_members WHERE release_id=? LIMIT 1", (release_id,)).fetchone()
        if indexed:
            denied = self.db.execute(
                "SELECT m.sample_id FROM release_members m LEFT JOIN sample_policies p ON p.sample_id=m.sample_id "
                "WHERE m.release_id=? AND m.split IN ('train','validation') AND "
                "(p.usage IN ('revoked','analysis_only') OR (p.usage='eval_only' AND m.split='train') "
                "OR (p.expires_at IS NOT NULL AND p.expires_at<=?)) LIMIT 1", (release_id, now())).fetchone()
            if denied:
                raise LoopError("Model release references restricted or expired data: " + denied["sample_id"])
            return
        for member in self.iter_members(release_id):
            if member["split"] in ("train", "validation"):
                self.check_policy(member["sample_id"], "train" if member["split"] == "train" else "eval")

    def train(self, release_id, run_id=None):
        self.check_release_access(release_id)
        if run_id:
            old = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if old:
                if old["release_id"] != release_id:
                    raise LoopError("Training run ID conflict")
                return run_id
        counts = [0, 0, 0]
        centers = [None, None, None]
        for member in self.iter_dataset(release_id, "train"):
            cls, vector = member["label"], member["features"]
            counts[cls] += 1
            if centers[cls] is None:
                centers[cls] = list(vector)
            else:
                # Online mean avoids loading the entire training matrix.
                centers[cls] = [a + (b - a) / counts[cls] for a, b in zip(centers[cls], vector)]
        if not all(counts):
            raise LoopError("训练集必须包含全部三类")
        artifact = {"algorithm": "nearest_centroid_v1", "centers": centers,
                    "dimension": len(centers[0]), "release_id": release_id,
                    "feature_schema": self.release_feature_schema(release_id),
                    "manifest_hash": self.row("releases", release_id)["manifest_hash"],
                    "implementation_sha256": digest(Path(__file__).read_bytes())}
        report = self.metrics(artifact, self.iter_dataset(release_id, "validation"))
        run_id = run_id or identifier("run")
        artifact_hash, report_hash = self.put(artifact), self.put(report)
        with self.transaction():
            self.check_release_access(release_id)
            old = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if old:
                if old["release_id"] != release_id or old["artifact_hash"] != artifact_hash:
                    raise LoopError("Training run ID conflict")
            else:
                self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?)", (run_id, release_id, artifact_hash, report_hash, now()))
                self.audit("trained", run_id, {"release_id": release_id})
        return run_id

    @staticmethod
    def classify(artifact, vector):
        vector = features(vector)
        if len(vector) != artifact["dimension"]:
            raise LoopError("特征维度与模型不匹配")
        algorithm = artifact.get("algorithm")
        if algorithm == "nearest_centroid_v1":
            logits = [-math.fsum((a-b)**2 for a,b in zip(vector, center)) for center in artifact["centers"]]
        elif algorithm == "linear_softmax_v1":
            logits = [math.fsum(a*b for a,b in zip(vector, weights)) + bias
                      for weights, bias in zip(artifact["weights"], artifact["bias"])]
        else:
            raise LoopError("Unsupported model algorithm")
        if len(logits) != 3 or not all(math.isfinite(value) for value in logits):
            raise LoopError("Invalid model scores")
        peak = max(logits)
        weights = [math.exp(value-peak) for value in logits]
        probabilities = [weight/sum(weights) for weight in weights]
        # Score normalization alone is not probability calibration.
        return max(range(3), key=lambda c: logits[c]), probabilities

    def metrics(self, artifact, data):
        total = 0
        matrix = [[0]*3 for _ in range(3)]
        slices = {}
        for m in data:
            total += 1
            predicted, _ = self.classify(artifact, m["features"])
            matrix[m["label"]][predicted] += 1
            entry = slices.setdefault(m["source"], {"count": 0, "correct": 0})
            entry["count"] += 1
            entry["correct"] += int(predicted == m["label"])
        if not total:
            raise LoopError("评估集不能为空")
        recall, f1 = [], []
        for c in range(3):
            tp, actual, selected = matrix[c][c], sum(matrix[c]), sum(row[c] for row in matrix)
            recall.append(tp/actual if actual else None)
            f1.append(2*tp/(actual+selected) if actual+selected else 0.0)
        return {"count": total, "accuracy": sum(matrix[c][c] for c in range(3))/total,
                "macro_f1": sum(f1)/3, "recall": recall, "confusion_matrix": matrix,
                "slices": {s: dict(v, accuracy=v["correct"]/v["count"]) for s, v in slices.items()}}

    def test_report(self, run_id):
        """Persist an evaluation of frozen test members without affecting routing."""
        run = self.row("runs", run_id)
        manifest_hash = self.row("releases", run["release_id"])["manifest_hash"]
        metrics = self.metrics(self.get(run["artifact_hash"]), self.iter_dataset(run["release_id"], "test"))
        if any(value is None for value in metrics["recall"]):
            raise LoopError("测试集必须覆盖三类")
        report = {"run_id": run_id, "manifest_hash": manifest_hash,
                  "model_hash": run["artifact_hash"], "split": "test", "metrics": metrics}
        report_hash = self.put(report)
        with self.transaction():
            inserted = self.db.execute(
                "INSERT INTO holdout_reports VALUES(?,?,?) ON CONFLICT DO NOTHING",
                (run_id, report_hash, now()),
            )
            if inserted.rowcount:
                self.audit("holdout_evaluated", run_id, {"report_hash": report_hash})
            stored = self.db.execute(
                "SELECT report_hash FROM holdout_reports WHERE run_id=?", (run_id,)
            ).fetchone()["report_hash"]
        return dict(self.get(stored), report_hash=stored)

    def active(self):
        row = self.db.execute("SELECT deployment_id FROM active WHERE slot='local'").fetchone()
        return self.row("deployments", row["deployment_id"]) if row else None

    def evaluate(self, run_id, min_accuracy=0.7, max_regression=0.0, evaluation_id=None, expected_incumbent=None):
        if not 0 <= min_accuracy <= 1 or not 0 <= max_regression <= 1:
            raise LoopError("门禁阈值必须位于 [0,1]")
        run = self.row("runs", run_id)
        self.check_release_access(run["release_id"])
        if evaluation_id:
            previous = self.db.execute("SELECT * FROM evaluations WHERE id=?", (evaluation_id,)).fetchone()
            if previous:
                report = self.get(previous["report_hash"])
                if previous["run_id"] != run_id or report["policy"] != {"min_accuracy": min_accuracy, "max_regression": max_regression} or (expected_incumbent is not None and previous["incumbent_id"] != expected_incumbent):
                    raise LoopError("Evaluation ID conflict")
                return dict(report, evaluation_id=evaluation_id)
        candidate = self.metrics(self.get(run["artifact_hash"]), self.iter_dataset(run["release_id"], "validation"))
        if any(r is None for r in candidate["recall"]):
            raise LoopError("验证集必须覆盖三类")
        incumbent = self.active()
        if expected_incumbent is not None and (not incumbent or incumbent["id"] != expected_incumbent):
            raise LoopError("Incumbent changed during workflow")
        baseline = None
        if incumbent:
            oldrun = self.row("runs", incumbent["run_id"])
            self.check_release_access(oldrun["release_id"])
            baseline = self.metrics(self.get(oldrun["artifact_hash"]), self.iter_dataset(run["release_id"], "validation"))
        passed = candidate["accuracy"] >= min_accuracy
        if baseline:
            passed = passed and candidate["accuracy"] >= baseline["accuracy"] - max_regression
            passed = passed and all(candidate["recall"][i] >= baseline["recall"][i] - max_regression for i in range(3))
            passed = passed and all(candidate["slices"][s]["accuracy"] >= baseline["slices"][s]["accuracy"] - max_regression for s in candidate["slices"])
        report = {"candidate": candidate, "baseline": baseline, "passed": passed,
                  "policy": {"min_accuracy": min_accuracy, "max_regression": max_regression},
                  "protocol": "validation_only_v1", "release_id": run["release_id"]}
        eid = evaluation_id or identifier("eval")
        report_hash = self.put(report)
        with self.transaction():
            active = self.active()
            if (active["id"] if active else None) != (incumbent["id"] if incumbent else None):
                raise LoopError("Incumbent changed during evaluation")
            existing = self.db.execute("SELECT * FROM evaluations WHERE id=?", (eid,)).fetchone()
            if existing:
                if existing["run_id"] != run_id or existing["report_hash"] != report_hash:
                    raise LoopError("Evaluation ID conflict")
            else:
                self.db.execute("INSERT INTO evaluations VALUES(?,?,?,?,?,?)",
                                (eid, run_id, incumbent["id"] if incumbent else None, report_hash, int(passed), now()))
                self.audit("evaluated", eid, report)
        return dict(report, evaluation_id=eid)

    def deploy(self, evaluation_id):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM experiment_slot WHERE slot='local'").fetchone():
                raise LoopError("Finish or cancel current canary before direct deployment")
            evaluation = self.row("evaluations", evaluation_id)
            incumbent = self.active()
            if not evaluation["passed"] or evaluation["incumbent_id"] != (incumbent["id"] if incumbent else None):
                raise LoopError("门禁未通过或基线部署已变化，请重新评估")
            run = self.row("runs", evaluation["run_id"])
            self.check_release_access(run["release_id"])
            self.get(run["artifact_hash"])
            did = identifier("deploy")
            self.db.execute("INSERT INTO deployments VALUES(?,?,?,?,?)", (did, evaluation["run_id"], evaluation_id, evaluation["incumbent_id"], now()))
            self.db.execute("INSERT INTO active VALUES('local',?) ON CONFLICT(slot) DO UPDATE SET deployment_id=excluded.deployment_id", (did,))
            self.audit("deployed_local", did)
            self.db.commit()
            return did
        except Exception:
            self.db.rollback()
            raise

    def rollback(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            active = self.active()
            experiment = self.db.execute("SELECT experiment_id FROM experiment_slot WHERE slot='local'").fetchone()
            if experiment:
                self.db.execute("UPDATE experiments SET state='CANCELLED' WHERE id=?", (experiment["experiment_id"],))
                self.db.execute("DELETE FROM experiment_slot WHERE slot='local'")
                self.audit("canary_rollback", experiment["experiment_id"], {"restored": active["id"]})
                self.db.commit()
                return active["id"]
            if not active or not active["previous_id"]:
                raise LoopError("无上一部署可回滚")
            previous = self.row("deployments", active["previous_id"])
            run = self.row("runs", previous["run_id"])
            self.check_release_access(run["release_id"])
            self.get(run["artifact_hash"])
            self.db.execute("UPDATE active SET deployment_id=? WHERE slot='local'", (previous["id"],))
            self.audit("rollback", active["id"], {"restored": previous["id"]})
            self.db.commit()
            return previous["id"]
        except Exception:
            self.db.rollback()
            raise

    def predict(self, sample_id, request_id):
        from .canary import route
        if not isinstance(request_id, str) or not request_id.strip():
            raise LoopError("Request ID required")
        started = time.monotonic()
        for _ in range(3):
            existing = self.db.execute("SELECT * FROM predictions WHERE id=?", (request_id,)).fetchone()
            if existing:
                if existing["sample_id"] != sample_id:
                    raise LoopError("request_id 对应其他样本")
                return dict(existing)
            baseline = self.active()
            if baseline is None:
                raise LoopError("尚无活动部署")
            sample = self.row("samples", sample_id)
            if sample["status"] != "READY":
                raise LoopError("样本未通过质检")
            policy = self.check_policy(sample_id, "inference")
            deployment, allocation = route(self, baseline, sample)
            run = self.row("runs", deployment["run_id"])
            self.check_release_access(run["release_id"])
            artifact = self.get(run["artifact_hash"])
            schema = artifact.get("feature_schema") or self.release_feature_schema(run["release_id"])
            if schema != policy["feature_schema"]:
                raise LoopError("Feature schema does not match model")
            value, probabilities = self.classify(artifact, self.get(sample["object_hash"])["features"])
            with self.transaction():
                existing = self.db.execute("SELECT * FROM predictions WHERE id=?", (request_id,)).fetchone()
                if existing:
                    if existing["sample_id"] != sample_id:
                        raise LoopError("request_id 对应其他样本")
                    return dict(existing)
                current = self.active()
                if current is None:
                    raise LoopError("Deployment disappeared")
                selected, current_allocation = route(self, current, sample)
                if selected["id"] != deployment["id"] or current_allocation != allocation:
                    continue
                self.check_policy(sample_id, "inference")
                self.check_release_access(run["release_id"])
                self.db.execute("INSERT INTO predictions VALUES(?,?,?,?,?,?)",
                                (request_id, sample_id, deployment["id"], value, encode(probabilities), now()))
                if allocation:
                    self.db.execute("INSERT INTO experiment_predictions VALUES(?,?,?,?,?)",
                                    (request_id, allocation["experiment_id"], allocation["arm"],
                                     allocation["unit_id"], (time.monotonic() - started) * 1000))
                self.audit("predicted", request_id, allocation)
                return self.row("predictions", request_id)
        raise LoopError("Deployment changed repeatedly; retry the same request ID")

    def feedback(self, feedback_id, prediction_id, value, source, available_at):
        label(value)
        if not source:
            raise LoopError("反馈来源不能为空")
        available_at = timestamp(available_at)
        with self.transaction():
            prediction = self.row("predictions", prediction_id)
            if available_at < prediction["created"]:
                raise LoopError("反馈可用时间早于预测")
            old = self.db.execute("SELECT * FROM feedback WHERE id=?", (feedback_id,)).fetchone()
            values = (prediction_id, value, source, available_at)
            if old:
                if tuple(old[k] for k in ("prediction_id", "label", "source", "available_at")) != values:
                    raise LoopError("反馈 ID 冲突")
                return feedback_id
            self.db.execute("INSERT INTO feedback VALUES(?,?,?,?,?,?)", (feedback_id,) + values + (now(),))
            self.audit("feedback", feedback_id)
        return feedback_id

    def mine(self, budget=30, cutoff=None, seed=42, batch_id=None,
             schema_filter=None, reference_release=None, max_scan=100000):
        from .selection import mine
        return mine(self, budget, cutoff, seed, batch_id, schema_filter, reference_release, max_scan)

    def finish_iteration(self, batch_id, release_id, run_id, baseline_id, iteration_id=None):
        if iteration_id:
            old = self.db.execute("SELECT * FROM iterations WHERE id=?", (iteration_id,)).fetchone()
            if old:
                if (old["batch_id"], old["release_id"], old["run_id"], old["baseline_id"]) != (batch_id, release_id, run_id, baseline_id):
                    raise LoopError("Iteration ID conflict")
                return dict(json.loads(old["payload"]), iteration_id=iteration_id)
        batch = json.loads(self.row("batches", batch_id)["payload"])
        run = self.row("runs", run_id)
        if run["release_id"] != release_id:
            raise LoopError("运行与数据版本不匹配")
        base = self.row("runs", baseline_id)
        batch_ids = {m["sample_id"] for m in batch["members"]}
        if not batch_ids:
            raise LoopError("Empty candidate batch")
        def signature(member):
            return (member["sample_id"], member["object_hash"], member["annotation_revision_id"])
        old_training = iter(self.iter_members(base["release_id"], "train"))
        previous = next(old_training, None)
        additions = set()
        for member in self.iter_members(release_id, "train"):
            sid = member["sample_id"]
            if previous and previous["sample_id"] == sid:
                if signature(previous) != signature(member) or sid in batch_ids:
                    raise LoopError("Baseline training members and labels must remain frozen")
                previous = next(old_training, None)
            elif sid in batch_ids:
                additions.add(sid)
            else:
                raise LoopError("Incremental training contains an unplanned member or dropped baseline data")
        if previous is not None or additions != batch_ids:
            raise LoopError("Incremental training must contain the full baseline and reviewed candidate batch")
        for before, after in zip_longest(self.iter_members(base["release_id"], "validation"),
                                         self.iter_members(release_id, "validation")):
            if before is None or after is None or signature(before) != signature(after):
                raise LoopError("闭环收益比较要求固定验证样本及标签修订")
        self.check_release_access(base["release_id"])
        self.check_release_access(release_id)
        before = self.metrics(self.get(base["artifact_hash"]), self.iter_dataset(release_id, "validation"))
        after = self.metrics(self.get(run["artifact_hash"]), self.iter_dataset(release_id, "validation"))
        result = {"before": before, "after": after, "accuracy_delta": after["accuracy"]-before["accuracy"],
                  "conclusion": "offline_improved" if after["accuracy"]>before["accuracy"] else "no_offline_accuracy_gain",
                  "business_gain_verified": False}
        iid = iteration_id or identifier("loop")
        with self.transaction():
            old = self.db.execute("SELECT * FROM iterations WHERE id=?", (iid,)).fetchone()
            if old:
                if (old["batch_id"], old["release_id"], old["run_id"], old["baseline_id"]) != (batch_id, release_id, run_id, baseline_id):
                    raise LoopError("Iteration ID conflict")
                return dict(json.loads(old["payload"]), iteration_id=iid)
            self.db.execute("INSERT INTO iterations VALUES(?,?,?,?,?,?,?)", (iid, batch_id, release_id, run_id, baseline_id, encode(result), now()))
            self.audit("iteration_completed", iid, result)
        return dict(result, iteration_id=iid)

    def lineage(self, prediction_id):
        prediction = self.row("predictions", prediction_id)
        deployment = self.row("deployments", prediction["deployment_id"])
        run = self.row("runs", deployment["run_id"])
        release = self.row("releases", run["release_id"])
        allocation = self.db.execute("SELECT * FROM experiment_predictions WHERE prediction_id=?", (prediction_id,)).fetchone()
        return {"prediction": prediction, "experiment_allocation": dict(allocation) if allocation else None, "deployment": deployment, "training_run": run,
                "dataset_release": release, "manifest": self.get(release["manifest_hash"]),
                "input_sample": self.row("samples", prediction["sample_id"])}

    def status(self):
        tables = ("events", "imports", "samples", "annotations", "releases", "runs", "evaluations", "deployments", "predictions", "feedback", "batches", "iterations", "experiments", "workflows", "feature_contracts", "quality_checks", "stream_sources", "stream_partitions", "stream_records", "lake_publications", "audit")
        counts = {t: self.db.execute("SELECT COUNT(*) AS n FROM " + t).fetchone()["n"] for t in tables}
        counts["jobs"] = {r["state"]: r["n"] for r in self.db.execute("SELECT state,COUNT(*) n FROM jobs GROUP BY state")}
        counts["active_deployment"] = self.active()
        return counts
