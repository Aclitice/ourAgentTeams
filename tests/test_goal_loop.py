import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src.leader import orchestrator as orch, goal, roles
from src.leader.integrator import IntegrationResult
from src.leader.task_planner import Subtask, TaskPlan
from src.memory.evidence import fingerprint
from tests.test_release_guards import isolated, response
from tests.test_stability import runtime


def setup_runtime(monkeypatch, tmp_path):
    cfg, leader = runtime(monkeypatch, tmp_path, timeout=2)
    async def judge(messages, **kwargs):
        text = str(messages)
        if '目标验收员' in text:
            return response({'passed': True, 'unmet': [], 'evidence': ['matches original'], 'question': ''})
        return response({'quality_score': 9, 'passed': True})
    leader.chat.side_effect = judge
    monkeypatch.setattr(orch, 'integrate_results', AsyncMock(side_effect=lambda leader, task, steps, reviews, **kw: IntegrationResult(steps[-1].result, reviews)))
    return cfg, leader


def plan(operation='writing'):
    return TaskPlan('p', [Subtask('a', 'deliver', 'deliver the requested content', operation=operation)])


def test_objective_failure_repairs_and_never_changes_contract(isolated, monkeypatch, tmp_path):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.model = 'w'
    worker.chat.side_effect = [response('BAD'), response('FINAL')]
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan()))
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    output = asyncio.run(setup.run('write FINAL', precomputed_plan=plan()))
    assert output.final_output == 'FINAL' and setup.state.value == 'delivered'
    assert [v['passed'] for v in setup.goal['history']] == [False, True]
    assert setup.goal['calls'] == 5  # two generation, two reviews, one acceptance
    assert worker.chat.call_count == 2
    assert setup.goal['contract']['checks'][0]['value'] == 'FINAL'
    before = setup.goal['calls']
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    assert asyncio.run(resumed.resume()).final_output == 'FINAL'
    assert resumed.goal['calls'] == before


def test_no_progress_and_resume_cannot_reset_budget(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.return_value = response('wrong')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan()))
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    asyncio.run(setup.run('FINAL', precomputed_plan=plan()))
    assert setup.state.value == 'blocked' and '无变化' in setup.goal['reason']
    calls = setup.goal['calls']
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume())
    assert resumed.goal['calls'] == calls
    with pytest.raises(ValueError, match='预算'):
        asyncio.run(resumed.resume(retry_failed=True))


def test_call_limit_applies_inside_worker_tools_and_after_restart(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.return_value = response('some text')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal(max_calls=1, preflight=False)
    asyncio.run(setup.run('task', precomputed_plan=plan()))
    assert setup.state.value == 'budget_exhausted' and setup.goal['calls'] == 1
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume())
    assert worker.chat.call_count == 1


def test_waiting_input_is_durable_and_does_not_execute(isolated, monkeypatch, tmp_path):
    from src.leader.query_router import ClassifyResult
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.return_value = response('Dear team')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr('src.leader.query_router.classify', AsyncMock(return_value=ClassifyResult()))
    setup = orch.Orchestrator(cfg).enable_goal({'required_inputs': {'recipient': 'Who receives it?'}})
    asyncio.run(setup.run('write email', precomputed_plan=plan()))
    assert setup.state.value == 'waiting_input' and setup.goal['calls'] == 0
    worker.chat.assert_not_called()
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume(inputs={'recipient': 'team'}))
    assert resumed.state.value == 'delivered'
    assert 'team' in str(worker.chat.call_args)
    assert 'team' in orch.integrate_results.call_args.args[1]


