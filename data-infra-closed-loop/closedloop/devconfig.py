"""Create local development credentials without printing or overwriting them."""
import argparse
import json
import os
import secrets
from pathlib import Path


def create(path):
    target = Path(path)
    env = {
        "CLOSEDLOOP_DB_PASSWORD": secrets.token_urlsafe(32),
        "CLOSEDLOOP_TOKEN_WRITER": secrets.token_urlsafe(32),
        "CLOSEDLOOP_TOKEN_INFERENCE": secrets.token_urlsafe(32),
        "CLOSEDLOOP_TOKEN_FEEDBACK": secrets.token_urlsafe(32),
        "CLOSEDLOOP_TOKEN_OPERATOR": secrets.token_urlsafe(32),
        "CLOSEDLOOP_TOKEN_AUDITOR": secrets.token_urlsafe(32),
        "CLOSEDLOOP_IDENTITIES_JSON": json.dumps({
            name: {"role": role, "token": secrets.token_urlsafe(32)}
            for name, role in (("alice","annotator"),("bob","annotator"),("carol","reviewer"))
        }, separators=(",",":")),
        "CLOSEDLOOP_S3_BUCKET": "",
        "CLOSEDLOOP_S3_ENDPOINT": "",
        "CLOSEDLOOP_S3_PREFIX": "closedloop",
        "CLOSEDLOOP_REQUIRE_POLICY": "0",
        "CLOSEDLOOP_REQUIRE_CONTRACT": "0",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        for key, value in env.items():
            stream.write(key + "='" + value + "'\n")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", default=".env")
    args = parser.parse_args()
    print("Created private development configuration:", create(args.file))


if __name__ == "__main__":
    main()
