"""Discovery and a real, resumable first delivery. Never publishes capability scores."""
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile
import uuid

import httpx

from src import config
from src.memory.evidence import Evidence, fingerprint
from src.models.registry import is_loopback, endpoint

# These are startup hints backed by a recorded sample, not global capability scores.
KNOWN_LEADER = "qwen3.5:4b"
KNOWN_DIGEST = "2a654d98e6fba55d452b7043684e9b57a947e393bbffa62485a7aac05ee4eefd"
TASK = "读取 facts.txt，将两条简洁中文发布说明保存到 release.md，保留对应提交号，只使用材料中的事实。"
FACTS = "abc123: 修复预算重复预留。\ndef456: 新增项目偏好隔离。\n"
CONTRACT = {"checks": [{"kind": "contains", "value": "abc123"}, {"kind": "contains", "value": "def456"},
                       {"kind": "max_lines", "value": 6}],
            "criteria": ["草稿保留 abc123 和 def456 两个提交号。", "仅依据 facts.txt 的两条事实写中文发布说明。"]}


def environment():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=config.DATA_DIR) as handle:
        handle.write(b"setup")
    return {"python": platform.python_version(), "platform": platform.system(),
            "architecture": platform.machine(), "home": str(config.HOME_DIR),
            "ollama_cli": bool(shutil.which("ollama")), "storage_writable": True}


async def discover_service(provider, base_url, *, key=None, timeout=2):
    """Only explicit endpoints or the loopback defaults below are contacted."""
    path = "/api/tags" if provider == "ollama" else "/models"
    result = {"provider": provider, "base_url": base_url.rstrip("/"), "models": [], "status": "ok"}
    try:
        async with httpx.AsyncClient(trust_env=not is_loopback(base_url), follow_redirects=False,
                timeout=timeout, headers={"Authorization": "Bearer " + key} if key else {}) as client:
            reply = await asyncio.wait_for(client.get(base_url.rstrip("/") + path), timeout)
            reply.raise_for_status()
            data = reply.json()
        if provider == "ollama":
            result["models"] = [{"model": m.get("name") or m["model"], "revision": m.get("digest") or "default",
                                  "size": m.get("size"), "remote": bool(m.get("remote_host") or m.get("remote_model"))}
                                 for m in data.get("models", [])]
        else:
            result["models"] = [{"model": m["id"], "revision": "default"} for m in data.get("data", [])]
        if not result["models"]:
            result["status"] = "no_models"
    except (httpx.TimeoutException, asyncio.TimeoutError):
        result["status"] = "discovery_timeout"
    except httpx.HTTPStatusError as exc:
        result["status"] = "http_" + str(exc.response.status_code)
    except (httpx.ConnectError, OSError):
        result["status"] = "service_unreachable"
    except Exception as exc:
        result["status"] = "discovery_error:" + type(exc).__name__
    return result


async def discover_local():
    candidates = [("ollama", "http://127.0.0.1:11434"), ("openai-compatible", "http://127.0.0.1:1234/v1"),
                  ("openai-compatible", "http://127.0.0.1:8000/v1"), ("openai-compatible", "http://127.0.0.1:8080/v1")]
    override = os.environ.get("OLLAMA_BASE_URL")
    if override and is_loopback(override):
        try:
            candidates.insert(0, ("ollama", endpoint(override)))
        except ValueError:
            pass  # Never discover or display credential-bearing environment URLs.
    return await asyncio.gather(*(discover_service(p, u) for p, u in dict.fromkeys(candidates)))


def recommend(models):
    local = [m for m in models if not m.get("remote")]
    if not local:
        raise ValueError("没有可推荐的本地模型；远端模型需要显式选择 --remote")
    choice = next((m for m in local if m["model"] == KNOWN_LEADER), local[0])
    proven = choice["model"] == KNOWN_LEADER and choice.get("revision") == KNOWN_DIGEST
    return {"model": choice["model"], "revision": choice.get("revision", "default"),
            "reason": "此部署有真实示例交付记录，本机仍需验证" if proven else
                      "该型号有示例交付记录，当前部署仍需验证" if choice["model"] == KNOWN_LEADER else
                      "当前部署未通过本项目资格验证，将先运行真实示例；失败不会显示已就绪",
            "team": "先用一个模型承担 Leader、资料读取、写作与编辑角色，减少内存占用和模型切换"}


async def refresh_revisions(cfg):
    """Observe mutable Ollama tags again before trusting a previous sample."""
    import re
    changes=[]
    services={}
    for entry in cfg.workers_local:
        if entry.provider != 'ollama':
            continue
        if entry.base_url not in services:
            services[entry.base_url]=await discover_service('ollama',entry.base_url,key=entry.api_key,timeout=5)
        service=services[entry.base_url]
        if service['status']!='ok':
            raise ValueError('无法重新核对模型版本：'+service['status'])
        installed=next((m for m in service['models'] if m['model']==entry.model),None)
        if not installed or installed.get('remote'):
            raise ValueError('本地模型缺失或已指向云端：'+entry.model)
        digest=installed.get('revision','default')
        if digest=='default':
            raise ValueError('服务未提供模型 digest，不能沿用就绪记录')
        # Preserve explicit human labels while binding them to actual installed bytes.
        label=entry.revision.split('@sha256:',1)[0]
        actual=digest if label=='default' or re.fullmatch(r'[0-9a-f]{64}',label) else label+'@sha256:'+digest
        if actual!=entry.revision:
            entry.revision=actual
            changes.append(entry.model)
    return changes


