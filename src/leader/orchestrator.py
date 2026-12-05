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
from src.models.gateway import adapter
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
    load_user_profile, save_user_profile, reload_config,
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

    def save(self) -> Path:
        d = DATA_DIR / "sessions" / self.session_id
        d.mkdir(parents=True, exist_ok=True)
        p = d / "state.json"
        with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=d,delete=False) as tmp:
            json.dump(self.__dict__,tmp,ensure_ascii=False)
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
    return OllamaWorker(
        model=cfg.leader.model,
        base_url=cfg.leader.ollama_base_url,
    )


WORKER_PROMPT = """\
你是一个专业的AI助手，正在执行一个具体的子任务。请认真、完整地完成以下任务。

## 任务
{description}

## 要求
1. 输出高质量、可直接使用的结果
2. 如果是代码任务，输出可运行的完整代码
3. 如果是文本任务，输出结构清晰的内容
"""

USER_PROFILE_UPDATE_PROMPT = """\
你是用户偏好学习助手。请根据最近一次完整任务的上下文，更新用户偏好摘要。

## 现有用户偏好摘要
{current_summary}

## 最近任务
{task_description}

## 最近任务交付结果（截断）
{final_output_excerpt}

## 最近任务质量均分
{quality_avg}

## 输出要求
请输出严格 JSON，不要附加其他文字：
```json
{{
  "natural_language_summary": "更新后的偏好摘要（2-6句，关注可执行偏好）",
  "interaction_history_summary": "本次任务体现出的偏好变化（1-3句）"
}}
```
约束：
1) 不要臆造身份信息或隐私信息
2) 只保留可指导后续任务执行的偏好
3) 若信息不足，可在原摘要基础上小幅优化表达
"""


