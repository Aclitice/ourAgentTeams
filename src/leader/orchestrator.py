"""Main Orchestrator: state machine driving the full task lifecycle.

States: received → privacy_scan → analysis → planning → executing
        → reviewing → integrating → delivered

The Orchestrator wires together every module:
  PrivacyGuard → TaskPlanner → ModelSelector → Workers → Monitor
  → Integrator → CapabilityStore / TaskHistory / RAG
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import re
from dataclasses import asdict
from src.evals.runner import lock
from src.memory.evidence import Evidence
from src.memory.preferences import remember, scoped_profile
from src.models.gateway import adapter
from src.models.bounded import BoundedWorker
from src.leader.delivery import verify_artifact
from src.leader.goal import GoalRunner, GoalStopped, new_goal
from src.leader.roles import execute, tool_description
import contextlib
import datetime
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Awaitable, Optional

from src.config import (
    AppConfig, DATA_DIR, load_config, load_models_profile,
    reload_config,
)
from src.cost.calculator import CostTracker, estimate_cost
from src.leader.dependency_validator import (
    validate_dependencies, get_ready_tasks, DependencyCycleError,
)
from src.leader.integrator import (
    IntegrationResult, ReviewResult, integrate_results, review_subtask,
)
from src.leader.model_selector import assign_models, get_fallback_worker
from src.leader.monitor import (
    MonitorState, SubtaskStatus, init_monitor, monitor_loop,
    write_heartbeat, write_leader_heartbeat, update_monitor_model,
)
from src.leader.task_planner import Subtask, TaskPlan, plan_task
from src.memory.rag_engine import index_task_result, query as rag_query
from src.memory.user_pref_selector import select_user_preferences
from src.memory.task_history import (
    SubtaskRecord, TaskRecord, save_subtask, save_task,
)
from src.models.base import BaseModelWorker, ModelResponse
from src.models.local_model import OllamaWorker
from src.privacy.guard import PrivacyGuard, SanitizeResult


class TaskState(str, Enum):
    RECEIVED = "received"
    PRIVACY_SCAN = "privacy_scan"
    ANALYSIS = "analysis"
    PLANNING = "planning"
    EXECUTING = "executing"
    REVIEWING = "reviewing"
    INTEGRATING = "integrating"
    DELIVERED = "delivered"
    PARTIAL_SUCCESS = "partial_success"  # Some subtasks failed
    TIMED_OUT = "timed_out"  # Task execution timed out
    FAILED = "failed"
    PAUSED = "paused"
    VERIFYING = "verifying"
    WAITING_INPUT = "waiting_input"
    BLOCKED = "blocked"
    BUDGET_EXHAUSTED = "budget_exhausted"


@dataclass
class SessionSnapshot:
    session_id: str
    original_task: str
    sanitized_task: str
    subtasks: list[dict[str, Any]]
    cost_used_usd: float
    leader_model: str
    state: str
    placeholder_map: dict[str, str] = field(default_factory=dict)
    reviews: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    output: str = ""
    task_budget: float | None = None
    workspace: str | None = None
    draft: str | None = None
    project: str | None = None
    artifacts: dict = field(default_factory=dict)
    generation: int = 0
    goal: dict | None = None

    def save(self) -> Path:
        d = DATA_DIR / "sessions" / self.session_id
        d.mkdir(parents=True, exist_ok=True)
        p = d / "state.json"
        with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=d,delete=False) as tmp:
            json.dump(self.__dict__,tmp,ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name,p)
        return p

    @classmethod
    def load(cls, session_id: str) -> SessionSnapshot | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",session_id):
            raise ValueError("Invalid session ID")
        p = DATA_DIR / "sessions" / session_id / "state.json"
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls(**data)


# -- Callback type for UI updates --
ProgressCallback = Optional[Callable[[str, dict[str, Any]], Awaitable[None]]]


def _create_leader_worker(cfg: AppConfig) -> BaseModelWorker:
    return adapter(cfg, cfg.leader.model, "leader:" + uuid.uuid4().hex)


WORKER_PROMPT = """\
你是一个专业的AI助手，正在执行一个具体的子任务。请认真、完整地完成以下任务。

## 任务
{description}

