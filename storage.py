"""
storage.py — SQLite persistence for NextUp using parameterized queries.
"""

import json
import os
import sqlite3
import tempfile
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    import psycopg2
except ImportError:  # pragma: no cover - optional locally when using SQLite
    psycopg2 = None


def _postgres_dsn(db_path=None):
    """Return a clean libpq PostgreSQL DSN when configured for cloud deployment.

    Unit tests pass temporary paths like `unit.db` / `routes.db`; only `None`
    or `nextup*.db` names route to Postgres so local test suites stay isolated.
    """
    if psycopg2 is None:
        return None
    if db_path is not None:
        base = os.path.basename(str(db_path))
        if not base.startswith("nextup"):
            return None
    raw = (
        os.environ.get("POSTGRES_URL_NON_POOLING")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("DATABASE_URL")
        or ""
    ).strip()
    if not raw:
        return None
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    parsed = urlparse(raw)
    kept_qs = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("supa", "pgbouncer")]
    if not any(k == "sslmode" for k, _ in kept_qs):
        kept_qs.append(("sslmode", "require"))
    return urlunparse(parsed._replace(query=urlencode(kept_qs)))

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,
    subject         TEXT    NOT NULL DEFAULT '',
    deadline        TEXT    NOT NULL,
    deadline_time   TEXT,
    difficulty      INTEGER NOT NULL,
    estimated_hours REAL    NOT NULL DEFAULT 1.0,
    task_type       TEXT    NOT NULL DEFAULT 'other',
    completed       INTEGER NOT NULL DEFAULT 0,
    completed_at    TEXT
);
CREATE TABLE IF NOT EXISTS deleted_tasks (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,
    subject         TEXT    NOT NULL DEFAULT '',
    deadline        TEXT    NOT NULL,
    deadline_time   TEXT,
    difficulty      INTEGER NOT NULL,
    estimated_hours REAL    NOT NULL DEFAULT 1.0,
    task_type       TEXT    NOT NULL DEFAULT 'other',
    completed       INTEGER NOT NULL DEFAULT 0,
    completed_at    TEXT,
    deleted_at      TEXT    NOT NULL DEFAULT ''
);
"""


PG_TASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS nextup_tasks (
    owner_key       TEXT             NOT NULL,
    id              INTEGER          NOT NULL,
    name            TEXT             NOT NULL,
    subject         TEXT             NOT NULL DEFAULT '',
    deadline        TEXT             NOT NULL,
    deadline_time   TEXT,
    difficulty      INTEGER          NOT NULL,
    estimated_hours DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    task_type       TEXT             NOT NULL DEFAULT 'other',
    completed       INTEGER          NOT NULL DEFAULT 0,
    completed_at    TEXT,
    PRIMARY KEY (owner_key, id)
);
CREATE TABLE IF NOT EXISTS nextup_deleted_tasks (
    owner_key       TEXT             NOT NULL,
    id              INTEGER          NOT NULL,
    name            TEXT             NOT NULL,
    subject         TEXT             NOT NULL DEFAULT '',
    deadline        TEXT             NOT NULL,
    deadline_time   TEXT,
    difficulty      INTEGER          NOT NULL,
    estimated_hours DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    task_type       TEXT             NOT NULL DEFAULT 'other',
    completed       INTEGER          NOT NULL DEFAULT 0,
    completed_at    TEXT,
    deleted_at      TEXT             NOT NULL DEFAULT '',
    PRIMARY KEY (owner_key, id)
);
"""