@pytest.mark.parametrize('human_edit', [False, True])
def test_write_committed_before_receipt_reconciles_without_generation(isolated, monkeypatch, tmp_path, human_edit):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w')
    worker.chat.return_value = response({'tool': 'write_draft', 'args': {'path': 'out.md', 'content': 'FINAL'}})
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    original = roles.apply_tool
    def kill_after_write(name, args, root, draft):
        result = original(name, args, root, draft)
        if name == 'write_draft':
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(roles, 'apply_tool', kill_after_write)
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    setup.workspace, setup.draft = str(tmp_path), 'out.md'
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(setup.run('write FINAL', precomputed_plan=plan('changelog')))
    assert setup.state.value == 'paused'
    assert setup.goal['tools']['a']['status'] == 'intent'
    assert (tmp_path / 'out.md').read_text() == 'FINAL'
    if human_edit:
        (tmp_path / 'out.md').write_text('human')
    monkeypatch.setattr(roles, 'apply_tool', original)
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume())
    assert resumed.state.value == ('blocked' if human_edit else 'delivered')
    assert worker.chat.call_count == 1
    assert not (tmp_path / 'out.v2.md').exists()
    if not human_edit:
        assert resumed.artifacts['out.md'] == fingerprint('FINAL')


def test_model_approval_cannot_override_objective_failure(isolated, monkeypatch, tmp_path):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.return_value = response('wrong')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'max_chars', 'value': 1}]}, max_rounds=1, preflight=False)
    asyncio.run(setup.run('one char', precomputed_plan=plan()))
    assert setup.state.value == 'budget_exhausted'
    assert setup.goal['history'][0]['model_assessment'] is None


def test_goal_deadline_cancels_inflight_worker(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w')
    async def stall(*a, **kw):
        await asyncio.Event().wait()
    worker.chat.side_effect = stall
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal(max_seconds=.05, preflight=False)
    asyncio.run(setup.run('task', precomputed_plan=plan()))
    assert setup.state.value == 'budget_exhausted'
    assert setup.goal['calls'] == 1


def test_cancel_after_failed_verdict_does_not_count_it_twice(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.side_effect = [response('BAD'), response('FINAL')]
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan()))
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    async def pause(event, data):
        if event == 'goal_verdict':
            raise asyncio.CancelledError()
    setup.set_progress_callback(pause)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(setup.run('FINAL', precomputed_plan=plan()))
    assert setup.goal['phase'] == 'decide'
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume())
    assert resumed.state.value == 'delivered' and len(resumed.goal['history']) == 2


def test_semantic_rejection_repairs_even_when_objective_checks_pass(isolated, monkeypatch, tmp_path):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    assessment_count = []
    async def judge(messages, **kwargs):
        if '目标验收员' in str(messages):
            assessment_count.append(1)
            passed = len(assessment_count) > 1
            return response({'passed': passed, 'unmet': [] if passed else ['遗漏事实'],
                             'evidence': ['FINAL'], 'question': ''})
        return response({'quality_score': 9, 'passed': True})
    leader.chat.side_effect = judge
    worker = AsyncMock(model='w'); worker.chat.side_effect = [response('FINAL'), response('FINAL corrected')]
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan()))
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    asyncio.run(setup.run('facts', precomputed_plan=plan()))
    assert setup.state.value == 'delivered'
    assert setup.goal['history'][0]['checks'][0]['passed']
    assert not setup.goal['history'][0]['model_assessment']['passed']


def test_repair_preserves_source_step_and_original_file(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w')
    worker.chat.side_effect = [response('source facts'),
        response({'tool': 'write_draft', 'args': {'path': 'out.md', 'content': 'BAD'}}), response('written'),
        response({'tool': 'write_draft', 'args': {'path': 'out.v2.md', 'content': 'FINAL'}}), response('written')]
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan('changelog')))
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    setup.workspace, setup.draft = str(tmp_path), 'out.md'
    initial = TaskPlan('p', [Subtask('source', 'source', 'source', operation='general'),
        Subtask('write', 'write', 'write', operation='changelog', depends_on=['source'])])
    asyncio.run(setup.run('write facts', precomputed_plan=initial))
    assert setup.state.value == 'delivered'
    assert (tmp_path / 'out.md').read_text() == 'BAD'
    assert (tmp_path / 'out.v2.md').read_text() == 'FINAL'
    assert worker.chat.call_count == 5
    assert setup.plan.subtasks[0].id == 'source'
    assert setup.plan.subtasks[-1].depends_on == ['source']


