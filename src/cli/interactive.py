"""Dual-mode interactive REPL: Single (smart-routed chat) + Team (plan-confirm-execute).

Single mode (default):
  Every user message → Leader classifies → routes to best available model → reply.
  If no matching model, shows hint + Leader answers itself.

Team mode (/team):
  Phase 1 — Planning: Leader generates a plan; user reviews/modifies in multi-turn dialogue
  Phase 2 — Execution: confirmed plan runs through full Orchestrator pipeline
"""

from __future__ import annotations

import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import typer
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt

from src.cli.coro import run_coro
from src.cli.display import console, subtask_tree
from src.config import AppConfig, load_config, load_models_profile
from src.leader.orchestrator import Orchestrator
from src.leader.query_router import classify, dispatch_action, route, ClassifyResult
from src.leader.task_planner import Subtask, TaskPlan, plan_task
from src.memory.rag_engine import query as rag_query
from src.memory.user_pref_selector import select_user_preferences
from src.memory.preferences import scoped_profile
from src.models.gateway import adapter, project_scope
from src.leader.roles import execute, tool_description
import os
import time
from src.models.local_model import OllamaWorker
from src.models.bounded import BoundedWorker
from src.leader.delivery import verify_artifact
from src.cli.context import show_context, prepare_draft

# ── Constants ────────────────────────────────────────────────────────────────

_MAX_TURNS = 20  # max user/assistant pairs kept in transcript

SINGLE_SYSTEM = """\
你是 ourAgentTeams 的交互助手，由本机 Ollama 驱动。
- 用清晰、可执行的语言回答；写代码时给出可运行片段。
- 如果收到工具上下文或 RAG 参考，优先依据其中信息回答。"""


# ── Helpers ──────────────────────────────────────────────────────────────────

def _cap_transcript(msgs: list[dict[str, str]]) -> None:
    while len(msgs) > _MAX_TURNS * 2:
        del msgs[0:2]


