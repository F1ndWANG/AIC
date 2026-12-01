"""Bounded JSONL import with a durable metadata checkpoint per committed batch."""
import hashlib
import json
from pathlib import Path

from .core import LoopError, now


def import_jsonl(loop, import_id, file, batch_size=100):
    if not isinstance(import_id, str) or not import_id.strip() or type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise LoopError("Import ID and batch size 1–1000 are required")
    path = Path(file)
    original = path.stat()
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b""):
            checksum.update(chunk)

    def check_file():
        current = path.stat()
        if (current.st_size,current.st_mtime_ns,current.st_ino) != (original.st_size,original.st_mtime_ns,original.st_ino):
            raise LoopError("Import input changed; use an immutable input file")

    check_file()
    key = checksum.hexdigest()
    with loop.transaction():
        old = loop.db.execute("SELECT * FROM imports WHERE id=?", (import_id,)).fetchone()
        if not old:
            loop.db.execute("INSERT INTO imports VALUES(?,?,?,?,?,?,?,?,?)",
                            (import_id,key,original.st_size,0,0,0,"IMPORTING",now(),now()))
            loop.audit("import_created",import_id,{"sha256":key,"bytes":original.st_size})
        elif old["file_hash"] != key or old["file_size"] != original.st_size:
            raise LoopError("Import ID already binds different bytes")
    while True:
        progress = loop.row("imports",import_id)
        if progress["state"] == "DONE":
            return progress
        check_file()
        prepared, consumed = [], 0
        with path.open("rb") as stream:
            stream.seek(progress["byte_offset"])
            for _ in range(batch_size):
                line = stream.readline(2*1024*1024+1)
                if not line:
                    break
                if len(line)>2*1024*1024:
                    raise LoopError("JSONL line exceeds 2 MiB; store raw assets separately")
                consumed += 1
                if line.strip():
                    try:
                        prepared.append(loop.prepare_event(json.loads(line)))
                    except (ValueError,TypeError) as exc:
                        raise LoopError("Import row %s: %s" % (progress["line_count"]+consumed,exc)) from exc
            offset=stream.tell()
        check_file()
        done=offset==original.st_size
        with loop.transaction():
            latest=loop.row("imports",import_id)
            if latest["byte_offset"]!=progress["byte_offset"] or latest["state"]=="DONE":
                continue
            ids=loop.save_prepared(prepared)
            loop.db.execute("UPDATE imports SET byte_offset=?,line_count=line_count+?,event_count=event_count+?,state=?,updated=? WHERE id=?",
                            (offset,consumed,len(ids),"DONE" if done else "IMPORTING",now(),import_id))
            loop.audit("import_checkpoint",import_id,{"offset":offset,"event_count":len(ids)})