def setup_fingerprint(cfg):
    from src.leader.roles import catalog, PROTOCOL
    from importlib.metadata import version
    from src.models.registry import validate_config
    validate_config(cfg)
    return fingerprint(["first-delivery-v1", version("ouragentteams"), PROTOCOL, cfg.leader.model,
        [(w.model, w.version_id, w in cfg.workers_api, w.key_env) for w in cfg.all_workers],
        asdict(cfg.privacy), asdict(cfg.cost), asdict(cfg.monitor), catalog(), CONTRACT, FACTS])


def state_path():
    return config.DATA_DIR / "onboarding" / "state.json"


def save_state(value):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)


def read_state():
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def confirmed_delivery(state):
    from src.leader.orchestrator import SessionSnapshot
    from src.leader.delivery import verify_artifact
    try:
        snap = SessionSnapshot.load(state["session"])
        if not snap or snap.state != "delivered" or not snap.goal or snap.goal["phase"] != "delivered":
            return None
        from src.leader.goal import contract
        if snap.original_task != TASK or snap.goal.get("contract") != contract(CONTRACT):
            return None
        # A report can only reference this installation's isolated sample workspace.
        root = (config.DATA_DIR / "onboarding" / "runs").resolve()
        workspace = Path(snap.workspace).resolve(strict=True)
        if not workspace.is_relative_to(root) or workspace != Path(state["workspace"]).resolve():
            return None
        if (workspace / "facts.txt").read_text(encoding="utf-8") != FACTS:
            return None
        if not snap.goal["history"] or not snap.goal["history"][-1]["passed"]:
            return None
        artifact = verify_artifact(snap.workspace, snap.draft, snap.artifacts)
        from src.leader.goal import objective_checks
        if not all(row["passed"] for row in objective_checks(Path(artifact["path"]).read_text(encoding="utf-8"), CONTRACT["checks"])):
            return None
        return artifact
    except (ValueError, KeyError, OSError, TypeError):
        return None


@contextmanager
def demo_scope(workspace):
    # A sample must never inherit project tool grants, manual worker pins or an eval shadow.
    changes = {"OURAGENTTEAMS_WORKSPACE": str(workspace), "OURAGENTTEAMS_DRAFT": "release.md",
               "OURAGENTTEAMS_PROJECT": "onboarding:" + str(workspace), "OURAGENTTEAMS_WORKER": None,
               "OURAGENTTEAMS_SHADOW": None, "OURAGENTTEAMS_DISABLE_RAG": "1"}
    previous = {key: os.environ.get(key) for key in changes}
    try:
        for key, value in changes.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


async def deliver_example(cfg, state, *, progress=None, recheck=False, answer=None):
    from src.leader.orchestrator import Orchestrator, SessionSnapshot
    stamp = setup_fingerprint(cfg)
    saved = SessionSnapshot.load(state["session"]) if state.get("session") and state.get("fingerprint") == stamp else None
    if saved and saved.state in {"blocked", "budget_exhausted", "failed"} and not recheck:
        state.update(status=saved.state, reason=(saved.goal or {}).get("reason", "示例未通过；使用 init --recheck 明确开始新尝试"))
        save_state(state)
        return state
    reusable = saved and saved.state in {"paused", "waiting_input", "received", "analysis", "planning", "executing", "reviewing", "integrating", "verifying"}
    if reusable and not recheck:
        workspace = Path(state["workspace"]).resolve(strict=True)
        if (not workspace.is_relative_to((config.DATA_DIR / "onboarding" / "runs").resolve())
                or workspace != Path(saved.workspace).resolve() or saved.original_task != TASK):
            raise ValueError("示例工作区不属于本安装，未恢复")
        with demo_scope(workspace):
            orch = Orchestrator.from_snapshot(saved.session_id, cfg)
    else:
        workspace = config.DATA_DIR / "onboarding" / "runs" / uuid.uuid4().hex[:12]
        workspace.mkdir(parents=True)
        (workspace / "facts.txt").write_text(FACTS, encoding="utf-8")
        (workspace / "acceptance.json").write_text(json.dumps(CONTRACT, ensure_ascii=False, indent=2), encoding="utf-8")
        with demo_scope(workspace):
            orch = Orchestrator(cfg).enable_goal(CONTRACT, max_rounds=2, max_calls=40, max_seconds=600)
        orch.cost_tracker.budget_usd = min(cfg.cost.monthly_budget_usd, .25)
        state.update(session=orch.session_id, workspace=str(workspace), fingerprint=stamp)
    state.update(status="verifying", reason="")
    save_state(state)
    if progress:
        orch.set_progress_callback(progress)
    try:
        with demo_scope(workspace):
            if reusable and not recheck:
                await orch.resume(answer=answer)
            else:
                await orch.run(TASK)
    except (asyncio.CancelledError, KeyboardInterrupt):
        state.update(status="paused", reason="验证已中断；再次运行 ouragentteams init 继续")
        save_state(state)
        raise
    artifact = confirmed_delivery(state)
    state.update(status="ready" if artifact else orch.state.value,
                 artifact=artifact, reason="" if artifact else (orch.goal or {}).get("reason", "尚未成功交付"),
                 calls=(orch.goal or {}).get("calls", 0))
    save_state(state)
    # Keep each attempt's record even after a later recheck changes the current pointer.
    (workspace / "setup-result.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state
