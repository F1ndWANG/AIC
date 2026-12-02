"""Authenticated internal WSGI entry point for ingestion and feedback."""
import argparse
import hmac
import json
import logging
import os
import time
from pathlib import Path
from dataclasses import dataclass
from wsgiref.simple_server import make_server

from .core import Loop, LoopError
from . import workflow, annotation_view, contracts, stream, stream_health
from .monitor import inspect as monitor_queue
from .canary import finish as finish_canary, promote as promote_canary, cancel as cancel_canary

LOG = logging.getLogger(__name__)
MAX_BODY = 1024 * 1024
CONSOLE = Path(__file__).with_name("console")


@dataclass
class BinaryResponse:
    data: bytes
    content_type: str
    status: str = "200 OK"


def create_app(root, tokens, identities=None, require_assignments=False):
    """Map each role to a distinct credential. Run behind an internal TLS proxy."""
    tokens = {role: token.encode() for role, token in tokens.items() if token}
    if (not tokens and not identities) or len(set(tokens.values())) != len(tokens):
        raise ValueError("Configure distinct service tokens")
    if any(len(token) < 32 for token in tokens.values()):
        raise ValueError("Service tokens must contain at least 32 bytes")

    # Per-person credentials bind votes and reviews to authenticated identities.
    people = {}
    for name, config in (identities or {}).items():
        if not isinstance(name, str) or not name.strip() or config["role"] not in ("annotator", "reviewer"):
            raise ValueError("Invalid annotation identity")
        credential = config["token"].encode()
        if len(credential) < 32 or credential in tokens.values() or credential in people:
            raise ValueError("Annotation credentials must be distinct and at least 32 bytes")
        people[credential] = (name, config["role"])

    def assign(loop, body):
        voters, reviewer = body["voters"], body["reviewer"]
        roles = dict(people.values())
        if not isinstance(voters, list) or any(roles.get(v) != "annotator" for v in voters) or roles.get(reviewer) != "reviewer":
            raise LoopError("Assignments must use configured annotation identities")
        loop.assign_annotation(body["sample_id"], body["revision"], voters, reviewer)
        return {"assigned": True}

    def create_workflow(loop, body):
        settings = body.get("configuration", {})
        if not isinstance(settings, dict):
            raise LoopError("Workflow configuration must be an object")
        if settings.get("voters") is not None:
            roles = dict(people.values())
            if any(roles.get(v) != "annotator" for v in settings["voters"]) or roles.get(settings.get("reviewer")) != "reviewer":
                raise LoopError("Workflow assignment identities must be configured")
        return workflow.create(loop, body["workflow_id"], **settings)

    def samples(loop, body):
        after = body.get("after", "")
        if not isinstance(after, str):
            raise LoopError("Invalid sample cursor")
        rows = loop.db.execute(
            "SELECT s.id,s.source,s.group_id,s.event_time FROM samples s WHERE s.status='READY' AND s.id>? "
            "AND NOT EXISTS(SELECT 1 FROM annotations a WHERE a.sample_id=s.id) "
            "AND NOT EXISTS(SELECT 1 FROM annotation_assignments a WHERE a.sample_id=s.id) ORDER BY s.id LIMIT 100",
            (after,)).fetchall()
        return [dict(row) for row in rows]

    def workflow_list(loop, _body):
        rows = loop.db.execute("SELECT id,stage,state,updated,error FROM workflows ORDER BY updated DESC,id LIMIT 100")
        return [dict(row) for row in rows]

    def experiment_list(loop, _body):
        rows = loop.db.execute("SELECT id,state,start_at,end_at,report_hash,baseline_id,candidate_id FROM experiments ORDER BY created DESC,id LIMIT 100")
        return [dict(row) for row in rows]

    def metrics(loop, _body):
        lines = ["# TYPE closedloop_jobs gauge"]
        counts = {row["state"]: row["n"] for row in loop.db.execute("SELECT state,COUNT(*) AS n FROM jobs GROUP BY state")}
        for state in ("PENDING","RUNNING","SUCCEEDED","QUARANTINED"):
            lines.append('closedloop_jobs{state="' + state.lower() + '"} ' + str(counts.get(state,0)))
        expired = loop.db.execute("SELECT COUNT(*) AS n FROM jobs WHERE state='RUNNING' AND lease_until<=?",
                                  (time.time(),)).fetchone()["n"]
        lines.extend(["# TYPE closedloop_expired_leases gauge", "closedloop_expired_leases " + str(expired)])
        lines.append("# TYPE closedloop_workflows gauge")
        workflow_states = {row["state"]:row["n"] for row in loop.db.execute("SELECT state,COUNT(*) AS n FROM workflows GROUP BY state")}
        for name in ("QUEUED","RUNNING","WAITING","SUCCEEDED","REJECTED","FAILED","CANCELLED"):
            lines.append('closedloop_workflows{state="' + name.lower() + '"} ' + str(workflow_states.get(name,0)))
        lines.extend(stream_health.database_metrics(loop))
        return BinaryResponse(("\n".join(lines)+"\n").encode(), "text/plain; version=0.0.4; charset=utf-8")

    routes = {
        ("GET", "/metrics"): ("operator", metrics),
        ("GET", "/v1/workflows"): ("operator", workflow_list),
        ("POST", "/v1/workflows/create"): ("operator", create_workflow),
        ("POST", "/v1/workflows/status"): ("operator", lambda loop, body: workflow.state(loop, body["workflow_id"])),
        ("POST", "/v1/workflows/approve"): ("operator", lambda loop, body: workflow.approve(loop, body["workflow_id"], body["gate"], body.get("note", ""))),
        ("POST", "/v1/workflows/cancel"): ("operator", lambda loop, body: workflow.cancel(loop, body["workflow_id"])),
        ("GET", "/v1/experiments"): ("operator", experiment_list),
        ("POST", "/v1/experiments/report"): ("operator", lambda loop, body: finish_canary(loop, body["experiment_id"])),
        ("POST", "/v1/experiments/promote"): ("operator", lambda loop, body: {"deployment_id": promote_canary(loop, body["experiment_id"])}),
        ("POST", "/v1/experiments/cancel"): ("operator", lambda loop, body: cancel_canary(loop, body["experiment_id"])),
        ("POST", "/v1/samples"): ("operator", samples),
        ("POST", "/v1/contracts/register"): ("operator", lambda loop, body: contracts.register(loop,body)),
        ("POST", "/v1/contracts/get"): ("operator", lambda loop, body: contracts.get(loop,body["schema"])),
        ("POST", "/v1/quality/sample"): ("operator", lambda loop, body: contracts.history(loop,body["sample_id"])),
        ("GET", "/v1/quality/quarantine"): ("operator", lambda loop, body: contracts.quarantined(loop)),
        ("POST", "/v1/data/policy"): ("operator", lambda loop, body: loop.policy(body["sample_id"])),
        ("POST", "/v1/data/restrict"): ("operator", lambda loop, body: loop.restrict(loop.row("samples", body["sample_id"])["id"], body["usage"], body["reason"], body.get("expires_at"))),
        ("POST", "/v1/reports/holdout"): ("auditor", lambda loop, body: loop.test_report(body["run_id"])),
        ("POST", "/v1/monitor"): ("operator", lambda loop, body: monitor_queue(loop, body.get("max_pending",1000), body.get("max_expired",0), body.get("max_quarantined",0))),
        ("POST", "/v1/annotations/assign"): ("operator", assign),
        ("POST", "/v1/events/batch"): ("writer", lambda loop, body: {"sample_ids":loop.ingest_batch(body["events"])}),
        ("POST", "/v1/events"): ("writer", lambda loop, body: {"sample_id": loop.ingest(body)}),
        ("POST", "/v1/predictions"): ("inference", lambda loop, body: loop.predict(body["sample_id"], body["request_id"])),
        ("POST", "/v1/feedback"): ("feedback", lambda loop, body: {"feedback_id": loop.feedback(
            body["feedback_id"], body["prediction_id"], body["label"], body["source"], body["available_at"])}),
        ("GET", "/v1/status"): ("operator", lambda loop, body: loop.status()),
        ("GET", "/v1/streams"): ("operator", lambda loop, body: stream.status(loop)),
        ("GET", "/v1/queue"): ("operator", lambda loop, body: dict(loop.db.execute(
            "SELECT COUNT(CASE WHEN state='PENDING' THEN 1 END) AS pending, "
            "COUNT(CASE WHEN state='RUNNING' AND lease_until<=? THEN 1 END) AS expired, "
            "COUNT(CASE WHEN state='QUARANTINED' THEN 1 END) AS quarantined FROM jobs",
            (time.time(),),
        ).fetchone())),
    }

    def vote(loop, body, actor):
        loop.vote(body["sample_id"], body["revision"], actor, body["label"], require_assignment=require_assignments,
                  reason=body.get("reason"), confidence=body.get("confidence"))
        return {"recorded": True}

    def review(loop, body, actor):
        return {"annotation_id": loop.review(body["sample_id"], body["revision"], actor,
                                              body.get("arbitration"), body.get("reason"), require_assignment=require_assignments,
                                              unresolved=body.get("unresolved",False))}

    def preview(loop, body, actor, role):
        data, mime = annotation_view.media(loop, body, actor, role)
        return BinaryResponse(data, mime)

    annotation_routes = {
        ("POST", "/v1/annotations/detail"): ("annotator", lambda loop, body, actor: annotation_view.detail(loop, body, actor, "annotator")),
        ("POST", "/v1/annotations/review-detail"): ("reviewer", lambda loop, body, actor: annotation_view.detail(loop, body, actor, "reviewer")),
        ("POST", "/v1/annotations/media"): ("annotator", lambda loop, body, actor: preview(loop, body, actor, "annotator")),
        ("POST", "/v1/annotations/review-media"): ("reviewer", lambda loop, body, actor: preview(loop, body, actor, "reviewer")),
        ("GET", "/v1/annotations/tasks"): ("annotator", lambda loop, body, actor: loop.annotation_tasks(actor, "annotator")),
        ("GET", "/v1/annotations/review-tasks"): ("reviewer", lambda loop, body, actor: loop.annotation_tasks(actor, "reviewer")),
        ("POST", "/v1/annotations/vote"): ("annotator", vote),
        ("POST", "/v1/annotations/review"): ("reviewer", review),
    }

    def app(environ, start_response):
        def respond(status, value):
            binary = isinstance(value, BinaryResponse)
            payload = value.data if binary else json.dumps(value, ensure_ascii=False).encode()
            content_type = value.content_type if binary else "application/json; charset=utf-8"
            start_response(value.status if binary else status, [
                ("Content-Type", content_type), ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
                ("Content-Length", str(len(payload)))])
            return [payload]

        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if (method, path) == ("GET", "/healthz"):
            return respond("200 OK", {"live": True})
        if (method, path) == ("GET", "/readyz"):
            try:
                loop = Loop(root)
                try:
                    loop.db.execute("SELECT 1").fetchone()
                    if loop.remote_objects:
                        loop.remote_objects.client.head_bucket(Bucket=loop.remote_objects.bucket)
                finally:
                    loop.close()
                return respond("200 OK", {"ready": True})
            except Exception:
                return respond("503 Service Unavailable", {"ready": False})
        static = {"/console": ("index.html", "text/html; charset=utf-8"),
                  "/console/": ("index.html", "text/html; charset=utf-8"),
                  "/console/app.js": ("app.js", "text/javascript; charset=utf-8"),
                  "/console/style.css": ("style.css", "text/css; charset=utf-8")}
        if method == "GET" and path in static:
            name, mime = static[path]
            return respond("200 OK", BinaryResponse((CONSOLE / name).read_bytes(), mime))
        personal = (method, path) in annotation_routes
        route = annotation_routes.get((method, path)) if personal else routes.get((method, path))
        if not route:
            return respond("404 Not Found", {"error": "unknown endpoint"})
        role, handler = route
        supplied = environ.get("HTTP_AUTHORIZATION", "").encode()
        expected = tokens.get(role)
        actor = None
        if personal:
            for token, (name, assigned_role) in people.items():
                if assigned_role == role and hmac.compare_digest(supplied, b"Bearer " + token):
                    actor = name
            authorized = actor is not None
        else:
            authorized = expected is not None and hmac.compare_digest(supplied, b"Bearer " + expected)
        if not authorized:
            return respond("401 Unauthorized", {"error": "unauthorized"})
        try:
            body = {}
            if method == "POST":
                length = int(environ.get("CONTENT_LENGTH") or 0)
                if length > MAX_BODY:
                    return respond("413 Payload Too Large", {"error": "request exceeds 1 MiB"})
                if length <= 0 or environ.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
                    return respond("400 Bad Request", {"error": "expected a JSON object"})
                body = json.loads(environ["wsgi.input"].read(length))
                if not isinstance(body, dict):
                    return respond("400 Bad Request", {"error": "expected a JSON object"})
            loop = Loop(root)
            try:
                result = handler(loop, body, actor) if personal else handler(loop, body)
            finally:
                loop.close()
            return respond("200 OK", result)
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            message = str(exc) if isinstance(exc, LoopError) else "invalid request fields"
            return respond("400 Bad Request", {"error": message})
        except Exception:
            LOG.exception("Data service request failed")
            return respond("503 Service Unavailable", {"error": "backend unavailable"})

    return app


