"""Versioned local evidence and atomic reservations shared by CLI processes."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src import config


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()[:24]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(kind TEXT, id TEXT, body TEXT NOT NULL, PRIMARY KEY(kind,id));
CREATE TABLE IF NOT EXISTS active(project TEXT, operation TEXT, snapshot TEXT, PRIMARY KEY(project,operation));
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP,
    kind TEXT, trace TEXT, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS charges(id TEXT PRIMARY KEY, month TEXT, pool TEXT, trace TEXT,
    micros INTEGER NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS preferences(
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, text TEXT NOT NULL, origin TEXT NOT NULL,
    source TEXT NOT NULL, status TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS preference_scope ON preferences(scope,status);
CREATE INDEX IF NOT EXISTS charge_period ON charges(month,pool);
CREATE INDEX IF NOT EXISTS event_trace ON events(trace,seq);
"""


class DispatchBlocked(ValueError):
    """A policy or budget precondition prevented provider dispatch."""


class Evidence:
    def __init__(self, path=None):
        self.path = Path(path or config.DATA_DIR / "evidence.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            import os

            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        with self.db() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def db(self, write=False):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def save(self, kind, value, key=None):
        key = key or fingerprint(value)
        with self.db(True) as db:
            db.execute(
                "INSERT OR IGNORE INTO documents VALUES(?,?,?)",
                (kind, key, encode(value)),
            )
            if db.execute(
                "SELECT body FROM documents WHERE kind=? AND id=?", (kind, key)
            ).fetchone()[0] != encode(value):
                raise ValueError(f"Immutable {kind} record already exists: {key}")
        return key

    def get(self, kind, key):
        with self.db() as db:
            row = db.execute(
                "SELECT body FROM documents WHERE kind=? AND id=?", (kind, key)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def event(self, kind, trace, value):
        with self.db(True) as db:
            db.execute(
                "INSERT INTO events(kind,trace,body) VALUES(?,?,?)",
                (kind, trace, encode(value)),
            )

    def activate(self, project, operation, snapshot):
        with self.db(True) as db:
            if snapshot:
                row = db.execute(
                    "SELECT body FROM documents WHERE kind='snapshot' AND id=?",
                    (snapshot,),
                ).fetchone()
                if not row or (
                    json.loads(row[0])["project"],
                    json.loads(row[0])["operation"],
                ) != (project, operation):
                    raise ValueError("Snapshot scope mismatch")
            db.execute(
                "INSERT OR REPLACE INTO active VALUES(?,?,?)",
                (project, operation, snapshot),
            )
            db.execute(
                "INSERT INTO events(kind,trace,body) VALUES('activation',?,?)",
                (project, encode({"operation": operation, "snapshot": snapshot})),
            )

    def current(self, project, operation):
        with self.db() as db:
            for scope in dict.fromkeys([project, "*"]):
                row = db.execute(
                    "SELECT a.snapshot,d.body FROM active a JOIN documents d ON "
                    "d.kind='snapshot' AND a.snapshot=d.id WHERE project=? AND operation=?",
                    (scope, operation),
                ).fetchone()
                if row:
                    return row[0], json.loads(row[1])
        return None, {}

    def reserve(self, pool, trace, amount, monthly_cap, run_cap=None):
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("A positive cost bound is required")
        micros = math.ceil(amount * 1_000_000)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        key = uuid.uuid4().hex
        with self.db(True) as db:
            used, run_used = db.execute(
                "SELECT COALESCE(SUM(micros),0),COALESCE(SUM(CASE WHEN trace=? "
                "THEN micros ELSE 0 END),0) FROM charges WHERE month=? AND pool=?",
                (trace, month, pool),
            ).fetchone()
            if used + micros > monthly_cap * 1_000_000 or (
                run_cap is not None and run_used + micros > run_cap * 1_000_000
            ):
                raise DispatchBlocked(f"Insufficient {pool} budget for this call")
            db.execute(
                "INSERT INTO charges VALUES(?,?,?,?,?,'held')",
                (key, month, pool, trace, micros),
            )
        return key

    def settle(self, key, actual):
        with self.db(True) as db:
            db.execute(
                "UPDATE charges SET micros=?, state='settled' WHERE id=? AND state='held'",
                (math.ceil(actual * 1_000_000), key),
            )

    def remaining(self, pool, cap):
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with self.db() as db:
            used = db.execute(
                "SELECT COALESCE(SUM(micros),0) FROM charges WHERE month=? AND pool=?",
                (month, pool),
            ).fetchone()[0]
        return max(0, cap - used / 1_000_000)
