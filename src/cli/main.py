"""CLI entry point: all user-facing commands for ourAgentTeams."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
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

from src.cli.onboarding import initialize, doctor
app.command("init")(initialize)
app.command("doctor")(doctor)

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
def _default_command(ctx: typer.Context, version: bool = typer.Option(False, "--version", is_eager=True, help="Show installed version")) -> None:
    """With no subcommand, open dual-mode interactive session (Single + Team)."""
    if version:
        from importlib.metadata import version as installed_version
        typer.echo(installed_version("ouragentteams"))
        raise typer.Exit(0)
    if ctx.invoked_subcommand is None:
        if not sys.stdin.isatty():
            console.print(
                "[yellow]非交互式环境：请使用 [bold]ouragentteams start \"…\"[/bold] "
                "或 [bold]ouragentteams --help[/bold][/yellow]"
            )
            raise typer.Exit(1)
        from src import config as configuration
        if not (configuration.CONFIG_DIR / "config.yaml").exists():
            from typer.main import get_command
            ctx.invoke(get_command(app).commands["init"])
        from src.cli.interactive import run_interactive

        run_interactive()
        raise typer.Exit(0)


async def _progress_callback(event: str, data: dict[str, Any]) -> None:
    """Display events from the Orchestrator."""
    if event == "goal_replan":
        console.print(f"修订交付目标：{data['draft']}（保留已有文件）", markup=False)
        return
    if event == "goal_verdict":
        console.print(f"目标验收 · 第 {data['round']} 轮 · {'通过' if data['passed'] else '未通过'}", markup=False)
        for reason in data.get("unmet", []):
            console.print("  " + reason, markup=False)
        return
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
            {"id": a["id"], "title": a.get("title", a["id"]), "model": a.get("model", "?"), "status": "pending", "importance": a.get("importance", "?")}
            for a in assignments
        ]
        console.print(subtask_tree(tree_data))

    elif event == "stage":
        console.print(f"阶段：{data['stage']} · {data.get('subtask_id', '')}", markup=False)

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


@app.command("web")
def web(port: int = typer.Option(8765, min=0, max=65535),
        open_browser: bool = typer.Option(True, "--open/--no-open")):
    """Open the local browser workbench (loopback only)."""
    from src.web.server import serve
    try:
        serve(port=port, open_browser=open_browser)
    except (ValueError, OSError):
        typer.echo("工作台无法启动：检查端口是否被占用、是否已启动同一数据目录，以及目录权限。可用 --port 0 自动选择端口。")
        raise typer.Exit(1)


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
    acceptance: Optional[Path] = typer.Option(None, help="JSON acceptance contract (checks, criteria, required_inputs)"),
    max_rounds: int = typer.Option(3, min=1, max=20),
    max_calls: int = typer.Option(80, min=1, max=1000),
    max_seconds: float = typer.Option(900, min=1, max=86400),
    start_watchdog: bool = typer.Option(True, "--watchdog/--no-watchdog", help="Start watchdog process"),
):
    """Submit a task to ourAgentTeams."""
    cfg = load_config()

    console.print(header_panel("initializing...", cfg.leader.model, "received"))

    orch = Orchestrator(cfg)
    import json
    try:
        orch.enable_goal(json.loads(acceptance.read_text()) if acceptance else None,
                         max_rounds=max_rounds, max_calls=max_calls, max_seconds=max_seconds)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc))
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

    from src.cli.context import prepare_draft
    if orch.draft:
        orch.draft = prepare_draft(orch.workspace, orch.draft)
    console.print(f"项目：{orch.run_project} · 工作区：{orch.workspace or '未授权'} · 草稿：{orch.draft or '未指定'}", markup=False)
    orch.set_progress_callback(_progress_callback)
    if start_watchdog:
        subprocess.Popen(
            [sys.executable, "-m", "src.watchdog", "--session", orch.session_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    try:
        result = _run(orch.run(task))
    except KeyboardInterrupt:
        console.print(f"已暂停。继续：ouragentteams resume {orch.session_id}")
        raise typer.Exit(130)
    except Exception as exc:
        console.print(f"任务未完成：{exc}\n查看记录：ouragentteams sessions show {orch.session_id}", style="red", markup=False)
        raise typer.Exit(1)

    console.print(f"会话：{orch.session_id} · 状态：{orch.state.value}", markup=False)
    console.print("\n[bold]═══ Final Output ═══[/bold]\n")
    console.print(result.final_output)
    console.print(f"\n[dim]Average quality: {result.total_quality_avg:.1f}/10[/dim]")
    if orch.state.value != "delivered":
        raise typer.Exit(2 if orch.state.value == "waiting_input" else 1)


@app.command("resume")
def resume(
    session_id: str = typer.Argument("latest", help="Session id or 'latest'"),
    retry_failed: bool = typer.Option(False, "--retry-failed", help="Retry failed steps of legacy sessions"),
    answer: Optional[str] = typer.Option(None, help="Answer the saved clarification question"),
    inputs: list[str] = typer.Option(None, "--input", help="Required input as key=value; repeatable"),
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
    if orch.state.value in {"delivered", "partial_success"} and not retry_failed and not orch.goal:
        console.print("显示已保存的结果；如需重试未完成步骤，添加 --retry-failed。")
    try:
        supplied = {}
        for item in inputs or []:
            key, sep, value = item.partition("=")
            if not sep or not key or not value.strip():
                raise ValueError("--input requires key=value")
            supplied[key] = value
        result = _run(orch.resume(retry_failed=retry_failed, answer=answer, inputs=supplied))
    except KeyboardInterrupt:
        console.print(f"已暂停；可继续 resume {sid}")
        raise typer.Exit(130)
    except Exception as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    console.print(f"会话：{orch.session_id} · 状态：{orch.state.value}", markup=False)
    console.print("\n[bold]═══ Final Output ═══[/bold]\n")
    console.print(result.final_output)
    if orch.state.value != "delivered":
        raise typer.Exit(2 if orch.state.value == "waiting_input" else 1)


@sessions_app.command("list")
def sessions_list(
    limit: int = typer.Option(20, "--limit", "-n", help="Max sessions to display"),
):
    """List latest saved sessions."""
    from src.leader.orchestrator import SessionSnapshot
    paths = sorted((DATA_DIR / "sessions").glob("*/state.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not paths:
        console.print("没有已保存会话。")
    for path in paths[:max(1, limit)]:
        snap = SessionSnapshot.load(path.parent.name)
        done = sum(s["status"] == "completed" for s in snap.subtasks)
        console.print(f"{snap.session_id} · {snap.state} · {done}/{len(snap.subtasks)} 步完成 · {snap.project or '旧会话'}", markup=False)


@sessions_app.command("show")
def session_show(session_id: str):
    from src.leader.orchestrator import SessionSnapshot
    snap = SessionSnapshot.load(session_id)
    if not snap:
        raise typer.BadParameter("Unknown session")
    console.print_json(data=snap.__dict__)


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
    """List models advertised by the configured Leader service."""
    from src.models.registry import resolve, transport
    from src.models.gateway import only_local
    cfg = load_config()
    entry = resolve(cfg, cfg.leader.model)
    if entry in cfg.workers_api and only_local(cfg):
        raise typer.BadParameter("Local-only mode blocks remote discovery")
    try:
        models = _run(transport(entry, cfg.monitor.timeout_threshold_s).list_models())
    except Exception as exc:
        typer.echo(f"Model discovery failed ({type(exc).__name__}); run ouragentteams doctor")
        raise typer.Exit(1)
    if not models:
        typer.echo("No models found. Run ouragentteams doctor for the failing stage.")
        raise typer.Exit(1)
    for model in models:
        typer.echo(model + (" <- current leader" if model == cfg.leader.model else ""))


@leader_app.command("use")
def leader_use(model: str = typer.Argument(..., help="Registered model ID")):
    """Switch the Leader model (persisted to config.yaml)."""
    cfg = load_config()
    from src.models.registry import resolve
    try:
        selected = resolve(cfg, model)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    old = cfg.leader.model
    cfg.leader.provider = selected.provider
    cfg.leader.model = model
    save_config(cfg)
    console.print(f"Leader changed: [red]{old}[/red] -> [green]{model}[/green]")


@leader_app.command("switch")
def leader_switch(
    model: str = typer.Option(..., "--model", "-m", help="New leader model"),
    persist: bool = typer.Option(False, "--persist", help="Write to config.yaml"),
):
    """Persist a Leader change; use /leader MODEL inside a live chat."""
    if not persist:
        raise typer.BadParameter("会话内切换请用 /leader MODEL；修改后续启动配置请添加 --persist。")
    cfg = load_config()
    from src.models.registry import resolve
    try:
        selected = resolve(cfg, model)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    old = cfg.leader.model
    cfg.leader.provider = selected.provider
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
    provider: Optional[str] = None, base_url: Optional[str] = None, reasoning_effort: Optional[str] = None,
    structured_output: bool = typer.Option(True, "--structured-output/--no-structured-output"),
):
    """Add a new worker model."""
    cfg = load_config()
    strength_list = [s.strip() for s in strengths.split(",")] if strengths else []

    if model in {w.model for w in cfg.all_workers}:
        raise typer.BadParameter("Duplicate deployment name")
    if max_context<1 or any(v is not None and v<0 for v in (price_input,price_output)):
        raise typer.BadParameter("Invalid context or price")
    entry = WorkerEntry(model=model,provider=provider or ("ollama" if local else "litellm"),api_key=api_key,
        base_url=base_url, structured_output=structured_output, reasoning_effort=reasoning_effort,
        strengths=strength_list, revision=revision,roles=[r.strip() for r in roles.split(",") if r.strip()],
        key_env=key_env, price_input=price_input,price_output=price_output,max_context=max_context)
    from src.models.registry import validate_entry
    try:
        validate_entry(entry, cfg, local=local)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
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
    if model == cfg.leader.model:
        raise typer.BadParameter("先用 leader use MODEL 切换 Leader，再移除当前部署。")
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
    from src.cli.onboarding import report
    results = report(load_config(), infer=infer, timeout=timeout)
    for item in results:
        typer.echo(f"{item['model']}: {item['status'].upper()} · {item['hint']}")
    if any(item["status"] not in {"ok", "configured"} for item in results):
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



@app.command("status")
def current_status():
    """Show the effective project, paths, model and file permissions."""
    from src.cli.context import show_context
    show_context(load_config())


@app.command("ask")
def ask(task: str, workspace: Optional[str] = None, draft: Optional[str] = None,
        project: Optional[str] = None):
    """One task entry: answer, clarify, delegate, or execute a dependent team plan."""
    from pathlib import Path
    from src.cli.interactive import _handle_single
    from src.cli.context import show_context
    keys = ("OURAGENTTEAMS_WORKSPACE", "OURAGENTTEAMS_DRAFT", "OURAGENTTEAMS_PROJECT")
    saved = {key: os.environ.get(key) for key in keys}
    try:
        if workspace:
            os.environ[keys[0]] = str(Path(workspace).resolve(strict=True))
        if draft:
            if not os.environ.get(keys[0]):
                raise typer.BadParameter("--draft requires --workspace")
            os.environ[keys[1]] = draft
        if project:
            os.environ[keys[2]] = project
        cfg = load_config()
        show_context(cfg)
        leader = adapter(cfg, cfg.leader.model, "leader-cli:" + str(time.time_ns()))
        result = _handle_single(task, [], cfg, leader, _run, review_plan=False)
        if result and (result.get("action") == "clarify" or result.get("state") == "waiting_input"):
            console.print("请在 chat 中直接补充，或使用 resume SESSION --answer '补充信息' 继续原目标。")
            raise typer.Exit(2)
        if not result or result.get("action") == "blocked" or result.get("state") in {"partial_success", "blocked", "budget_exhausted"}:
            raise typer.Exit(1)
    except KeyboardInterrupt:
        console.print("任务已取消；如已开始 Team 执行，可用 sessions list 查看恢复点。")
        raise typer.Exit(130)
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"任务未完成：{exc}", style="red", markup=False)
        raise typer.Exit(1)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@config_app.command("update-worker")
def update_worker(model: str, revision: Optional[str] = None, strengths: Optional[str] = None,
                  roles: Optional[str] = None, max_context: Optional[int] = None,
                  price_input: Optional[float] = None, price_output: Optional[float] = None,
                  detect_revision: bool = typer.Option(False, "--detect-revision"),
                  provider: Optional[str] = None, base_url: Optional[str] = None, reasoning_effort: Optional[str] = None,
                  structured_output: Optional[bool] = typer.Option(None, "--structured-output/--no-structured-output")):
    """Update a registered deployment; optionally discover its Ollama model digest."""
    cfg = load_config()
    worker = next((w for w in cfg.all_workers if w.model == model), None)
    if not worker:
        raise typer.BadParameter("Unknown worker")
    if detect_revision:
        if worker.provider != "ollama" or worker not in cfg.workers_local or revision:
            raise typer.BadParameter("--detect-revision requires a local worker and no --revision")
        client = adapter(cfg, model, "detect-revision")
        tags = _run(client._request("GET", "api/tags"))
        revision = next((m.get("digest") for m in tags.get("models", []) if model in {m.get("name"), m.get("model")}), None)
        if not revision:
            raise typer.BadParameter("No installed model digest found")
    before = worker.version_id
    for name, value in {"revision": revision, "max_context": max_context,
                        "price_input": price_input, "price_output": price_output}.items():
        if value is not None:
            if name == "max_context" and value < 1 or name.startswith("price_") and value < 0:
                raise typer.BadParameter("Invalid context or price")
            setattr(worker, name, None if name == "reasoning_effort" and value == "" else value)
    if strengths is not None:
        worker.strengths = [v.strip() for v in strengths.split(",") if v.strip()]
    if roles is not None:
        worker.roles = [v.strip() for v in roles.split(",") if v.strip()]
    from src.models.registry import validate_entry
    for name, value in {"provider": provider, "base_url": base_url, "structured_output": structured_output, "reasoning_effort": reasoning_effort}.items():
        if value is not None:
            setattr(worker, name, None if name == "reasoning_effort" and value == "" else value)
    try:
        validate_entry(worker, cfg, local=worker in cfg.workers_local)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    save_config(cfg)
    console.print(f"已更新 {model} · {worker.version_id}", markup=False)
    if before != worker.version_id:
        console.print("部署版本已改变：旧能力证据不再适用，请重新评测。")


# ── Entry ────────────────────────────────────────────────

def main():
    app()


if __name__ == "__main__":
    main()
