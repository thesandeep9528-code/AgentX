"""User and revocable session repository with local SQLite and pooled PostgreSQL."""

import os
import sqlite3
import uuid
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class UserStore:
    def __init__(self, *, environ=None, local_path=None):
        env = os.environ if environ is None else environ
        production = env.get("VERCEL") == "1" or env.get("AGENTX_ENV") == "production"
        if production:
            url = env.get("DATABASE_URL", "")
            if not url.startswith(("postgres://", "postgresql://")):
                raise RuntimeError("Production user sessions require PostgreSQL.")
            try:
                from psycopg_pool import ConnectionPool
            except ImportError:
                raise RuntimeError("Install psycopg_pool for production sessions.") from None
            self.backend = "postgres"
            self.pool = ConnectionPool(url, min_size=0, max_size=4, timeout=5,
                                       kwargs={"connect_timeout": 5}, open=False)
            self.pool.open(wait=False)
        else:
            self.backend = "sqlite"
            self.path = Path(local_path or env.get("AGENTX_USER_DB") or ROOT / "database" / "agentx_users.sqlite3")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._db() as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS agentx_users(
                        user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE IF NOT EXISTS agentx_sessions(
                        token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES agentx_users(user_id) ON DELETE CASCADE,
                        expires_at TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                    CREATE INDEX IF NOT EXISTS agentx_sessions_user_idx ON agentx_sessions(user_id);
                    CREATE INDEX IF NOT EXISTS agentx_sessions_expiry_idx ON agentx_sessions(expires_at);
                """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _connection(self):
        if self.backend == "postgres":
            with self.pool.connection() as db:
                yield db
        else:
            with self._db() as db:
                yield db

    def create_user(self, email, password_hash):
        user_id = str(uuid.uuid4())
        sql = ("INSERT INTO agentx_users(user_id,email,password_hash) VALUES (%s,%s,%s) RETURNING user_id,email"
               if self.backend == "postgres" else
               "INSERT INTO agentx_users(user_id,email,password_hash) VALUES (?,?,?)")
        with self._connection() as db:
            if self.backend == "postgres":
                row = db.execute(sql, (user_id, email, password_hash)).fetchone()
                return {"user_id": str(row[0]), "email": row[1]}
            db.execute(sql, (user_id, email, password_hash))
        return {"user_id": user_id, "email": email}

    def by_email(self, email):
        placeholder = "%s" if self.backend == "postgres" else "?"
        with self._connection() as db:
            row = db.execute(f"SELECT user_id,email,password_hash FROM agentx_users WHERE email={placeholder}",
                             (email,)).fetchone()
        if not row:
            return None
        if self.backend == "postgres":
            return {"user_id": str(row[0]), "email": row[1], "password_hash": row[2]}
        return dict(row)

    def create_session(self, token_hash, user_id, expires_at):
        placeholder = "%s" if self.backend == "postgres" else "?"
        with self._connection() as db:
            db.execute(f"INSERT INTO agentx_sessions(token_hash,user_id,expires_at) VALUES ({placeholder},{placeholder},{placeholder})",
                       (token_hash, user_id, expires_at))

    def user_for_session(self, token_hash):
        placeholder = "%s" if self.backend == "postgres" else "?"
        expiry_check = ("s.expires_at > now()" if self.backend == "postgres"
                        else "julianday(s.expires_at) > julianday('now')")
        sql = f"""SELECT u.user_id,u.email FROM agentx_sessions s JOIN agentx_users u USING(user_id)
                  WHERE s.token_hash={placeholder} AND {expiry_check}"""
        with self._connection() as db:
            row = db.execute(sql, (token_hash,)).fetchone()
        if not row:
            return None
        if self.backend == "postgres":
            return {"user_id": str(row[0]), "email": row[1]}
        return dict(row)

    def delete_session(self, token_hash):
        placeholder = "%s" if self.backend == "postgres" else "?"
        with self._connection() as db:
            db.execute(f"DELETE FROM agentx_sessions WHERE token_hash={placeholder}", (token_hash,))

    def healthcheck(self):
        with self._connection() as db:
            return db.execute("SELECT 1").fetchone()[0] == 1

    def close(self):
        if self.backend == "postgres":
            self.pool.close()


@lru_cache(maxsize=1)
def get_user_store():
    """Reuse a small process-local pool in warm workers; durable state stays in PostgreSQL."""
    return UserStore()
