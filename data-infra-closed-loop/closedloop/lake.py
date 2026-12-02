"""Publish fixed train/validation releases to partitioned Iceberg Parquet tables."""
import argparse
import json
import re
import sqlite3
import tempfile
from pathlib import Path

from .core import Loop, LoopError, digest, encode, now

FORMAT = "closedloop_iceberg_release_v1"
SPLITS = ("train", "validation")
NAMESPACE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def local_catalog(directory):
    from pyiceberg.catalog import load_catalog
    path = Path(directory).resolve()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    warehouse = path / "warehouse"
    warehouse.mkdir(exist_ok=True)
    return load_catalog("local", type="sql", uri="sqlite:///" + str(path / "catalog.sqlite"),
                        warehouse=warehouse.as_uri())


def publication_binding(loop, release_id, catalog_id, namespace):
    if not isinstance(namespace, str) or not NAMESPACE.fullmatch(namespace):
        raise LoopError("Use a lowercase Iceberg namespace")
    if not isinstance(catalog_id, str) or not catalog_id.strip() or len(catalog_id) > 128:
        raise LoopError("Stable catalog identifier required")
    release = loop.row("releases", release_id)
    manifest = loop.manifest_root(release_id)
    source_hash = release["manifest_hash"]
    name_key = digest(encode([release_id, source_hash]).encode())[:32]
    table_name = f"{namespace}.release_{name_key}"
    key = digest(encode([catalog_id, table_name]).encode())
    return {
        "id": key, "release_id": release_id, "catalog_id": catalog_id, "table_name": table_name,
        "release_manifest_sha256": source_hash, "feature_schema": loop.release_feature_schema(release_id),
        "contract_sha256": (manifest.get("quality") or {}).get("contract_sha256"),
    }


def properties(binding):
    return {"format-version": "2", "write.parquet.compression-codec": "zstd",
            "closedloop.format": FORMAT, "closedloop.release-id": binding["release_id"],
            "closedloop.manifest-sha256": binding["release_manifest_sha256"],
            "closedloop.feature-schema": binding["feature_schema"],
            "closedloop.contract-sha256": binding["contract_sha256"] or "",
            "closedloop.catalog-id": binding["catalog_id"]}


def arrow_schema():
    import pyarrow as pa
    return pa.schema([
        pa.field("sample_id", pa.string(), nullable=False),
        pa.field("split", pa.string(), nullable=False),
        pa.field("label", pa.int32(), nullable=False),
        pa.field("features", pa.list_(pa.float64()), nullable=False),
        pa.field("object_sha256", pa.string(), nullable=False),
        pa.field("annotation_revision_id", pa.string(), nullable=False),
        pa.field("quality_report_sha256", pa.string()),
        pa.field("source", pa.string(), nullable=False),
        pa.field("group_id", pa.string(), nullable=False),
    ])


def rows(loop, release_id, split):
    if split not in SPLITS:
        raise LoopError("Lakehouse publication permits train and validation only")
    for member in loop.iter_dataset(release_id, split):
        yield {
            "sample_id": member["sample_id"], "split": split, "label": member["label"],
            "features": member["features"], "object_sha256": member["object_hash"],
            "annotation_revision_id": member["annotation_revision_id"],
            "quality_report_sha256": member.get("quality_report_sha256"),
            "source": member["source"], "group_id": member["group_id"],
        }


def append_split(loop, transaction, release_id, split, schema, batch_rows):
    import pyarrow as pa
    batch, count, values = [], 0, 0

    def write():
        transaction.append(pa.Table.from_pylist(batch, schema=schema),
                           snapshot_properties={"closedloop.split": split})

    for row in rows(loop, release_id, split):
        width = len(row["features"])
        if batch and (len(batch) >= batch_rows or values + width > 2_000_000):
            write()
            batch, values = [], 0
        batch.append(row)
        values += width
        count += 1
    if batch:
        write()
    return count


def load_table(catalog, name):
    from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError
    try:
        return catalog.load_table(name)
    except (NoSuchTableError, NoSuchNamespaceError):
        return None


def report_for(table, binding):
    expected = properties(binding)
    if any(table.properties.get(key) != value for key, value in expected.items() if key.startswith("closedloop.")):
        raise LoopError("Iceberg table has a different data release binding")
    snapshot = table.current_snapshot()
    if snapshot is None or not table.spec().fields or table.spec().fields[0].name != "split":
        raise LoopError("Iceberg release has no partitioned snapshot")
    counts = {split: int(table.properties[f"closedloop.rows.{split}"]) for split in SPLITS}
    if any(count < 0 for count in counts.values()) or not sum(counts.values()):
        raise LoopError("Iceberg release has invalid row counts")
    return {**binding, "format": FORMAT, "table_uuid": str(table.metadata.table_uuid),
            "snapshot_id": snapshot.snapshot_id, "row_counts": counts}


def saved_report(loop, publication_id):
    row = loop.db.execute("SELECT * FROM lake_publications WHERE id=?", (publication_id,)).fetchone()
    return loop.get(row["report_hash"]) if row else None


def register_report(loop, report):
    encoded = loop.put(report)
    loop.db.execute("INSERT INTO lake_publications VALUES(?,?,?,?,?,?,?,?)",
                    (report["id"], report["release_id"], report["catalog_id"], report["table_name"],
                     report["table_uuid"], report["snapshot_id"], encoded, now()))
    loop.audit("iceberg_release_registered", report["id"], {"report_hash": encoded})
    return report


