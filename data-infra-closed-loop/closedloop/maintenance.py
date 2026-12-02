"""Read-only integrity/reconciliation and verified local snapshot recovery."""
import argparse
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path

from .core import Loop, LoopError, digest, now

HASH = re.compile(r"^[0-9a-f]{64}$")
BACKUP_FILE = re.compile(r"^(metadata\.sqlite|(objects|media)/[0-9a-f]{64})$")


def referenced(db, read):
    objects, media, issues = set(), set(), []
    for table, columns in (
        ("samples", ("object_hash",)), ("releases", ("manifest_hash",)),
        ("runs", ("artifact_hash", "report_hash")), ("evaluations", ("report_hash",)),
        ("holdout_reports", ("report_hash",)), ("experiments", ("report_hash",)),
        ("stream_records", ("raw_hash",)),
        ("lake_publications", ("report_hash",)),
    ):
        for row in db.execute("SELECT " + ",".join(columns) + " FROM " + table):
            objects.update(row[col] for col in columns if row[col])
    for row in db.execute("SELECT manifest_hash FROM releases"):
        try:
            manifest = read(row["manifest_hash"])
            if manifest.get("schema_version") == 3:
                objects.update(shard["object_hash"] for shard in manifest["shards"])
        except (ValueError, KeyError, OSError) as exc:
            issues.append({"key": row["manifest_hash"], "reason": type(exc).__name__})
    for row in db.execute("SELECT payload FROM audit"):
        payload = json.loads(row["payload"])
        report_hash = payload.get("report_hash")
        if isinstance(report_hash, str) and HASH.fullmatch(report_hash):
            objects.add(report_hash)
    for row in db.execute("SELECT payload FROM events"):
        key = json.loads(row["payload"]).get("media_sha256")
        if isinstance(key, str) and HASH.fullmatch(key):
            media.add(key)
    return objects, media, issues


def hash_file(path):
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024*1024), b""):
            sha.update(block)
            size += len(block)
    return sha.hexdigest(), size


def verify_media(loop, key):
    if loop.remote_objects:
        try:
            response = loop.remote_objects.client.get_object(
                Bucket=loop.remote_objects.bucket, Key=loop.remote_objects.prefix+"media/"+key)
        except loop.remote_objects.error as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey","404","NotFound"):
                raise LoopError("Referenced media is missing") from exc
            raise
        sha = hashlib.sha256()
        stream = response["Body"]
        try:
            for block in iter(lambda: stream.read(1024*1024), b""):
                sha.update(block)
        finally:
            stream.close()
        actual = sha.hexdigest()
    else:
        actual, _ = hash_file(loop.root/"media"/key)
    if actual != key:
        raise LoopError("Media digest mismatch")


