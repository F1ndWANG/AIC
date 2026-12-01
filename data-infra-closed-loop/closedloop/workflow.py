"""Durable, resumable data iteration coordinator using the shared metadata store."""
import argparse
import hashlib
import json
import logging
import math
import signal
import time
from itertools import chain
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread

from . import canary
from .core import Loop, LoopError, encode, identifier, now

TERMINAL = {"SUCCEEDED", "REJECTED", "FAILED", "CANCELLED"}
APPROVAL_STAGES = {"APPROVE_CANARY", "APPROVE_PROMOTION"}


def options(budget=30, seed=42, max_scan=100000, voters=None, reviewer=None,
            min_accuracy=.7, max_regression=0.0, auto_canary=False,
            auto_promote=False, experiment=None, max_attempts=5):
    if type(budget) is not int or not 1 <= budget <= 10000 or type(seed) is not int:
        raise LoopError("Invalid workflow budget or seed")
    if type(max_scan) is not int or not budget <= max_scan <= 1000000:
        raise LoopError("Invalid workflow scan limit")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 20:
        raise LoopError("Invalid retry limit")
    if type(auto_canary) is not bool or type(auto_promote) is not bool:
        raise LoopError("Automatic release settings must be boolean")
    for threshold in (min_accuracy, max_regression):
        if isinstance(threshold, bool) or not isinstance(threshold, (float, int)) or not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise LoopError("Invalid offline threshold")
    if voters is not None:
        if not isinstance(voters, list) or len(voters) < 2 or not all(isinstance(v, str) and v.strip() for v in voters):
            raise LoopError("Provide at least two annotation identities")
        if len(set(voters)) != len(voters) or not isinstance(reviewer, str) or not reviewer.strip() or reviewer in voters:
            raise LoopError("Workflow reviewer must be independent")
    elif reviewer is not None:
        raise LoopError("Provide assigned voters with reviewer")
    return dict(budget=budget, seed=seed, max_scan=max_scan, voters=voters, reviewer=reviewer,
                min_accuracy=min_accuracy, max_regression=max_regression, auto_canary=auto_canary,
                auto_promote=auto_promote, experiment=canary.configuration(**(experiment or {})),
                max_attempts=max_attempts)


def state(loop, workflow_id):
    row = loop.row("workflows", workflow_id)
    return dict(row, configuration=json.loads(row["configuration"]),
                payload=json.loads(row["payload"]), token=None)


def create(loop, workflow_id, **settings):
    if not isinstance(workflow_id, str) or not workflow_id.strip() or len(workflow_id) > 128:
        raise LoopError("Invalid workflow ID")
    requested = options(**settings)
    with loop.transaction():
        old = loop.db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id,)).fetchone()
        if old:
            if json.loads(old["configuration"])["requested"] != requested:
                raise LoopError("Workflow ID conflict")
            return state(loop, workflow_id)
        active = loop.active()
        if not active:
            raise LoopError("Bootstrap an initial deployment before starting a feedback workflow")
        baseline = loop.row("runs", active["run_id"])
        loop.check_release_access(baseline["release_id"])
        artifact = loop.get(baseline["artifact_hash"])
        config = {"requested": requested, "cutoff": now(), "baseline_deployment": active["id"],
                  "baseline_run": baseline["id"], "baseline_release": baseline["release_id"],
                  "feature_schema": artifact.get("feature_schema") or loop.release_feature_schema(baseline["release_id"])}
        prefix = "workflow_" + hashlib.sha256(workflow_id.encode()).hexdigest()
        payload = {name: prefix + "_" + name for name in ("batch", "release", "run", "evaluation", "iteration", "experiment")}
        created = now()
        loop.db.execute("INSERT INTO workflows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (workflow_id, encode(config), "MINE", "QUEUED", encode(payload),
                         0, None, None, time.time(), None, created, created))
        loop.audit("workflow_created", workflow_id, config)
        return state(loop, workflow_id)