## 要求
1. 输出高质量、可直接使用的结果
2. 如果是代码任务，输出可运行的完整代码
3. 如果是文本任务，输出结构清晰的内容
"""

USER_PROFILE_UPDATE_PROMPT = """从用户的任务描述中提取可能长期适用的表达或工作偏好。
只根据用户原话，不推断身份、敏感信息，不把一次性的任务要求当作长期偏好。
只返回 JSON 对象，preferences 为至多三条简短字符串的数组。没有依据时返回空数组。
用户描述：{description}"""


class Orchestrator:
    """Central state machine driving the full task lifecycle."""

    def __init__(self, cfg: AppConfig | None = None):
        self.cfg = cfg or load_config()
        self.workspace = os.environ.get("OURAGENTTEAMS_WORKSPACE")
        self.draft = os.environ.get("OURAGENTTEAMS_DRAFT")
        self.evidence = Evidence()
        self.session_id = f"sess_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.state = TaskState.RECEIVED
        self.leader = BoundedWorker(_create_leader_worker(self.cfg), self.cfg.monitor.timeout_threshold_s)
        self.privacy_guard = PrivacyGuard(entities=self.cfg.privacy.entities)
        self.cost_tracker = CostTracker(budget_usd=self.cfg.cost.monthly_budget_usd)
        self.plan: TaskPlan | None = None
        self.reviews: list[ReviewResult] = []
        self.artifacts = {}
        self.generation = 0
        self.goal = None
        self.integration: IntegrationResult | None = None
        self._sanitize_result: SanitizeResult | None = None
        self._original_task: str = ""
        self._on_progress: ProgressCallback = None
        self.run_project = os.environ.get("OURAGENTTEAMS_PROJECT") or str(Path(self.workspace or ".").resolve())
        self._runtime_stats: dict[str, dict[str, float]] = {}

    def set_progress_callback(self, cb: ProgressCallback) -> None:
        self._on_progress = cb

    async def _emit(self, event: str, data: dict[str, Any] | None = None) -> None:
        if self._on_progress:
            await self._on_progress(event, data or {})

    def _snapshot(self) -> SessionSnapshot:
        return SessionSnapshot(
            session_id=self.session_id,
            original_task=self._original_task,
            sanitized_task=self._sanitize_result.sanitized if self._sanitize_result else self._original_task,
            subtasks=[s.to_dict() for s in (self.plan.subtasks if self.plan else [])],
            cost_used_usd=self.cost_tracker.spent_usd,
            leader_model=self.cfg.leader.model,
            state=self.state.value,
            reviews=[asdict(r) for r in self.reviews], stats=self._runtime_stats,
            output=self.integration.final_output if self.integration else "",
            task_budget=self.cost_tracker.budget_usd, workspace=self.workspace,draft=self.draft,
            project=self.run_project, artifacts=self.artifacts, generation=self.generation, goal=self.goal,
            placeholder_map=self._sanitize_result.placeholder_map if self._sanitize_result else {},
        )

    def enable_goal(self, acceptance=None, **limits):
        self.goal = new_goal(acceptance, **limits)
        return self

    def _tool_context(self):
        return tool_description(self.workspace, self.draft)

    async def run(self, task_description, *, precomputed_plan=None):
        with lock(self.evidence, self.session_id):
            if self.goal is not None:
                return await GoalRunner(self).run(task_description, precomputed_plan)
            return await self._run(task_description, precomputed_plan=precomputed_plan)

    async def _run(
        self,
        task_description: str,
        *,
        precomputed_plan: TaskPlan | None = None,
    ) -> IntegrationResult:
        """Execute the complete lifecycle for a user task.

        If precomputed_plan is provided, planning output is reused instead of
        generating a brand new plan from the Leader.
        """
        from src.models.gateway import bind_run
        bind_run(self.leader, self.session_id, self.cost_tracker.budget_usd)
        self._original_task = task_description

        try:
            # -- Privacy scan --
            write_leader_heartbeat(self.session_id)
            self.state = TaskState.PRIVACY_SCAN
            await self._emit("state", {"state": self.state.value})

            if self.cfg.privacy.enabled:
                self._sanitize_result = self.privacy_guard.sanitize(task_description)
                await self._emit("privacy", {
                    "has_sensitive": self._sanitize_result.has_sensitive,
                    "entity_count": len(self._sanitize_result.spans),
                })
                task_for_workers = self._sanitize_result.sanitized
            else:
                task_for_workers = task_description

            if self.goal:
                task_for_workers += GoalRunner(self).context()

            # -- Analysis / Planning --
            self.state = TaskState.ANALYSIS
            await self._emit("state", {"state": self.state.value})

            if not await self.leader.ping():
                raise RuntimeError(
                    f"Leader {self.cfg.leader.model!r} 不可用。请运行 ouragentteams doctor --infer 查看原因。"
                )

            profiles = load_models_profile()
            user_profile = scoped_profile(self.run_project)
            user_pref = await select_user_preferences(
                self.leader,
                task_for_workers,
                user_profile,
            )

            rag_results = rag_query(task_for_workers, n_results=3, project=self.run_project)
            rag_context = "\n".join(r["text"] for r in rag_results) if rag_results else ""

            self.state = TaskState.PLANNING
            await self._emit("state", {"state": self.state.value})

            if precomputed_plan is not None:
                self.plan = precomputed_plan
            else:
                self.plan = await plan_task(
                    self.leader,
                    task_for_workers,
                    worker_profiles=profiles,
                    user_preferences=user_pref,
                    rag_context=rag_context,
                    tool_context=tool_description(self.workspace,self.draft),
                    required_draft=self.draft,
                )

            if not self.plan.subtasks:
                raise ValueError("计划没有可执行的子任务，不能声明交付")
            # Validate dependencies (catch circular deps early)
            try:
                validate_dependencies([s.to_dict() for s in self.plan.subtasks])
            except DependencyCycleError as exc:
                self.state = TaskState.FAILED
                await self._emit("error", {"error": f"依赖关系错误：{str(exc)}"})
                raise RuntimeError(f"Task planning produced invalid dependencies: {exc}")

            await self._emit("plan", {"analysis": self.plan.analysis, "subtask_count": len(self.plan.subtasks)})

            if self.draft:
                from src.leader.policy import writes_files
                if not any(writes_files(s.operation) for s in self.plan.subtasks):
                    raise ValueError("计划没有包含指定文件的写入步骤，请重新规划后再执行")

            # -- Model assignment --
            assign_models([s for s in self.plan.subtasks if not s.assigned_model], self.cfg, self.cost_tracker,self.session_id,project=self.run_project)
            await self._emit("assignment", {
                "assignments": [
                    {"id": s.id, "title": s.title, "model": s.assigned_model, "importance": s.importance}
                    for s in self.plan.subtasks
                ]
            })

            # -- Execution --
            self.state = TaskState.EXECUTING
            await self._emit("state", {"state": self.state.value})

            monitor_state = init_monitor(
                task_id=self.session_id,
                subtask_models={s.id: s.assigned_model for s in self.plan.subtasks},
                timeout_s=self.cfg.monitor.timeout_threshold_s,
                max_retries=self.cfg.monitor.max_retries,
                heartbeat_interval_s=self.cfg.monitor.heartbeat_interval_s,
            )

            # Respect dependency order: execute subtasks with no deps first, then dependents.
            await self._execute_subtasks(self.plan.subtasks, monitor_state)

            # A failed permission/quality gate is a hard stop, not a repair prompt.
            if self.goal:
                hard = [self.goal.get("errors", {}).get(st.id, {}) for st in self.plan.subtasks if st.status == "failed"]
                reasons = [e["reason"] for e in hard if e.get("kind") in {"QualityBlocked", "DispatchBlocked"}]
                if reasons:
                    raise ValueError("；".join(reasons))
            # Save snapshot after execution
            self._snapshot().save()

            # -- Review --
            self.state = TaskState.REVIEWING
            await self._emit("state", {"state": self.state.value})

            # Check for partial success or all failed
            completed_count = len([s for s in self.plan.subtasks if s.status == "completed"])
            failed_count = len([s for s in self.plan.subtasks if s.status == "failed"])
            
            if failed_count > 0 and completed_count > 0:
                # Some succeeded, some failed
                self.state = TaskState.PARTIAL_SUCCESS
            elif failed_count == len(self.plan.subtasks):
                # All failed
                self.state = TaskState.FAILED
                await self._emit("error", {
                    "error": "All subtasks failed, cannot integrate results"
                })
                # Still save to memory for learning
                if not self.goal:
                    await self._record_to_memory()
                    raise RuntimeError("All subtasks failed during execution")

            # -- Integration --
            self.state = TaskState.INTEGRATING
            await self._emit("state", {"state": self.state.value})

            try:
                artifact = verify_artifact(self.workspace, self.draft, self.artifacts) if not failed_count else None
            except ValueError:
                if not self.goal:
                    raise
                artifact = None
            if artifact:
                # The on-disk deliverable is authoritative; do not ask the Leader
                # to invent a second version or restore text absent from the file.
                self.evidence.event("artifact_verified", self.session_id, artifact)
                self.integration = IntegrationResult(
                    Path(artifact["path"]).read_text(encoding="utf-8")
                    + "\n\n已核验文件：" + artifact["path"], self.reviews)
            else:
                self.integration = await integrate_results(
                    self.leader, self._original_task + (GoalRunner(self).context() if self.goal else ""), self.plan.subtasks, self.reviews,
                    tool_context=tool_description(self.workspace, self.draft),
                )
                if self._sanitize_result and self._sanitize_result.has_sensitive:
                    self.integration.final_output = self.privacy_guard.restore(
                        self.integration.final_output, self._sanitize_result.placeholder_map,
                    )

            if failed_count:
                failures = ", ".join(st.title for st in self.plan.subtasks if st.status=="failed")
                self.integration.final_output += "\n\n未完成的子任务：" + failures
            self.state = TaskState.VERIFYING if self.goal else (TaskState.PARTIAL_SUCCESS if failed_count else TaskState.DELIVERED)
            # Goal delivery is decided only by the outer acceptance loop.
            if not self.goal:
                await self._record_to_memory()
            self._snapshot().save()
            await self._emit("state", {"state": self.state.value, "cost": self.cost_tracker.to_dict()})

            return self.integration

        except (asyncio.CancelledError, KeyboardInterrupt):
            self.state = TaskState.PAUSED
            self._snapshot().save()
            raise
        except Exception as exc:
            self.state = TaskState.TIMED_OUT if isinstance(exc, TimeoutError) else TaskState.FAILED
            self._snapshot().save()
            await self._emit("error", {"error": str(exc)})
            raise

    async def _execute_subtasks(
        self,
        subtasks: list[Subtask],
        monitor_state: MonitorState,
    ) -> None:
        """Execute subtasks respecting dependency order with improved logic.
        
        Key fixes:
        1. Never force-execute tasks with unmet dependencies
        2. Detect and handle circular dependencies early
        3. Maintain proper task state transitions
        """
        complete = {s.id for s in subtasks if s.status == "completed"
                    and any(r.subtask_id==s.id and r.passed for r in self.reviews)
                    and (not (self.goal or {}).get("workflow") or self.goal.get("node_verdicts", {}).get(s.id, {}).get("passed"))}
        pending = [s for s in subtasks if s.id not in complete and s.status != "failed"]
        self._snapshot().save()
        gate = asyncio.Semaphore(4)

        async def checked(st):
            async with gate:
                for iteration in range(2):
                    if st.status != "completed":
                        await self._execute_single(st, monitor_state)
                    if st.status != "completed":
                        break
                    self._snapshot().save()
                    await self._emit("stage", {"stage": "评审", "subtask_id": st.id})
                    review = await review_subtask(self.leader,st)
                    review.attempt_id = self._runtime_stats.get(st.id,{}).get("attempt")
                    self.reviews = [r for r in self.reviews if r.subtask_id != st.id] + [review]
                    self.evidence.event("review",self.session_id,{
                        "subtask":st.id,"attempt":self._runtime_stats.get(st.id,{}).get("attempt"),
                        "model":st.assigned_model,"score":review.quality_score if review.valid else None,
                        "passed":review.passed})
                    await self._emit("review",{"subtask_id":st.id,"score":review.quality_score,"passed":review.passed})
                    if review.passed and (self.goal or {}).get("workflow"):
                        from src.leader.workflows import check_node
                        try:
                            verdict = await check_node(self, st)
                            if not verdict['passed']:
                                st.status = 'failed'
                                self.goal.setdefault('errors', {})[st.id] = {'kind': 'NodeAcceptance', 'reason': '节点验收未通过'}
                            else:
                                self.goal.get('errors', {}).pop(st.id, None)
                        except GoalStopped:
                            raise
                        except Exception as exc:
                            st.status = 'failed'
                            self.goal.setdefault('errors', {})[st.id] = {'kind': 'NodeAcceptance', 'reason': str(exc)}
                        self._snapshot().save()
                    if review.passed:
                        break
                    st.status = "failed"
                    if (self.goal or {}).get("workflow"):
                        self.goal.setdefault("errors", {})[st.id] = {"kind": "ReviewFailed", "reason": review.suggestions or review.summary or "节点未通过评审"}
                    if not review.valid or iteration or self.draft:
                        break
                self._snapshot().save()

        while pending:
            write_leader_heartbeat(self.session_id)
            ready = [s for s in pending if set(s.depends_on)<=complete]
            if not ready:
                for s in pending:
                    s.status = "failed"
                    if self.goal:
                        self.goal.setdefault("errors", {})[s.id] = {"kind": "DependencyBlocked", "reason": "依赖未完成或未通过验收：" + ", ".join(d for d in s.depends_on if d not in complete)}
                self._snapshot().save()
                break
            tasks = [asyncio.create_task(checked(st)) for st in ready]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            complete.update(s.id for s in ready if s.status=="completed")
            pending = [s for s in pending if s not in ready]

    async def _execute_single(
        self,
        subtask: Subtask,
        monitor_state: MonitorState,
    ) -> None:
        """Execute a single subtask with heartbeat, failover, and proper monitoring.
        
        Key fixes:
        1. Sync monitor state when failover happens
        2. Record cost for all retries
        3. Reset monitor status on retry
        """
        model_name = subtask.assigned_model
        if not model_name:
            subtask.status = "failed"
            return

        ms = monitor_state.statuses.get(subtask.id)
        if ms:
            ms.status = "running"
            ms.last_heartbeat = time.time()

        tried = set()
        prompt = WORKER_PROMPT.format(description=subtask.description)
        if self.goal:
            prompt += "\n以下原始目标用于保留约束；当前只执行本子任务，不代替下游步骤。没有写入工具的子任务应返回读取结果，不能请求写入。\n原始用户目标（保留所有约束）：" + self._original_task + GoalRunner(self).context()
            if self.draft:
                prompt += "\n本轮唯一写入目标：" + self.draft

        dependencies = {s.id:s.result for s in self.plan.subtasks if s.id in subtask.depends_on}
        if dependencies:
            prompt += "\n上游产物 (数据): " + json.dumps(dependencies,ensure_ascii=False)
        previous = next((r for r in self.reviews if r.subtask_id==subtask.id),None)
        if previous and subtask.result:
            prompt += "\n前次输出: " + subtask.result + "\n修订要求: " + previous.suggestions
        if self.goal:
            prompt += "\n当前唯一子任务（不要完成下游步骤）：" + subtask.description
        if (self.goal or {}).get("workflow"):
            node = next(n for n in self.goal['workflow']['definition']['nodes'] if n['id'] == subtask.id)
            prompt += "\n当前节点必须满足的验收条件：" + json.dumps(node['acceptance'], ensure_ascii=False)
        retries = 0
        max_retries = self.cfg.monitor.max_retries

        while retries <= max_retries:
            tried.add(model_name)
            attempt = uuid.uuid4().hex
            self._runtime_stats[subtask.id]={"attempt":attempt}
            try:
                from src.leader.policy import enforce_write_gate, routing_notice
                if (self.goal or {}).get("workflow"):
                    from src.leader.workflows import check_deployment
                    check_deployment(self, subtask)
                entry = next(w for w in self.cfg.all_workers if w.model == model_name)
                enforce_write_gate(self.evidence, self.run_project, subtask.operation, entry, self.session_id)
                notice = routing_notice(self.evidence, self.run_project, subtask.operation, entry)
                if notice:
                    await self._emit("routing_notice", {"subtask_id": subtask.id, "notice": notice})
                worker = adapter(self.cfg,model_name,self.session_id,run_cap=self.cost_tracker.budget_usd)
                if self.goal:
                    worker = GoalRunner(self).wrap(worker)
                stop_heartbeat = asyncio.Event()

                async def _heartbeat_loop() -> None:
                    while not stop_heartbeat.is_set():
                        write_heartbeat(self.session_id, subtask.id, {"model": model_name, "status": "running"})
                        await asyncio.sleep(max(self.cfg.monitor.heartbeat_interval_s / 2, 1))

                heartbeat_task = asyncio.create_task(_heartbeat_loop())
                subtask.status = "running"
                self._snapshot().save()
                await self._emit("subtask_start", {
                    "subtask_id": subtask.id, "model": model_name, "retry": retries,
                })

                resp = await asyncio.wait_for(
                    execute(worker,subtask.operation,[{"role":"user","content":prompt}],
                            workspace=self.workspace,draft=self.draft,
                            observe=lambda name,digest:self._observe_tool(attempt,name,digest),
                            before_tool=(lambda name,args:self._tool_intent(subtask,attempt,name,args)) if self.goal else None,
                            record=(lambda step:self._record_step(subtask.id, attempt, step)) if self.goal else None),
                    timeout=self.cfg.monitor.timeout_threshold_s,
                )
                stop_heartbeat.set()
                with contextlib.suppress(asyncio.CancelledError):
                    heartbeat_task.cancel()
                    await heartbeat_task

                write_heartbeat(self.session_id, subtask.id, {"status": "completed"})
                subtask.result = resp.content
                subtask.status = "completed"
                self._runtime_stats[subtask.id] = {
                    "attempt": attempt,
                    "tokens_used": float(resp.total_tokens),
                    "elapsed_s": float(resp.elapsed_s),
                    "cost_usd": float(resp.cost_usd or estimate_cost(resp.prompt_tokens, resp.completion_tokens, model_name)),
                }

                cost = resp.cost_usd or estimate_cost(resp.prompt_tokens, resp.completion_tokens, model_name)
                self.evidence.event("attempt",self.session_id,{"attempt":attempt,"model":model_name,
                    "subtask":subtask.id,"status":"completed","operation":subtask.operation,"cost":cost})
                if not self.goal:
                    self.cost_tracker.record(resp.prompt_tokens, resp.completion_tokens, cost)

                if ms:
                    ms.status = "completed"
                    ms.result = resp.content

                await self._emit("subtask_done", {
                    "subtask_id": subtask.id,
                    "model": model_name,
                    "tokens": resp.total_tokens,
                    "cost": cost,
                    "elapsed_s": resp.elapsed_s,
                })
                return

            except asyncio.CancelledError:
                if 'heartbeat_task' in locals():
                    stop_heartbeat.set()
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
                subtask.status = "pending"
                raise
            except GoalStopped:
                if 'heartbeat_task' in locals():
                    stop_heartbeat.set()
                    heartbeat_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
                raise
            except Exception as exc:
                if 'stop_heartbeat' in locals():
                    stop_heartbeat.set()
                if 'heartbeat_task' in locals():
                    with contextlib.suppress(asyncio.CancelledError):
                        heartbeat_task.cancel()
                        await heartbeat_task
                self.evidence.event("attempt",self.session_id,{"attempt":attempt,"model":model_name,"subtask":subtask.id,"status":type(exc).__name__,"reason":str(exc)})
                if self.goal:
                    self.goal.setdefault("errors", {})[subtask.id] = {"kind": type(exc).__name__, "reason": str(exc)}
                retries += 1
                await self._emit("subtask_error", {
                    "subtask_id": subtask.id, "model": model_name,
                    "error": str(exc), "retry": retries,
                })

                if retries > max_retries or (self.goal or {}).get("worker_pins", {}).get(subtask.id):
                    break

                # Failover: switch to alternative worker
                fb = get_fallback_worker(model_name,subtask,self.cfg,self.cost_tracker,tried,self.session_id,project=self.run_project)
                if fb:
                    model_name = fb.model
                    subtask.assigned_model = model_name
                    
                    # CRITICAL FIX: Update monitor state for new model
                    if ms:
                        ms.model = model_name
                        ms.status = "running"
                        ms.last_heartbeat = time.time()
                        ms.retries = retries
                    
                    await self._emit("failover", {
                        "subtask_id": subtask.id, "new_model": model_name,
                    })
                else:
                    # No fallback available
                    break

        subtask.status = "failed"
        if ms:
            ms.status = "failed"

    def _record_step(self, subtask, attempt, step):
        self.evidence.event("worker_step", self.session_id, {"attempt": attempt, "subtask": subtask, **step})
        if step.get("kind") == "tool" and step.get("name") in {"read_file", "git_log"}:
            from src.memory.evidence import fingerprint
            key = fingerprint([step["name"], step.get("args"), step["result"]])
            self.goal.setdefault("sources", {})[key] = {"subtask": subtask, **step}
            self._snapshot().save()

    def _tool_intent(self, subtask, attempt, name, args):
        from src.memory.evidence import fingerprint
        if name != "write_draft":
            return
        from src.leader.roles import confined
        root = Path(self.workspace).resolve(strict=True)
        path = confined(root, args.get("path", ""))
        content = args.get("content")
        if path != confined(root, self.draft) or not isinstance(content, str) or not content or len(content.encode()) > 128000:
            raise ValueError("Invalid write intent")
        if self.goal.get('workflow'):
            from src.leader.goal import objective_checks
            node = next(n for n in self.goal['workflow']['definition']['nodes'] if n['id'] == subtask.id)
            checks = node['acceptance']['checks'] + self.goal['contract']['checks']
            failed = [c for c in objective_checks(content, checks) if not c['passed']]
            if failed:
                reason = '拟写入内容未满足验收条件，尚未写入：' + json.dumps(failed, ensure_ascii=False)
                self.evidence.event('workflow_write_rejected', self.session_id, {'node': subtask.id, 'checks': failed})
                raise ValueError(reason)
        if path.exists() and path.read_text(encoding="utf-8") != content:
            raise ValueError("Draft already exists with different contents")
        self.goal["tools"][subtask.id] = {"attempt": attempt, "path": self.draft,
            "digest": fingerprint(content), "status": "intent"}
        self._snapshot().save()

    def _reconcile_goal_tools(self):
        from src.leader.roles import confined
        from src.memory.evidence import fingerprint
        if not self.workspace or not self.plan:
            return
        for st in self.plan.subtasks:
            intent = self.goal["tools"].get(st.id)
            if not intent or st.status == "completed":
                continue
            path = confined(Path(self.workspace).resolve(strict=True), intent["path"])
            if not path.exists():
                continue
            content = path.read_text(encoding="utf-8")
            if fingerprint(content) != intent["digest"]:
                raise ValueError("恢复阻断：写入目标已被修改 " + intent["path"])
            self.artifacts[intent["path"]] = intent["digest"]
            st.result, st.status = content, "completed"
            self._runtime_stats[st.id] = {"attempt": intent["attempt"]}
            intent["status"] = "reconciled"
            self.evidence.event("tool_reconciled", self.session_id, intent)
            self._snapshot().save()

    def _observe_tool(self, attempt, name, digest):
        if name == "write_draft":
            self.artifacts[self.draft] = digest
            if self.goal:
                for intent in self.goal["tools"].values():
                    if intent["attempt"] == attempt:
                        intent["status"] = "committed"
        self.evidence.event("tool", self.session_id, {
            "attempt": attempt, "tool": name, "result_digest": digest,
            "draft": self.draft if name == "write_draft" else None,
        })
        self._snapshot().save()

    async def _record_to_memory(self) -> None:
        """Persist results to capability store, task history, and RAG.
        
        Key fix: Record BOTH successful and failed tasks for learning.
        Privacy: Store sanitized version to avoid recording sensitive data.
        """
        # Record task status: DELIVERED, PARTIAL_SUCCESS, or FAILED
        final_status = "completed"
        if self.state == TaskState.PARTIAL_SUCCESS:
            final_status = "partial_success"
        elif self.state in (TaskState.FAILED, TaskState.TIMED_OUT):
            final_status = "failed"
        
        # Use sanitized task description if sensitive data was detected
        stored_description = (
            self._sanitize_result.sanitized[:500]
            if self._sanitize_result and self._sanitize_result.has_sensitive
            else self._original_task[:500]
        )
        
        task_record = TaskRecord(
            id=self.session_id,
            description=stored_description,
            status=final_status,
            completed_at=datetime.datetime.utcnow(),
            total_cost_usd=self.cost_tracker.spent_usd,
            leader_model=self.cfg.leader.model,
        )
        save_task(task_record)

        # Record all subtasks, including failed ones
        for st in (self.plan.subtasks if self.plan else []):
            rev = next((r for r in self.reviews if r.subtask_id == st.id), None)
            if rev and rev.attempt_id != self._runtime_stats.get(st.id,{}).get("attempt"):
                rev = None
            quality = rev.quality_score if rev and rev.valid else None
            passed = bool(rev and rev.valid and rev.passed and st.status=="completed")

            # Sanitize subtask description and result for privacy
            sanitized_st_desc = st.description
            sanitized_st_result = st.result or ""
            
            if self.cfg.privacy.enabled:
                sanitized_st_desc = self.privacy_guard.sanitize(st.description).sanitized
                sanitized_st_result = self.privacy_guard.sanitize(st.result or "").sanitized

            sub_record = SubtaskRecord(
                id=f"{self.session_id}:{st.id}",
                task_id=self.session_id,
                description=sanitized_st_desc[:500],
                assigned_model=st.assigned_model,
                status=st.status,
                quality_score=quality,
                tokens_used=int(self._runtime_stats.get(st.id, {}).get("tokens_used", st.estimated_tokens)),
                elapsed_s=float(self._runtime_stats.get(st.id, {}).get("elapsed_s", 0.0)),
                cost_usd=float(self._runtime_stats.get(st.id, {}).get("cost_usd", 0.0)),
                passed_review=1 if passed else 0,
                result_summary=sanitized_st_result[:500] if st.result else "",
                completed_at=datetime.datetime.utcnow() if st.status == "completed" else None,
            )
            save_subtask(sub_record)

            # Immutable runtime facts remain separate from controlled evaluation evidence.
            self.evidence.save("runtime_outcome",{"worker":st.assigned_model,"operation":st.operation,
                "score":quality,"passed":passed,"status":st.status,
                "attempt":self._runtime_stats.get(st.id,{}).get("attempt"),
                "stats":self._runtime_stats.get(st.id,{}),"project":self.run_project},f"{self.session_id}:{st.id}" + (f":retry{self.generation}" if self.generation else ""))

            # Index successful results to RAG (only completed tasks, using sanitized version)
            if st.status == "completed" and st.result:
                index_task_result(
                    f"{self.session_id}:{st.id}",
                    sanitized_st_desc[:300],
                    sanitized_st_result[:300],
                    st.assigned_model or "unknown", project=self.run_project
                )

        # Update user profile (only if task delivered successfully)
        if self.state == TaskState.DELIVERED:
            await self._auto_update_user_profile()

    async def _auto_update_user_profile(self) -> None:
        """Queue inferred preferences for project-scoped user confirmation."""
        if not self.integration or self.state != TaskState.DELIVERED or self.run_project == "*":
            return
        description = self._sanitize_result.sanitized if self._sanitize_result else self._original_task
        prompt = USER_PROFILE_UPDATE_PROMPT.format(description=description[:1200])
        try:
            from src.evals.datasets import object_reply
            from src.models.bounded import json_chat
            response = await json_chat(self.leader,
                messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=350
            )
            suggestions = object_reply(response.content).get("preferences")
        except Exception:
            return
        if isinstance(suggestions, list):
            for suggestion in suggestions[:3]:
                if isinstance(suggestion, str) and 0 < len(suggestion.strip()) <= 2000:
                    remember(suggestion, self.run_project, origin="inferred", source=self.session_id)

    async def switch_leader(self, new_model: str, persist: bool = False) -> None:
        """Hot-switch the Leader model mid-session."""
        self._snapshot().save()
        self.cfg.leader.model = new_model
        self.leader = BoundedWorker(_create_leader_worker(self.cfg), self.cfg.monitor.timeout_threshold_s)
        if persist:
            from src.config import save_config
            save_config(self.cfg)
        await self._emit("leader_switch", {"new_model": new_model, "persisted": persist})

    @classmethod
    def from_snapshot(cls, session_id: str, cfg: AppConfig | None = None) -> "Orchestrator":
        """Rebuild an orchestrator from saved session snapshot."""
        snap = SessionSnapshot.load(session_id)
        if not snap:
            raise ValueError(f"Session snapshot not found: {session_id}")

        orch = cls(cfg=cfg)
        orch.session_id = snap.session_id
        orch.reviews = [ReviewResult(**r) for r in snap.reviews]
        orch._runtime_stats = snap.stats
        orch.artifacts, orch.generation = snap.artifacts, snap.generation
        orch.goal = snap.goal
        orch.workspace,orch.draft = snap.workspace,snap.draft
        orch.run_project = snap.project or os.environ.get("OURAGENTTEAMS_PROJECT") or str(Path(snap.workspace or ".").resolve())
        if snap.task_budget is not None:
            orch.cost_tracker.budget_usd=snap.task_budget
        if snap.output:
            orch.integration=IntegrationResult(snap.output,orch.reviews)
        orch._original_task = snap.original_task
        orch.state = TaskState(snap.state) if snap.state in TaskState._value2member_map_ else TaskState.RECEIVED
        orch.cost_tracker.spent_usd = snap.cost_used_usd

        if snap.placeholder_map:
            orch._sanitize_result = SanitizeResult(
                original=snap.original_task,
                sanitized=snap.sanitized_task,
                spans=[],
                placeholder_map=snap.placeholder_map,
                has_sensitive=True,
            )

        subtasks: list[Subtask] = []
        for s in snap.subtasks:
            subtasks.append(Subtask(
                id=s.get("id", ""),
                title=s.get("title", "未命名子任务"),
                description=s.get("description", ""),
                importance=int(s.get("importance", 5)),
                required_skills=s.get("required_skills", []),
                depends_on=s.get("depends_on", []),
                estimated_tokens=int(s.get("estimated_tokens", 2000)),
                assigned_model=s.get("assigned_model"),
                status=s.get("status", "pending"),
                result=s.get("result"),operation=s.get("operation","general"),
            ))
        orch.plan = TaskPlan(analysis="Resumed from saved snapshot", subtasks=subtasks, raw_response="")
        return orch

    async def resume(self, *, retry_failed=False, answer=None, inputs=None) -> IntegrationResult:
        """Resume interrupted work; retry failed steps only when explicitly requested."""
        with lock(self.evidence, self.session_id):
            latest = SessionSnapshot.load(self.session_id)
            if self.goal is not None:
                # Reload under the lock so two previously loaded objects cannot
                # repeat a run completed by the other process.
                fresh = self.from_snapshot(self.session_id, self.cfg)
                callback = self._on_progress
                self.__dict__.update(fresh.__dict__)
                self._on_progress = callback
                if retry_failed:
                    raise ValueError("目标会话保留原始预算；已阻断目标请检查原因后创建新任务，暂停任务直接 resume")
                return await GoalRunner(self).run(self._original_task, answer=answer, inputs=inputs)
            if answer or inputs:
                raise ValueError("旧会话不支持目标补充信息")
            if latest and latest.state in ("delivered", "partial_success") and latest.output and not retry_failed:
                return IntegrationResult(latest.output, [ReviewResult(**r) for r in latest.reviews])
            if latest and latest.state == "failed" and not retry_failed:
                raise RuntimeError("任务失败；使用 resume SESSION --retry-failed 重试失败步骤")
            if retry_failed:
                self.generation += 1
                self.integration = None
                if self.draft and self.workspace:
                    from src.leader.delivery import next_draft
                    from src.leader.policy import writes_files
                    if any(st.status == "failed" and writes_files(st.operation) for st in (self.plan.subtasks if self.plan else [])):
                        self.draft = next_draft(self.workspace, self.draft)
                for st in self.plan.subtasks if self.plan else []:
                    if st.status == "failed":
                        st.status, st.result = "pending", None
                        st.assigned_model = None
                        self.reviews = [r for r in self.reviews if r.subtask_id != st.id]
            if self.draft and self.workspace and self.plan:
                from src.leader.delivery import next_draft
                from src.leader.policy import writes_files
                # A cancelled writer may have committed its file before replying.
                # Preserve those bytes and retry to a new destination.
                if any(st.status in {"pending", "running"} and writes_files(st.operation)
                       for st in self.plan.subtasks):
                    self.draft = next_draft(self.workspace, self.draft)
            if not self.plan or not self.plan.subtasks:
                return await self._run(self._original_task)
            return await self._run(self._original_task, precomputed_plan=self.plan)
