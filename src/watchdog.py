"""Lightweight watchdog that monitors leader heartbeat and triggers resume.

Usage:
  python -m src.watchdog --session <session_id|latest>
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from src.config import DATA_DIR, load_config
from src.leader.monitor import check_leader_alive


def _latest_session_id() -> str | None:
    sdir = DATA_DIR / "sessions"
    if not sdir.exists():
        return None
    candidates = [p for p in sdir.glob("sess_*") if (p / "state.json").exists()]
    if not candidates:
        return None
    return sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0].name


def terminal(snapshot):
    if snapshot.get("goal"):
        return snapshot["state"] == "paused" or snapshot["goal"]["phase"] in {
            "delivered", "waiting_input", "blocked", "budget_exhausted"}
    return snapshot["state"] in {"delivered", "partial_success", "failed", "paused", "timed_out"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Leader watchdog")
    parser.add_argument("--session", default="latest", help="session id to resume when failure detected")
    args = parser.parse_args()

    cfg = load_config()
    timeout = max(int(cfg.leader.watchdog_timeout_s), 5)
    interval = max(timeout // 2, 3)

    while True:
        time.sleep(interval)

        sid = args.session if args.session != "latest" else _latest_session_id()
        if not sid:
            continue

        state_path = DATA_DIR / "sessions" / sid / "state.json"
        if not state_path.exists():
            if not check_leader_alive(timeout,sid):
                return
            continue
        snapshot = json.loads(state_path.read_text())
        if terminal(snapshot):
            return
        if check_leader_alive(timeout,sid):
            continue
        from src.evals.runner import lock
        from src.memory.evidence import Evidence
        try:
            with lock(Evidence(),sid):
                pass
        except ValueError:
            continue
        subprocess.Popen(
            [sys.executable, "-m", "src.cli.main", "resume", sid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return


if __name__ == "__main__":
    main()