def claim(loop, lease_seconds=300):
    if not math.isfinite(lease_seconds) or lease_seconds < 1:
        raise LoopError("Workflow lease must be at least one second")
    with loop.transaction():
        while True:
            current = time.time()
            row = loop.db.execute(
                "SELECT * FROM workflows WHERE ((state IN ('QUEUED','WAITING') AND next_at<=? "
                "AND stage NOT IN ('APPROVE_CANARY','APPROVE_PROMOTION')) "
                "OR (state='RUNNING' AND lease_until<=?)) ORDER BY next_at,created,id LIMIT 1",
                (current, current)).fetchone()
            if not row:
                return None
            maximum = json.loads(row["configuration"])["requested"]["max_attempts"]
            if row["attempts"] >= maximum:
                payload = json.loads(row["payload"])
                experiment = loop.db.execute("SELECT * FROM experiments WHERE id=?", (payload["experiment"],)).fetchone()
                if row["stage"] == "PROMOTE" and experiment and experiment["state"] == "PROMOTED":
                    payload["deployment"] = experiment["candidate_id"]
                    loop.db.execute("UPDATE workflows SET state='SUCCEEDED',stage='DONE',payload=?,token=NULL,lease_until=NULL,error=NULL,updated=? WHERE id=?",
                                    (encode(payload), now(), row["id"]))
                    loop.audit("workflow_reconciled_promotion", row["id"], {"deployment": payload["deployment"]})
                    continue
                loop.db.execute("UPDATE workflows SET state='FAILED',token=NULL,lease_until=NULL,error=?,updated=? WHERE id=?",
                                ("Retry limit reached", now(), row["id"]))
                _cancel_experiment_locked(loop, json.loads(row["payload"])["experiment"])
                loop.audit("workflow_failed", row["id"], {"stage": row["stage"], "reason": "retry_limit"})
                continue
            token = identifier("workflow_lease")
            loop.db.execute(
                "UPDATE workflows SET state='RUNNING',attempts=attempts+1,token=?,lease_until=?,updated=? WHERE id=?",
                (token, current + lease_seconds, now(), row["id"]))
            loop.audit("workflow_claimed", row["id"], {"stage": row["stage"], "attempt": row["attempts"] + 1})
            return dict(row, token=token, lease_until=current+lease_seconds, attempts=row["attempts"]+1)


def guard(loop, job):
    latest = loop.row("workflows", job["id"])
    if latest["state"] != "RUNNING" or latest["token"] != job["token"] or latest["lease_until"] <= time.time():
        raise LoopError("Stale workflow lease")


def renew(loop, job, seconds):
    with loop.transaction():
        guard(loop, job)
        loop.db.execute("UPDATE workflows SET lease_until=?,updated=? WHERE id=?",
                        (time.time()+seconds, now(), job["id"]))


def result(stage, payload, status="QUEUED", wait=0, error=None):
    return dict(stage=stage, payload=payload, state=status, next_at=time.time()+wait, error=error)


def _annotation_plan(loop, members):
    rounds = []
    for member in members:
        sid = member["sample_id"]
        verified = member.get("verified_label_revision_id")
        if verified:
            row = loop.db.execute("SELECT revision FROM annotations WHERE id=? AND sample_id=?", (verified, sid)).fetchone()
            if not row:
                raise LoopError("Verified label disappeared")
            rounds.append({"sample_id": sid, "revision": row["revision"], "annotation_revision_id": verified})
            continue
        last = 0
        for table in ("annotations", "votes", "annotation_assignments", "annotation_exclusions"):
            row = loop.db.execute("SELECT MAX(revision) AS revision FROM " + table + " WHERE sample_id=?", (sid,)).fetchone()
            last = max(last, row["revision"] or 0)
        rounds.append({"sample_id": sid, "revision": last+1})
    return rounds


