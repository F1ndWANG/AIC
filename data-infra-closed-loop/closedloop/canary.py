"""Sticky group-level canaries with separate offline and online release gates."""
import hashlib
import json
import math
from datetime import datetime, timedelta

from .core import LoopError, encode, now


def configuration(candidate_bps=1000, duration_seconds=3600, maturity_seconds=3600,
                  feedback_source="reviewed_business_feedback", min_units=100,
                  min_coverage=.9, max_regression=.02, min_improvement=0.0):
    values = (candidate_bps, duration_seconds, maturity_seconds, min_units)
    if any(type(v) is not int for v in values):
        raise LoopError("Canary counts and durations must be integers")
    if not 1 <= candidate_bps < 10000 or duration_seconds < 1 or maturity_seconds < 0 or min_units < 1:
        raise LoopError("Invalid canary allocation, duration or sample minimum")
    for value in (min_coverage, max_regression, min_improvement):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
            raise LoopError("Canary thresholds must be in [0,1]")
    if min_coverage <= 0 or not isinstance(feedback_source, str) or not feedback_source.strip():
        raise LoopError("Trusted feedback source and positive coverage are required")
    return dict(candidate_bps=candidate_bps, duration_seconds=duration_seconds,
                maturity_seconds=maturity_seconds, feedback_source=feedback_source,
                min_units=min_units, min_coverage=min_coverage, max_regression=max_regression,
                min_improvement=min_improvement)


def start(loop, experiment_id, evaluation_id, guard=None, **options):
    config = configuration(**options)
    with loop.transaction():
        if guard:
            guard()
        previous = loop.db.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,)).fetchone()
        if previous:
            if previous["evaluation_id"] != evaluation_id or json.loads(previous["configuration"]) != config:
                raise LoopError("Experiment ID conflict")
            return dict(previous)
        if loop.db.execute("SELECT 1 FROM experiment_slot WHERE slot='local'").fetchone():
            raise LoopError("Another canary is active")
        active = loop.active()
        evaluation = loop.row("evaluations", evaluation_id)
        if not active or not evaluation["passed"] or evaluation["incumbent_id"] != active["id"]:
            raise LoopError("Canary requires a passed gate against the current active baseline")
        candidate_run = loop.row("runs", evaluation["run_id"])
        baseline_run = loop.row("runs", active["run_id"])
        if candidate_run["id"] == baseline_run["id"]:
            raise LoopError("Candidate and baseline runs must differ")
        for run in (candidate_run, baseline_run):
            loop.check_release_access(run["release_id"])
        candidate = loop.get(candidate_run["artifact_hash"])
        baseline = loop.get(baseline_run["artifact_hash"])
        if (candidate["dimension"], candidate.get("feature_schema") or loop.release_feature_schema(candidate_run["release_id"])) != (
                baseline["dimension"], baseline.get("feature_schema") or loop.release_feature_schema(baseline_run["release_id"])):
            raise LoopError("Model feature contracts differ")
        started = now()
        end = (datetime.fromisoformat(started) + timedelta(seconds=config["duration_seconds"])).isoformat()
        deployment_id = "canary_" + hashlib.sha256(experiment_id.encode()).hexdigest()
        if guard:
            guard()
        loop.db.execute("INSERT INTO deployments VALUES(?,?,?,?,?)",
                        (deployment_id, candidate_run["id"], evaluation_id, active["id"], started))
        loop.db.execute("INSERT INTO experiments VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (experiment_id, evaluation_id, active["id"], deployment_id, encode(config),
                         started, end, "RUNNING", None, started))
        loop.db.execute("INSERT INTO experiment_slot VALUES('local',?)", (experiment_id,))
        loop.audit("canary_started", experiment_id, {"baseline": active["id"], "candidate": deployment_id, "config": config})
    return loop.row("experiments", experiment_id)


