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


def _existing_config(path):
    try:
        cfg = config.load_config(path)
        from src.leader.roles import catalog
        catalog()
        return cfg
    except Exception as exc:
        # Parser errors may contain legacy inline credentials; don't echo their source.
        raise typer.BadParameter("已有配置或角色文件无法读取（" + type(exc).__name__ + "）。运行 doctor 查看位置并修复后重试；未覆盖配置。") from None


def initialize(
    model: Optional[str] = typer.Option(None, help="Leader model ID; default: recommend an installed model"),
    worker: list[str] = typer.Option([], "--worker", help="Additional model IDs at the same endpoint"),
    provider: str = typer.Option("auto", help="auto | ollama | openai-compatible | litellm"),
    base_url: Optional[str] = typer.Option(None, help="Explicit endpoint; include /v1 when required"),
    remote: bool = typer.Option(False, "--remote", help="Remote service; verification may incur model charges"),
    key_env: Optional[str] = None,
    price_input: Optional[float] = None,
    price_output: Optional[float] = None,
    revision: str = "default",
    structured_output: bool = typer.Option(True, "--structured-output/--no-structured-output"),
    reasoning_effort: Optional[str] = None,
    timeout: Optional[int] = typer.Option(None, min=1, help="Generation timeout; saved to this team, default 180s for new teams"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept discovered recommendation and run the real sample without prompts"),
    force: bool = typer.Option(False, "--force", help="Back up and replace model configuration; keep privacy/budget policies"),
    configure_only: bool = typer.Option(False, "--configure-only", help="Save configuration without generation; does not mark setup ready"),
    recheck: bool = typer.Option(False, "--recheck", help="Run a fresh sample even after prior success"),
    answer: Optional[str] = typer.Option(None, help="Answer a saved sample clarification"),
):
    """Discover models, configure a team and verify your first file delivery."""
    from src.cli import setup_flow as flow
    from src.models.registry import is_loopback, endpoint
    from src.models.gateway import only_local
    from src.models.diagnostics import HINTS
    path = config.CONFIG_DIR / "config.yaml"
    # CliRunner and redirected input can also provide explicit answers; --yes remains the scripting contract.
    if not yes and not sys.stdin.isatty() and not model and provider == "auto":
        typer.echo("非交互式输入请添加 --yes 自动使用推荐配置。")
        raise typer.Exit(2)
    try:
        env = flow.environment()
    except OSError:
        typer.echo("数据目录不可写。请设置 OURAGENTTEAMS_HOME 为可写目录后重试。")
        raise typer.Exit(1)
    typer.echo(f"[1/4] 环境：Python {env['python']} · {env['platform']} {env['architecture']} · 数据目录 {env['home']}")
    if path.exists() and not force:
        if configure_only:
            typer.echo(f"Configuration exists: {path}. Kept unchanged. Use --force to back up and replace.")
            raise typer.Exit(1)
        cfg = _existing_config(path)
        if (model and model != cfg.leader.model) or provider != "auto" or base_url or worker:
            raise typer.BadParameter("已有团队配置。直接 init 继续验证；需要替换模型时添加 --force。")
        if timeout is not None:
            cfg.monitor.timeout_threshold_s = timeout
            config.save_config(cfg, path)
        timeout = cfg.monitor.timeout_threshold_s
        typer.echo(f"[2/4] 继续现有团队：Leader={cfg.leader.model}；保留已有配置。")
    else:
        cfg = _existing_config(path) if path.exists() else config.AppConfig()
        timeout = timeout or (cfg.monitor.timeout_threshold_s if path.exists() else 180)
        cfg.monitor.timeout_threshold_s = timeout
        service = None
        if provider == "auto":
            if remote:
                raise typer.BadParameter("远端初始化请指定 --provider 和服务地址/凭据环境变量")
            if base_url:
                provider = "openai-compatible" if base_url.rstrip('/').endswith('/v1') else "ollama"
            elif model and configure_only:
                provider = "ollama"
            else:
                typer.echo("[2/4] 发现本机模型服务（只检查已知回环端口）…")
                discoveries = run_coro(flow.discover_local())
                available = [row for row in discoveries if row['status'] == 'ok']
                if available:
                    for n, row in enumerate(available, 1):
                        typer.echo(f"  {n}. {row['provider']} {row['base_url']} · " + ", ".join(m['model'] for m in row['models']))
                    index = 1 if yes or len(available) == 1 else typer.prompt("选择模型服务编号", default=1, type=int)
                    if not 1 <= index <= len(available):
                        raise typer.BadParameter("请选择列表中的服务编号")
                    service = available[index - 1]
                    provider, base_url = service['provider'], service['base_url']
                else:
                    typer.echo("未发现可用模型。" + ("已找到 Ollama 命令。" if env['ollama_cli'] else "未找到 Ollama 命令。"))
                    typer.echo("本机模式：安装 https://ollama.com/download，启动 Ollama，运行 ollama pull qwen3.5:4b，再运行 init。")
                    typer.echo("已有服务：init --provider openai-compatible --base-url URL；远端服务再添加 --remote。")
                    raise typer.Exit(1)
        if provider not in PROVIDERS:
            raise typer.BadParameter("Unknown provider; choose " + ", ".join(PROVIDERS))
        if not base_url:
            if provider == "ollama":
                base_url = os.environ.get('OLLAMA_BASE_URL') or "http://127.0.0.1:11434"
            elif provider == "openai-compatible":
                if yes:
                    raise typer.BadParameter("--base-url is required for openai-compatible")
                base_url = typer.prompt("模型服务 base URL（通常以 /v1 结尾）")
        if base_url:
            try:
                base_url = endpoint(base_url)
            except ValueError as exc:
                raise typer.BadParameter(str(exc)) from None
        if not remote and (provider == 'litellm' or not is_loopback(base_url or '')):
            raise typer.BadParameter("非本机服务必须显式指定 --remote；本地数据不会自动发送到远端")
        if remote and not yes:
            key_env = key_env or typer.prompt("凭据环境变量名称（不是密钥；无需鉴权可留空）", default="") or None
            if price_input is None:
                price_input = typer.prompt("输入价格 USD/百万 token（自托管免费填 0）", type=float)
            if price_output is None:
                price_output = typer.prompt("输出价格 USD/百万 token（自托管免费填 0）", type=float)
        if remote and only_local(cfg):
            raise typer.BadParameter("LOCAL_ONLY 或严格隐私模式禁止远端调用，请调整策略或选择本机模型")
        entry = config.WorkerEntry(model or "discovery", provider=provider, base_url=base_url,
            key_env=key_env, price_input=price_input, price_output=price_output, revision=revision,
            structured_output=structured_output, reasoning_effort=reasoning_effort, strengths=["general", "writing", "reasoning"])
        try:
            validate_entry(entry, cfg, local=not remote)
            if remote:
                from src.models.gateway import pricing
                pricing(entry)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        if not service and provider != 'litellm' and not (model and configure_only):
            service = run_coro(flow.discover_service(provider, base_url, key=entry.api_key, timeout=min(timeout, 10)))
        if service and service['status'] != 'ok':
            typer.echo(f"模型发现失败：{service['status']} · {HINTS.get(service['status'], '检查服务地址、鉴权和已安装模型。')}")
            if service['status'] == 'no_models' and provider == 'ollama':
                typer.echo("先运行 ollama pull qwen3.5:4b，然后再次运行 init。")
            raise typer.Exit(1)
        choices = service['models'] if service else []
        if not model:
            if choices:
                recommendation = flow.recommend(choices) if not remote else {'model': choices[0]['model'], 'reason': '远端部署需要本次实测', 'team': '从单模型团队起步'}
                typer.echo(f"推荐 Leader：{recommendation['model']} · {recommendation['reason']}")
                typer.echo(recommendation['team'])
                model = recommendation['model'] if yes else typer.prompt("使用的 Leader 模型", default=recommendation['model'])
            elif yes:
                raise typer.BadParameter("服务不支持发现时，--yes 需要提供 --model")
            else:
                model = typer.prompt("模型 ID（与服务端一致）")
        found = next((m for m in choices if m['model'] == model), {})
        if found.get('remote') and not remote:
            raise typer.BadParameter("这是由本机服务转发的云模型，必须显式使用 --remote")
        if choices and not found:
            raise typer.BadParameter("模型不在服务列表中：" + model)
        if provider == 'openai-compatible' and base_url == 'http://127.0.0.1:11434/v1' and model == flow.KNOWN_LEADER and reasoning_effort is None:
            entry.reasoning_effort = 'none'
            typer.echo("采用已验证的 Ollama 兼容参数：reasoning_effort=none。")
        from dataclasses import replace
        entries = []
        for name in dict.fromkeys([model, *worker]):
            metadata = next((m for m in choices if m['model'] == name), {})
            if metadata.get('remote') and not remote:
                raise typer.BadParameter("云 Worker 需要 --remote：" + name)
            entries.append(replace(entry, model=name, revision=metadata.get('revision', revision) if revision == 'default' else revision))
        cfg.workers_api, cfg.workers_local = (entries, []) if remote else ([], entries)
        cfg.leader.model, cfg.leader.provider, cfg.leader.fallbacks = model, provider, []
        validate_config(cfg)
        typer.echo(f"团队：Leader={model}；{len(entries)} 个模型；assistant / researcher / writer / editor 等角色。")
        if not yes and not configure_only and not typer.confirm("保存配置并运行真实文件示例？" + ("远端调用可能计费。" if remote else "仅在本机处理。"), default=True):
            typer.echo("已取消，未写入配置。")
            raise typer.Exit(2)
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup = path.with_name("config." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".bak.yaml")
            shutil.copy2(path, backup)
            typer.echo(f"旧配置已备份：{backup}")
        config.save_config(cfg, path)
        config.initialize_config()
        from src.leader.roles import catalog
        roles, aliases = catalog()
        team_path = config.CONFIG_DIR / "agents.json"
        if not team_path.exists():
            team_path.write_text(json.dumps({"roles": roles, "operations": aliases}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if configure_only:
        typer.echo(f"配置已保存：{path}。尚未验证；运行 ouragentteams init 完成真实交付。")
        return
    try:
        finish_setup(cfg, timeout=timeout, recheck=recheck, answer=answer, environment=env)
    except KeyboardInterrupt:
        typer.echo("初始化验证已中断，配置和检查点已保留。再次运行 ouragentteams init 继续。")
        raise typer.Exit(130)
    except typer.Exit:
        raise
    except Exception as exc:
        typer.echo(f"初始化未完成（{type(exc).__name__}）。配置保留；运行 doctor 或再次 init。")
        raise typer.Exit(1)


def finish_setup(cfg, *, timeout, recheck, answer, environment):
    from src.cli import setup_flow as flow
    from src.evals.runner import lock
    from src.memory.evidence import Evidence
    from src.cli.main import _progress_callback
    with lock(Evidence(), 'onboarding-setup'):
        changed = run_coro(flow.refresh_revisions(cfg))
        if changed:
            config.save_config(cfg)
            typer.echo('检测到实际模型版本变化，已更新部署记录并重新验证：' + ', '.join(changed))
        previous = flow.read_state()
        stamp = flow.setup_fingerprint(cfg)
        cached = previous.get('fingerprint') == stamp and flow.confirmed_delivery(previous)
        typer.echo("[3/4] 检查模型连接" + ("（已有交付记录，不重复生成）…" if cached and not recheck else "并验证真实生成…"))
        checks = report(cfg, infer=not cached or recheck, timeout=timeout)
        for check in checks:
            typer.echo(f"  {check['model']}: {check['status'].upper()} · {check['hint']}")
        if any(check['status'] not in {'ok', 'configured'} for check in checks):
            flow.save_state({**previous, 'status': 'diagnostic_failed', 'checks': checks, 'environment': environment})
            typer.echo("连接/生成检查未通过，尚未就绪。配置保留，修复提示中的问题后再次运行 init。")
            raise typer.Exit(1)
        if cached and not recheck:
            flow.save_state({**previous, "status": "ready", "checks": checks, "environment": environment})
            typer.echo(f"[4/4] 已核验上次成功交付：{cached['path']}（内容与凭据匹配）。")
            typer.echo("开始自己的任务：ouragentteams chat；重新实测：ouragentteams init --recheck")
            return
        typer.echo("[4/4] 运行真实示例：读取材料 → 生成文件 → 验收。最多 2 轮、40 次调用、10 分钟。")
        state = {**previous, 'checks': checks, 'environment': environment}
        state = run_coro(flow.deliver_example(cfg, state, progress=_progress_callback, recheck=recheck, answer=answer))
        if state['status'] != 'ready':
            typer.echo("尚未成功交付：" + state.get('reason', state['status']))
            typer.echo(f"记录：{flow.state_path()}；会话：{state['session']}")
            typer.echo('暂停后继续：init；补充信息：init --answer "内容"；失败后新尝试：init --recheck；更换模型：init --force --model MODEL')
            raise typer.Exit(2 if state['status'] == 'waiting_input' else 1)
        typer.echo("初始化完成：你的团队已成功交付并通过验收。")
        typer.echo(f"示例文件：{state['artifact']['path']}")
        typer.echo(Path(state['artifact']['path']).read_text(encoding='utf-8'))
        typer.echo(f"验收记录：{flow.state_path()}；这次示例不代表所有任务能力，也不会发布能力分数。")
        typer.echo('下一步：ouragentteams chat，或 ouragentteams ask "你的任务"')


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
