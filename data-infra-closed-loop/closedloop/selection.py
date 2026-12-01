"""Bounded, auditable, point-in-time candidate mining."""
import hashlib
import heapq
import json

from .core import LoopError, encode, feature_schema, identifier, now, timestamp

PRIORITY = {
    "verified_high_score_error": 0,
    "verified_error": 1,
    "feedback_disagreement_requires_review": 2,
    "uncertain_score": 3,
    "new_source_coverage": 4,
    "random_coverage": 5,
}


def retain(heap, rank, member, capacity):
    item = (-rank, member["sample_id"], member)
    if len(heap) < capacity:
        heapq.heappush(heap, item)
    elif item > heap[0]:
        heapq.heapreplace(heap, item)


def mine(loop, budget=30, cutoff=None, seed=42, batch_id=None,
         schema_filter=None, reference_release=None, max_scan=100000):
    if type(budget) is not int or not 1 <= budget <= 10000:
        raise LoopError("Mining budget must be 1–10000")
    if type(seed) is not int or type(max_scan) is not int or not budget <= max_scan <= 1000000:
        raise LoopError("Invalid scan limit or seed")
    cutoff = timestamp(cutoff) if cutoff else now()
    if cutoff > now():
        raise LoopError("Mining cutoff cannot be in the future")
    config = dict(strategy="bounded_review_priority_random_v3", seed=seed, cutoff=cutoff,
                  budget=budget, schema_filter=schema_filter, reference_release=reference_release,
                  max_scan=max_scan)
    bid = batch_id or identifier("batch")

    def existing():
        row = loop.db.execute("SELECT payload FROM batches WHERE id=?", (bid,)).fetchone()
        if row:
            payload = json.loads(row["payload"])
            if any(payload.get(k) != v for k, v in config.items()):
                raise LoopError("Mining batch ID conflict")
            return dict(payload, batch_id=bid)
        return None

    old = existing()
    if old:
        return old
    sources = set()
    if reference_release:
        sources = {m["source"] for m in loop.iter_members(reference_release, "train")}
    random_pool, priority_pool = [], []
    capacity = max(100, budget*4)
    scanned = eligible = 0
    after = ""
    # Bounded keyset pages and bounded heaps; one query supplies each row's evidence.
    while scanned < max_scan:
        rows = loop.db.execute(
            "SELECT s.*,e.payload AS event_payload,sp.usage,sp.expires_at,sp.feature_schema,"
            "p.id AS pred_id,p.label AS pred_label,p.probabilities,f.id AS fb_id,f.label AS fb_label,"
            "a.id AS verified_id,a.label AS verified_label "
            "FROM samples s JOIN events e ON s.event_id=e.id "
            "LEFT JOIN sample_policies sp ON sp.sample_id=s.id "
            "LEFT JOIN predictions p ON p.id=(SELECT id FROM predictions WHERE sample_id=s.id "
            "AND created<=? ORDER BY created DESC,id DESC LIMIT 1) "
            "LEFT JOIN feedback f ON f.id=(SELECT id FROM feedback WHERE prediction_id=p.id "
            "AND available_at<=? AND created<=? ORDER BY available_at DESC,id DESC LIMIT 1) "
            "LEFT JOIN annotations a ON a.id=(SELECT id FROM annotations WHERE sample_id=s.id "
            "AND created<=? ORDER BY revision DESC LIMIT 1) "
            "WHERE s.status='READY' AND e.created<=? AND s.event_time<=? AND s.id>? "
            "AND NOT EXISTS (SELECT 1 FROM split_groups WHERE (kind='group' AND value=s.group_id) "
            "OR (kind='hash' AND value=s.object_hash)) ORDER BY s.id LIMIT ?",
            (cutoff, cutoff, cutoff, cutoff, cutoff, cutoff, after, min(1000, max_scan-scanned)),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            scanned += 1
            after = row["id"]
            event = json.loads(row["event_payload"])
            schema = row["feature_schema"] or feature_schema(event)
            usage = row["usage"] or event.get("usage", "train_eval")
            expiry = row["expires_at"] or event.get("expires_at")
            if usage != "train_eval" or (expiry and timestamp(expiry) <= now()) or (schema_filter and schema != schema_filter):
                continue
            media = event.get("media_sha256")
            if not isinstance(media, str):
                media = None
            if media and loop.db.execute("SELECT 1 FROM split_groups WHERE kind='media' AND value=?", (media,)).fetchone():
                continue
            reason = "random_coverage"
            score = max(json.loads(row["probabilities"])) if row["pred_id"] else None
            if row["pred_id"] and row["verified_id"] and row["verified_label"] != row["pred_label"]:
                reason = "verified_high_score_error" if score >= .8 else "verified_error"
            elif row["pred_id"] and row["fb_id"] and row["fb_label"] != row["pred_label"]:
                reason = "feedback_disagreement_requires_review"
            elif score is not None and score < .65:
                reason = "uncertain_score"
            elif sources and row["source"] not in sources:
                reason = "new_source_coverage"
            member = {"sample_id": row["id"], "group_id": row["group_id"],
                      "object_hash": row["object_hash"], "media_sha256": media,
                      "reason": reason, "prediction_id": row["pred_id"], "feedback_id": row["fb_id"],
                      "verified_label_revision_id": row["verified_id"], "source": row["source"]}
            rank = int.from_bytes(hashlib.sha256((str(seed)+"\0"+row["id"]).encode()).digest(), "big")
            retain(random_pool, rank, member, capacity)
            retain(priority_pool, (PRIORITY[reason] << 256) + rank, member, capacity)
            eligible += 1
    chosen, seen = [], set()
    for heap, limit, name in ((random_pool, max(1,budget//4), "random"),
                              (priority_pool, budget, "priority")):
        for _, _, member in sorted(heap, reverse=True):
            if len(chosen) >= limit:
                break
            keys = {("group", member["group_id"]), ("hash", member["object_hash"])}
            if member["media_sha256"]:
                keys.add(("media", member["media_sha256"]))
            if keys & seen:
                continue
            seen.update(keys)
            chosen.append(dict(member, selection_pool=name))
    payload = dict(config, members=chosen, scanned=scanned, eligible=eligible,
                   scan_limit_reached=scanned >= max_scan,
                   reservoir_capacity_per_pool=capacity, eligible_pool_truncated=eligible > capacity)
    with loop.transaction():
        old = existing()
        if old:
            return old
        loop.db.execute("INSERT INTO batches VALUES(?,?,?)", (bid, encode(payload), now()))
        loop.audit("mined", bid, {"count": len(chosen), "scanned": scanned, "eligible": eligible})
    return dict(payload, batch_id=bid)