def route(loop, baseline, sample):
    slot = loop.db.execute("SELECT experiment_id FROM experiment_slot WHERE slot='local'").fetchone()
    if not slot:
        return baseline, None
    experiment = loop.row("experiments", slot["experiment_id"])
    if experiment["state"] != "RUNNING" or not experiment["start_at"] <= now() < experiment["end_at"]:
        return baseline, None
    if baseline["id"] != experiment["baseline_id"]:
        raise LoopError("Experiment baseline changed")
    event = json.loads(loop.row("events", sample["event_id"])["payload"])
    media = event.get("media_sha256")
    if not isinstance(media, str):
        media = None
    locked = loop.db.execute(
        "SELECT 1 FROM split_groups WHERE (kind='group' AND value=?) OR (kind='hash' AND value=?) "
        "OR (kind='media' AND value=?) LIMIT 1",
        (sample["group_id"], sample["object_hash"], media)).fetchone()
    if locked:
        # Training and evaluation samples are excluded from the business cohort.
        return baseline, None
    config = json.loads(experiment["configuration"])
    unit = sample["group_id"]
    bucket = int.from_bytes(hashlib.sha256((experiment["id"] + "\0" + unit).encode()).digest()[:8], "big") % 10000
    arm = "candidate" if bucket < config["candidate_bps"] else "baseline"
    selected = loop.row("deployments", experiment["candidate_id"]) if arm == "candidate" else baseline
    return selected, {"experiment_id": experiment["id"], "arm": arm, "unit_id": unit}


def wilson(correct, total, z=1.959963984540054):
    if not total:
        return None
    fraction = correct / total
    scale = 1 + z*z/total
    center = (fraction + z*z/(2*total))/scale
    margin = z*math.sqrt(fraction*(1-fraction)/total + z*z/(4*total*total))/scale
    return [max(0, center-margin), min(1, center+margin)]


def summarize(loop, experiment, cutoff):
    config = json.loads(experiment["configuration"])
    # One first request per independent randomized unit, regardless of which requests got feedback.
    rows = loop.db.execute(
        "WITH ranked AS ("
        "SELECT ep.arm,ep.unit_id,ep.prediction_id,ep.latency_ms,p.label,"
        "ROW_NUMBER() OVER(PARTITION BY ep.unit_id ORDER BY p.created,p.id) AS rn "
        "FROM experiment_predictions ep JOIN predictions p ON p.id=ep.prediction_id "
        "WHERE ep.experiment_id=? AND p.created>=? AND p.created<?), "
        "first_requests AS (SELECT * FROM ranked WHERE rn=1) "
        "SELECT r.arm,r.unit_id,r.label,r.latency_ms,COUNT(f.id) AS feedback_count,"
        "MIN(f.label) AS min_label,MAX(f.label) AS max_label FROM first_requests r "
        "LEFT JOIN feedback f ON f.prediction_id=r.prediction_id AND f.source=? AND f.available_at<=? AND f.created<=? "
        "GROUP BY r.arm,r.unit_id,r.label,r.latency_ms ORDER BY r.arm,r.unit_id",
        (experiment["id"], experiment["start_at"], experiment["end_at"], config["feedback_source"], cutoff, cutoff))
    arms = {name: {"units": 0, "labeled": 0, "correct": 0, "conflicting": 0,
                   "latencies": [], "confusion_matrix": [[0]*3 for _ in range(3)]}
            for name in ("baseline", "candidate")}
    for row in rows:
        arm = arms[row["arm"]]
        arm["units"] += 1
        arm["latencies"].append(row["latency_ms"])
        if row["feedback_count"] and row["min_label"] == row["max_label"]:
            arm["labeled"] += 1
            arm["correct"] += int(row["min_label"] == row["label"])
            arm["confusion_matrix"][row["min_label"]][row["label"]] += 1
        elif row["feedback_count"]:
            arm["conflicting"] += 1
    for arm in arms.values():
        n, labeled, correct = arm["units"], arm["labeled"], arm["correct"]
        arm["coverage"] = labeled/n if n else 0
        arm["accuracy"] = correct/labeled if labeled else None
        arm["accuracy_ci95"] = wilson(correct, labeled)
        # Missing labels may be nonrandom: worst and best case bounds over all routed units.
        arm["all_units_accuracy_bounds"] = [correct/n, (correct+n-labeled)/n] if n else None
        latencies = sorted(arm.pop("latencies"))
        arm["p95_internal_prediction_ms"] = latencies[math.ceil(.95*n)-1] if n else None
    baseline, candidate = arms["baseline"], arms["candidate"]
    sufficient = all(a["labeled"] >= config["min_units"] and a["coverage"] >= config["min_coverage"] for a in arms.values())
    delta = interval = worst_case = None
    if baseline["labeled"] and candidate["labeled"]:
        delta = candidate["accuracy"] - baseline["accuracy"]
        # Newcombe score interval for a difference of independent proportions.
        lo2, hi2 = candidate["accuracy_ci95"]
        lo1, hi1 = baseline["accuracy_ci95"]
        interval = [max(-1, delta-math.hypot(candidate["accuracy"]-lo2, hi1-baseline["accuracy"])),
                    min(1, delta+math.hypot(hi2-candidate["accuracy"], baseline["accuracy"]-lo1))]
        worst_case = candidate["all_units_accuracy_bounds"][0] - baseline["all_units_accuracy_bounds"][1]
    passed = bool(sufficient and interval is not None and interval[0] >= -config["max_regression"]
                  and delta >= config["min_improvement"] and worst_case >= -config["max_regression"])
    return {"experiment_id": experiment["id"], "policy": config, "cutoff": cutoff, "arms": arms,
            "accuracy_delta": delta, "delta_ci95": interval, "worst_case_delta": worst_case,
            "status": "PASSED" if passed else "FAILED",
            "reason": "passed" if passed else "insufficient_data" if not sufficient else "online_gate_failed",
            "metric": "reference_label_accuracy_first_request_per_group",
            "business_gain_verified": False}


