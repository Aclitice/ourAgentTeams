"""CLI entry point: all user-facing commands for ourAgentTeams."""

from __future__ import annotations

import datetime
import os
import subprocess
import sys
import time
from getpass import getpass
from typing import Any, Optional

import typer
from rich.prompt import Confirm, Prompt

from src.evals.cli import app as eval_app
from src.memory import preferences
from src.models.gateway import adapter, project_scope
from src.cli.coro import run_coro as _run
from src.cli.display import (
    console, cost_panel, create_progress, header_panel,
    model_report_table, privacy_result, savings_panel,
    subtask_tree, workers_table,
)
from src.config import (
    AppConfig, DATA_DIR, WorkerEntry, load_config, load_models_profile,
    load_user_profile, save_config,
)
from src.cost.calculator import CostTracker
from src.leader.orchestrator import Orchestrator
from src.memory.task_history import list_tasks
from src.memory.capability_store import get_all_verdicts, get_savings_suggestions
from src.models.local_model import OllamaWorker

app = typer.Typer(
    name="ourAgentTeams",
    help="ourAgentTeams — local LLM Leader orchestrates your AI workforce.",
)

leader_app = typer.Typer(help="Leader model management")
config_app = typer.Typer(help="Worker model & API key management")
profile_app = typer.Typer(help="User preference management")
report_app = typer.Typer(help="Performance reports")
sessions_app = typer.Typer(help="Session management")

app.add_typer(eval_app,name="eval")
app.add_typer(leader_app, name="leader")
app.add_typer(config_app, name="config")
app.add_typer(profile_app, name="profile")
app.add_typer(report_app, name="report")
app.add_typer(sessions_app, name="sessions")


@app.callback(invoke_without_command=True)
def _default_command(ctx: typer.Context) -> None:
    """With no subcommand, open dual-mode interactive session (Single + Team)."""
    if ctx.invoked_subcommand is None:
        if not sys.stdin.isatty():
            console.print(
                "[yellow]非交互式环境：请使用 [bold]ouragentteams start \"…\"[/bold] "
                "或 [bold]ouragentteams --help[/bold][/yellow]"
            )
            raise typer.Exit(1)
        from src.cli.interactive import run_interactive

        run_interactive()
        raise typer.Exit(0)


