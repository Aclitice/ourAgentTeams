"""First-run setup and explicit, machine-readable diagnostics."""
import datetime
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Optional

import typer

from src import config
from src.cli.coro import run_coro
from src.models.registry import PROVIDERS, transport, validate_config, validate_entry
from src.models.diagnostics import probe


def initialize(
    model: Optional[str] = typer.Option(None, help="Leader model ID; also registered as a worker"),
    worker: list[str] = typer.Option([], "--worker", help="Additional model ID at the same endpoint; repeatable"),
    provider: str = typer.Option("ollama", help="ollama | openai-compatible | litellm"),
    base_url: Optional[str] = typer.Option(None, help="Server endpoint; include /v1 for OpenAI-compatible"),
    remote: bool = typer.Option(False, "--remote", help="Register as remote; apply privacy and monetary budget checks"),
    key_env: Optional[str] = None,
    price_input: Optional[float] = None,
    price_output: Optional[float] = None,
    revision: str = "default",
    structured_output: bool = typer.Option(True, "--structured-output/--no-structured-output"),
    reasoning_effort: Optional[str] = typer.Option(None, help="OpenAI-compatible reasoning level; Ollama Qwen supports none"),
    timeout: int = typer.Option(120, min=1),
    yes: bool = typer.Option(False, "--yes", "-y", help="Non-interactive; requires --model"),
    force: bool = typer.Option(False, "--force", help="Back up and replace existing model configuration"),
):
    """Create a team from your own models. No model download or paid inference."""
    path = config.CONFIG_DIR / "config.yaml"
    if path.exists() and not force:
        typer.echo(f"Configuration exists: {path}. Kept unchanged. Use --force to back up and replace.")
        raise typer.Exit(1)
    if not yes:
        provider = typer.prompt("Provider (ollama / openai-compatible / litellm)", default=provider)
        base_url = typer.prompt("Server base URL (empty for LiteLLM default)",
            default=base_url or ("http://127.0.0.1:11434" if provider == "ollama" else "http://127.0.0.1:8000/v1" if provider == "openai-compatible" else "")) or None
        remote = typer.confirm("Is this a remote/API service? Privacy and budget checks will apply", default=remote or provider == "litellm")
        if remote:
            key_env = typer.prompt("Credential environment variable (not the key; empty if none)", default=key_env or "") or None
            price_input = typer.prompt("Input price USD / million tokens", default=price_input if price_input is not None else 1.0, type=float)
            price_output = typer.prompt("Output price USD / million tokens", default=price_output if price_output is not None else 1.0, type=float)
    if provider not in PROVIDERS:
        raise typer.BadParameter("Unknown provider; choose " + ", ".join(PROVIDERS))
    if provider == "openai-compatible" and not base_url:
        raise typer.BadParameter("--base-url is required for openai-compatible")
    try:
        cfg = config.load_config(path) if path.exists() else config.AppConfig()
    except Exception as exc:
        raise typer.BadParameter("Existing config is invalid (" + type(exc).__name__ + "); repair it or move it aside before init") from None
    cfg.monitor.timeout_threshold_s = timeout
    entry = config.WorkerEntry(model or "discovery", provider=provider, base_url=base_url,
        key_env=key_env, price_input=price_input, price_output=price_output,
        revision=revision, structured_output=structured_output, reasoning_effort=reasoning_effort, strengths=["general", "writing", "reasoning"])
    try:
        validate_entry(entry, cfg, local=not remote)
        if remote:
            from src.models.gateway import pricing
            pricing(entry)
    except (ValueError, RuntimeError) as exc:
        raise typer.BadParameter(str(exc)) from None
    if not model:
        if yes:
            raise typer.BadParameter("--yes requires --model")
        try:
            names = run_coro(transport(entry, timeout).list_models())
            typer.echo("Available model IDs: " + (", ".join(names) or "none"))
        except Exception as exc:
            typer.echo(f"Discovery unavailable ({type(exc).__name__}); enter the exact server model ID, then run doctor.")
        model = typer.prompt("Leader model ID")
    if not yes and not worker:
        worker = [v.strip() for v in typer.prompt("Additional worker IDs (comma separated; empty = one-model team)", default="").split(",") if v.strip()]
    from dataclasses import replace
    entries = [replace(entry, model=name) for name in dict.fromkeys([model, *worker])]
    cfg.workers_api, cfg.workers_local = (entries, []) if remote else ([], entries)
    cfg.leader.model, cfg.leader.provider, cfg.leader.fallbacks = model, provider, []
    validate_config(cfg)
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name("config." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".bak.yaml")
        shutil.copy2(path, backup)
        typer.echo(f"Previous config backed up: {backup}")
    config.save_config(cfg, path)
    config.initialize_config()
    # Built-in roles supply prompt/tool boundaries, separate from deployment capability evidence.
    from src.leader.roles import catalog
    roles, aliases = catalog()
    team_path = config.CONFIG_DIR / "agents.json"
    if not team_path.exists():
        team_path.write_text(json.dumps({"roles": roles, "operations": aliases}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    typer.echo(f"Team configured: Leader={model}; {len(entries)} deployment(s). Config: {path}")
    typer.echo("Built-in roles: assistant, writer, researcher, repo, editor. One model can serve several roles.")
    typer.echo("Not yet verified. Next: ouragentteams doctor --infer")
    typer.echo('Then: ouragentteams ask "Introduce your team in three sentences"')


def report(cfg, *, infer, timeout):
    results = []
    for name in dict.fromkeys([cfg.leader.model, *(w.model for w in cfg.all_workers)]):
        item = run_coro(probe(cfg, name, infer=infer, timeout=timeout))
        item["roles"] = (["leader"] if name == cfg.leader.model else []) + (["worker", "eval-author/judge eligible"] if name in {w.model for w in cfg.all_workers} else [])
        results.append(item)
    return results


def doctor(infer: bool = typer.Option(False, "--infer", help="Generate real JSON responses; remote services may charge"),
           timeout: float = typer.Option(60, min=1),
           json_output: bool = typer.Option(False, "--json", help="Machine-readable report")):
    """Check config, writable storage, optional features, model discovery and optional inference."""
    result = {"python": sys.version.split()[0], "config": str(config.CONFIG_DIR / "config.yaml"),
              "home": str(config.HOME_DIR), "models": [], "errors": [], "warnings": []}
    if not (config.CONFIG_DIR / "config.yaml").exists():
        result["errors"].append("Not initialized. Run ouragentteams init first.")
    else:
        try:
            cfg = config.load_config()
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=config.DATA_DIR) as handle:
                handle.write(b"storage-check")
            from src.leader.roles import catalog
            catalog()
            result["models"] = report(cfg, infer=infer, timeout=timeout)
        except Exception as exc:
            # Config can contain old inline secrets: never echo raw parser/transport errors.
            result["errors"].append("Configuration/storage error: " + type(exc).__name__ + "; check config.yaml, agents.json and directory permissions")
    result["optional_features"] = {name: importlib.util.find_spec(module) is not None
        for name, module in {"cloud_litellm": "litellm", "rag": "chromadb", "privacy_ner": "presidio_analyzer"}.items()}
    if not result["optional_features"]["privacy_ner"]:
        result["warnings"].append("Privacy uses regex rules; person/entity detection is not installed. Local-only use needs no extra package.")
    result["ok"] = not result["errors"] and all(m["status"] in {"ok", "configured"} for m in result["models"])
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        typer.echo(f"Python {result['python']} | Config: {result['config']} | Data: {config.DATA_DIR}")
        for item in result["models"]:
            typer.echo(f"{item['model']}: {item['status'].upper()} · {'inference verified' if item['inference_measured'] else 'inference NOT measured'} · {item['hint']}")
        for message in result["errors"] + result["warnings"]:
            typer.echo(message)
    if not result["ok"]:
        raise typer.Exit(1)
