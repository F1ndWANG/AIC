"""Portable, non-executable model artifacts and streaming trainer exports."""
import hashlib
import os
import tempfile
from pathlib import Path

from .core import LoopError, encode, features, now


def export_dataset(loop, release_id, split, destination):
    if split not in ("train", "validation"):
        raise LoopError("Trainer exports permit train and validation only")
    path = Path(destination).resolve()
    if path.exists():
        raise LoopError("Export path already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256()
    count = 0
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with temporary.open("wb") as stream:
            for member in loop.iter_dataset(release_id, split):
                row = (encode(member) + "\n").encode()
                stream.write(row)
                sha.update(row)
                count += 1
            stream.flush()
            os.fsync(stream.fileno())
        if not count:
            raise LoopError("Export split is empty")
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    report = {"release_id": release_id, "manifest_hash": loop.row("releases", release_id)["manifest_hash"],
              "feature_schema": loop.release_feature_schema(release_id), "split": split,
              "count": count, "sha256": sha.hexdigest()}
    quality=loop.manifest_root(release_id).get("quality")
    if quality:
        report["feature_contract_sha256"]=quality["contract_sha256"]
    with loop.transaction():
        loop.audit("dataset_exported", release_id, report)
    return report


def register_linear(loop, run_id, release_id, artifact):
    """Register a three-class linear classifier exported by a trusted external trainer."""
    if not isinstance(run_id, str) or not run_id.strip() or not isinstance(artifact, dict):
        raise LoopError("Invalid external model registration")
    if artifact.get("algorithm") != "linear_softmax_v1":
        raise LoopError("Unsupported portable model algorithm")
    loop.check_release_access(release_id)
    manifest_hash = loop.row("releases", release_id)["manifest_hash"]
    schema = loop.release_feature_schema(release_id)
    if artifact.get("manifest_hash") != manifest_hash or artifact.get("feature_schema") != schema:
        raise LoopError("External artifact must name the exact dataset and feature contract")
    provenance = artifact.get("provenance")
    if not isinstance(provenance, dict) or not all(isinstance(provenance.get(key), str) and provenance[key].strip()
                                                  for key in ("code_ref", "environment")) or not isinstance(provenance.get("configuration"), dict):
        raise LoopError("External artifact must record code_ref, environment and training configuration")
    matrix = artifact.get("weights")
    if not isinstance(matrix, list) or len(matrix) != 3:
        raise LoopError("Three classifier weight rows required")
    weights = [features(row) for row in matrix]
    bias = features(artifact.get("bias"))
    dimension = len(weights[0])
    if len(bias) != 3 or any(len(row) != dimension for row in weights):
        raise LoopError("Invalid classifier shapes")
    first = next(loop.iter_members(release_id, "train"), None)
    if not first or first["dimension"] != dimension:
        raise LoopError("Model dimension does not match training release")
    normalized = {"algorithm": "linear_softmax_v1", "weights": weights, "bias": bias,
                  "dimension": dimension, "feature_schema": schema, "release_id": release_id,
                  "manifest_hash": manifest_hash, "provenance": provenance}
    metrics = loop.metrics(normalized, loop.iter_dataset(release_id, "validation"))
    if any(value is None for value in metrics["recall"]):
        raise LoopError("Validation set must contain all classes")
    artifact_hash, report_hash = loop.put(normalized), loop.put(metrics)
    with loop.transaction():
        loop.check_release_access(release_id)
        old = loop.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if old:
            if old["release_id"] != release_id or old["artifact_hash"] != artifact_hash:
                raise LoopError("External run ID conflict")
            return run_id
        loop.db.execute("INSERT INTO runs VALUES(?,?,?,?,?)", (run_id, release_id, artifact_hash, report_hash, now()))
        loop.audit("external_model_registered", run_id, {"release_id": release_id, "artifact_hash": artifact_hash})
    return run_id