async def _progress_callback(event: str, data: dict[str, Any]) -> None:
    """Display events from the Orchestrator."""
    if event == "state":
        state = data.get("state", "")
        state_labels = {
            "privacy_scan": "[Privacy] Scanning for sensitive information...",
            "analysis": "[Analysis] Leader is analyzing the task...",
            "planning": "[Planning] Decomposing into subtasks...",
            "executing": "[Executing] Running subtasks...",
            "reviewing": "[Reviewing] Leader is reviewing results...",
            "integrating": "[Integrating] Merging final output...",
            "delivered": "[Delivered] Task complete!",
            "failed": "[Failed] Task execution failed.",
        }
        label = state_labels.get(state, f"[{state}]")
        if state == "delivered":
            console.print(f"\n[green bold]{label}[/green bold]")
            cost_data = data.get("cost", {})
            if cost_data:
                console.print(cost_panel(cost_data))
        elif state == "failed":
            console.print(f"\n[red bold]{label}[/red bold]")
        else:
            console.print(f"\n{label}")

    elif event == "privacy":
        console.print(privacy_result(data.get("has_sensitive", False), data.get("entity_count", 0)))

    elif event == "plan":
        console.print(f"\n[bold]Analysis:[/bold] {data.get('analysis', '')}")
        console.print(f"Decomposed into [cyan]{data.get('subtask_count', 0)}[/cyan] subtasks")

    elif event == "assignment":
        assignments = data.get("assignments", [])
        tree_data = [
            {"id": a["id"], "title": a.get("title", a["id"]), "model": a.get("model", "?"), "status": "pending"}
            for a in assignments
        ]
        console.print(subtask_tree(tree_data))

    elif event == "routing_notice":
        console.print(data["notice"], style="yellow", markup=False)

    elif event == "subtask_start":
        sid = data.get("subtask_id", "?")
        model = data.get("model", "?")
        retry = data.get("retry", 0)
        retry_text = f" (retry #{retry})" if retry > 0 else ""
        console.print(f"  [yellow]>>>[/yellow] {sid} -> [cyan]{model}[/cyan]{retry_text}")

    elif event == "subtask_done":
        sid = data.get("subtask_id", "?")
        model = data.get("model", "?")
        tokens = data.get("tokens", 0)
        cost = data.get("cost", 0.0)
        elapsed = data.get("elapsed_s", 0.0)
        console.print(f"  [green]OK[/green]  {sid} ({model}) — {tokens} tokens, ${cost:.4f}, {elapsed:.1f}s")

    elif event == "subtask_error":
        sid = data.get("subtask_id", "?")
        error = data.get("error", "unknown")
        retry = data.get("retry", 0)
        console.print(f"  [red]ERR[/red] {sid} — {error} (attempt {retry})")

    elif event == "failover":
        sid = data.get("subtask_id", "?")
        new_model = data.get("new_model", "?")
        console.print(f"  [yellow]FAILOVER[/yellow] {sid} -> [cyan]{new_model}[/cyan]")

    elif event == "review":
        sid = data.get("subtask_id", "?")
        score = data.get("score", 0)
        passed = data.get("passed", True)
        icon = "[green]PASS[/green]" if passed else "[red]FAIL[/red]"
        console.print(f"  [Review] {sid}: score {score:.1f} {icon}")

    elif event == "rework":
        sid = data.get("subtask_id", "?")
        console.print(f"  [yellow]REWORK[/yellow] {sid} — {data.get('reason', '')}")

    elif event == "leader_switch":
        console.print(f"  [bold]Leader switched to [cyan]{data.get('new_model', '?')}[/cyan][/bold]")


# ── Core commands ────────────────────────────────────────

@app.command("chat")
def chat() -> None:
    """Interactive REPL with Single + Team modes (default: Single — smart model routing)."""
    from src.cli.interactive import run_interactive

    run_interactive()