def execute_stage(loop, job, poll_seconds=10):
    config = json.loads(job["configuration"])
    requested = config["requested"]
    payload = json.loads(job["payload"])
    stage = job["stage"]
    if stage == "MINE":
        batch = loop.mine(requested["budget"], config["cutoff"], requested["seed"], payload["batch"],
                          config["feature_schema"], config["baseline_release"], requested["max_scan"])
        if not batch["members"]:
            return result("DONE", payload, "REJECTED", error="No eligible candidates")
        payload["rounds"] = _annotation_plan(loop, batch["members"])
        return result("ASSIGN", payload)

    if stage == "ASSIGN":
        if requested["voters"]:
            for item in payload["rounds"]:
                if not item.get("annotation_revision_id"):
                    loop.assign_annotation(item["sample_id"], item["revision"], requested["voters"], requested["reviewer"])
        return result("WAIT_LABELS", payload)

    if stage == "WAIT_LABELS":
        pending = []
        for item in payload["rounds"]:
            if item.get("annotation_revision_id"):
                continue
            if loop.db.execute("SELECT 1 FROM annotation_exclusions WHERE sample_id=? AND revision=?",
                               (item["sample_id"], item["revision"])).fetchone():
                return result("DONE", payload, "REJECTED", error="Candidate review unresolved; replan required")
            row = loop.db.execute("SELECT id FROM annotations WHERE sample_id=? AND revision=?",
                                  (item["sample_id"], item["revision"])).fetchone()
            if row:
                item["annotation_revision_id"] = row["id"]
            else:
                pending.append(item["sample_id"])
        payload["pending_annotations"] = len(pending)
        if pending:
            return result(stage, payload, "WAITING", poll_seconds)
        # Persist the pinned revision IDs in the stage checkpoint before publishing.
        return result("PUBLISH", payload)

    if stage == "PUBLISH":
        base = loop.iter_members(config["baseline_release"])
        additions = [dict(item, split="train") for item in payload["rounds"]]
        loop.publish(payload["release"], chain(base, additions))
        return result("TRAIN", payload)

    if stage == "TRAIN":
        loop.train(payload["release"], run_id=payload["run"])
        return result("EVALUATE", payload)

    if stage == "EVALUATE":
        gate = loop.evaluate(payload["run"], requested["min_accuracy"], requested["max_regression"],
                             evaluation_id=payload["evaluation"], expected_incumbent=config["baseline_deployment"])
        payload["offline_gate"] = gate["passed"]
        if not gate["passed"]:
            return result("DONE", payload, "REJECTED", error="Offline release gate failed")
        return result("COMPARE", payload)

    if stage == "COMPARE":
        comparison = loop.finish_iteration(payload["batch"], payload["release"], payload["run"],
                                           config["baseline_run"], iteration_id=payload["iteration"])
        payload["offline_accuracy_delta"] = comparison["accuracy_delta"]
        if requested["auto_canary"]:
            return result("START_CANARY", payload)
        return result("APPROVE_CANARY", payload, "WAITING")

    if stage in APPROVAL_STAGES:
        return result(stage, payload, "WAITING")

    if stage == "START_CANARY":
        experiment = canary.start(loop, payload["experiment"], payload["evaluation"],
                                 guard=lambda: guard(loop, job), **requested["experiment"])
        if experiment["state"] == "CANCELLED":
            return result("DONE", payload, "REJECTED", error="Canary cancelled")
        return result("WAIT_CANARY", payload)

    if stage == "WAIT_CANARY":
        experiment = loop.row("experiments", payload["experiment"])
        if experiment["state"] == "CANCELLED":
            return result("DONE", payload, "REJECTED", error="Canary cancelled")
        maturity = datetime.fromisoformat(experiment["end_at"]) + timedelta(seconds=requested["experiment"]["maturity_seconds"])
        remaining = maturity.timestamp() - time.time()
        if remaining > 0:
            return result(stage, payload, "WAITING", min(remaining+1, 60))
        report = canary.finish(loop, payload["experiment"], guard=lambda: guard(loop, job))
        payload["online_report_hash"] = report["report_hash"]
        if report["status"] != "PASSED":
            return result("DONE", payload, "REJECTED", error=report["reason"])
        if requested["auto_promote"]:
            return result("PROMOTE", payload)
        return result("APPROVE_PROMOTION", payload, "WAITING")

    if stage == "PROMOTE":
        payload["deployment"] = canary.promote(loop, payload["experiment"], guard=lambda: guard(loop, job))
        return result("DONE", payload, "SUCCEEDED")

    raise LoopError("Unknown workflow stage")


def checkpoint(loop, job, outcome):
    with loop.transaction():
        guard(loop, job)
        loop.db.execute(
            "UPDATE workflows SET stage=?,state=?,payload=?,attempts=0,lease_until=NULL,token=NULL,"
            "next_at=?,error=?,updated=? WHERE id=?",
            (outcome["stage"], outcome["state"], encode(outcome["payload"]), outcome["next_at"],
             outcome["error"], now(), job["id"]))
        loop.audit("workflow_checkpoint", job["id"], {"from": job["stage"], "to": outcome["stage"], "state": outcome["state"]})
    return state(loop, job["id"])


def fail(loop, job, exception):
    with loop.transaction():
        guard(loop, job)
        maximum = json.loads(job["configuration"])["requested"]["max_attempts"]
        terminal = isinstance(exception, LoopError) or job["attempts"] >= maximum
        message = str(exception)[:500] if isinstance(exception, LoopError) else type(exception).__name__
        delay = min(300, 2 ** job["attempts"])
        loop.db.execute("UPDATE workflows SET state=?,lease_until=NULL,token=NULL,next_at=?,error=?,updated=? WHERE id=?",
                        ("FAILED" if terminal else "QUEUED", time.time()+delay, message, now(), job["id"]))
        if terminal:
            _cancel_experiment_locked(loop, json.loads(job["payload"])["experiment"])
        loop.audit("workflow_stage_error", job["id"], {"stage": job["stage"], "attempt": job["attempts"], "error": message})
    return state(loop, job["id"])


