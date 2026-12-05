"""CLI for reproducible experiments, calibrated publishing and reversible activation."""
import json
from pathlib import Path
from typing import Optional

import typer

from src.cli.coro import run_coro
from src.config import load_config
from src.evals.datasets import load_cases, validate_rubric
from src.evals.report import calibrate, publish, report
from src.evals.runner import author, make_run, required, run_matrix
from src.memory.evidence import Evidence

app = typer.Typer(
    help="Import datasets, grade trials, compare workers and publish evidence."
)


def show(value):
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2))


@app.command("import")
def import_dataset(file: Path, mapping: Optional[Path] = None):
    """Import JSONL/CSV. Optional mapping JSON maps header -> canonical field."""
    fields = json.loads(mapping.read_text()) if mapping else {}
    typer.echo(Evidence().save("dataset", load_cases(file, fields)))


@app.command("rubric")
def rubric(dataset: str, operation: str, author_model: str):
    """Draft an immutable rubric using the specified model."""
    typer.echo(
        run_coro(author(Evidence(), load_config(), dataset, author_model, operation))
    )


@app.command("freeze")
def freeze(dataset: str, operation: str, file: Path):
    """Freeze a manually reviewed or edited rubric JSON."""
    db = Evidence()
    if operation not in {c["operation"] for c in required(db, "dataset", dataset)}:
        raise typer.BadParameter("Unknown operation")
    typer.echo(
        db.save(
            "rubric",
            {
                "dataset": dataset,
                "operation": operation,
                "author": "human-reviewed",
                "spec": validate_rubric(json.loads(file.read_text())),
            },
        )
    )


@app.command("show")
def inspect_record(kind: str, key: str):
    show(required(Evidence(), kind, key))


@app.command("run")
def run(
    dataset: str,
    rubric: str,
    workers: str = typer.Option(..., help="Comma-separated deployment names"),
    judge: str = typer.Option(...),
    split: str = "dev",
    repeats: int = 1,
    seed: int = 19,
    jobs: int = 2,
    timeout: float = 120,
    budget: Optional[float] = None,
):
    """Create or resume the same matrix; print its ID before dispatch."""
    db, cfg = Evidence(), load_config()
    rid = make_run(
        db,
        cfg,
        dataset,
        rubric,
        [w.strip() for w in workers.split(",")],
        judge,
        split,
        repeats,
        seed,
    )
    typer.echo(rid)
    run_coro(run_matrix(db, cfg, rid, jobs, timeout, budget))
    result = report(db, rid)
    show(result)
    if result["missing"]:
        raise typer.Exit(2)


@app.command("resume")
def resume(
    run_id: str, jobs: int = 2, timeout: float = 120, budget: Optional[float] = None
):
    db = Evidence()
    run_coro(run_matrix(db, load_config(), run_id, jobs, timeout, budget))
    if report(db, run_id)["missing"]:
        raise typer.Exit(2)


@app.command("report")
def compare(run_id: str):
    show(report(Evidence(), run_id))


@app.command("calibrate")
def calibration(run_id: str, labels: Path):
    """Compare JSON array of human labels against held-out calibration judgments."""
    typer.echo(calibrate(Evidence(), run_id, json.loads(labels.read_text())))


@app.command("publish")
def release(
    run_id: str,
    project: str,
    calibration: str,
    holdout: str,
    min_cases: int = 10,
    min_success: float = 0.5,
    min_agreement: float = 0.8,
    baseline: Optional[str] = None,
    noninferiority: float = 0.02,
    min_saving: float = 0.0,
):
    typer.echo(
        publish(
            Evidence(),
            run_id,
            project,
            calibration,
            holdout,
            min_cases,
            min_success,
            min_agreement,
            baseline,
            noninferiority,
            min_saving,
        )
    )


@app.command("activate")
def activate(project: str, operation: str, snapshot: str):
    """Restore a published snapshot for its scope; 'off' clears the project override."""
    Evidence().activate(project, operation, None if snapshot == "off" else snapshot)


@app.command("route")
def explain(operation: str, project: str, skills: str = "", shadow: bool = False):
    from src.leader.policy import choose

    db = Evidence()
    worker = choose(
        load_config(),
        operation,
        skills.split(","),
        project=project,
        trace=project,
        shadow=shadow,
    )
    from src.leader.policy import routing_notice
    notice = routing_notice(db, project, operation, worker)
    result = {"selected": worker.model, "snapshot": db.current(project, operation)[0]}
    if notice:
        result["notice"] = notice
    show(result)


@app.command("trace")
def trace(trace_id: str, limit: int = 100):
    with Evidence().db() as db:
        rows = db.execute(
            "SELECT seq,at,kind,body FROM events WHERE trace=? ORDER BY seq DESC LIMIT ?",
            (trace_id, min(1000, max(1, limit))),
        ).fetchall()
    show([dict(seq=i, at=t, kind=k, detail=json.loads(b)) for i, t, k, b in rows])


@app.command("feedback")
def feedback(trace_id: str, verdict: str):
    if verdict not in ("accepted", "edited", "rejected", "undone"):
        raise typer.BadParameter("Use accepted, edited, rejected, or undone")
    Evidence().event("feedback", trace_id, {"verdict": verdict})


@app.command("backup")
def backup(file: Path):
    """Create a consistent new evidence DB backup, including active policy and budget."""
    import sqlite3

    with file.open("xb"):
        pass
    file.chmod(0o600)
    target = sqlite3.connect(file)
    try:
        with Evidence().db() as db:
            db.backup(target)
    finally:
        target.close()


