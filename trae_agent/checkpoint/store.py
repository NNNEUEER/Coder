"""Short SQLite transactions and a disposable index. No locks held across user I/O
except the per-task OS lock (released by the kernel on process death).
"""

import json
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from trae_agent.utils.constants import LOCAL_STORAGE_PATH

TTL = 7 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
 task_id TEXT PRIMARY KEY, task TEXT NOT NULL, workspace TEXT NOT NULL, config TEXT NOT NULL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL,
 status TEXT NOT NULL, phase TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 1,
 pending TEXT NOT NULL, history TEXT NOT NULL, tokens TEXT, elapsed REAL DEFAULT 0,
 error TEXT, final_result TEXT, manifest TEXT, container TEXT
);
CREATE TABLE IF NOT EXISTS steps(
 task_id TEXT REFERENCES tasks ON DELETE CASCADE, step INTEGER, response TEXT,
 state TEXT NOT NULL, reflection TEXT, error TEXT, PRIMARY KEY(task_id,step)
);
CREATE TABLE IF NOT EXISTS messages(
 task_id TEXT REFERENCES tasks ON DELETE CASCADE, step INTEGER, ordinal INTEGER,
 role TEXT, body TEXT, PRIMARY KEY(task_id,step,ordinal)
);
CREATE TABLE IF NOT EXISTS calls(
 task_id TEXT, step INTEGER, pos INTEGER, call_id TEXT NOT NULL, payload TEXT NOT NULL, assistant INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL, result TEXT, reason TEXT, binding TEXT,
 PRIMARY KEY(task_id,step,pos), UNIQUE(task_id,step,call_id),
 FOREIGN KEY(task_id,step) REFERENCES steps ON DELETE CASCADE,
 FOREIGN KEY(task_id,step,assistant) REFERENCES messages ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS approvals(
 id INTEGER PRIMARY KEY, task_id TEXT, step INTEGER, pos INTEGER,
 at REAL, decision TEXT, reason TEXT, instruction TEXT, binding TEXT,
 FOREIGN KEY(task_id,step,pos) REFERENCES calls ON DELETE CASCADE
);
"""


class Busy(RuntimeError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def directory():
    return Path(os.environ.get("CODER_STATE_DIR", LOCAL_STORAGE_PATH / "coder")).resolve()


class Store:
    def __init__(self, root=None):
        self.root = Path(root) if root else directory()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / "tasks.sqlite3"
        self.index = self.root / "undone.json"
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def new_id():
        return f"{int(time.time() * 1000)}-{uuid.uuid4()}"

    @contextmanager
    def lock(self, task_id):
        import re

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
            raise ValueError("Invalid task ID")
        with (self.root / f"{task_id}.lock").open("a+b") as handle:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise Busy(f"Task {task_id} is already in use") from exc
            yield  # closing the file releases the lock, including on Windows

    def active(self, task_id):
        try:
            with self.lock(task_id):
                return False
        except Busy:
            return True

    def get(self, task_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["status"] == "COMPLETED":
                raise ValueError(f"No unfinished task {task_id}")
            return dict(row)

    def abandon(self, task_id, expected=None):
        with self.lock(task_id), self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if (
                not row
                or row["status"] == "COMPLETED"
                or (expected is not None and expected != row["updated_at"])
            ):
                raise ValueError("Task has changed or no longer exists")
            db.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
        self._remove_lock(task_id)
        self.sync()

    def _remove_lock(self, task_id):
        # Only called after deleting the corresponding task, never for a reusable task ID.
        with suppress(PermissionError):
            (self.root / f"{task_id}.lock").unlink(missing_ok=True)

    def sync(self, *, startup=False):
        # Always read the newest committed snapshot under the SQLite writer lock,
        # so concurrent tasks cannot replace a newer index with a stale one.
        with self.transaction() as db:
            if startup:
                now = time.time()
                for row in db.execute(
                    "SELECT task_id FROM tasks WHERE expires_at<=?", (now,)
                ).fetchall():
                    try:
                        with self.lock(row[0]):
                            db.execute("DELETE FROM tasks WHERE task_id=?", (row[0],))
                        self._remove_lock(row[0])
                    except Busy:
                        continue
                for row in db.execute(
                    "SELECT task_id FROM tasks WHERE status='RUNNING'"
                ).fetchall():
                    try:
                        with self.lock(row[0]):
                            db.execute(
                                "UPDATE calls SET status='UNKNOWN' WHERE task_id=? AND status='RUNNING'",
                                (row[0],),
                            )
                            db.execute(
                                "UPDATE tasks SET status='PAUSED' WHERE task_id=?", (row[0],)
                            )
                    except Busy:
                        continue
            rows = db.execute("""
                SELECT task_id, task, workspace, config, created_at, updated_at, expires_at,
                       status, step, phase FROM tasks WHERE status!='COMPLETED'
                AND EXISTS(SELECT 1 FROM messages m WHERE m.task_id=tasks.task_id
                    AND m.step=tasks.step AND m.ordinal<0)
                ORDER BY updated_at DESC
            """)
            records = [dict(row) | {"config": json.loads(row["config"])} for row in rows]
            try:
                if json.loads(self.index.read_text("utf8")) == records:
                    return records
            except (FileNotFoundError, ValueError):
                pass
            with tempfile.NamedTemporaryFile(
                dir=self.root, delete=False, mode="w", encoding="utf8"
            ) as f:
                tmp = Path(f.name)
                try:
                    json.dump(records, f, ensure_ascii=False, indent=2, allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                    f.close()  # Windows cannot replace an open file.
                    os.replace(tmp, self.index)
                finally:
                    f.close()
                    tmp.unlink(missing_ok=True)
            return records