def integrity(loop):
    from . import contracts, stream
    objects, media, issues = referenced(loop.db, loop.get)
    for key in sorted(objects):
        try:
            loop.get(key)
        except Exception as exc:
            issues.append({"key": key, "reason": type(exc).__name__})
    for key in sorted(media):
        try:
            verify_media(loop, key)
        except Exception as exc:
            issues.append({"media": key, "reason": type(exc).__name__})
    differences = {}
    for name, query in {
        "events_without_sample": "SELECT COUNT(*) AS n FROM events e LEFT JOIN samples s ON s.event_id=e.id WHERE s.id IS NULL",
        "samples_without_job": "SELECT COUNT(*) AS n FROM samples s LEFT JOIN jobs j ON j.sample_id=s.id WHERE j.id IS NULL",
        "inconsistent_quality_state": "SELECT COUNT(*) AS n FROM samples s JOIN jobs j ON j.sample_id=s.id WHERE "
                                      "(s.status='READY' AND j.state!='SUCCEEDED') OR "
                                      "(s.status='QUARANTINED' AND j.state!='QUARANTINED') OR "
                                      "(s.status='PENDING' AND j.state NOT IN ('PENDING','RUNNING'))",
        "missing_contract_evidence": "SELECT COUNT(*) AS n FROM samples s JOIN jobs j ON j.sample_id=s.id "
                                     "JOIN sample_policies p ON p.sample_id=s.id JOIN feature_contracts c ON c.name=p.feature_schema "
                                     "LEFT JOIN quality_checks q ON q.sample_id=s.id AND q.attempt=j.attempts "
                                     "WHERE j.state IN ('SUCCEEDED','QUARANTINED') AND (q.sample_id IS NULL OR "
                                     "q.contract_sha256 IS NULL OR q.contract_sha256!=c.sha256 OR q.outcome!=s.status)",
    }.items():
        differences[name] = loop.db.execute(query).fetchone()["n"]
    for row in loop.db.execute("SELECT id,digest,payload FROM events"):
        if digest(row["payload"].encode())!=row["digest"]:
            issues.append({"event":row["id"],"reason":"event_digest_mismatch"})
    for row in loop.db.execute("SELECT name FROM feature_contracts"):
        try:
            contracts.get(loop,row["name"])
        except Exception as exc:
            issues.append({"contract":row["name"],"reason":type(exc).__name__})
    for row in loop.db.execute("SELECT * FROM quality_checks"):
        try:
            contracts.read_report(row)
        except Exception as exc:
            issues.append({"sample":row["sample_id"],"quality_attempt":row["attempt"],"reason":type(exc).__name__})
    for release in loop.db.execute("SELECT id FROM releases").fetchall():
        try:
            count = 0
            warning_samples = 0
            manifest=loop.manifest_root(release["id"])
            contract=contracts.release_contract(loop,manifest)
            for member in loop._members(manifest):
                count += 1
                fixed = loop.db.execute("SELECT * FROM annotations WHERE id=?", (member["annotation_revision_id"],)).fetchone()
                sample = loop.row("samples", member["sample_id"])
                if not fixed or fixed["sample_id"] != sample["id"] or fixed["label"] != member["label"] or sample["object_hash"] != member["object_hash"]:
                    issues.append({"release": release["id"], "sample": sample["id"], "reason": "member_mismatch"})
                if contract:
                    evidence=contracts.member_evidence(loop,member,contract)
                    warning_samples+=int(bool(evidence["warnings"]))
            if contract and manifest["quality"]!=dict(contract_sha256=contract["sha256"],checked_samples=count,warning_samples=warning_samples):
                raise LoopError("Release quality summary differs")
            indexed = loop.db.execute("SELECT COUNT(*) AS n FROM release_members WHERE release_id=?", (release["id"],)).fetchone()["n"]
            if indexed and indexed != count:
                issues.append({"release": release["id"], "reason": "membership_index_count_mismatch"})
        except Exception as exc:
            issues.append({"release": release["id"], "reason": type(exc).__name__})
    issues.extend(stream.check_ledger(loop))
    for publication in loop.db.execute("SELECT p.*,r.manifest_hash FROM lake_publications p JOIN releases r ON r.id=p.release_id"):
        try:
            report=loop.get(publication["report_hash"])
            if (any(publication[key]!=report[key] for key in ("release_id","catalog_id","table_name","table_uuid","snapshot_id")) or
                    report["release_manifest_sha256"]!=publication["manifest_hash"]):
                raise LoopError("Lakehouse publication binding differs")
        except Exception as exc:
            issues.append({"publication":publication["id"],"reason":type(exc).__name__})
    return {"checked_at": now(), "object_references": len(objects), "media_references": len(media),
            "differences": differences, "issues": issues,
            "passed": not issues and not any(differences.values())}


def retention_plan(loop):
    rows = []
    for sample in loop.db.execute("SELECT id FROM samples"):
        policy = loop.policy(sample["id"])
        if policy["usage"] != "revoked" and not (policy["expires_at"] and policy["expires_at"] <= now()):
            continue
        indexed = [dict(r) for r in loop.db.execute(
            "SELECT release_id,split FROM release_members WHERE sample_id=?", (sample["id"],))]
        # Old releases predate the membership index; include their references too.
        for old in loop.db.execute("SELECT r.id FROM releases r WHERE NOT EXISTS "
                                   "(SELECT 1 FROM release_members m WHERE m.release_id=r.id)").fetchall():
            indexed.extend({"release_id": old["id"], "split": m["split"]}
                           for m in loop.iter_members(old["id"]) if m["sample_id"] == sample["id"])
        rows.append({"sample_id": sample["id"], "usage": policy["usage"], "expires_at": policy["expires_at"],
                     "retained_release_memberships": indexed})
    return {"checked_at": now(), "restricted_samples": rows,
            "action": "operator_review_required_before_physical_erasure"}