class TaskStore:
    """SQLite / Supabase PostgreSQL task repository with parameterized queries."""

    def __init__(self, db_path=None):
        if db_path is None:
            app_dir = os.path.dirname(os.path.abspath(__file__))
            if os.environ.get("VERCEL") or not os.access(app_dir, os.W_OK):
                db_path = os.path.join(tempfile.gettempdir(), "nextup.db")
            else:
                db_path = os.path.join(app_dir, "nextup.db")
        self.db_path = db_path
        self._pg_dsn = _postgres_dsn(db_path)
        self._owner = os.path.splitext(os.path.basename(str(db_path)))[0] or "nextup"
        if self._pg_dsn:
            self._pg_conn = None
            self._pg_connect()
            self._pg_exec(PG_TASK_SCHEMA, commit=True)
            self._fresh = False
            print(f"[NextUp] connected to Supabase PostgreSQL ({self._owner})")
        else:
            # check_same_thread=False allows Flask worker threads to share the connection.
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._fresh = self._is_fresh_database()
            self._conn.executescript(SCHEMA)
            self._conn.commit()
            if self._fresh:
                print(f"[NextUp] new database created at {os.path.basename(db_path)}")

    def _pg_connect(self):
        if self._pg_conn is not None:
            try:
                self._pg_conn.close()
            except Exception:
                pass
        self._pg_conn = psycopg2.connect(self._pg_dsn)

    def _pg_exec(self, sql, params=(), fetch=None, commit=False):
        for attempt in range(2):
            try:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, params)
                    res = None
                    if fetch == "one":
                        res = cur.fetchone()
                    elif fetch == "all":
                        res = cur.fetchall()
                if commit:
                    self._pg_conn.commit()
                return res
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                if attempt == 1:
                    raise
                self._pg_connect()

    def _is_fresh_database(self):
        """True only if the tasks table does not exist yet. O(1)."""
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'tasks'")
        return cur.fetchone()[0] == 0

    def next_id(self) -> int:
        """Return 1 + max stored id across active and deleted tasks (or 1 if empty). O(log n)."""
        if self._pg_dsn:
            row = self._pg_exec(
                "SELECT MAX(m) FROM ("
                "  SELECT MAX(id) AS m FROM nextup_tasks WHERE owner_key = %s "
                "  UNION ALL "
                "  SELECT MAX(id) AS m FROM nextup_deleted_tasks WHERE owner_key = %s"
                ") t",
                (self._owner, self._owner),
                fetch="one",
            )
            return (row[0] or 0) + 1
        cur = self._conn.execute(
            "SELECT MAX(m) FROM ("
            "  SELECT MAX(id) AS m FROM tasks "
            "  UNION ALL "
            "  SELECT MAX(id) AS m FROM deleted_tasks"
            ")"
        )
        top = cur.fetchone()[0]
        return (top or 0) + 1

    def load_tasks(self):
        """Load all task rows as dicts for Task.from_dict(). O(n)."""
        if self._pg_dsn:
            rows = self._pg_exec(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM nextup_tasks WHERE owner_key = %s ORDER BY id",
                (self._owner,),
                fetch="all",
            )
        else:
            rows = self._conn.execute(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM tasks ORDER BY id").fetchall()
        return [{"id": r[0], "name": r[1], "subject": r[2],
                 "deadline": r[3], "deadline_time": r[4],
                 "difficulty": r[5], "estimated_hours": r[6],
                 "task_type": r[7], "completed": bool(r[8]),
                 "completed_at": r[9]} for r in rows]

    def upsert(self, task):
        """Insert or update one task row (parameterized). O(1)."""
        if self._pg_dsn:
            self._pg_exec(
                "INSERT INTO nextup_tasks (owner_key, id, name, subject, deadline, "
                "                          deadline_time, difficulty, estimated_hours, "
                "                          task_type, completed, completed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT(owner_key, id) DO UPDATE SET "
                "  name=EXCLUDED.name, subject=EXCLUDED.subject, "
                "  deadline=EXCLUDED.deadline, deadline_time=EXCLUDED.deadline_time, "
                "  difficulty=EXCLUDED.difficulty, "
                "  estimated_hours=EXCLUDED.estimated_hours, "
                "  task_type=EXCLUDED.task_type, completed=EXCLUDED.completed, "
                "  completed_at=EXCLUDED.completed_at",
                (self._owner, task.id, task.name, task.subject, task.deadline_str(),
                 task.deadline_time, task.difficulty, task.estimated_hours,
                 task.task_type, 1 if task.completed else 0, task.completed_at),
                commit=True,
            )
            return
        self._conn.execute(
            "INSERT INTO tasks (id, name, subject, deadline, deadline_time, "
            "                   difficulty, estimated_hours, task_type, "
            "                   completed, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  name=excluded.name, subject=excluded.subject, "
            "  deadline=excluded.deadline, deadline_time=excluded.deadline_time, "
            "  difficulty=excluded.difficulty, "
            "  estimated_hours=excluded.estimated_hours, "
            "  task_type=excluded.task_type, completed=excluded.completed, "
            "  completed_at=excluded.completed_at",
            (task.id, task.name, task.subject, task.deadline_str(),
             task.deadline_time, task.difficulty, task.estimated_hours,
             task.task_type, 1 if task.completed else 0, task.completed_at))
        self._conn.commit()

    def delete(self, task_id):
        """Delete one task row by primary key (parameterized). O(1)."""
        if self._pg_dsn:
            self._pg_exec(
                "DELETE FROM nextup_tasks WHERE owner_key = %s AND id = %s",
                (self._owner, task_id),
                commit=True,
            )
            return
        self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        self._conn.commit()

    def save_deleted(self, task, deleted_at=""):
        """Store a deleted task in the deleted_tasks table for later restore. O(1)."""
        if self._pg_dsn:
            self._pg_exec(
                "INSERT INTO nextup_deleted_tasks (owner_key, id, name, subject, deadline, "
                "                                  deadline_time, difficulty, estimated_hours, "
                "                                  task_type, completed, completed_at, deleted_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT(owner_key, id) DO UPDATE SET "
                "  name=EXCLUDED.name, subject=EXCLUDED.subject, "
                "  deadline=EXCLUDED.deadline, deadline_time=EXCLUDED.deadline_time, "
                "  difficulty=EXCLUDED.difficulty, "
                "  estimated_hours=EXCLUDED.estimated_hours, "
                "  task_type=EXCLUDED.task_type, completed=EXCLUDED.completed, "
                "  completed_at=EXCLUDED.completed_at, deleted_at=EXCLUDED.deleted_at",
                (self._owner, task.id, task.name, task.subject, task.deadline_str(),
                 task.deadline_time, task.difficulty, task.estimated_hours,
                 task.task_type, 1 if task.completed else 0, task.completed_at,
                 deleted_at),
                commit=True,
            )
            return
        self._conn.execute(
            "INSERT INTO deleted_tasks (id, name, subject, deadline, deadline_time, "
            "                           difficulty, estimated_hours, task_type, "
            "                           completed, completed_at, deleted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  name=excluded.name, subject=excluded.subject, "
            "  deadline=excluded.deadline, deadline_time=excluded.deadline_time, "
            "  difficulty=excluded.difficulty, "
            "  estimated_hours=excluded.estimated_hours, "
            "  task_type=excluded.task_type, completed=excluded.completed, "
            "  completed_at=excluded.completed_at, deleted_at=excluded.deleted_at",
            (task.id, task.name, task.subject, task.deadline_str(),
             task.deadline_time, task.difficulty, task.estimated_hours,
             task.task_type, 1 if task.completed else 0, task.completed_at,
             deleted_at))
        self._conn.commit()

    def load_deleted(self):
        """Load all deleted task rows ordered most recently deleted first. O(n)."""
        if self._pg_dsn:
            rows = self._pg_exec(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM nextup_deleted_tasks WHERE owner_key = %s "
                "ORDER BY deleted_at DESC, id DESC",
                (self._owner,),
                fetch="all",
            )
        else:
            rows = self._conn.execute(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM deleted_tasks ORDER BY deleted_at DESC, id DESC").fetchall()
        return [{"id": r[0], "name": r[1], "subject": r[2],
                 "deadline": r[3], "deadline_time": r[4],
                 "difficulty": r[5], "estimated_hours": r[6],
                 "task_type": r[7], "completed": bool(r[8]),
                 "completed_at": r[9]} for r in rows]

    def pop_deleted(self, task_id):
        """Load and remove one deleted task row by id. Returns dict or None. O(1)."""
        if self._pg_dsn:
            r = self._pg_exec(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM nextup_deleted_tasks WHERE owner_key = %s AND id = %s",
                (self._owner, task_id),
                fetch="one",
            )
            if r is None:
                return None
            self._pg_exec(
                "DELETE FROM nextup_deleted_tasks WHERE owner_key = %s AND id = %s",
                (self._owner, task_id),
                commit=True,
            )
        else:
            cur = self._conn.execute(
                "SELECT id, name, subject, deadline, deadline_time, difficulty, "
                "       estimated_hours, task_type, completed, completed_at "
                "FROM deleted_tasks WHERE id = ?", (task_id,))
            r = cur.fetchone()
            if r is None:
                return None
            self._conn.execute("DELETE FROM deleted_tasks WHERE id = ?", (task_id,))
            self._conn.commit()
        return {"id": r[0], "name": r[1], "subject": r[2],
                "deadline": r[3], "deadline_time": r[4],
                "difficulty": r[5], "estimated_hours": r[6],
                "task_type": r[7], "completed": bool(r[8]),
                "completed_at": r[9]}

    def remove_deleted(self, task_id):
        """Delete one row from deleted_tasks without returning it. O(1)."""
        if self._pg_dsn:
            self._pg_exec(
                "DELETE FROM nextup_deleted_tasks WHERE owner_key = %s AND id = %s",
                (self._owner, task_id),
                commit=True,
            )
            return
        self._conn.execute("DELETE FROM deleted_tasks WHERE id = ?", (task_id,))
        self._conn.commit()

    def close(self):
        """Close the database connection."""
        if self._pg_dsn:
            if self._pg_conn is not None:
                self._pg_conn.close()
        else:
            self._conn.close()

    def migrate_from_json(self, json_path):
        """One-time import of legacy tasks.json on fresh SQLite startup. O(n)."""
        if not os.path.exists(json_path):
            return 0
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[NextUp] could not read tasks.json for migration: {exc}")
            return 0
        imported = 0
        for entry in data.get("tasks", []):
            cur = self._conn.execute(
                "SELECT 1 FROM tasks WHERE id = ?", (entry["id"],))
            if cur.fetchone() is not None:
                continue
            self._conn.execute(
                "INSERT INTO tasks (id, name, subject, deadline, "
                "                   deadline_time, difficulty, "
                "                   estimated_hours, task_type, "
                "                   completed, completed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry["id"], entry["name"], entry.get("subject", ""),
                 entry["deadline"], entry.get("deadline_time"),
                 entry["difficulty"], entry.get("estimated_hours", 1.0),
                 entry.get("task_type", "other"),
                 1 if entry.get("completed") else 0,
                 entry.get("completed_at")))
            imported += 1
        self._conn.commit()
        if imported:
            print(f"[NextUp] migrated {imported} task(s) from tasks.json "
                  "(the file is kept as a backup)")
        return imported


USER_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT    NOT NULL UNIQUE,
    name        TEXT    NOT NULL,
    program     TEXT    NOT NULL DEFAULT '',
    year_level  TEXT    NOT NULL DEFAULT '',
    pw_hash     TEXT    NOT NULL
);
"""


PG_USER_SCHEMA = """
CREATE TABLE IF NOT EXISTS nextup_users (
    id          SERIAL  PRIMARY KEY,
    username    TEXT    NOT NULL UNIQUE,
    name        TEXT    NOT NULL,
    program     TEXT    NOT NULL DEFAULT '',
    year_level  TEXT    NOT NULL DEFAULT '',
    pw_hash     TEXT    NOT NULL
);
"""


class UserStore:
    """SQLite / Supabase PostgreSQL persistence for student accounts."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._pg_dsn = _postgres_dsn(db_path)
        if self._pg_dsn:
            self._pg_conn = None
            self._pg_connect()
            self._pg_exec(PG_USER_SCHEMA, commit=True)
        else:
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.executescript(USER_SCHEMA)
            self._conn.commit()

    def _pg_connect(self):
        if self._pg_conn is not None:
            try:
                self._pg_conn.close()
            except Exception:
                pass
        self._pg_conn = psycopg2.connect(self._pg_dsn)

    def _pg_exec(self, sql, params=(), fetch=None, commit=False):
        for attempt in range(2):
            try:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, params)
                    res = None
                    if fetch == "one":
                        res = cur.fetchone()
                    elif fetch == "all":
                        res = cur.fetchall()
                if commit:
                    self._pg_conn.commit()
                return res
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                if attempt == 1:
                    raise
                self._pg_connect()

    def create_user(self, name, program, year_level, pw_hash):
        """Insert a new student account; raises ValueError if username exists."""
        clean_name = name.strip()
        username = clean_name.lower()
        if self._pg_dsn:
            existing = self._pg_exec(
                "SELECT id FROM nextup_users WHERE username = %s",
                (username,),
                fetch="one",
            )
            if existing is not None:
                raise ValueError("An account with that name already exists.")
            row = self._pg_exec(
                "INSERT INTO nextup_users (username, name, program, year_level, pw_hash) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (username, clean_name, program.strip(), year_level.strip(), pw_hash),
                fetch="one",
                commit=True,
            )
            return self.get_by_id(row[0])
        existing = self._conn.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()
        if existing is not None:
            raise ValueError("An account with that name already exists.")
        cur = self._conn.execute(
            "INSERT INTO users (username, name, program, year_level, pw_hash) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, clean_name, program.strip(), year_level.strip(), pw_hash),
        )
        self._conn.commit()
        return self.get_by_id(cur.lastrowid)

    def authenticate(self, name):
        """Return (user_dict, pw_hash) for case-insensitive name, or (None, None)."""
        username = name.strip().lower()
        if self._pg_dsn:
            row = self._pg_exec(
                "SELECT id, name, program, year_level, pw_hash "
                "FROM nextup_users WHERE username = %s",
                (username,),
                fetch="one",
            )
        else:
            row = self._conn.execute(
                "SELECT id, name, program, year_level, pw_hash FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        if row is None:
            return None, None
        return {
            "id": row[0],
            "name": row[1],
            "program": row[2],
            "yearLevel": row[3],
        }, row[4]

    def get_by_id(self, user_id):
        """Return user dict by id, or None."""
        if self._pg_dsn:
            row = self._pg_exec(
                "SELECT id, name, program, year_level FROM nextup_users WHERE id = %s",
                (user_id,),
                fetch="one",
            )
        else:
            row = self._conn.execute(
                "SELECT id, name, program, year_level FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "program": row[2],
            "yearLevel": row[3],
        }

    def close(self):
        if self._pg_dsn:
            if self._pg_conn is not None:
                self._pg_conn.close()
        else:
            self._conn.close()
