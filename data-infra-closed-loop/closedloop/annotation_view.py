"""Read only the evidence of an assigned annotation round."""
import hashlib
import json

from .core import LoopError, features
from . import contracts

PREVIEW_LIMIT = 32 * 1024 * 1024


def assigned_sample(loop, body, actor, role):
    sid, revision = body["sample_id"], body["revision"]
    if type(revision) is not int or revision < 1:
        raise LoopError("Invalid annotation revision")
    loop.check_assignment(sid, revision, actor, role, True)
    loop.check_policy(sid, "analysis")
    sample = loop.row("samples", sid)
    if sample["status"] != "READY":
        raise LoopError("Sample not ready")
    return sample


def detail(loop, body, actor, role):
    sample = assigned_sample(loop, body, actor, role)
    event = json.loads(loop.row("events", sample["event_id"])["payload"])
    result = {
        "sample_id": sample["id"], "revision": body["revision"],
        "source": sample["source"], "group_id": sample["group_id"], "event_time": sample["event_time"],
        "feature_schema": loop.policy(sample["id"])["feature_schema"],
        "features": features(loop.get(sample["object_hash"])["features"]),
        "has_media": bool(event.get("media_sha256")),
        "label_options": [0, 1, 2, None],
        "guideline": "The project-specific label definition must be supplied by the project operator. null means cannot determine.",
    }
    contract=contracts.get(loop,result["feature_schema"],False)
    if contract:
        result["feature_definitions"]=[dict(name=f["name"],unit=f["unit"]) for f in contract["definition"]["features"]]
        result["quality_warnings"]=contracts.evidence(loop,sample["id"],contract)["warnings"]
    exclusion = loop.db.execute("SELECT reason FROM annotation_exclusions WHERE sample_id=? AND revision=?",
                                (sample["id"], body["revision"])).fetchone()
    final = loop.db.execute("SELECT label FROM annotations WHERE sample_id=? AND revision=?",
                            (sample["id"], body["revision"])).fetchone()
    result["state"] = "UNRESOLVED" if exclusion else "VERIFIED" if final else "OPEN"
    if role == "reviewer":
        result["votes"] = [dict(v) for v in loop.db.execute(
            "SELECT v.voter,v.label,v.created,m.reason,m.confidence FROM votes v LEFT JOIN vote_metadata m "
            "ON m.sample_id=v.sample_id AND m.revision=v.revision AND m.voter=v.voter "
            "WHERE v.sample_id=? AND v.revision=? ORDER BY v.voter",
            (sample["id"], body["revision"]))]
        result["required_votes"] = loop.db.execute(
            "SELECT COUNT(*) AS n FROM annotation_assignments WHERE sample_id=? AND revision=? AND role='annotator'",
            (sample["id"], body["revision"])).fetchone()["n"]
    return result


def media(loop, body, actor, role):
    sample = assigned_sample(loop, body, actor, role)
    event = json.loads(loop.row("events", sample["event_id"])["payload"])
    key = event.get("media_sha256")
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise LoopError("Sample has no valid video asset")
    if loop.remote_objects:
        data = loop.remote_objects.read_media(key, PREVIEW_LIMIT)
    else:
        path = loop.root / "media" / key
        if not path.is_file():
            raise LoopError("Video asset missing")
        with path.open("rb") as stream:
            data = stream.read(PREVIEW_LIMIT + 1)
    if len(data) > PREVIEW_LIMIT:
        raise LoopError("Video exceeds the 32 MiB annotation preview limit")
    if hashlib.sha256(data).hexdigest() != key:
        raise LoopError("Video digest does not match")
    # Only known video container types. Never return executable HTML as inline content.
    if data[4:8] == b"ftyp":
        mime = "video/mp4"
    elif data[:4] == bytes.fromhex("1a45dfa3"):
        mime = "video/webm"
    else:
        mime = "application/octet-stream"
    return data, mime