def verify_rows(loop, table, report):
    """Compare by sample ID with a disk-backed index, independent of scan order."""
    release_id = report["release_id"]
    with tempfile.TemporaryDirectory(dir=loop.root) as folder:
        spool = sqlite3.connect(str(Path(folder) / "verify.sqlite"))
        try:
            spool.execute("CREATE TABLE expected(sample_id TEXT PRIMARY KEY, sha TEXT NOT NULL)")
            for split in SPLITS:
                spool.executemany("INSERT INTO expected VALUES(?,?)", (
                    (row["sample_id"], digest(encode(row).encode())) for row in rows(loop, release_id, split)
                ))
            actual = dict.fromkeys(SPLITS, 0)
            scan = table.scan(snapshot_id=report["snapshot_id"]).to_arrow_batch_reader()
            for batch in scan:
                for row in batch.to_pylist():
                    if row["split"] not in SPLITS:
                        raise LoopError("Iceberg scan contains a reserved split")
                    pointer = spool.execute("DELETE FROM expected WHERE sample_id=? AND sha=?",
                                            (row["sample_id"], digest(encode(row).encode())))
                    if pointer.rowcount != 1:
                        raise LoopError("Iceberg member duplicates or differs from frozen release")
                    actual[row["split"]] += 1
            if spool.execute("SELECT 1 FROM expected LIMIT 1").fetchone() or actual != report["row_counts"]:
                raise LoopError("Iceberg snapshot omitted frozen members")
            return actual
        finally:
            spool.close()


def publish(loop, release_id, catalog, catalog_id, namespace="closedloop", batch_rows=4096):
    if type(batch_rows) is not int or not 1 <= batch_rows <= 16384:
        raise LoopError("Iceberg write batch must contain 1–16384 rows")
    loop.check_release_access(release_id)
    binding = publication_binding(loop, release_id, catalog_id, namespace)
    table = load_table(catalog, binding["table_name"])
    saved = saved_report(loop, binding["id"])
    if saved and table is None:
        raise LoopError("Recorded Iceberg table is missing from this catalog")
    if saved and report_for(table, binding) != saved:
        raise LoopError("Committed Iceberg snapshot changed")
    if saved:
        return saved
    if table is not None:
        # The catalog can have committed before the metadata receipt was written.
        verified = report_for(table, binding)
        verify_rows(loop, table, verified)
        with loop.transaction():
            loop.check_release_access(release_id)
            current = report_for(catalog.load_table(binding["table_name"]), binding)
            if current != verified:
                raise LoopError("Iceberg snapshot changed during reconciliation")
            return saved_report(loop, binding["id"]) or register_report(loop, current)
    from pyiceberg.exceptions import NamespaceAlreadyExistsError
    try:
        catalog.create_namespace(namespace)
    except NamespaceAlreadyExistsError:
        pass
    schema = arrow_schema()
    transaction = catalog.create_table_transaction(binding["table_name"], schema=schema,
                                                   properties=properties(binding))
    with transaction.update_spec() as spec:
        spec.add_identity("split")
    counts = {split: append_split(loop, transaction, release_id, split, schema, batch_rows) for split in SPLITS}
    if not sum(counts.values()):
        raise LoopError("Release has no eligible training or validation data")
    transaction.set_properties({f"closedloop.rows.{split}": str(count) for split, count in counts.items()})
    with loop.transaction():
        loop.check_release_access(release_id)
        existing = load_table(catalog, binding["table_name"])
        if existing is not None:
            # Concurrent publishers under the shared metadata database converge here.
            report = report_for(existing, binding)
            previous = saved_report(loop, binding["id"])
            if previous != report:
                raise LoopError("Concurrent catalog commit lacks a matching receipt; retry to reconcile")
            return previous
        transaction.commit_transaction()
        report = report_for(catalog.load_table(binding["table_name"]), binding)
        return register_report(loop, report)


def verify(loop, release_id, catalog, catalog_id, namespace="closedloop"):
    loop.check_release_access(release_id)
    binding = publication_binding(loop, release_id, catalog_id, namespace)
    saved = saved_report(loop, binding["id"])
    if not saved:
        raise LoopError("Iceberg release has no committed publication receipt")
    table = catalog.load_table(saved["table_name"])
    if report_for(table, binding) != saved:
        raise LoopError("Iceberg snapshot differs from the recorded publication")
    counts = verify_rows(loop, table, saved)
    files = sum(1 for _ in table.scan(snapshot_id=saved["snapshot_id"]).plan_files())
    return {**saved, "verified": True, "parquet_files": files, "verified_row_counts": counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="runtime")
    parser.add_argument("--catalog", help="Configured PyIceberg catalog name")
    parser.add_argument("--catalog-dir", help="Local development catalog directory")
    parser.add_argument("--namespace", default="closedloop")
    sub = parser.add_subparsers(dest="command", required=True)
    pub = sub.add_parser("publish")
    pub.add_argument("release_id")
    pub.add_argument("--batch-rows", type=int, default=4096)
    check = sub.add_parser("verify")
    check.add_argument("release_id")
    args = parser.parse_args()
    if args.catalog and args.catalog_dir:
        parser.error("Choose a configured catalog or local directory")
    loop = Loop(args.root)
    try:
        if args.catalog:
            from pyiceberg.catalog import load_catalog
            catalog, catalog_id = load_catalog(args.catalog), args.catalog
        else:
            path = Path(args.catalog_dir or loop.root / "lake").resolve()
            catalog, catalog_id = local_catalog(path), "local_" + digest(str(path).encode())[:20]
        if args.command == "publish":
            result = publish(loop, args.release_id, catalog, catalog_id, args.namespace, args.batch_rows)
        else:
            result = verify(loop, args.release_id, catalog, catalog_id, args.namespace)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        loop.close()


if __name__ == "__main__":
    main()