def copy_file(source, target, expected=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256()
    size = 0
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        for block in iter(lambda: incoming.read(1024*1024), b""):
            outgoing.write(block)
            sha.update(block)
            size += len(block)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    key = sha.hexdigest()
    if expected and key != expected:
        raise LoopError("Backup object digest mismatch: " + str(source.name))
    return {"sha256": key, "size": size}


def require_local(loop=None):
    if os.getenv("CLOSEDLOOP_POSTGRES_DSN") or os.getenv("CLOSEDLOOP_POSTGRES_HOST") or os.getenv("CLOSEDLOOP_S3_BUCKET"):
        raise LoopError("Local snapshot supports SQLite and local immutable objects only")
    if loop and (not isinstance(loop.db, sqlite3.Connection) or loop.remote_objects):
        raise LoopError("Local snapshot requires local storage")


def clear_restored_ownership(loop):
    """Discard execution ownership inherited from the source environment."""
    loop.db.execute("UPDATE jobs SET lease_until=0 WHERE state='RUNNING'")
    loop.db.execute("UPDATE workflows SET lease_until=0 WHERE state='RUNNING'")
    loop.db.execute("UPDATE stream_partitions SET owner_token=NULL")


def backup(loop, destination):
    require_local(loop)
    target = Path(destination).resolve()
    if target.exists():
        raise LoopError("Backup destination already exists")
    target.mkdir(parents=True, mode=0o700)
    marker = target/".incomplete"
    marker.write_text("Snapshot not completed")
    snapshot = sqlite3.connect(str(target/"metadata.sqlite"))
    snapshot.row_factory = sqlite3.Row
    try:
        loop.db.backup(snapshot)
        objects, media, issues = referenced(snapshot, loop.get)
        if issues:
            raise LoopError("Cannot back up inconsistent manifests")
    finally:
        snapshot.close()
    metadata_hash, size = hash_file(target/"metadata.sqlite")
    entries = [{"path":"metadata.sqlite", "sha256":metadata_hash, "size":size}]
    for directory, keys in (("objects", objects), ("media", media)):
        for key in sorted(keys):
            if not HASH.fullmatch(key):
                raise LoopError("Invalid object key")
            relative = directory+"/"+key
            entries.append(dict(copy_file(loop.root/relative, target/relative, key), path=relative))
    manifest = {"format":"closedloop_local_snapshot_v1", "created":now(), "files":entries}
    (target/"backup-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    marker.unlink()
    return {"backup":str(target), "files":len(entries), "bytes":sum(e["size"] for e in entries)}


def restore(source, destination):
    require_local()
    backup_root = Path(source).resolve()
    target = Path(destination).resolve()
    if (backup_root/".incomplete").exists() or target.exists():
        raise LoopError("Incomplete source or existing destination")
    manifest = json.loads((backup_root/"backup-manifest.json").read_text(encoding="utf-8"))
    if manifest["format"] != "closedloop_local_snapshot_v1":
        raise LoopError("Unsupported snapshot")
    seen = set()
    for entry in manifest["files"]:
        relative = entry["path"]
        key = entry["sha256"]
        if (not BACKUP_FILE.fullmatch(relative) or relative in seen or not HASH.fullmatch(key)
                or relative != "metadata.sqlite" and relative.split("/")[1] != key):
            raise LoopError("Invalid backup manifest entry")
        path = (backup_root/relative).resolve()
        if backup_root not in path.parents or hash_file(path) != (key, entry["size"]):
            raise LoopError("Backup checksum mismatch: " + relative)
        seen.add(relative)
    if "metadata.sqlite" not in seen:
        raise LoopError("Missing metadata backup")
    target.mkdir(parents=True, mode=0o700)
    marker = target/".incomplete"
    marker.write_text("Restore not completed")
    for entry in manifest["files"]:
        relative = entry["path"]
        copy_file(backup_root/relative, target/relative, entry["sha256"])
    loop = Loop(target)
    try:
        with loop.transaction():
            clear_restored_ownership(loop)
            sqlite_result = loop.db.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_keys = loop.db.execute("PRAGMA foreign_key_check").fetchall()
            report = integrity(loop)
            if sqlite_result != "ok" or foreign_keys or not report["passed"]:
                raise LoopError("Restored database or object references are incomplete")
    finally:
        loop.close()
    marker.unlink()
    return {"restored":str(target), "integrity":report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="runtime")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("integrity")
    sub.add_parser("retention-plan")
    p = sub.add_parser("backup")
    p.add_argument("destination")
    p = sub.add_parser("restore")
    p.add_argument("source")
    p.add_argument("destination")
    args = parser.parse_args()
    if args.command == "restore":
        result = restore(args.source, args.destination)
    else:
        loop = Loop(args.root)
        try:
            if args.command == "integrity":
                result = integrity(loop)
            elif args.command == "retention-plan":
                result = retention_plan(loop)
            else:
                result = backup(loop, args.destination)
        finally:
            loop.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if args.command=="integrity" and not result["passed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
