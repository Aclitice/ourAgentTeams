"""Project-scoped preference records with explicit confirmation and revocation."""
import sqlite3
import uuid

from src.config import load_user_profile
from src.memory.evidence import Evidence, fingerprint


def remember(text, scope, *, origin="explicit", source=None):
    text = text.strip()
    if not 0 < len(text) <= 2000 or not scope:
        raise ValueError("Expected a scope and 1–2000 characters of preference text")
    if origin not in {"explicit", "inferred"} or (origin == "inferred" and (scope == "*" or not source)):
        raise ValueError("Inferred preferences require a project and source session")
    source = source or "cli:" + uuid.uuid4().hex
    key = fingerprint([scope, text, origin, source])
    status = "active" if origin == "explicit" else "proposed"
    with Evidence().db(True) as db:
        db.execute(
            "INSERT OR IGNORE INTO preferences(id,scope,text,origin,source,status) VALUES(?,?,?,?,?,?)",
            (key, scope, text, origin, source, status),
        )
    return key


def records(scope):
    with Evidence().db() as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(
            "SELECT * FROM preferences WHERE scope IN (?, '*') ORDER BY rowid", (scope,)
        )]


def set_status(key, status):
    if status not in {"active", "revoked"}:
        raise ValueError("Invalid preference status")
    with Evidence().db(True) as db:
        updated = db.execute(
            "UPDATE preferences SET status=? WHERE id=? AND status IN ('active','proposed')",
            (status, key),
        )
        if updated.rowcount != 1:
            raise ValueError("Preference does not exist or has been revoked")


def scoped_profile(scope):
    profile = dict(load_user_profile())
    active = [r["text"] for r in records(scope) if r["status"] == "active"]
    profile["natural_language_summary"] = "\n".join(filter(None, [
        profile.get("natural_language_summary", ""), *active
    ]))
    return profile