def tick(loop, lease_seconds=300, poll_seconds=10, heartbeat=True):
    job = claim(loop, lease_seconds)
    if not job:
        return None
    stopped = Event()
    thread = None

    def keep_alive():
        connection = None
        try:
            connection = Loop(loop.root)
            while not stopped.wait(lease_seconds/3):
                renew(connection, job, lease_seconds)
        except Exception:
            logging.exception("Workflow lease renewal stopped")
        finally:
            if connection:
                connection.close()

    if heartbeat:
        thread = Thread(target=keep_alive, daemon=True)
        thread.start()
    try:
        outcome = execute_stage(loop, job, poll_seconds)
        return checkpoint(loop, job, outcome)
    except Exception as exc:
        try:
            return fail(loop, job, exc)
        except LoopError:
            # Another coordinator recovered the lease or an operator cancelled it.
            return state(loop, job["id"])
    finally:
        stopped.set()
        if thread:
            thread.join()


def approve(loop, workflow_id, gate, note=""):
    gates = {"canary": ("APPROVE_CANARY", "START_CANARY"),
             "promotion": ("APPROVE_PROMOTION", "PROMOTE")}
    if gate not in gates or not isinstance(note, str):
        raise LoopError("Invalid approval gate")
    expected, following = gates[gate]
    with loop.transaction():
        row = state(loop, workflow_id)
        payload = row["payload"]
        if gate in payload.get("approvals", {}):
            return row
        if row["stage"] != expected or row["state"] != "WAITING":
            raise LoopError("Workflow is not awaiting this approval")
        payload.setdefault("approvals", {})[gate] = {"note": note, "at": now()}
        loop.db.execute("UPDATE workflows SET stage=?,state='QUEUED',payload=?,next_at=?,updated=? WHERE id=?",
                        (following, encode(payload), time.time(), now(), workflow_id))
        loop.audit("workflow_approved", workflow_id, {"gate": gate, "note": note})
    return state(loop, workflow_id)


def _cancel_experiment_locked(loop, experiment_id):
    experiment = loop.db.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,)).fetchone()
    if experiment and experiment["state"] in ("RUNNING", "PASSED"):
        loop.db.execute("UPDATE experiments SET state='CANCELLED' WHERE id=?", (experiment_id,))
        loop.db.execute("DELETE FROM experiment_slot WHERE experiment_id=?", (experiment_id,))
        loop.audit("canary_cancelled", experiment_id)


def cancel(loop, workflow_id):
    with loop.transaction():
        row = state(loop, workflow_id)
        if row["state"] == "CANCELLED":
            return row
        if row["state"] in TERMINAL:
            raise LoopError("Workflow already terminal")
        experiment_id = row["payload"]["experiment"]
        experiment = loop.db.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,)).fetchone()
        if experiment and experiment["state"] == "PROMOTED":
            raise LoopError("Deployment was promoted; use model rollback")
        _cancel_experiment_locked(loop, experiment_id)
        loop.db.execute("UPDATE workflows SET state='CANCELLED',token=NULL,lease_until=NULL,updated=? WHERE id=?",
                        (now(), workflow_id))
        loop.audit("workflow_cancelled", workflow_id)
    return state(loop, workflow_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="runtime")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("create")
    p.add_argument("workflow_id")
    p.add_argument("config", help="JSON file with workflow options")
    for name in ("status", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("workflow_id")
    p = sub.add_parser("approve")
    p.add_argument("workflow_id")
    p.add_argument("gate", choices=("canary", "promotion"))
    p.add_argument("--note", default="")
    sub.add_parser("tick")
    p = sub.add_parser("serve")
    p.add_argument("--poll", type=float, default=2)
    args = parser.parse_args()
    if args.command == "serve":
        if not math.isfinite(args.poll) or args.poll <= 0:
            parser.error("poll must be positive")
        logging.basicConfig(level=logging.INFO)
        stopped = Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopped.set())
        while not stopped.is_set():
            try:
                loop = Loop(args.root)
                try:
                    completed = tick(loop)
                finally:
                    loop.close()
                if completed:
                    logging.info("workflow=%s stage=%s state=%s", completed["id"], completed["stage"], completed["state"])
                else:
                    stopped.wait(args.poll)
            except Exception:
                logging.exception("Coordinator failure; will retry")
                stopped.wait(max(args.poll, 2))
        return
    loop = Loop(args.root)
    try:
        if args.command == "create":
            data = create(loop, args.workflow_id, **json.loads(Path(args.config).read_text(encoding="utf-8")))
        elif args.command == "status":
            data = state(loop, args.workflow_id)
        elif args.command == "cancel":
            data = cancel(loop, args.workflow_id)
        elif args.command == "approve":
            data = approve(loop, args.workflow_id, args.gate, args.note)
        else:
            data = tick(loop)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        loop.close()


if __name__ == "__main__":
    main()
