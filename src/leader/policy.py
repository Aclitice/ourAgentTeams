"""Shared, explainable policy for interactive, planned and fallback decisions."""
import os

from src.leader.roles import deployment_key, role_for, catalog
from src.memory.evidence import Evidence
from src.models.gateway import only_local, pricing, project_scope


class QualityBlocked(ValueError):
    pass


def writes_files(operation):
    return "write_draft" in catalog()[0][role_for(operation)]["tools"]


def evidence_status(profile, operation, entry):
    evidence = profile.get("workers", {}).get(deployment_key(entry, operation))
    if evidence is None:
        return "unmeasured"
    if evidence["lower"] >= profile["min_success"] and evidence.get("cost_per_success") is not None:
        return "qualified"
    return "below_threshold"


def routing_notice(db, project, operation, entry):
    snapshot, profile = db.current(project, operation)
    status = evidence_status(profile, operation, entry)
    if status == "qualified":
        return ""
    if writes_files(operation):
        return "首次运行：尚无已发布能力快照，仅按角色与显式文件授权执行；质量尚未验证。" if not snapshot else ""
    reason = "当前部署版本尚未评测" if status == "unmeasured" else "当前部署的已发布评测未达质量或成本门槛"
    return f"纯文本降级：{reason}，本次结果不视为经验证的可靠交付。"


def write_gate_active(db, project):
    """Once a scope publishes evidence, unmeasured write operations stay closed.

    A role alias or newly registered operation must not reopen cold-start access.
    Scores still come exclusively from that operation's own snapshot.
    """
    with db.db() as connection:
        return connection.execute(
            "SELECT 1 FROM active WHERE project IN (?, '*') AND snapshot IS NOT NULL AND snapshot != '' LIMIT 1",
            (project,),
        ).fetchone() is not None


def enforce_write_gate(db, project, operation, entry, trace=""):
    if not writes_files(operation):
        return
    snapshot, profile = db.current(project,operation)
    if write_gate_active(db, project):
        if evidence_status(profile, operation, entry) != "qualified":
            reason = f"{operation}: no qualifying published evidence for {entry.model}"
            db.event("write_blocked", trace or project, {
                "project": project, "operation": operation, "snapshot": snapshot,
                "worker": entry.model, "deployment": deployment_key(entry, operation), "reason": reason,
            })
            raise QualityBlocked(reason)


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
    write_gated = writes_files(operation) and write_gate_active(db, project)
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
        elif cloud and only_local(cfg):
            reason = "privacy/budget"
        elif cloud:
            try:
                rates = pricing(w)
                if available <= 0 and any(rates):
                    reason = "privacy/budget"
            except ValueError:
                reason = "unknown price"
        overlap = len(set(map(str.lower, skills)) & set(map(str.lower, w.strengths)))
        baseline = overlap * 3 + (
            1 if (cloud == (importance >= cfg.cost.importance_threshold_best)) else 0
        )
        evidence = profile.get("workers", {}).get(deployment_key(w, operation))
        rank = (0, 0, 0, 0, baseline)
        if write_gated and not reason:
            if evidence_status(profile, operation, w) != "qualified":
                reason = "published write quality gate"
        if evidence:
            eligible = evidence_status(profile, operation, w) == "qualified"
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
        db.event("route_blocked",trace or project,{"operation":operation,"snapshot":snapshot,
                 "candidates":{w.model:reason for w,reason,_,_ in rows}})
        if write_gated:
            raise QualityBlocked("写入已暂停：没有满足资格及已发布质量门槛的 Worker")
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
            "degraded": not writes_files(operation) and evidence_status(profile, operation, selected) != "qualified",
            "evidence_status": evidence_status(profile, operation, selected),
            "notice": routing_notice(db, project, operation, selected),
            "proposed": best.model,
            "baseline": previous.model,
            "candidates": [
                {"model": w.model, "deployment": deployment_key(w, operation),
                 "evidence_status": evidence_status(profile, operation, w), "reason": reason, "rank": rank}
                for w, reason, _, rank in rows
            ],
        },
    )
    return selected