def _format_context(transcript: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for m in transcript:
        if m["role"] == "user":
            lines.append(f"用户: {m['content']}")
        elif m["role"] == "assistant":
            lines.append(f"助手: {m['content']}")
    if not lines:
        return ""
    return "【对话上下文】\n" + "\n".join(lines[-_MAX_TURNS * 2:])


def _render_reply(text: str) -> None:
    if len(text) < 12_000 and ("```" in text or text.strip().startswith("#")):
        console.print(Markdown(text))
    else:
        console.print(text, highlight=False, markup=False)


def _plan_to_tree_data(plan: TaskPlan) -> list[dict[str, Any]]:
    return [
        {
            "id": s.id,
            "title": s.title,
            "model": s.assigned_model or "pending",
            "status": s.status,
            "importance": s.importance,
        }
        for s in plan.subtasks
    ]


# ── Single mode handler ─────────────────────────────────────────────────────

def _handle_single(
    line: str,
    transcript: list[dict[str, str]],
    cfg: AppConfig,
    leader: OllamaWorker,
    _run,
    *, review_plan=True,
) -> dict:
    """Process one user turn in Single mode: classify → route → answer."""

    leader = BoundedWorker(leader, cfg.monitor.timeout_threshold_s)
    preference = re.match(r"^(?:/remember\s+|(?:请)?记住[：:\s]*)(.+)$", line.strip(), re.DOTALL)
    if preference:
        from src.memory.preferences import remember
        key = remember(preference.group(1), project_scope(), source="chat:" + uuid.uuid4().hex)
        _render_reply(f"已记住，仅对当前项目生效。偏好 ID：{key}（/forget ID 可撤销）")
        return {"action": "remember", "id": key}
    pending_session = transcript[-1].get("goal_session") if transcript else None
    if pending_session:
        orch = Orchestrator.from_snapshot(pending_session, cfg)
        if orch.run_project != project_scope() or orch.workspace != os.environ.get("OURAGENTTEAMS_WORKSPACE"):
            reason = f"等待补充的会话属于原项目 {orch.run_project}。用 resume {pending_session} 继续原目标；用 /clear 开始当前项目的新任务。"
            _render_reply(reason)
            return {"action": "blocked", "reason": reason, "session": pending_session}
        result = _run(orch.resume(answer=line))
        _render_reply(result.final_output)
        reply = {"role": "assistant", "content": result.final_output}
        if orch.state.value == "waiting_input":
            reply["goal_session"] = orch.session_id
        transcript.extend([{"role": "user", "content": line}, reply])
        _cap_transcript(transcript)
        return {"action": "clarify" if orch.state.value == "waiting_input" else ("delegate" if orch.state.value == "delivered" else "blocked"),
                "output": result.final_output, "session": orch.session_id, "state": orch.state.value}
    with console.status("Leader 正在判断任务…（Ctrl+C 可取消）"):
        try:
            from src.leader.roles import routing_context
            cr = run_coro(classify(leader, (_format_context(transcript)+"\n\n【当前用户消息】\n"+line).strip(),
                tool_context=routing_context(os.environ.get("OURAGENTTEAMS_WORKSPACE"), os.environ.get("OURAGENTTEAMS_DRAFT"))))
        except Exception as exc:
            console.print(f"任务识别未完成：{type(exc).__name__}。请重试。", style="red", markup=False)
            return {"action": "blocked", "reason": type(exc).__name__}
    if not cr.valid:
        cr.question = "未能可靠识别任务，请补充具体目标、已有材料和期望交付物；本次没有执行。"
    action = dispatch_action(cr)
    if action == "clarify":
        cr.question = cr.question.strip() or "请补充完成这个任务所需的信息。"
        _render_reply(cr.question)
        orch = Orchestrator(cfg).enable_goal()
        orch._original_task = (_format_context(transcript) + "\n\n【当前用户消息】\n" + line).strip()
        from src.leader.orchestrator import TaskState
        orch.state = TaskState.WAITING_INPUT
        orch.goal.update(phase="waiting_input", question=cr.question, reason=cr.question)
        orch._snapshot().save()
        console.print(f"会话：{orch.session_id} · 补充：ouragentteams resume {orch.session_id} --answer '补充信息'", markup=False)
        transcript.extend([{"role":"user","content":line},{"role":"assistant","content":cr.question,"goal_session":orch.session_id}])
        _cap_transcript(transcript)
        return {"action": "clarify", "question": cr.question, "valid": cr.valid, "session": orch.session_id}
    if action == "team":
        from src.cli.main import _progress_callback
        return _handle_team(line,transcript,cfg,leader,_run,_progress_callback, review_plan=review_plan)

    if cr.complexity == "complex":
        console.print(
            "[dim]此任务看起来较为复杂，你可以用 [bold]/team[/bold] 模式让整个团队协作完成。[/dim]"
        )

    trace = uuid.uuid4().hex
    from src.leader.query_router import RouteResult
    from src.leader.policy import writes_files
    rr = (RouteResult(classify=cr) if action == "chat"
          else route(cr,cfg,trace=trace))

    if rr.hint:
        console.print(f"[yellow]{rr.hint}[/yellow]")

    if rr.blocked:
        return {"action": "blocked", "reason": rr.hint}
    if action == "delegate":
        from src.cli.main import _progress_callback
        from src.leader.task_planner import Subtask
        task = (_format_context(transcript) + "\n\n【当前用户消息】\n" + line).strip()
        orch = Orchestrator(cfg).enable_goal(preflight=False)
        orch.leader = leader
        if orch.draft:
            orch.draft = prepare_draft(orch.workspace, orch.draft)
        orch.set_progress_callback(_progress_callback)
        plan = TaskPlan("单 Worker 目标", [Subtask("work", "完成用户目标", task,
            assigned_model=rr.worker.model, operation=cr.operation)])
        try:
            result = _run(orch.run(task, precomputed_plan=plan))
        except KeyboardInterrupt:
            console.print(f"已暂停；继续：ouragentteams resume {orch.session_id}")
            raise
        out = result.final_output
        _render_reply(out)
        console.print(f"会话：{orch.session_id} · 状态：{orch.state.value}", markup=False)
        if orch.state.value != "delivered":
            return {"action": "blocked", "reason": out, "session": orch.session_id, "state": orch.state.value}
        transcript.extend([{"role": "user", "content": line}, {"role": "assistant", "content": out}])
        _cap_transcript(transcript)
        artifact = verify_artifact(orch.workspace, orch.draft, orch.artifacts)
        return {"action": "delegate", "worker": rr.worker.model, "output": out,
                "artifact": artifact, "session": orch.session_id, "state": orch.state.value}

    messages: list[dict[str, str]] = [{"role": "system", "content": SINGLE_SYSTEM}]

    preference_text = scoped_profile(project_scope()).get("natural_language_summary", "")
    if preference_text:
        messages[0]["content"] += "\n用户偏好：\n" + preference_text

    if cr.needs_tools:
        rag_results = rag_query(line, n_results=3)
        rag_text = "\n".join(r["text"] for r in rag_results) if rag_results else ""
        extra = ""
        if rag_text:
            extra += f"\n\n【RAG 参考资料】\n{rag_text}"

        messages[0]["content"] += extra

    for m in transcript:
        messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": line})

    chosen_worker = adapter(cfg,rr.worker.model,trace) if rr.worker else None
    if rr.is_fallback and os.environ.get("OURAGENTTEAMS_WORKER"):
        console.print("[yellow]指定 Worker 不满足当前任务约束[/yellow]")
        return
    receipts, steps = {}, []
    workspace, draft = os.environ.get("OURAGENTTEAMS_WORKSPACE"), os.environ.get("OURAGENTTEAMS_DRAFT")
    if draft:
        draft = prepare_draft(workspace, draft)
    def observed(name, digest):
        if name == "write_draft":
            receipts[draft] = digest
    worker_to_use = BoundedWorker(chosen_worker or leader, cfg.monitor.timeout_threshold_s)
    model_label = worker_to_use.model
    with console.status(f"[bold green]{model_label} 思考中…", spinner="dots"):
        try:
            if rr.worker:
                from src.leader.policy import enforce_write_gate
                from src.memory.evidence import Evidence
                enforce_write_gate(Evidence(), project_scope(), cr.operation, rr.worker, trace)
            resp = run_coro(execute(worker_to_use,cr.operation,messages,
                            workspace=workspace, draft=draft, observe=observed, record=steps.append))
            artifact = verify_artifact(workspace, draft, receipts)
        except Exception as exc:
            from src.memory.evidence import Evidence
            Evidence().event("single_failed", trace, {"operation": cr.operation, "error": type(exc).__name__, "steps": steps})
            if draft or not chosen_worker or cr.needs_tools or writes_files(cr.operation) or os.environ.get("OURAGENTTEAMS_WORKER"):
                console.print(f"调用 {model_label} 未完成: {exc}", style="red", markup=False)
                return {"action": "blocked", "reason": str(exc)}
            console.print("[yellow]纯文本降级：Worker 调用失败，改由 Leader 回答；交付质量尚未验证。[/yellow]")
            resp = run_coro(execute(leader,cr.operation,messages))
            model_label = leader.model
            artifact = None

    text = (resp.content or "").strip()
    if not text:
        return {"action": "blocked", "reason": "模型返回空回复"}
    if artifact:
        text = Path(artifact["path"]).read_text(encoding="utf-8") + "\n\n已核验文件：" + artifact["path"]

    if chosen_worker:
        console.print(f"[dim]( 由 [cyan]{model_label}[/cyan] 回答 )[/dim]")

    from src.memory.evidence import Evidence
    Evidence().event("single_outcome",trace,{"worker":model_label,"operation":cr.operation,"tokens":resp.total_tokens,"cost":resp.cost_usd})
    console.print(f"[dim]trace: {trace}[/dim]")
    _render_reply(text)

    transcript.append({"role": "user", "content": line})
    transcript.append({"role": "assistant", "content": text})
    _cap_transcript(transcript)
    return {"action": action, "worker": model_label, "output": text, "artifact": artifact, "trace": trace}


# ── Team mode handler ────────────────────────────────────────────────────────

def _handle_team(
    initial_task: str,
    transcript: list[dict[str, str]],
    cfg: AppConfig,
    leader: OllamaWorker,
    _run,
    _progress_callback,
    *, review_plan=True,
) -> dict:
    """Full Team mode: plan → confirm → execute."""

    if not initial_task:
        try:
            initial_task = Prompt.ask(
                "[bold cyan]team[/bold cyan] 请输入任务描述", default=""
            ).strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not initial_task:
            console.print("[yellow]未输入任务，回到 Single 模式。[/yellow]")
            return

    console.print(
        Panel(
            f"[bold]Team 模式[/bold] — 任务: {initial_task}\n"
            "[dim]Leader 正在制定执行计划…[/dim]",
            border_style="magenta",
        )
    )

    if os.environ.get("OURAGENTTEAMS_DRAFT"):
        os.environ["OURAGENTTEAMS_DRAFT"] = prepare_draft(os.environ.get("OURAGENTTEAMS_WORKSPACE"), os.environ["OURAGENTTEAMS_DRAFT"])
    profiles = load_models_profile()
    user_profile = scoped_profile(project_scope())
    rag_results = rag_query(initial_task, n_results=3)
    rag_context = "\n".join(r["text"] for r in rag_results) if rag_results else ""
    tools = tool_description(os.environ.get("OURAGENTTEAMS_WORKSPACE"),os.environ.get("OURAGENTTEAMS_DRAFT"))

    ctx = _format_context(transcript)
    task_with_ctx = (ctx + "\n\n" + initial_task) if ctx else initial_task
    user_pref = run_coro(select_user_preferences(leader, task_with_ctx, user_profile))

    with console.status("[bold green]Leader 规划中…", spinner="dots"):
        plan: TaskPlan = run_coro(plan_task(
            leader,
            task_with_ctx,
            worker_profiles=profiles,
            user_preferences=user_pref,
            rag_context=rag_context,
            tool_context=tools,
            required_draft=os.environ.get("OURAGENTTEAMS_DRAFT"),
        ))

    console.print(f"\n[bold]Analysis:[/bold] {plan.analysis}")
    console.print(subtask_tree(_plan_to_tree_data(plan)))

    # ── Plan confirmation loop ──
    while review_plan:
        console.print(
            "\n[dim]操作: 直接输入修改意见 | [bold]/edit[/bold] 结构化编辑 "
            "| [bold]/go[/bold] 确认执行 | [bold]/cancel[/bold] 取消[/dim]"
        )
        try:
            cmd = Prompt.ask("[bold magenta]team/plan[/bold magenta]", default="").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("[dim]已取消 Team 模式。[/dim]")
            return

        if not cmd:
            continue

        if cmd.lower() in ("/cancel", "cancel"):
            console.print("[dim]已取消，回到 Single 模式。[/dim]")
            return

        if cmd.lower() in ("/go", "go", "y", "yes", "确认", "执行"):
            break

        # ── /edit structured editing ──
        edit_m = re.match(
            r"^/edit\s+(del|add|mod)\s*(.*)", cmd, re.IGNORECASE | re.DOTALL
        )
        if edit_m:
            action = edit_m.group(1).lower()
            arg = edit_m.group(2).strip()
            if action == "del":
                before = len(plan.subtasks)
                plan.subtasks = [s for s in plan.subtasks if s.id != arg]
                if len(plan.subtasks) < before:
                    console.print(f"[green]已删除子任务 {arg}[/green]")
                else:
                    console.print(f"[yellow]未找到子任务 {arg}[/yellow]")
            elif action == "add":
                new_id = f"sub_{uuid.uuid4().hex[:8]}"
                plan.subtasks.append(Subtask(
                    id=new_id,
                    title=arg[:60] or "新子任务",
                    description=arg,
                    importance=6,
                ))
                console.print(f"[green]已添加子任务 {new_id}: {arg[:60]}[/green]")
            elif action == "mod":
                parts = arg.split(maxsplit=1)
                if len(parts) == 2:
                    sid, new_desc = parts
                    found = False
                    for s in plan.subtasks:
                        if s.id == sid:
                            s.description = new_desc
                            s.title = new_desc[:60]
                            found = True
                            break
                    if found:
                        console.print(f"[green]已修改 {sid}[/green]")
                    else:
                        console.print(f"[yellow]未找到 {sid}[/yellow]")
                else:
                    console.print("[yellow]格式: /edit mod sub_1 \"新描述\"[/yellow]")

            console.print(subtask_tree(_plan_to_tree_data(plan)))
            continue

        if cmd.startswith("/edit"):
            console.print(
                "[bold]结构化编辑命令:[/bold]\n"
                "  /edit del <sub_id>         删除子任务\n"
                "  /edit add <描述>           添加子任务\n"
                "  /edit mod <sub_id> <描述>  修改子任务"
            )
            continue

        # ── Natural language modification ──
        console.print("[dim]Leader 根据你的意见重新规划…[/dim]")
        revision_prompt = (
            f"用户对以下执行计划提出了修改意见，请据此调整计划。\n\n"
            f"## 原计划\n{plan.analysis}\n子任务:\n"
            + "\n".join(f"- {s.id}: {s.title} — {s.description}" for s in plan.subtasks)
            + f"\n\n## 用户修改意见\n{cmd}\n\n"
            f"## 原始任务\n{initial_task}"
        )

        with console.status("[bold green]Leader 重新规划中…", spinner="dots"):
            plan = run_coro(plan_task(
                leader,
                revision_prompt,
                worker_profiles=profiles,
                user_preferences=user_pref,
                rag_context=rag_context,
                tool_context=tools,
            required_draft=os.environ.get("OURAGENTTEAMS_DRAFT"),
            ))

        console.print(f"\n[bold]Analysis:[/bold] {plan.analysis}")
        console.print(subtask_tree(_plan_to_tree_data(plan)))

    # ── Phase 2: Execute ──
    console.print(
        Panel("[bold]开始执行[/bold] — Leader 调度 Agent Team 协作", border_style="green")
    )

    orch = Orchestrator(cfg).enable_goal(preflight=False)
    orch.set_progress_callback(_progress_callback)
    orch.plan = plan

    subprocess.Popen(
        [sys.executable, "-m", "src.watchdog", "--session", orch.session_id],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        result = _run(orch.run(task_with_ctx, precomputed_plan=plan))
    except Exception as exc:
        console.print(f"执行未完成：{exc}；查看记录：sessions show {orch.session_id}", style="red", markup=False)
        return {"action": "blocked", "reason": str(exc), "session": orch.session_id}

    out = result.final_output.strip()
    console.print("\n[bold]── Leader 整合交付 ──[/bold]\n")
    _render_reply(out)
    console.print(
        f"\n[dim]质量均分: {result.total_quality_avg:.1f}/10 · "
        f"session [cyan]{orch.session_id}[/][/dim]\n"
    )

    transcript.append({"role": "user", "content": f"[Team 任务] {initial_task}"})
    transcript.append({"role": "assistant", "content": out})
    _cap_transcript(transcript)
    artifact = verify_artifact(orch.workspace, orch.draft, orch.artifacts) if orch.state.value == "delivered" else None
    return {"action": "team", "output": out, "session": orch.session_id,
            "state": orch.state.value, "artifact": artifact}


# ── Main REPL ────────────────────────────────────────────────────────────────

def run_interactive() -> None:
    """Dual-mode REPL entry point."""
    if not sys.stdin.isatty():
        console.print(
            "[yellow]非交互式环境：请使用 [bold]ouragentteams start \"…\"[/bold] "
            "或 [bold]ouragentteams --help[/bold][/yellow]"
        )
        raise typer.Exit(1)

    from src.cli.main import _progress_callback, _run

    cfg = load_config()
    leader = adapter(cfg, cfg.leader.model, "leader-chat:" + str(time.time_ns()))

    if not _run(leader.ping()):
        console.print(
            f"[red]Leader {cfg.leader.model!r} 不可用。[/red]\n"
            "请运行 ouragentteams doctor --infer 查看原因。"
        )
        raise typer.Exit(1)

    show_context(cfg)
    transcript: list[dict[str, str]] = []
    workers_local = ", ".join(w.model for w in cfg.workers_local) or "无"
    workers_api = ", ".join(w.model for w in cfg.workers_api) or "无"

    banner = (
        f"[bold]ourAgentTeams[/bold] — Leader: [cyan]{cfg.leader.model}[/cyan]\n"
        f"[dim]本地模型: {workers_local} · API 模型: {workers_api}[/dim]\n\n"
        "[dim][bold]Single 模式[/bold]（默认）：Leader 智能路由，选择最合适的模型回答每条消息。[/dim]\n"
        "[dim][bold]/team[/bold] <任务>：切换到 Team 模式，Leader 制定计划，整个团队协作执行。[/dim]\n"
        "[dim][bold]/help[/] · [bold]/mode[/] · [bold]/clear[/] · [bold]/exit[/][/dim]"
    )
    console.print(Panel(banner, title="交互模式", border_style="blue"))

    while True:
        prompt_label = "[bold cyan]single[/bold cyan]"
        try:
            line = Prompt.ask(f"\n{prompt_label}", default="").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]再见。[/dim]")
            return

        if not line:
            continue

        if line == "/status":
            show_context(cfg)
            continue
        if line.startswith("/leader "):
            model = line.partition(" ")[2].strip()
            try:
                candidate = adapter(cfg, model, "leader-switch:" + str(time.time_ns()))
                available = _run(candidate.ping())
            except Exception as exc:
                console.print(f"无法切换：{type(exc).__name__}；请先注册模型并运行 doctor。", markup=False)
                continue
            if available:
                cfg.leader.model, leader = model, candidate
                console.print(f"当前会话 Leader 已切换为 {model}", markup=False)
            else:
                console.print("模型不可用，保留原 Leader。", style="red")
            continue
        if line.startswith("/workspace "):
            from pathlib import Path
            try:
                os.environ["OURAGENTTEAMS_WORKSPACE"] = str(Path(line.partition(" ")[2]).resolve(strict=True))
                os.environ.pop("OURAGENTTEAMS_DRAFT", None)
                show_context(cfg)
            except OSError as exc:
                console.print(str(exc), style="red", markup=False)
            continue
        if line.startswith("/draft "):
            try:
                from src.leader.roles import confined
                from pathlib import Path
                workspace = os.environ.get("OURAGENTTEAMS_WORKSPACE")
                if not workspace:
                    raise ValueError("先用 /workspace PATH 指定工作区")
                draft = line.partition(" ")[2].strip()
                confined(Path(workspace), draft)
                os.environ["OURAGENTTEAMS_DRAFT"] = draft
                console.print(f"下一次文件交付：{draft}；已有文件将生成新版本。", markup=False)
            except ValueError as exc:
                console.print(str(exc), style="red", markup=False)
            continue
        if line == "/preferences":
            from src.cli.main import profile_show
            profile_show(raw=False, project=project_scope())
            continue
        if line.startswith(("/confirm ", "/forget ")):
            from src.memory import preferences
            command, _, key = line.partition(" ")
            try:
                if key not in {r["id"] for r in preferences.records(project_scope())}:
                    raise ValueError("当前项目中不存在该偏好")
                preferences.set_status(key, "active" if command == "/confirm" else "revoked")
                console.print("偏好已更新。")
            except ValueError as exc:
                console.print(str(exc), style="red", markup=False)
            continue
        # ── Global commands ──
        if line in ("/exit", "/quit", "exit", "quit"):
            console.print("[dim]再见。[/dim]")
            return

        if line in ("/help", "help", "?"):
            console.print(
                "[bold]模式[/bold]\n"
                "  当前默认为 [cyan]Single[/] 模式：Leader 对每条消息做领域分类，"
                "路由到最合适的可用模型回答。\n"
                "  [magenta]/team[/] <任务> 进入 Team 模式：Leader 制定执行计划，"
                "多轮确认后由整个 Agent Team 协作执行。\n\n"
                "[bold]Single 模式命令[/bold]\n"
                "  直接输入 — Leader 分类后路由模型回答\n\n"
                "[bold]Team 模式命令（规划阶段）[/bold]\n"
                "  直接输入 — 自然语言修改计划\n"
                "  [cyan]/edit del[/] <id> — 删除子任务\n"
                "  [cyan]/edit add[/] <描述> — 添加子任务\n"
                "  [cyan]/edit mod[/] <id> <描述> — 修改子任务\n"
                "  [cyan]/go[/] — 确认执行\n"
                "  [cyan]/cancel[/] — 取消回到 Single\n\n"
                "[bold]通用命令[/bold]\n"
                "  /status — 当前项目、配置、模型与文件授权\n"
                "  /workspace PATH · /draft FILE — 工作区与下一次文件交付\n"
                "  /leader MODEL — 切换当前会话 Leader\n"
                "  /remember 偏好（或‘记住：偏好’）· /preferences · /confirm ID · /forget ID\n"
                "  [cyan]/team[/] [任务] — 进入 Team 模式\n"
                "  [cyan]/single[/] — 回到 Single 模式\n"
                "  [cyan]/mode[/] — 查看当前模式\n"
                "  [cyan]/clear[/] — 清空对话上下文\n"
                "  [cyan]/exit[/] — 退出"
            )
            continue

        if line in ("/mode",):
            console.print("当前模式: [cyan]Single[/cyan]（输入 /team 进入 Team 流程）")
            continue

        if line in ("/clear", "/reset"):
            transcript.clear()
            console.print("[green]已清空对话上下文。[/green]")
            continue

        if line in ("/single",):
            console.print("[cyan]当前已在 Single 模式。[/cyan]")
            continue

        # ── /team trigger ──
        team_m = re.match(r"^/team\s*(.*)", line, re.DOTALL | re.IGNORECASE)
        if team_m:
            try:
                result = _handle_team(team_m.group(1).strip(), transcript, cfg, leader, _run, _progress_callback)
                if result and result.get("state") == "delivered":
                    os.environ.pop("OURAGENTTEAMS_DRAFT", None)
            except KeyboardInterrupt:
                console.print("任务已取消；如已开始执行，可用 sessions list 查看恢复点。")
            except Exception as exc:
                console.print(f"任务未完成：{exc}", style="red", markup=False)
            continue

        try:
            result = _handle_single(line, transcript, cfg, leader, _run)
            if result and (result.get("artifact") or result.get("state") == "delivered"):
                os.environ.pop("OURAGENTTEAMS_DRAFT", None)
        except KeyboardInterrupt:
            console.print("本次任务已取消；Team 的恢复点已保存。")
        except Exception as exc:
            console.print(f"本次任务未完成：{exc}", style="red", markup=False)