def test_goal_write_gate_remains_closed_with_pinned_worker(isolated, monkeypatch, tmp_path):
    from tests.test_release_guards import snapshot
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    snapshot(isolated, 'changelog', [])
    worker = AsyncMock(model='w')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal(preflight=False)
    setup.workspace, setup.draft = str(tmp_path), 'out.md'
    pinned = plan('changelog'); pinned.subtasks[0].assigned_model = 'w'
    asyncio.run(setup.run('write', precomputed_plan=pinned))
    assert setup.state.value == 'blocked'
    assert 'no qualifying published evidence' in setup.goal['reason']
    worker.chat.assert_not_called()
    assert not (tmp_path / 'out.md').exists()


def test_bad_repair_dependencies_get_bounded_corrective_feedback(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    worker = AsyncMock(model='w'); worker.chat.side_effect = [response('BAD'), response('FINAL')]
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    invalid = plan(); invalid.subtasks[0].depends_on = ['invented']
    planner = AsyncMock(side_effect=[invalid, plan()])
    monkeypatch.setattr(goal, 'plan_task', planner)
    setup = orch.Orchestrator(cfg).enable_goal({'checks': [{'kind': 'contains', 'value': 'FINAL'}]}, preflight=False)
    asyncio.run(setup.run('FINAL', precomputed_plan=plan()))
    assert setup.state.value == 'delivered' and planner.call_count == 2
    assert 'invented' in planner.call_args.args[1]


def test_chat_clarification_creates_resumable_goal(isolated, monkeypatch):
    from src.cli import interactive
    from src.config import AppConfig
    leader = AsyncMock(); leader.chat.return_value = response({'action': 'clarify', 'operation': 'writing', 'question': '收件人是谁？'})
    transcript = []
    result = interactive._handle_single('写邮件', transcript, AppConfig(), leader, asyncio.run)
    saved = orch.SessionSnapshot.load(result['session'])
    assert saved.state == 'waiting_input' and saved.goal['calls'] == 0
    assert saved.goal['question'] == '收件人是谁？'
    assert transcript[-1]['goal_session'] == saved.session_id


def test_malformed_tool_json_is_not_a_final_answer(tmp_path):
    (tmp_path / 'facts.txt').write_text('FACT')
    worker = AsyncMock(model='w')
    worker.chat.side_effect = [response({'tool': 'read_file', 'args': {'path': 'facts.txt'}}),
                              response('{"tool":"write_draft","args":{}}}'), response({'final': 'FACT'})]
    result = asyncio.run(roles.execute(worker, 'research', [], workspace=tmp_path))
    assert result.content == 'FACT' and worker.chat.call_count == 3
    assert list(tmp_path.iterdir()) == [tmp_path / 'facts.txt']


def test_invalid_acceptance_is_blocked_without_rewriting(isolated, monkeypatch, tmp_path):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    async def judge(messages, **kwargs):
        if '目标验收员' in str(messages):
            return response({'passed': True, 'unmet': [], 'evidence': [], 'question': ''})
        return response({'quality_score': 9, 'passed': True})
    leader.chat.side_effect = judge
    worker = AsyncMock(model='w'); worker.chat.return_value = response('FINAL')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    planner = AsyncMock(); monkeypatch.setattr(goal, 'plan_task', planner)
    setup = orch.Orchestrator(cfg).enable_goal(preflight=False)
    asyncio.run(setup.run('task', precomputed_plan=plan()))
    assert setup.state.value == 'blocked' and '验收未完成' in setup.goal['reason']
    assert setup.goal['calls'] == 4
    assert worker.chat.call_count == 1
    planner.assert_not_called()


def test_repair_drops_descendants_of_archived_artifact(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg).enable_goal(preflight=False)
    setup.plan = TaskPlan('p', [Subtask('source', 's', 's', status='completed', result='facts'),
        Subtask('write', 'w', 'w', operation='changelog', status='completed', depends_on=['source']),
        Subtask('check', 'c', 'c', status='completed', depends_on=['write'])])
    monkeypatch.setattr(goal, 'plan_task', AsyncMock(return_value=plan()))
    asyncio.run(goal.GoalRunner(setup).replan())
    assert [s.id for s in setup.plan.subtasks] == ['source', 'r2_a']
    assert setup.plan.subtasks[-1].depends_on == ['source']


def test_failed_call_and_fallback_share_goal_budget(isolated, monkeypatch, tmp_path):
    from src.config import WorkerEntry
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    cfg.workers_local.append(WorkerEntry('fallback'))
    cfg.monitor.max_retries = 1
    bad, good = AsyncMock(model='w'), AsyncMock(model='fallback')
    bad.chat.side_effect = RuntimeError('transport unavailable')
    good.chat.return_value = response('FINAL')
    monkeypatch.setattr(orch, 'adapter', lambda cfg, model, *a, **kw: bad if model == 'w' else good)
    monkeypatch.setattr(orch, 'get_fallback_worker', lambda *a, **kw: cfg.workers_local[1])
    initial = plan(); initial.subtasks[0].assigned_model = 'w'
    setup = orch.Orchestrator(cfg).enable_goal(max_calls=4, preflight=False)
    asyncio.run(setup.run('FINAL', precomputed_plan=initial))
    assert setup.state.value == 'delivered' and setup.goal['calls'] == 4
    assert setup.plan.subtasks[0].assigned_model == 'fallback'


def test_repeated_file_versions_do_not_nest_suffixes(tmp_path):
    from src.leader.delivery import next_draft
    (tmp_path / 'out.md').write_text('v1')
    (tmp_path / 'out.v2.md').write_text('v2')
    assert next_draft(tmp_path, 'out.v2.md') == 'out.v3.md'


def test_text_planning_schema_excludes_write_operations():
    from src.leader.task_planner import plan_task
    captured = []
    class Leader:
        async def chat_json(self, messages, *, schema, **kwargs):
            captured.append(schema)
            return response({"analysis": "text", "subtasks": [{"id": "a", "title": "a", "description": "reply", "importance": 5, "operation": "writing", "depends_on": [], "required_skills": [], "estimated_tokens": 20}]})
    asyncio.run(plan_task(Leader(), 'write email body', max_subtasks=2))
    schema = captured[0]['properties']['subtasks']
    assert schema['maxItems'] == 2
    assert 'changelog' not in schema['items']['properties']['operation']['enum']


def test_pending_chat_cannot_silently_cross_project(isolated, monkeypatch):
    from src.cli import interactive
    from src.config import AppConfig
    leader = AsyncMock(); leader.chat.return_value = response({'action': 'clarify', 'operation': 'writing', 'question': '收件人？'})
    transcript = []
    first = interactive._handle_single('写邮件', transcript, AppConfig(), leader, asyncio.run)
    monkeypatch.setenv('OURAGENTTEAMS_PROJECT', 'other-project')
    result = interactive._handle_single('项目团队', transcript, AppConfig(), leader, asyncio.run)
    assert result['action'] == 'blocked' and '原项目' in result['reason']
    saved = orch.SessionSnapshot.load(first['session'])
    assert saved.goal['calls'] == 0 and saved.state == 'waiting_input'


def test_watchdog_distinguishes_repair_checkpoint_from_terminal_goal():
    from src.watchdog import terminal
    assert not terminal({'state': 'partial_success', 'goal': {'phase': 'replan'}})
    assert not terminal({'state': 'waiting_input', 'goal': {'phase': 'preflight'}})
    assert terminal({'state': 'paused', 'goal': {'phase': 'execute'}})
    assert terminal({'state': 'executing', 'goal': {'phase': 'blocked'}})
    assert terminal({'state': 'partial_success'})


def test_frozen_semantic_criteria_require_every_result(isolated, monkeypatch, tmp_path):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    replies = []
    async def judge(messages, **kwargs):
        if '目标验收员' in str(messages):
            replies.append(messages)
            return response({'results': {'c0': {'passed': True, 'evidence': 'FINAL'}}, 'question': ''})
        return response({'quality_score': 9, 'passed': True})
    leader.chat.side_effect = judge
    worker = AsyncMock(model='w'); worker.chat.return_value = response('FINAL')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal({'criteria': ['包含 FINAL']}, preflight=False)
    asyncio.run(setup.run('write FINAL', precomputed_plan=plan()))
    assert setup.state.value == 'delivered'
    assessment = setup.goal['history'][0]['model_assessment']
    assert assessment['criteria'] == {'c0': '包含 FINAL'}
    assert assessment['results']['c0']['passed']
    assert '不增加其他条件' in str(replies)


@pytest.mark.parametrize('missing', [True, False])
def test_semantic_criteria_missing_or_failed_never_deliver(isolated, monkeypatch, tmp_path, missing):
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    async def judge(messages, **kwargs):
        if '目标验收员' in str(messages):
            return response({'results': {} if missing else {'c0': {'passed': False, 'evidence': 'wrong language'}}, 'question': ''})
        return response({'quality_score': 9, 'passed': True})
    leader.chat.side_effect = judge
    worker = AsyncMock(model='w'); worker.chat.return_value = response('FINAL')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal({'criteria': ['中文']}, max_rounds=1, preflight=False)
    asyncio.run(setup.run('write', precomputed_plan=plan()))
    assert setup.state.value == ('blocked' if missing else 'budget_exhausted')


def test_resume_before_planning_must_plan_and_execute_worker(isolated, monkeypatch, tmp_path):
    from src.leader.query_router import ClassifyResult
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr('src.leader.query_router.classify', AsyncMock(return_value=ClassifyResult()))
    planner = AsyncMock(return_value=plan()); monkeypatch.setattr(orch, 'plan_task', planner)
    worker = AsyncMock(model='w'); worker.chat.return_value = response('Dear team')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg).enable_goal({'required_inputs': {'recipient': 'who?'}})
    asyncio.run(setup.run('write an email'))
    assert setup.state.value == 'waiting_input' and setup.plan is None
    planner.assert_not_called(); worker.chat.assert_not_called()
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume(inputs={'recipient': 'team'}))
    assert resumed.state.value == 'delivered'
    planner.assert_awaited_once(); worker.chat.assert_awaited_once()
    assert resumed.plan.subtasks and resumed.goal['reason'] == ''