@app.command()
def start(
    task: str = typer.Argument(..., help="Task description"),
    budget: float = typer.Option(None, "--budget", "-b", help="Override budget for this task (USD)"),
    workspace: Optional[str] = typer.Option(None, help="Explicit project tool workspace"),
    draft: Optional[str] = typer.Option(None, help="Allow creation of this one new draft file"),
    start_watchdog: bool = typer.Option(True, "--watchdog/--no-watchdog", help="Start watchdog process"),
):
    """Submit a task to ourAgentTeams."""
    cfg = load_config()

    console.print(header_panel("initializing...", cfg.leader.model, "received"))

    orch = Orchestrator(cfg)
    if workspace:
        from pathlib import Path
        orch.workspace = str(Path(workspace).resolve(strict=True))
        orch.run_project = os.environ.get("OURAGENTTEAMS_PROJECT") or orch.workspace
    if draft:
        if not orch.workspace:
            raise typer.BadParameter("--draft requires --workspace")
        orch.draft = draft
    if budget is not None:
        orch.cost_tracker.budget_usd = budget

    orch.set_progress_callback(_progress_callback)
    if start_watchdog:
        subprocess.Popen(
            [sys.executable, "-m", "src.watchdog", "--session", orch.session_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    try:
        result = _run(orch.run(task))
    except Exception as exc:
        console.print(f"\n[red bold]Error:[/red bold] {exc}")
        raise typer.Exit(1)

    console.print("\n[bold]═══ Final Output ═══[/bold]\n")
    console.print(result.final_output)
    console.print(f"\n[dim]Average quality: {result.total_quality_avg:.1f}/10[/dim]")


@app.command("resume")
def resume(
    session_id: str = typer.Argument("latest", help="Session id or 'latest'"),
):
    """Resume a previous session from snapshot."""
    cfg = load_config()
    sid = session_id
    if sid == "latest":
        sdir = DATA_DIR / "sessions"
        candidates = [p for p in sdir.glob("sess_*") if (p / "state.json").exists()] if sdir.exists() else []
        if not candidates:
            console.print("[red]No resumable session found.[/red]")
            raise typer.Exit(1)
        sid = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0].name

    try:
        orch = Orchestrator.from_snapshot(sid, cfg=cfg)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    console.print(header_panel(sid, cfg.leader.model, "resuming"))
    orch.set_progress_callback(_progress_callback)
    result = _run(orch.resume())
    console.print("\n[bold]═══ Final Output ═══[/bold]\n")
    console.print(result.final_output)


@sessions_app.command("list")
def sessions_list(
    limit: int = typer.Option(20, "--limit", "-n", help="Max sessions to display"),
):
    """List latest saved sessions."""
    rows = list_tasks(limit=limit)
    if not rows:
        console.print("[dim]No sessions found.[/dim]")
        return
    console.print("[bold]Recent sessions:[/bold]")
    for t in rows:
        completed = t.completed_at.strftime("%Y-%m-%d %H:%M:%S") if t.completed_at else "-"
        console.print(
            f"  - [cyan]{t.id}[/cyan] status={t.status} cost=${t.total_cost_usd:.4f} completed={completed}"
        )


@app.command("schedule")
def schedule(
    task: str = typer.Argument(..., help="Task description"),
    cron: str = typer.Option(..., "--cron", help='Cron expression, e.g. "0 8 * * *"'),
    max_runs: int = typer.Option(0, "--max-runs", help="Stop after N runs; 0 = infinite"),
):
    """Schedule recurring tasks with cron expression."""
    try:
        from croniter import croniter
    except ImportError:
        console.print("[red]croniter not installed. Run pip install croniter[/red]")
        raise typer.Exit(1)

    cfg = load_config()
    itr = croniter(cron, datetime.datetime.now())
    runs = 0
    console.print(f"[bold]Scheduler started[/bold] cron=[cyan]{cron}[/cyan]")
    while True:
        if max_runs and runs >= max_runs:
            console.print("[green]Reached max runs. Exiting scheduler.[/green]")
            return
        nxt = itr.get_next(datetime.datetime)
        wait_s = max((nxt - datetime.datetime.now()).total_seconds(), 0)
        console.print(f"[dim]Next run at {nxt.isoformat(sep=' ', timespec='seconds')}[/dim]")
        time.sleep(wait_s)

        orch = Orchestrator(cfg)
        orch.set_progress_callback(_progress_callback)
        console.print(f"[yellow]Running scheduled task #{runs + 1}[/yellow]")
        _run(orch.run(task))
        runs += 1


@app.command()
def reload():
    """Reload config.yaml for this invocation and show current values."""
    cfg = load_config()
    console.print("[green]Configuration reloaded successfully.[/green]")
    console.print(f"Leader: [cyan]{cfg.leader.model}[/cyan]")
    console.print(f"Workers: {len(cfg.workers_local)} local, {len(cfg.workers_api)} API")
    console.print("[dim]Note: already-running interactive sessions need restart to pick up changes.[/dim]")


# ── Leader commands ──────────────────────────────────────

@leader_app.command("list")
def leader_list():
    """List locally available Ollama models."""
    cfg = load_config()
    worker = OllamaWorker(model="dummy", base_url=cfg.leader.ollama_base_url)
    models = _run(worker.list_models())
    if not models:
        console.print("[yellow]No models found. Is Ollama running?[/yellow]")
        return
    console.print("[bold]Available local models:[/bold]")
    for m in models:
        marker = " [green]<- current leader[/green]" if cfg.leader.model == m else ""
        console.print(f"  - [cyan]{m}[/cyan]{marker}")


@leader_app.command("use")
def leader_use(model: str = typer.Argument(..., help="Model name (e.g. qwen2.5:72b)")):
    """Switch the Leader model (persisted to config.yaml)."""
    cfg = load_config()
    old = cfg.leader.model
    cfg.leader.model = model
    save_config(cfg)
    console.print(f"Leader changed: [red]{old}[/red] -> [green]{model}[/green]")


@leader_app.command("switch")
def leader_switch(
    model: str = typer.Option(..., "--model", "-m", help="New leader model"),
    persist: bool = typer.Option(False, "--persist", help="Write to config.yaml"),
):
    """Hot-switch Leader model (for use during a session)."""
    cfg = load_config()
    old = cfg.leader.model
    cfg.leader.model = model
    if persist:
        save_config(cfg)
    console.print(f"Leader switched: [red]{old}[/red] -> [green]{model}[/green]"
                  + (" [dim](persisted)[/dim]" if persist else " [dim](session only)[/dim]"))


# ── Config commands ──────────────────────────────────────

@config_app.command("list-workers")
def config_list_workers():
    """Show all configured worker models."""
    cfg = load_config()
    console.print(workers_table(cfg.workers_local, cfg.workers_api))


@config_app.command("add-worker")
def config_add_worker(
    model: str = typer.Option(..., "--model", "-m", help="Model name"),
    api_key: Optional[str] = typer.Option(None, "--api-key", "-k", help="API key (omit for local)"),
    strengths: Optional[str] = typer.Option(None, "--strengths", "-s", help="Comma-separated strengths"),
    local: bool = typer.Option(False, "--local", help="Add as local Ollama model"),
    revision: str = "default", roles: str = "", key_env: Optional[str] = None,
    price_input: Optional[float] = None, price_output: Optional[float] = None,
    max_context: int = 32768,
):
    """Add a new worker model."""
    cfg = load_config()
    strength_list = [s.strip() for s in strengths.split(",")] if strengths else []

    if model in {w.model for w in cfg.all_workers}:
        raise typer.BadParameter("Duplicate deployment name")
    if max_context<1 or any(v is not None and v<0 for v in (price_input,price_output)):
        raise typer.BadParameter("Invalid context or price")
    entry = WorkerEntry(model=model,provider="ollama" if local else "litellm",api_key=api_key,
        strengths=strength_list, revision=revision,roles=[r.strip() for r in roles.split(",") if r.strip()],
        key_env=key_env, price_input=price_input,price_output=price_output,max_context=max_context)
    (cfg.workers_local if local else cfg.workers_api).append(entry)
    save_config(cfg)
    console.print(f"Added {entry.model} ({entry.version_id})")
    if api_key and not key_env:
        console.print("For future sessions, set the provider environment variable or register --key-env.")


@config_app.command("remove-worker")
def config_remove_worker(
    model: str = typer.Option(..., "--model", "-m", help="Model name to remove"),
):
    """Remove a worker model."""
    cfg = load_config()
    orig_local = len(cfg.workers_local)
    orig_api = len(cfg.workers_api)
    cfg.workers_local = [w for w in cfg.workers_local if w.model != model]
    cfg.workers_api = [w for w in cfg.workers_api if w.model != model]

    removed = (len(cfg.workers_local) < orig_local) or (len(cfg.workers_api) < orig_api)
    if removed:
        save_config(cfg)
        console.print(f"[green]Removed:[/green] [cyan]{model}[/cyan]")
    else:
        console.print(f"[yellow]Model not found:[/yellow] {model}")


@config_app.command("verify")
def config_verify(infer: bool = typer.Option(False, "--infer", help="Also test a real local completion"),
                  timeout: float = typer.Option(60,min=1)):
    """Check configured endpoints and report the failing stage."""
    cfg = load_config()
    errors = False
    results = {}
    for label,name in [("Leader",cfg.leader.model)]+[("Local worker",w.model) for w in cfg.workers_local]:
        if name not in results:
            worker=OllamaWorker(model=name,base_url=cfg.leader.ollama_base_url)
            results[name]=_run(worker.diagnose(infer=infer,timeout=timeout))
        result=results[name]
        typer.echo(f"{label}: {name} {result.upper()}")
        errors |= result!="ok"
    for w in cfg.workers_api:
        try:
            ok = _run(adapter(cfg,w.model,"config-verify").ping())
        except Exception as exc:
            typer.echo(f"API worker: {w.model} {type(exc).__name__}")
            errors = True
        else:
            typer.echo(f"API worker: {w.model} {'OK' if ok else 'UNREACHABLE'}")
            errors |= not ok
    if errors:
        raise typer.Exit(1)


# ── Profile commands ─────────────────────────────────────

@profile_app.command("show")
def profile_show(
    raw: bool = typer.Option(False, "--raw", help="Show raw JSON"),
    project: Optional[str] = None,
):
    """Show effective preferences for this project, with provenance in raw mode."""
    profile = preferences.scoped_profile(project or project_scope())
    if raw:
        profile["records"] = preferences.records(project or project_scope())
        console.print_json(data=profile)
    else:
        console.print(profile.get("natural_language_summary") or "No active preferences.", markup=False)
        for r in preferences.records(project or project_scope()):
            if r["status"] == "proposed":
                console.print(f"Pending {r['id']}: {r['text']}", markup=False)


@profile_app.command("remember")
def profile_remember(text: str, project: Optional[str] = None, globally: bool = typer.Option(False, "--global")):
    """Record an explicit preference. Defaults to the current project."""
    if globally and project:
        raise typer.BadParameter("Choose one scope")
    typer.echo(preferences.remember(text, "*" if globally else project or project_scope()))


@profile_app.command("confirm")
def profile_confirm(key: str):
    """Activate a proposed preference by ID."""
    preferences.set_status(key, "active")
    typer.echo(key)


@profile_app.command("forget")
def profile_forget(key: str):
    """Revoke a preference by ID."""
    preferences.set_status(key, "revoked")
    typer.echo(key)


@profile_app.command("edit")
def profile_edit(project: Optional[str] = None):
    """Record preferences interactively for this project."""
    console.print("Enter a preference per line. Type done to finish.")
    while True:
        line = Prompt.ask("You").strip()
        if line.lower() in {"done", "quit", "exit"}:
            break
        if line:
            typer.echo(preferences.remember(line, project or project_scope()))


@profile_app.command("reset")
def profile_reset():
    """Reset user profile to defaults."""
    if Confirm.ask("Reset the legacy profile and revoke all preferences in every project?"):
        from src.memory.evidence import Evidence
        with Evidence().db(True) as db:
            db.execute("UPDATE preferences SET status='revoked'")
        from src.config import DATA_DIR
        p = DATA_DIR / "memory" / "user_profile.json"
        if p.exists():
            p.unlink()
        load_user_profile()
        console.print("[green]Profile reset to defaults.[/green]")


# ── Report commands ──────────────────────────────────────

@report_app.callback(invoke_without_command=True)
def report_default(
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Show single model detail"),
    suggest_savings: bool = typer.Option(False, "--suggest-savings", help="Show cost saving suggestions"),
):
    """View model performance reports."""
    from src.memory.capability_store import reporting_profiles
    profiles = reporting_profiles()

    if not profiles:
        console.print("[dim]No performance data yet. Run some tasks first.[/dim]")
        return

    if model:
        p = profiles.get(model)
        if not p:
            console.print(f"[yellow]No data for model: {model}[/yellow]")
            return
        import json
        console.print(f"\n[bold]{model} — Detailed Report[/bold]")
        console.print_json(json.dumps(p, ensure_ascii=False, indent=2))
        return

    console.print()
    console.print(model_report_table(profiles))

    if suggest_savings:
        suggestions = get_savings_suggestions(profiles)
        console.print()
        console.print(savings_panel(suggestions))


# ── Entry ────────────────────────────────────────────────

def main():
    app()


if __name__ == "__main__":
    main()
