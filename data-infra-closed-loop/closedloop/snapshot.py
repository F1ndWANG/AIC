"""Portable logical snapshots for SQLite/PostgreSQL and local/S3 objects.

Metadata is exported from a consistent read transaction. Referenced immutable
objects are copied after that snapshot; all bytes are verified before restore.
"""
import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .core import Loop, LoopError, SCHEMA, encode, now
from .maintenance import HASH, copy_file, hash_file, integrity, referenced

# Topological order of table dependencies. Schema version markers are rebuilt by Loop.
TABLES = (
    "events", "imports", "feature_contracts", "samples", "jobs", "quality_checks", "stream_sources",
    "stream_partitions", "stream_records", "annotations", "sample_policies",
    "votes", "vote_metadata", "annotation_exclusions", "annotation_assignments",
    "releases", "release_members", "lake_publications", "split_groups", "runs", "evaluations",
    "deployments", "active", "predictions", "feedback", "batches", "iterations",
    "experiments", "experiment_slot", "experiment_predictions", "holdout_reports",
    "workflows", "audit",
)
FORMAT = "closedloop_portable_snapshot_v1"


def schema_fingerprint():
    return hashlib.sha256(SCHEMA.encode()).hexdigest()


def verify_tables(db):
    if isinstance(db, sqlite3.Connection):
        rows = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        names = {row["name"] for row in rows if not row["name"].startswith("sqlite_")}
    else:
        rows = db.execute("SELECT table_name FROM information_schema.tables "
                          "WHERE table_schema=current_schema() AND table_type='BASE TABLE'")
        names = {row["table_name"] for row in rows} - {"closedloop_schema"}
    if names != set(TABLES):
        raise LoopError("Snapshot table inventory differs; use a dedicated compatible database")


@contextmanager
def consistent_read(db):
    if isinstance(db, sqlite3.Connection):
        db.execute("BEGIN")
    else:
        db.connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def columns(db, table):
    cursor = db.execute("SELECT * FROM " + table + " LIMIT 0")
    return [column[0] for column in cursor.description]


@contextmanager
def table_rows(db, table):
    if isinstance(db, sqlite3.Connection):
        cursor = db.execute("SELECT * FROM " + table)
        try:
            yield cursor
        finally:
            cursor.close()
    else:
        with db.connection.cursor(name="snapshot_" + table) as cursor:
            cursor.execute("SELECT * FROM " + table)
            cursor.itersize = 1000
            yield cursor


def stream_copy(stream, target, expected):
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with target.open("xb") as output:
        for block in iter(lambda: stream.read(1024*1024), b""):
            output.write(block)
            digest.update(block)
            size += len(block)
        output.flush()
        os.fsync(output.fileno())
    if digest.hexdigest() != expected:
        raise LoopError("Snapshot object digest mismatch: " + expected)
    return {"sha256": expected, "size": size}


def export_snapshot(loop, destination):
    target = Path(destination).resolve()
    if target.exists():
        raise LoopError("Snapshot destination already exists")
    target.mkdir(parents=True, mode=0o700)
    marker = target/".incomplete"
    marker.write_text("Snapshot not completed")
    entries = []
    with consistent_read(loop.db):
        verify_tables(loop.db)
        for table in TABLES:
            relative = "metadata/" + table + ".jsonl"
            path = target/relative
            path.parent.mkdir(exist_ok=True)
            field_names = columns(loop.db, table)
            count = 0
            checksum = hashlib.sha256()
            size = 0
            with path.open("xb") as output, table_rows(loop.db, table) as rows:
                for row in rows:
                    raw = (encode(dict(row))+"\n").encode()
                    output.write(raw)
                    checksum.update(raw)
                    size += len(raw)
                    count += 1
                output.flush()
                os.fsync(output.fileno())
            entries.append({"path":relative, "sha256":checksum.hexdigest(), "size":size,
                            "rows":count, "columns":field_names})
        objects, media, issues = referenced(loop.db, loop.get)
        if issues:
            raise LoopError("Source manifest references cannot be verified")
    for directory, keys in (("objects",objects),("media",media)):
        for key in sorted(keys):
            if not HASH.fullmatch(key):
                raise LoopError("Invalid snapshot object reference")
            relative = directory+"/"+key
            if loop.remote_objects:
                remote_key = loop.remote_objects.prefix + (key if directory=="objects" else "media/"+key)
                response = loop.remote_objects.client.get_object(Bucket=loop.remote_objects.bucket, Key=remote_key)
                stream = response["Body"]
                try:
                    entry = stream_copy(stream,target/relative,key)
                finally:
                    stream.close()
            else:
                entry = copy_file(loop.root/relative,target/relative,key)
            entries.append(dict(entry,path=relative))
    manifest = {"format":FORMAT,"schema_sha256":schema_fingerprint(),"created":now(),
                "metadata_backend":"sqlite" if isinstance(loop.db,sqlite3.Connection) else "postgresql",
                "object_backend":"s3" if loop.remote_objects else "filesystem","files":entries}
    with (target/"snapshot.json").open("x",encoding="utf-8") as output:
        output.write(json.dumps(manifest,ensure_ascii=False,indent=2))
        output.flush()
        os.fsync(output.fileno())
    marker.unlink()
    return {"snapshot":str(target),"files":len(entries),"bytes":sum(e["size"] for e in entries),
            "objects":len(objects),"media":len(media)}


