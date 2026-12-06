"""Optional infrastructure adapters. Local execution needs no extra packages."""
import os
from threading import Lock


_S3_CLIENT_LOCK = Lock()


class Postgres:
    """Match the transaction boundaries of the SQLite metadata implementation."""

    def __init__(self, dsn, schema):
        import hashlib
        import psycopg
        from psycopg.pq import TransactionStatus
        from psycopg.rows import dict_row

        self.idle = TransactionStatus.IDLE
        self.connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        self.statements = 0
        version = hashlib.sha256(("pg-adapter-v2:" + schema).encode()).hexdigest()
        try:
            try:
                ready = self.connection.execute("SELECT version FROM closedloop_schema WHERE version=%s", (version,)).fetchone()
            except psycopg.errors.UndefinedTable:
                ready = None
            if ready:
                return
            with self:
                self.execute("CREATE TABLE IF NOT EXISTS closedloop_schema(version TEXT PRIMARY KEY)")
                if not self.execute("SELECT version FROM closedloop_schema WHERE version=?", (version,)).fetchone():
                    for statement in schema.split(";"):
                        if statement.strip() and not statement.strip().startswith("PRAGMA"):
                            self.execute(statement.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
                                         .replace("lease_until REAL", "lease_until DOUBLE PRECISION")
                                         .replace("next_at REAL", "next_at DOUBLE PRECISION"))
                    self.execute("INSERT INTO closedloop_schema VALUES(?) ON CONFLICT DO NOTHING", (version,))
        except Exception:
            self.close()
            raise

    def execute(self, sql, parameters=()):
        if sql == "BEGIN IMMEDIATE":
            if self.connection.info.transaction_status != self.idle:
                return
            self.execute("BEGIN")
            try:
                self.execute("SELECT pg_advisory_xact_lock(826174211)")
            except Exception:
                self.rollback()
                raise
            return
        self.statements += 1
        return self.connection.execute(sql.replace("?", "%s"), parameters)

    def insert_values(self, prefix, rows):
        """Send a bounded list of rows as a single parameterized INSERT."""
        if rows:
            placeholders = "(" + ",".join("?" for _ in rows[0]) + ")"
            sql = prefix + ",".join([placeholders] * len(rows))
            self.execute(sql, [value for row in rows for value in row])

    def executemany(self, sql, rows):
        with self.connection.cursor() as cursor:
            cursor.executemany(sql.replace("?", "%s"), rows)

    def begin_queue(self):
        self.execute("BEGIN")

    def begin_ingress(self):
        """Concurrent ingress; exclusive governance transactions still fence all writers."""
        self.execute("BEGIN")
        try:
            self.execute("SELECT pg_advisory_xact_lock_shared(826174211)")
        except Exception:
            self.rollback()
            raise

    def lock_events(self, event_ids):
        import hashlib
        # Separate two-int advisory-lock namespace from the global bigint lock.
        # A hash collision only serializes unrelated events; identity is still checked in SQL.
        keys = {int.from_bytes(hashlib.sha256(value.encode()).digest()[:4], "big", signed=True)
                for value in event_ids}
        if keys:
            self.execute(
                "SELECT pg_advisory_xact_lock(826174212, ordered.event_key) "
                "FROM (SELECT unnest(?::integer[]) AS event_key ORDER BY event_key) AS ordered",
                (sorted(keys),),
            )

    def __enter__(self):
        self.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, kind, value, traceback):
        if kind:
            self.rollback()
        else:
            self.commit()

    def commit(self):
        self.execute("COMMIT")

    def rollback(self):
        self.execute("ROLLBACK")

    def close(self):
        self.connection.close()


class S3Objects:
    def __init__(self, bucket):
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError

        self.error = ClientError
        self.bucket = bucket
        prefix = os.environ.get("CLOSEDLOOP_S3_PREFIX", "closedloop").strip("/")
        self.prefix = prefix + "/" if prefix else ""
        # boto3's default session constructs clients serially. The resulting
        # low-level client can be shared by the consumer's writer threads.
        with _S3_CLIENT_LOCK:
            self.client = boto3.client(
                "s3", endpoint_url=os.environ.get("CLOSEDLOOP_S3_ENDPOINT") or None,
                config=Config(connect_timeout=5, read_timeout=30,
                              max_pool_connections=16, retries={"total_max_attempts": 3}),
            )

    def read(self, key):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self.prefix + key)
        except self.error as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
                raise FileNotFoundError(key) from exc
            raise
        body = response["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def write(self, key, data):
        try:
            self.client.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=data,
                                   ContentType="application/json", IfNoneMatch="*")
        except self.error as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                raise
            if self.read(key) != data:
                raise OSError("Existing S3 object does not match its content digest") from exc

    def write_media(self, digest, stream):
        """Stream a content-addressed media object without overwriting it."""
        import base64
        import hashlib

        key = self.prefix + "media/" + digest
        checksum = base64.b64encode(bytes.fromhex(digest)).decode("ascii")
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=stream,
                                   ContentType="application/octet-stream",
                                   ChecksumSHA256=checksum, IfNoneMatch="*")
        except self.error as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                raise
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
            actual = hashlib.sha256()
            try:
                for chunk in iter(lambda: body.read(1024 * 1024), b""):
                    actual.update(chunk)
            finally:
                body.close()
            if actual.hexdigest() != digest:
                raise OSError("Existing media failed SHA-256 verification") from exc
        return "s3://" + self.bucket + "/" + key

    def read_media(self, digest, max_bytes):
        response = self.client.get_object(Bucket=self.bucket, Key=self.prefix + "media/" + digest)
        body = response["Body"]
        try:
            if response["ContentLength"] > max_bytes:
                raise ValueError("Preview exceeds the configured size limit")
            data = body.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("Preview exceeds the configured size limit")
            return data
        finally:
            body.close()