def create_env_app():
    root = os.getenv("CLOSEDLOOP_ROOT", "runtime")
    tokens = {role: os.environ.get("CLOSEDLOOP_TOKEN_" + role.upper())
              for role in ("writer", "inference", "feedback", "operator", "auditor")}
    path = os.getenv("CLOSEDLOOP_IDENTITIES_FILE")
    identities = json.loads(Path(path).read_text(encoding="utf-8")) if path else json.loads(os.getenv("CLOSEDLOOP_IDENTITIES_JSON") or "{}")
    return create_app(root, tokens, identities, os.getenv("CLOSEDLOOP_REQUIRE_ASSIGNMENTS", "1") == "1")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="runtime")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--identities-file", help="JSON file mapping each person to role and token")
    parser.add_argument("--require-assignments", action="store_true")
    args = parser.parse_args()
    tokens = {role: os.environ.get("CLOSEDLOOP_TOKEN_" + role.upper())
              for role in ("writer", "inference", "feedback", "operator", "auditor")}
    identities = json.loads(os.getenv("CLOSEDLOOP_IDENTITIES_JSON") or "{}")
    if args.identities_file:
        with open(args.identities_file, encoding="utf-8") as file:
            identities = json.load(file)
    with make_server("127.0.0.1", args.port, create_app(args.root, tokens, identities, args.require_assignments)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