def validated_snapshot(source):
    root = Path(source).resolve()
    if (root/".incomplete").exists():
        raise LoopError("Snapshot is incomplete")
    manifest = json.loads((root/"snapshot.json").read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT or manifest.get("schema_sha256") != schema_fingerprint():
        raise LoopError("Snapshot schema differs; use a compatible version or reviewed migration")
    metadata_paths = {"metadata/"+name+".jsonl" for name in TABLES}
    found = {}
    for entry in manifest["files"]:
        relative, key = entry["path"], entry["sha256"]
        if relative in found or not isinstance(key,str) or not HASH.fullmatch(key):
            raise LoopError("Invalid or repeated snapshot path")
        if relative not in metadata_paths:
            parts = relative.split("/")
            if len(parts)!=2 or parts[0] not in ("objects","media") or parts[1]!=key:
                raise LoopError("Invalid object path in snapshot")
        path=(root/relative).resolve()
        if root not in path.parents or hash_file(path)!=(key,entry["size"]):
            raise LoopError("Snapshot checksum mismatch: "+relative)
        found[relative]=entry
    if not metadata_paths.issubset(found):
        raise LoopError("Snapshot tables are missing")
    return root, found


def require_empty(loop):
    verify_tables(loop.db)
    for table in TABLES:
        if loop.db.execute("SELECT 1 FROM "+table+" LIMIT 1").fetchone():
            raise LoopError("Restore target must be a dedicated empty metadata database")


def restore_snapshot(loop, source):
    root, entries = validated_snapshot(source)
    require_empty(loop)
    for relative, entry in entries.items():
        if relative.startswith("metadata/"):
            continue
        directory,key=relative.split("/")
        path=root/relative
        if loop.remote_objects:
            if directory=="objects":
                loop.remote_objects.write(key,path.read_bytes())
            else:
                with path.open("rb") as stream:
                    loop.remote_objects.write_media(key,stream)
        else:
            target=loop.root/relative
            if target.exists():
                if hash_file(target)!=(key,entry["size"]):
                    raise LoopError("Restore object already exists with different bytes")
            else:
                copy_file(path,target,key)
    with loop.transaction():
        require_empty(loop)
        for table in TABLES:
            path="metadata/"+table+".jsonl"
            entry=entries[path]
            field_names=columns(loop.db,table)
            if field_names!=entry["columns"]:
                raise LoopError("Target table schema differs: "+table)
            insert="INSERT INTO "+table+"("+",".join(field_names)+") VALUES("+",".join("?" for _ in field_names)+")"
            count=0
            batch=[]
            with (root/path).open(encoding="utf-8") as stream:
                for line in stream:
                    row=json.loads(line)
                    if set(row)!=set(field_names):
                        raise LoopError("Snapshot row schema differs: "+table)
                    batch.append(tuple(row[name] for name in field_names))
                    count+=1
                    if len(batch)>=500:
                        loop.db.executemany(insert,batch)
                        batch=[]
            if batch:
                loop.db.executemany(insert,batch)
            if count!=entry["rows"]:
                raise LoopError("Snapshot row count differs: "+table)
        if not isinstance(loop.db,sqlite3.Connection):
            loop.db.execute("SELECT setval(pg_get_serial_sequence('audit','seq'),COALESCE((SELECT MAX(seq) FROM audit),1),EXISTS(SELECT 1 FROM audit))")
        # Old execution ownership cannot be carried into the new environment.
        loop.db.execute("UPDATE jobs SET lease_until=0 WHERE state='RUNNING'")
        loop.db.execute("UPDATE workflows SET lease_until=0 WHERE state='RUNNING'")
        loop.db.execute("UPDATE stream_partitions SET owner_token=NULL")
        result=integrity(loop)
        if not result["passed"]:
            raise LoopError("Restored ledger or objects are incomplete")
        loop.audit("snapshot_restored",schema_fingerprint(),{"object_references":result["object_references"]})
    return {"restored":True,"metadata_tables":len(TABLES),"integrity":result}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",default="runtime")
    sub=parser.add_subparsers(dest="command",required=True)
    for name in ("export","restore"):
        p=sub.add_parser(name)
        p.add_argument("snapshot")
    args=parser.parse_args()
    loop=Loop(args.root)
    try:
        result=export_snapshot(loop,args.snapshot) if args.command=="export" else restore_snapshot(loop,args.snapshot)
        print(json.dumps(result,indent=2,ensure_ascii=False))
    finally:
        loop.close()


if __name__=="__main__":
    main()
