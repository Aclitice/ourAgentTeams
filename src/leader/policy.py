"""Shared, explainable policy for interactive, planned and fallback decisions."""
import os

from src.leader.roles import deployment_key, role_for
from src.memory.evidence import Evidence
from src.models.gateway import only_local, pricing, project_scope


def choose(
    cfg,
    operation,
    skills,
    *,
    importance=5,
    remaining=None,
    exclude=(),
    context=0,
    project=None,
    trace="",
    shadow=None,
):
    db = Evidence()
    pinned = os.environ.get("OURAGENTTEAMS_WORKER")
    project = project or project_scope()
    snapshot, profile = db.current(project, operation)
    cap = cfg.cost.monthly_budget_usd
    available = min(
        cap if remaining is None else remaining, db.remaining("runtime", cap)
    )
    rows = []
    for w in cfg.all_workers:
        cloud = w in cfg.workers_api
        reason = ""
        if pinned and w.model != pinned:
            reason = "manual worker override"
        elif w.model in exclude:
            reason = "excluded"
        elif w.roles and role_for(operation) not in w.roles:
            reason = "role"
        elif w.max_context < context:
            reason = "context"
        elif cloud and (only_local(cfg) or available <= 0):
            reason = "privacy/budget"
        elif cloud:
            try:
                pricing(w)
            except ValueError:
                reason = "unknown price"
        overlap = len(set(map(str.lower, skills)) & set(map(str.lower, w.strengths)))
        baseline = overlap * 3 + (
            1 if (cloud == (importance >= cfg.cost.importance_threshold_best)) else 0
        )
        evidence = profile.get("workers", {}).get(deployment_key(w, operation))
        rank = (0, 0, 0, 0, baseline)
        if evidence:
            eligible = evidence["lower"] >= profile["min_success"]
            rank = (
                1 if eligible else -1,
                -evidence["cost_per_success"] if eligible else evidence["lower"],
                evidence["lower"],
                -evidence["p95"],
                baseline,
            )
        rows.append((w, reason, baseline, rank))
    candidates = [r for r in rows if not r[1]]
    if not candidates:
        raise ValueError("No eligible workers for " + operation)
    previous = max(candidates, key=lambda r: r[2])[0]
    best = max(candidates, key=lambda r: r[3])[0]
    shadow = os.environ.get("OURAGENTTEAMS_SHADOW") == "1" if shadow is None else shadow
    selected = previous if shadow else best
    db.event(
        "route",
        trace or project,
        {
            "project": project,
            "operation": operation,
            "snapshot": snapshot,
            "selected": selected.model,
            "proposed": best.model,
            "baseline": previous.model,
            "candidates": [
                {"model": w.model, "reason": reason, "rank": rank}
                for w, reason, _, rank in rows
            ],
        },
    )
    return selected
