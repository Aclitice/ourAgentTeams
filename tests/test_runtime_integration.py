import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src import config
from src.config import AppConfig, WorkerEntry
from src.cost.calculator import CostTracker
from src.leader import orchestrator as orch
from src.leader.integrator import review_subtask
from src.leader.model_selector import get_fallback_worker, select_model_for_subtask
from src.leader.task_planner import Subtask, TaskPlan
from src.memory.evidence import Evidence
from src.models.base import ModelResponse
from src.models.gateway import adapter


def resp(text):
    return ModelResponse(
        text, "mock", prompt_tokens=2, completion_tokens=3, total_tokens=5
    )


def test_invalid_judge_and_string_verdict_fail_closed():
    leader = AsyncMock()
    leader.chat.side_effect = [
        resp("bad"),
        resp('{"quality_score":8,"passed":"false"}'),
    ]
    result = asyncio.run(review_subtask(leader, Subtask("s", "title", "description")))
    assert not result.passed and not result.valid and result.quality_score == 0


def test_exhausted_budget_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    cfg = AppConfig(workers_api=[WorkerEntry("gpt-4o", provider="litellm")])
    tracker = CostTracker(budget_usd=1, spent_usd=1)
    st = Subtask("s", "title", "description")
    with pytest.raises(ValueError, match="eligible"):
        select_model_for_subtask(st, cfg, tracker)
    assert get_fallback_worker("local", st, cfg, tracker) is None
    cfg.privacy.mode = "strict"
    with pytest.raises(ValueError, match="eligible"):
        select_model_for_subtask(st, cfg, CostTracker())


def test_cloud_boundary_scrubs_and_accounts(tmp_path, monkeypatch):
    from src.models import gateway
    from src.privacy import guard

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(guard, "_HAS_PRESIDIO", False)
    cfg = AppConfig(workers_api=[WorkerEntry("gpt-4o", provider="litellm")])
    captured = []

    async def chat(self, messages, **kwargs):
        captured.extend(m["content"] for m in messages)
        return resp(messages[-1]["content"])

    monkeypatch.setattr(gateway.APIModelWorker, "chat", chat)
    cloud = adapter(cfg, "gpt-4o", "test")
    output = asyncio.run(
        cloud.chat(
            [
                {"role": "system", "content": "history password=SensitiveTestValue"},
                {"role": "user", "content": "to me@example.com"},
            ]
        )
    )
    assert "me@example.com" not in str(captured) and "SensitiveTestValue" not in str(
        captured
    )
    assert output.content == "to me@example.com"
    assert Evidence().remaining("runtime", 20) < 20


def test_team_dependency_rework_record_and_resume(tmp_path, monkeypatch):
    from src.leader import monitor
    from src.memory import task_history

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(orch, "DATA_DIR", tmp_path)
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    monkeypatch.setattr(monitor, "HEARTBEAT_DIR", tmp_path / "tasks")
    monkeypatch.setattr(task_history, "DB_PATH", tmp_path / "history.db")
    monkeypatch.setattr(task_history, "_engine", None)
    monkeypatch.setattr(task_history, "_SessionLocal", None)
    monkeypatch.setenv("OURAGENTTEAMS_DISABLE_RAG", "1")
    monkeypatch.setattr(orch, "select_user_preferences", AsyncMock(return_value=""))
    monkeypatch.setattr(orch.Orchestrator, "_auto_update_user_profile", AsyncMock())
    cfg = AppConfig(workers_local=[WorkerEntry("fixture")])
    calls = []
    leader = AsyncMock()
    leader.ping.return_value = True

    async def judge(messages, **kwargs):
        prompt = messages[0]["content"]
        if "quality_score" in prompt:
            bad = "DRAFT-BAD" in prompt and "VALUE-FINAL" not in prompt
            return resp(
                json.dumps(
                    {
                        "quality_score": 2 if bad else 9,
                        "passed": not bad,
                        "suggestions": "include the final value",
                    }
                )
            )
        return resp("integrated VALUE-FINAL")

    leader.chat.side_effect = judge
    monkeypatch.setattr(orch, "_create_leader_worker", lambda cfg: leader)
    worker = AsyncMock()

    async def generate(messages, **kwargs):
        prompt = messages[-1]["content"]
        calls.append(prompt)
        return resp("DRAFT-BAD" if len(calls) == 1 else "VALUE-FINAL")

    worker.chat.side_effect = generate
    monkeypatch.setattr(orch, "adapter", lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg)
    plan = TaskPlan(
        "fixture",
        [
            Subtask("sub_1", "facts", "extract"),
            Subtask("sub_2", "report", "summarize facts", depends_on=["sub_1"]),
        ],
    )
    final = asyncio.run(setup.run("test project", precomputed_plan=plan))
    assert final.final_output == "integrated VALUE-FINAL"
    assert (
        len(calls) == 3
        and "DRAFT-BAD" in calls[1]
        and "include the final value" in calls[1]
    )
    assert "VALUE-FINAL" in calls[2]
    rec = Evidence().get("runtime_outcome", setup.session_id + ":sub_1")
    assert rec["score"] == 9 and rec["passed"]
    assert [r.quality_score for r in final.reviews] == [9, 9]
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    assert asyncio.run(resumed.resume()).final_output == final.final_output
    assert len(calls) == 3


def test_partial_delivery_and_blocked_descendant(tmp_path, monkeypatch):
    from src.leader import monitor

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(orch, "DATA_DIR", tmp_path)
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    monkeypatch.setattr(monitor, "HEARTBEAT_DIR", tmp_path / "tasks")
    monkeypatch.setenv("OURAGENTTEAMS_DISABLE_RAG", "1")
    monkeypatch.setattr(orch, "select_user_preferences", AsyncMock(return_value=""))
    monkeypatch.setattr(orch.Orchestrator, "_record_to_memory", AsyncMock())
    leader = AsyncMock()
    leader.ping.return_value = True
    leader.chat.return_value = resp('{"quality_score":9,"passed":true}')
    monkeypatch.setattr(orch, "_create_leader_worker", lambda cfg: leader)
    worker = AsyncMock()
    calls = []

    async def perform(messages, **kwargs):
        prompt = messages[-1]["content"]
        calls.append(prompt)
        if "broken input" in prompt:
            raise RuntimeError("provider error")
        return resp("working output")

    worker.chat.side_effect = perform
    monkeypatch.setattr(orch, "adapter", lambda *a, **kw: worker)
    cfg = AppConfig(workers_local=[WorkerEntry("fixture")])
    setup = orch.Orchestrator(cfg)
    plan = TaskPlan(
        "fixture",
        [
            Subtask("a", "failed extraction", "broken input"),
            Subtask("b", "independent", "work"),
            Subtask("c", "dependent", "must not run", depends_on=["a"]),
        ],
    )
    result = asyncio.run(setup.run("task", precomputed_plan=plan))
    assert setup.state == orch.TaskState.PARTIAL_SUCCESS
    assert (
        "failed extraction" in result.final_output
        and "dependent" in result.final_output
    )
    assert len(calls) == 2 and all("must not run" not in p for p in calls)