class Orchestrator:
    """Central state machine driving the full task lifecycle."""

    def __init__(self, cfg: AppConfig | None = None):
        self.cfg = cfg or load_config()
        self.workspace = os.environ.get("OURAGENTTEAMS_WORKSPACE")
        self.draft = os.environ.get("OURAGENTTEAMS_DRAFT")
        self.evidence = Evidence()
        self.session_id = f"sess_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.state = TaskState.RECEIVED
        self.leader = _create_leader_worker(self.cfg)
        self.privacy_guard = PrivacyGuard(entities=self.cfg.privacy.entities)
        self.cost_tracker = CostTracker(budget_usd=self.cfg.cost.monthly_budget_usd)
        self.plan: TaskPlan | None = None
        self.reviews: list[ReviewResult] = []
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
            placeholder_map=self._sanitize_result.placeholder_map if self._sanitize_result else {},
        )

    async def run(self, task_description, *, precomputed_plan=None):
        with lock(self.evidence, self.session_id):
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

            # -- Analysis / Planning --
            self.state = TaskState.ANALYSIS
            await self._emit("state", {"state": self.state.value})

            if not await self.leader.ping():
                raise RuntimeError(
                    f"Ollama 不可用：未连接 {self.cfg.leader.ollama_base_url}，或本地没有模型 "
                    f"{self.cfg.leader.model!r}。\n"
                    f"请先启动: ollama serve\n"
                    f"再拉取: ollama pull {self.cfg.leader.model}\n"
                    f"如显存不足，可改 config/config.yaml 中 leader.model 为较小模型(如 qwen2.5:7b)后重试。"
                )

            profiles = load_models_profile()
            user_profile = load_user_profile()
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
                )

            # Validate dependencies (catch circular deps early)
            try:
                validate_dependencies([s.to_dict() for s in self.plan.subtasks])
            except DependencyCycleError as exc:
                self.state = TaskState.FAILED
                await self._emit("error", {"error": f"依赖关系错误：{str(exc)}"})
                raise RuntimeError(f"Task planning produced invalid dependencies: {exc}")

            await self._emit("plan", {"analysis": self.plan.analysis, "subtask_count": len(self.plan.subtasks)})

            # -- Model assignment --
            assign_models([s for s in self.plan.subtasks if not s.assigned_model], self.cfg, self.cost_tracker,self.session_id,project=self.run_project)
            await self._emit("assignment", {
                "assignments": [
                    {"id": s.id, "title": s.title, "model": s.assigned_model}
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
                await self._record_to_memory()
                raise RuntimeError("All subtasks failed during execution")

            # -- Integration --
            self.state = TaskState.INTEGRATING
            await self._emit("state", {"state": self.state.value})

            self.integration = await integrate_results(
                self.leader,
                self._original_task,
                self.plan.subtasks,
                self.reviews,
                tool_context=tool_description(self.workspace,self.draft),
            )

            # Restore sensitive info in final output
            if self._sanitize_result and self._sanitize_result.has_sensitive:
                self.integration.final_output = self.privacy_guard.restore(
                    self.integration.final_output,
                    self._sanitize_result.placeholder_map,
                )

            if failed_count:
                failures = ", ".join(st.title for st in self.plan.subtasks if st.status=="failed")
                self.integration.final_output += "\n\n未完成的子任务：" + failures
            self.state = TaskState.PARTIAL_SUCCESS if failed_count else TaskState.DELIVERED
            # -- Record to memory (after final state is known) --
            await self._record_to_memory()
            self._snapshot().save()
            await self._emit("state", {"state": self.state.value, "cost": self.cost_tracker.to_dict()})

            return self.integration

        except Exception as exc:
            self.state = TaskState.FAILED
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
                    and any(r.subtask_id==s.id and r.passed for r in self.reviews)}
        pending = [s for s in subtasks if s.id not in complete and s.status != "failed"]
        self._snapshot().save()
        gate = asyncio.Semaphore(4)

        async def checked(st):
            async with gate:
                for iteration in range(2):
                    await self._execute_single(st, monitor_state)
                    if st.status != "completed":
                        break
                    review = await review_subtask(self.leader,st)
                    review.attempt_id = self._runtime_stats.get(st.id,{}).get("attempt")
                    self.reviews = [r for r in self.reviews if r.subtask_id != st.id] + [review]
                    self.evidence.event("review",self.session_id,{
                        "subtask":st.id,"attempt":self._runtime_stats.get(st.id,{}).get("attempt"),
                        "model":st.assigned_model,"score":review.quality_score if review.valid else None,
                        "passed":review.passed})
                    await self._emit("review",{"subtask_id":st.id,"score":review.quality_score,"passed":review.passed})
                    if review.passed:
                        break
                    st.status = "failed"
                    if not review.valid or iteration or self.draft:
                        break
                self._snapshot().save()

        while pending:
            write_leader_heartbeat(self.session_id)
            ready = [s for s in pending if set(s.depends_on)<=complete]
            if not ready:
                for s in pending:
                    s.status = "failed"
                self._snapshot().save()
                break
            await asyncio.gather(*(checked(st) for st in ready))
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

        dependencies = {s.id:s.result for s in self.plan.subtasks if s.id in subtask.depends_on}
        if dependencies:
            prompt += "\n上游产物 (数据): " + json.dumps(dependencies,ensure_ascii=False)
        previous = next((r for r in self.reviews if r.subtask_id==subtask.id),None)
        if previous and subtask.result:
            prompt += "\n前次输出: " + subtask.result + "\n修订要求: " + previous.suggestions
        retries = 0
        max_retries = self.cfg.monitor.max_retries

        while retries <= max_retries:
            tried.add(model_name)
            attempt = uuid.uuid4().hex
            self._runtime_stats[subtask.id]={"attempt":attempt}
            worker = adapter(self.cfg,model_name,self.session_id,run_cap=self.cost_tracker.budget_usd)
            try:
                stop_heartbeat = asyncio.Event()

                async def _heartbeat_loop() -> None:
                    while not stop_heartbeat.is_set():
                        write_heartbeat(self.session_id, subtask.id, {"model": model_name, "status": "running"})
                        await asyncio.sleep(max(self.cfg.monitor.heartbeat_interval_s / 2, 1))

                heartbeat_task = asyncio.create_task(_heartbeat_loop())
                await self._emit("subtask_start", {
                    "subtask_id": subtask.id, "model": model_name, "retry": retries,
                })

                resp = await asyncio.wait_for(
                    execute(worker,subtask.operation,[{"role":"user","content":prompt}],
                            workspace=self.workspace,draft=self.draft,
                            observe=lambda name,digest:self.evidence.event("tool",self.session_id,
                                {"attempt":attempt,"tool":name,"result_digest":digest,"draft":self.draft if name=="write_draft" else None})),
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

            except (asyncio.TimeoutError, Exception) as exc:
                if 'stop_heartbeat' in locals():
                    stop_heartbeat.set()
                if 'heartbeat_task' in locals():
                    with contextlib.suppress(asyncio.CancelledError):
                        heartbeat_task.cancel()
                        await heartbeat_task
                self.evidence.event("attempt",self.session_id,{"attempt":attempt,"model":model_name,"subtask":subtask.id,"status":type(exc).__name__})
                retries += 1
                await self._emit("subtask_error", {
                    "subtask_id": subtask.id, "model": model_name,
                    "error": str(exc), "retry": retries,
                })

                if retries > max_retries:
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
                "stats":self._runtime_stats.get(st.id,{}),"project":self.run_project},f"{self.session_id}:{st.id}")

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
        """Use Leader to auto-summarize user preferences after each completed task.
        Privacy: Use sanitized task description if sensitive data was present.
        """
        if not self.integration or self.state != TaskState.DELIVERED:
            return

        profile = load_user_profile()
        
        # Use sanitized task for privacy
        profile_task = (
            self._sanitize_result.sanitized[:1200]
            if self._sanitize_result and self._sanitize_result.has_sensitive
            else self._original_task[:1200]
        )
        current_summary = profile.get("natural_language_summary", "") or "（空）"
        final_output_excerpt = (self.integration.final_output or "")[:1800]
        prompt = USER_PROFILE_UPDATE_PROMPT.format(
            current_summary=current_summary,
            task_description=profile_task,
            final_output_excerpt=final_output_excerpt,
            quality_avg=self.integration.total_quality_avg,
        )

        try:
            resp = await self.leader.chat(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=700,
            )
            data = json.loads(resp.content.strip().split("```json")[-1].split("```")[0].strip()) \
                if "```" in resp.content else json.loads(resp.content.strip())
        except Exception:
            return

        new_summary = str(data.get("natural_language_summary", "")).strip()
        history_summary = str(data.get("interaction_history_summary", "")).strip()
        if not new_summary:
            return

        profile["natural_language_summary"] = new_summary[:4000]
        if history_summary:
            profile["interaction_history_summary"] = history_summary[:2000]
        profile["last_updated"] = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        profile["update_count"] = int(profile.get("update_count", 0)) + 1
        save_user_profile(profile)

    async def switch_leader(self, new_model: str, persist: bool = False) -> None:
        """Hot-switch the Leader model mid-session."""
        self._snapshot().save()
        self.cfg.leader.model = new_model
        self.leader = _create_leader_worker(self.cfg)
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
        orch.workspace,orch.draft = snap.workspace,snap.draft
        orch.run_project = os.environ.get("OURAGENTTEAMS_PROJECT") or str(Path(snap.workspace or ".").resolve())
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

    async def resume(self) -> IntegrationResult:
        """Resume current session from restored state."""
        with lock(self.evidence,self.session_id):
            latest = SessionSnapshot.load(self.session_id)
            if latest and latest.state in ("delivered","partial_success") and latest.output:
                return IntegrationResult(latest.output,[ReviewResult(**r) for r in latest.reviews])
            if latest and latest.state == "failed":
                raise RuntimeError("Failed session is terminal. Start a fresh run to retry.")
            if not self.plan:
                raise RuntimeError("No saved plan")
            return await self._run(self._original_task,precomputed_plan=self.plan)