@app.command("pair")
def pairwise(run_id: str, case_id: str, a: str, b: str, trial: int = 0):
    from src.evals.analysis import pair

    typer.echo(run_coro(pair(Evidence(), load_config(), run_id, case_id, a, b, trial)))


@app.command("replay")
def replay_policy(run_id: str, project: str, outcomes: Optional[Path] = typer.Option(None, "--outcomes", exists=True)):
    """Replay Leader decisions, optionally matching observed delivery outcomes (JSONL)."""
    from src.evals.analysis import replay

    db = Evidence()
    key = run_coro(replay(db, load_config(), run_id, project, outcomes))
    show({"replay": key, "summary": required(db, "replay", key)["summary"]})


@app.command("trials")
def inspect_trials(run_id: str, case_id: Optional[str] = None):
    """Emit JSONL with the candidate output, artifact and evidence for each graded trial."""
    from src.evals.runner import trials, trial_key, judgment_key

    db = Evidence()
    run = required(db, "run", run_id)
    for case, w, n in trials(run):
        if case_id is not None and case != case_id:
            continue
        key = trial_key(run, case, w, n)
        typer.echo(
            json.dumps(
                {
                    "case_id": case,
                    "worker": w,
                    "trial": n,
                    "attempt": db.get("attempt", key),
                    "judgment": db.get("judgment", judgment_key(run, key)),
                },
                ensure_ascii=False,
            )
        )


@app.command("restore")
def restore_backup(file: Path, new_home: Path):
    """Restore evidence into an unused data directory; never overwrite a live database."""
    import sqlite3
    import shutil

    if not file.is_file():
        raise typer.BadParameter("Backup does not exist")
    with sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True) as source:
        names = {
            r[0]
            for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if (
            not {"documents", "active", "events", "charges"} <= names
            or source.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        ):
            raise typer.BadParameter("Invalid evidence backup")
    dest = new_home / "data" / "evidence.sqlite3"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as output, file.open("rb") as inp:
        shutil.copyfileobj(inp, output)
    dest.chmod(0o600)
    typer.echo(str(dest))


@app.command("ledger")
def ledger(pool: str = "runtime"):
    """Show reserved/settled charges for manual reconciliation (no credentials)."""
    with Evidence().db() as db:
        rows = db.execute(
            "SELECT id,month,trace,micros,state FROM charges WHERE pool=? ORDER BY rowid DESC LIMIT 200",
            (pool,),
        ).fetchall()
    show([dict(id=k, month=m, trace=t, usd=u / 1e6, state=s) for k, m, t, u, s in rows])


@app.command("reconcile")
def reconcile(reservation: str, billed_usd: float, confirm: bool = False):
    """Set an uncertain reservation to the amount verified on the provider bill."""
    import math

    if not confirm or not math.isfinite(billed_usd) or billed_usd < 0:
        raise typer.BadParameter(
            "Verify the bill and pass --confirm with a nonnegative amount"
        )
    db = Evidence()
    with db.db(True) as conn:
        change = conn.execute(
            "UPDATE charges SET micros=?,state='reconciled' WHERE id=? AND state='held'",
            (math.ceil(billed_usd * 1e6), reservation),
        )
        if change.rowcount != 1:
            raise typer.BadParameter("Unknown or already settled reservation")


@app.command("suite")
def suite(
    file: Path,
    author_model: str,
    workers: str = typer.Option(...),
    judge: str = typer.Option(...),
    jobs: int = 2,
    repeats: int = 1,
    seed: int = 19,
    approved: Optional[Path] = None,
    timeout: float = 120,
):
    """Draft per-operation rubrics, then run all splits once an approval map is supplied."""
    db, cfg = Evidence(), load_config()
    cases = load_cases(file)
    dataset = db.save("dataset", cases)
    operations = sorted({c["operation"] for c in cases})
    versions = json.loads(approved.read_text()) if approved else {}
    if not approved:
        for operation in operations:
            versions[operation] = run_coro(
                author(db, cfg, dataset, author_model, operation)
            )
        show(versions)
        return
    if set(versions) != set(operations):
        raise typer.BadParameter("Approved rubric map must cover every operation")
    outcomes = []
    for operation in operations:
        for split in sorted({c["split"] for c in cases if c["operation"] == operation}):
            contract = required(db, "rubric", versions[operation])
            if contract["operation"] != operation:
                raise typer.BadParameter("Wrong rubric operation")
            rid = make_run(
                db,
                cfg,
                dataset,
                versions[operation],
                [w.strip() for w in workers.split(",")],
                judge,
                split,
                repeats,
                seed,
            )
            run_coro(run_matrix(db, cfg, rid, jobs, timeout))
            outcomes.append(
                {
                    "operation": operation,
                    "split": split,
                    "run": rid,
                    "missing": len(report(db, rid)["missing"]),
                }
            )
    show(outcomes)
    if any(row["missing"] for row in outcomes):
        raise typer.Exit(2)


@app.command("wizard")
def evaluation_wizard(name: str, file: Optional[Path] = None,
                      author_model: Optional[str] = typer.Option(None, "--author"),
                      workers: Optional[str] = None, judge: Optional[str] = None,
                      run: bool = typer.Option(False, "--run"),
                      project: Optional[str] = typer.Option(None, "--publish"),
                      operation: Optional[str] = None):
    """Named experiment: prepare rubrics, approve/run, review labels, publish."""
    from src.evals.workflow import wizard
    try:
        wizard(name, file, author_model, workers, judge, run, project, operation)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
