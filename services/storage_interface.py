"""Storage ports and explicit local versus production backend selection."""

import os
import re
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Protocol, runtime_checkable

from monitoring.event_manager import utc_now

ROOT = Path(__file__).resolve().parents[1]


@runtime_checkable
class StorageInterface(Protocol):
    def put(self, namespace: str, key: str, value: bytes, content_type: str = "application/octet-stream"): ...
    def get(self, namespace: str, key: str) -> tuple[bytes, str] | None: ...
    def delete(self, namespace: str, key: str) -> bool: ...
    def healthcheck(self) -> bool: ...

    def put_record(self, namespace: str, key: str, value: bytes): ...
    def get_record(self, namespace: str, key: str) -> bytes | None: ...


def _valid(namespace, key):
    if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", namespace) or not key or len(key) > 512
            or "\x00" in key or "\\" in key or key.startswith("/")
            or any(part in ("", ".", "..") for part in key.split("/"))):
        raise ValueError("Invalid storage namespace or key.")


class LocalSQLiteStorage:
    """Durable local adapter for development and tests."""
    production = False

    def __init__(self, path=None):
        self.path = Path(path or ROOT / "database" / "agentx_local_storage.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS storage_objects(
                namespace TEXT NOT NULL,key TEXT NOT NULL,value BLOB NOT NULL,
                content_type TEXT NOT NULL,updated_at TEXT NOT NULL,
                PRIMARY KEY(namespace,key))""")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(str(self.path), timeout=5)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def put(self, namespace, key, value, content_type="application/octet-stream"):
        _valid(namespace, key)
        if not isinstance(value, bytes):
            raise TypeError("Stored objects must be bytes.")
        with self._connect() as db:
            db.execute("""INSERT INTO storage_objects VALUES(?,?,?,?,?)
                ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value,
                content_type=excluded.content_type,updated_at=excluded.updated_at""",
                (namespace, key, value, content_type, utc_now()))

    def get(self, namespace, key):
        _valid(namespace, key)
        with self._connect() as db:
            row = db.execute("SELECT value,content_type FROM storage_objects WHERE namespace=? AND key=?",
                             (namespace, key)).fetchone()
        return (bytes(row[0]), row[1]) if row else None

    def delete(self, namespace, key):
        _valid(namespace, key)
        with self._connect() as db:
            return db.execute("DELETE FROM storage_objects WHERE namespace=? AND key=?",
                              (namespace, key)).rowcount == 1

    def put_record(self, namespace, key, value):
        self.put(namespace, key, value, "application/json")

    def get_record(self, namespace, key):
        item = self.get(namespace, key)
        return item[0] if item else None

    def healthcheck(self):
        with self._connect() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1


class PostgresStorage:
    """PostgreSQL adapter using a fresh bounded connection per operation."""
    production = True

    def __init__(self, database_url):
        if not database_url or not database_url.startswith(("postgresql://", "postgres://")):
            raise ValueError("A PostgreSQL DATABASE_URL is required.")
        self._database_url = database_url
        try:
            from psycopg_pool import ConnectionPool
        except ImportError:
            raise RuntimeError("Install psycopg_pool to use PostgreSQL storage.") from None
        self.pool = ConnectionPool(database_url, min_size=0, max_size=4, timeout=5,
                                   kwargs={"connect_timeout": 5}, open=False)
        self.pool.open(wait=False)

    @contextmanager
    def _connect(self):
        with self.pool.connection() as db:
            yield db

    def put(self, namespace, key, value, content_type="application/octet-stream"):
        _valid(namespace, key)
        with self._connect() as db:
            db.execute("""INSERT INTO agentx_storage_objects(namespace,object_key,value,content_type,updated_at)
                VALUES (%s,%s,%s,%s,now()) ON CONFLICT(namespace,object_key) DO UPDATE SET
                value=excluded.value,content_type=excluded.content_type,updated_at=now()""",
                (namespace, key, value, content_type))

    def get(self, namespace, key):
        _valid(namespace, key)
        with self._connect() as db:
            row = db.execute("SELECT value,content_type FROM agentx_storage_objects WHERE namespace=%s AND object_key=%s",
                             (namespace, key)).fetchone()
        return (bytes(row[0]), row[1]) if row else None

    def delete(self, namespace, key):
        _valid(namespace, key)
        with self._connect() as db:
            cursor = db.execute("DELETE FROM agentx_storage_objects WHERE namespace=%s AND object_key=%s",
                                (namespace, key))
            return cursor.rowcount == 1

    def put_record(self, namespace, key, value):
        self.put(namespace, key, value, "application/json")

    def get_record(self, namespace, key):
        item = self.get(namespace, key)
        return item[0] if item else None

    def healthcheck(self):
        with self._connect() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1


class S3ObjectStorage:
    """S3-compatible external object adapter. No local object persistence."""
    production = True

    def __init__(self, bucket, region=None):
        if not bucket or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("A valid object storage bucket is required.")
        import boto3
        self.bucket = bucket
        self.client = boto3.client("s3", region_name=region)

    @staticmethod
    def _key(namespace, key):
        _valid(namespace, key)
        return namespace + "/" + key

    def put(self, namespace, key, value, content_type="application/octet-stream"):
        self.client.put_object(Bucket=self.bucket, Key=self._key(namespace, key),
                               Body=value, ContentType=content_type)

    def get(self, namespace, key):
        try:
            result = self.client.get_object(Bucket=self.bucket, Key=self._key(namespace, key))
            return result["Body"].read(), result.get("ContentType", "application/octet-stream")
        except Exception as exc:
            # boto3 models missing keys as ClientError (and compatible providers
            # may expose NoSuchKey); do not hide authentication/network failures.
            try:
                from botocore.exceptions import ClientError
                if isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
                        "NoSuchKey", "404", "NotFound"):
                    return None
            except ImportError:
                pass
            raise

    def delete(self, namespace, key):
        self.client.delete_object(Bucket=self.bucket, Key=self._key(namespace, key))
        return True

    def presign_get(self, namespace, key, expires_in=300):
        if not 60 <= int(expires_in) <= 900:
            raise ValueError("Signed URL expiry must be between 60 and 900 seconds.")
        object_key = self._key(namespace, key)
        try:
            self.client.head_object(Bucket=self.bucket, Key=object_key)
        except Exception as exc:
            try:
                from botocore.exceptions import ClientError
                if isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
                    "NoSuchKey",
                    "404",
                    "NotFound",
                ):
                    raise FileNotFoundError from None
            except ImportError:
                pass
            raise
        return self.client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": object_key},
            ExpiresIn=int(expires_in))

    def put_record(self, namespace, key, value):
        self.put(namespace, key, value, "application/json")

    def get_record(self, namespace, key):
        item = self.get(namespace, key)
        return item[0] if item else None

    def healthcheck(self):
        self.client.head_bucket(Bucket=self.bucket)
        return True


class CompositeStorage:
    def __init__(self, records: StorageInterface, objects: StorageInterface):
        self.records, self.objects = records, objects
        self.production = records.production and objects.production

    def put(self, *args, **kwargs):
        return self.objects.put(*args, **kwargs)

    def get(self, *args, **kwargs):
        return self.objects.get(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self.objects.delete(*args, **kwargs)

    def put_record(self, *args, **kwargs):
        return self.records.put_record(*args, **kwargs)

    def get_record(self, *args, **kwargs):
        return self.records.get_record(*args, **kwargs)

    def healthcheck(self):
        return self.records.healthcheck() and self.objects.healthcheck()


def create_storage(*, environ=None, local_path=None):
    env = os.environ if environ is None else environ
    production = env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production"
    backend = env.get("AGENTX_STORAGE_BACKEND", "local").lower()
    if production and backend == "local":
        raise RuntimeError("Production cannot use local filesystem or SQLite storage.")
    if backend == "local":
        return LocalSQLiteStorage(local_path)
    if backend == "postgres_s3":
        return _external_storage(env.get("DATABASE_URL", ""),
                                 env.get("AGENTX_OBJECT_STORAGE_BUCKET", ""), env.get("AWS_REGION"))
    raise ValueError("AGENTX_STORAGE_BACKEND must be local or postgres_s3.")


@lru_cache(maxsize=8)
def _external_storage(database_url, bucket, region):
    """Reuse bounded PostgreSQL pools and the S3 client in warm workers."""
    return CompositeStorage(PostgresStorage(database_url), S3ObjectStorage(bucket, region))
