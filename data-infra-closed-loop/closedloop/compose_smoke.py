"""Smoke test a dedicated development Compose stack through actual HTTP."""
import argparse
import json
import time
from pathlib import Path
from urllib.request import Request, urlopen

from .core import now


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    # Parse the restricted format produced by devconfig; do not print any credentials.
    credentials = {}
    for line in Path(args.env_file).read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            credentials[key] = value.strip("'")

    def call(path, role=None, payload=None):
        headers = {}
        if role:
            headers["Authorization"] = "Bearer " + credentials["CLOSEDLOOP_TOKEN_"+role]
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = Request(args.base_url+path, data=body, headers=headers)
        with urlopen(req, timeout=20) as response:
            content = response.read()
        return content

    assert json.loads(call("/readyz"))["ready"]
    assert b"Data Infra" in call("/console")
    event = {"event_id":"compose-smoke","source":"fixture","group_id":"compose-smoke",
             "features":[1,2],"event_time":now(),"usage":"train_eval"}
    sample = json.loads(call("/v1/events", "WRITER", event))
    assert sample == json.loads(call("/v1/events", "WRITER", event))
    deadline = time.monotonic()+60
    while time.monotonic()<deadline:
        status = json.loads(call("/v1/status", "OPERATOR"))
        if status["jobs"].get("SUCCEEDED") == 1:
            break
        time.sleep(.5)
    else:
        raise RuntimeError("Worker did not process the smoke-test sample")
    assert status["events"] == 1
    assert b'closedloop_jobs{state="succeeded"} 1' in call("/metrics","OPERATOR")
    print(json.dumps({"ready":True,"idempotent_http_ingest":True,"worker_completed":True,
                      "console_served":True,"metrics_verified":True}))


if __name__=="__main__":
    main()