def finish(loop, experiment_id, guard=None):
    experiment = loop.row("experiments", experiment_id)
    if experiment["report_hash"]:
        return dict(loop.get(experiment["report_hash"]), report_hash=experiment["report_hash"])
    if experiment["state"] != "RUNNING":
        raise LoopError("Experiment is not running")
    config = json.loads(experiment["configuration"])
    maturity = (datetime.fromisoformat(experiment["end_at"]) + timedelta(seconds=config["maturity_seconds"])).isoformat()
    if now() < maturity:
        raise LoopError("Observation and feedback maturity window has not completed")
    # Only immutable predictions and feedback received by the fixed cutoff participate.
    report = summarize(loop, experiment, maturity)
    key = loop.put(report)
    with loop.transaction():
        if guard:
            guard()
        current = loop.row("experiments", experiment_id)
        if current["report_hash"]:
            return dict(loop.get(current["report_hash"]), report_hash=current["report_hash"])
        if current["state"] != "RUNNING":
            raise LoopError("Canary changed during report computation")
        loop.db.execute("UPDATE experiments SET state=?,report_hash=? WHERE id=?", (report["status"], key, experiment_id))
        if report["status"] == "FAILED":
            loop.db.execute("DELETE FROM experiment_slot WHERE experiment_id=?", (experiment_id,))
        loop.audit("canary_finished", experiment_id, {"state": report["status"], "report_hash": key})
    return dict(report, report_hash=key)


def promote(loop, experiment_id, guard=None):
    with loop.transaction():
        if guard:
            guard()
        experiment = loop.row("experiments", experiment_id)
        active = loop.active()
        if experiment["state"] == "PROMOTED" and active and active["id"] == experiment["candidate_id"]:
            return active["id"]
        slot = loop.db.execute("SELECT experiment_id FROM experiment_slot WHERE slot='local'").fetchone()
        if experiment["state"] != "PASSED" or not slot or slot["experiment_id"] != experiment_id or not active or active["id"] != experiment["baseline_id"]:
            raise LoopError("Canary did not pass against the current baseline")
        run = loop.row("runs", loop.row("deployments", experiment["candidate_id"])["run_id"])
        loop.check_release_access(run["release_id"])
        if guard:
            guard()
        loop.db.execute("UPDATE active SET deployment_id=? WHERE slot='local'", (experiment["candidate_id"],))
        loop.db.execute("UPDATE experiments SET state='PROMOTED' WHERE id=?", (experiment_id,))
        loop.db.execute("DELETE FROM experiment_slot WHERE experiment_id=?", (experiment_id,))
        loop.audit("canary_promoted", experiment_id, {"deployment_id": experiment["candidate_id"]})
        return experiment["candidate_id"]


def cancel(loop, experiment_id):
    with loop.transaction():
        experiment = loop.row("experiments", experiment_id)
        if experiment["state"] == "CANCELLED":
            return
        if experiment["state"] not in ("RUNNING", "PASSED"):
            raise LoopError("Only an active canary can be cancelled")
        loop.db.execute("UPDATE experiments SET state='CANCELLED' WHERE id=?", (experiment_id,))
        loop.db.execute("DELETE FROM experiment_slot WHERE experiment_id=?", (experiment_id,))
        loop.audit("canary_cancelled", experiment_id)
