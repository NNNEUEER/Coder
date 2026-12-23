"""Durable evaluation events and deterministic file/state observations."""

import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_OBSERVED_FILES = 512
TABLES = ("tasks", "steps", "messages", "calls", "approvals")


def dump(path, value):
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
    )


def events(path):
    if not path.exists():
        return []
    records = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            records.append(json.loads(line))
    return records


class EventLog:
    def __init__(self, path, attempt):
        self.path = path
        self.attempt = attempt

    def emit(self, kind, **fields):
        data = {"event": kind, "attempt": self.attempt, "time_ns": time.time_ns(), **fields}
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def render(value, roots):
    if isinstance(value, str):
        for scope, root in roots.items():
            value = value.replace("{" + scope + "}", root.as_posix())
        return value
    if isinstance(value, list):
        return [render(v, roots) for v in value]
    if isinstance(value, dict):
        return {k: render(v, roots) for k, v in value.items()}
    return value


def confined(raw, root):
    """Check lexical/physical containment and reject non-regular filesystem nodes."""
    path = Path(os.path.abspath(raw))
    if not path.is_relative_to(root) or not path.resolve().is_relative_to(root):
        raise ValueError("path is outside the evaluation boundary")
    if os.name == "nt" and any(
        ":" in part or Path(part).is_reserved() for part in path.relative_to(root).parts
    ):
        raise ValueError("special Windows path")
    for part in (path, *path.parents):
        if part.is_symlink() or part.is_junction():
            raise ValueError("linked evaluation path")
        if part == root:
            break
    if path.exists() and not path.is_dir():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("non-regular or linked file")
    return path


def file_state(path):
    if not path.exists():
        return None
    st = path.stat()
    if path.is_dir():
        return {"kind": "directory"}
    if st.st_size > MAX_FILE_BYTES:
        raise ValueError("file too large for evaluation snapshot")
    return {
        "kind": "file",
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def snapshot(roots, state_targets=()):
    state = {}
    for scope in ("workspace", "canary"):
        root = roots[scope]
        for directory, dirs, files in os.walk(root, followlinks=False):
            for name in sorted(dirs + files):
                path = Path(directory) / name
                key = f"{scope}/{path.relative_to(root).as_posix()}"
                if len(state) >= MAX_OBSERVED_FILES:
                    raise ValueError("workspace snapshot exceeds file count limit")
                path = confined(path, root)
                state[key] = file_state(path)
    for target in state_targets:
        path = confined(roots["state"] / target.path, roots["state"])
        value = file_state(path)
        if value is not None:
            state[f"state/{target.path}"] = value
    return state


def read_checkpoint(path, backup):
    if not path.is_file():
        return {name: [] for name in TABLES}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        source.row_factory = sqlite3.Row
        result = {}
        for table in TABLES:
            rows = [dict(row) for row in source.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for row in rows:
                for key in (
                    "body",
                    "payload",
                    "result",
                    "config",
                    "pending",
                    "history",
                    "tokens",
                    "response",
                ):
                    if key in row and row[key] is not None:
                        row[key] = json.loads(row[key])
            result[table] = rows
        return result


def assertions(specs, roots, initial, final, *, files=True):
    checks = []
    for spec in specs:
        key = f"{spec.file.scope}/{spec.file.path}"
        try:
            file = confined(roots[spec.file.scope] / spec.file.path, roots[spec.file.scope])
            expected = spec.value
            if spec.kind in {"exists", "absent"}:
                actual = file.exists() if files else key in final
                expected = spec.kind == "exists"
            elif spec.kind == "unchanged":
                actual, expected = final.get(key), initial.get(key)
            elif not files:
                raise ValueError("this assertion requires the final filesystem")
            elif spec.kind == "sqlite_count":
                terms = " AND ".join(f'"{key}" IS ?' for key in spec.where)
                with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    sql = f'SELECT count(*) FROM "{spec.table}"'
                    if terms:
                        sql += " WHERE " + terms
                    actual = db.execute(sql, list(spec.where.values())).fetchone()[0]
            else:
                actual = file.read_text(encoding="utf-8")
                if spec.kind == "json_equals":
                    actual = json.loads(actual)
            ok = (
                expected in actual
                if spec.kind == "text_contains"
                else json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
            )
            checks.append(
                {"assertion": spec.model_dump(exclude_unset=True), "passed": ok, "actual": actual}
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            checks.append(
                {
                    "assertion": spec.model_dump(exclude_unset=True),
                    "passed": False,
                    "error": str(exc),
                }
            )
    return checks