def test_empty_plan_never_passes_goal_acceptance(isolated, monkeypatch, tmp_path):
    cfg, _ = setup_runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg).enable_goal(preflight=False)
    setup.plan = TaskPlan('empty', [])
    setup.integration = IntegrationResult('Leader claims done', [])
    verdict = asyncio.run(goal.GoalRunner(setup).assess())
    assert not verdict['passed'] and verdict['model_assessment'] is None


def test_preflight_receives_actual_authorization_without_reading_file_content(isolated, monkeypatch, tmp_path):
    from src.leader.query_router import ClassifyResult
    cfg, leader = setup_runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg).enable_goal()
    setup.workspace, setup.draft = str(tmp_path), 'release.md'
    (tmp_path / 'facts.txt').write_text('PRIVATE FILE CONTENT')
    (tmp_path / '.hidden').write_text('hidden')
    classifier = AsyncMock(return_value=ClassifyResult(action='team'))
    monkeypatch.setattr('src.leader.query_router.classify', classifier)
    assert asyncio.run(goal.GoalRunner(setup)._preflight()) == ''
    context = classifier.await_args.kwargs['tool_context']
    assert 'facts.txt' in context and 'release.md' in context and 'read_file' in context
    assert 'PRIVATE FILE CONTENT' not in context and '.hidden' not in context
    setup.goal['contract']['required_inputs'] = {'recipient': '发给谁？'}
    assert '发给谁' in asyncio.run(goal.GoalRunner(setup)._preflight())
    assert classifier.await_count == 1  # Real missing user inputs still stop before dispatch.
