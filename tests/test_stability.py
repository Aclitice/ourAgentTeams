import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from src import config
from src.cli.main import app
from src.cli import interactive
from src.config import AppConfig, WorkerEntry
from src.evals import runner
from src.evals.datasets import load_cases
from src.evals.report import calibrate, publish, report
from src.leader import orchestrator as orch
from src.leader.delivery import next_draft, verify_artifact
from src.leader.roles import execute
from src.leader.task_planner import Subtask, TaskPlan
from src.memory import preferences, task_history
from src.memory.evidence import Evidence, fingerprint
from src.models.local_model import OllamaWorker
from tests.test_release_guards import isolated, response


def test_local_protocol_disables_thinking_and_bounds_whole_call(monkeypatch):
    worker = OllamaWorker('qwen', timeout=.01)
    captured = []
    async def request(*args, **kwargs):
        captured.append(kwargs['json'])
        return {'message': {'content': 'hello'}}
    monkeypatch.setattr(worker, '_request', request)
    assert asyncio.run(worker.chat([])).content == 'hello'
    assert captured[0]['think'] is False
    async def stalled(*a, **kw):
        await asyncio.Event().wait()
    monkeypatch.setattr(worker, '_request', stalled)
    with pytest.raises(TimeoutError):
        asyncio.run(worker.chat([]))


def test_invalid_route_never_dispatches(isolated, monkeypatch):
    leader = AsyncMock()
    leader.chat.return_value = response('')
    perform = AsyncMock()
    monkeypatch.setattr(interactive, 'execute', perform)
    result = interactive._handle_single('write file', [], AppConfig(), leader, asyncio.run)
    assert result['action'] == 'clarify' and result['valid'] is False
    perform.assert_not_called()


def test_wrong_operation_cannot_claim_file_delivery(isolated, monkeypatch, tmp_path):
    monkeypatch.setenv('OURAGENTTEAMS_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('OURAGENTTEAMS_DRAFT', 'out.md')
    cfg = AppConfig(workers_local=[WorkerEntry('worker')])
    leader = AsyncMock()
    leader.chat.return_value = response({'action': 'delegate', 'operation': 'general'})
    worker = AsyncMock(); worker.model = 'worker'
    worker.chat.return_value = response('Saved out.md successfully')
    monkeypatch.setattr(interactive, 'adapter', lambda *a: worker)
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    transcript = []
    result = interactive._handle_single('Save out.md', transcript, cfg, leader, asyncio.run)
    assert result['action'] == 'blocked' and not transcript
    assert not (tmp_path / 'out.md').exists()


def test_artifact_verification_and_new_versions(tmp_path):
    path = tmp_path / 'draft.md'
    path.write_text('human edit')
    assert next_draft(tmp_path, 'draft.md') == 'draft.v2.md'
    with pytest.raises(ValueError, match='没有本任务'):
        verify_artifact(tmp_path, 'draft.md', {})
    receipts = {'draft.md': fingerprint('human edit')}
    assert verify_artifact(tmp_path, 'draft.md', receipts)['bytes'] > 0
    path.write_text('changed')
    with pytest.raises(ValueError):
        verify_artifact(tmp_path, 'draft.md', receipts)


def test_tools_repair_shape_without_bypassing_permissions(tmp_path):
    (tmp_path / 'facts.txt').write_text('fact')
    worker = AsyncMock()
    worker.chat.side_effect = [response({'tool': 'read_file', 'args': 'facts.txt'}),
                              response({'tool': 'read_file', 'args': {'path': 'facts.txt'}}),
                              response('I saved it'),
                              response({'tool': 'write_draft', 'args': {'path': 'out.md', 'content': 'fact'}}),
                              response('done')]
    result = asyncio.run(execute(worker, 'changelog', [], workspace=tmp_path, draft='out.md'))
    assert result.content == 'done' and (tmp_path / 'out.md').read_text() == 'fact'
    worker.chat.side_effect = [response({'tool': 'shell', 'args': {'cmd': 'touch unexpected'}})]
    with pytest.raises(ValueError, match='permissions'):
        asyncio.run(execute(worker, 'changelog', [], workspace=tmp_path, draft='out.md'))


def grouped_experiment(db, tmp_path, groups):
    cfg = AppConfig(workers_local=[WorkerEntry('good'), WorkerEntry('bad')])
    cases = [dict(case_id=f'{split}-{n}', operation='writing', split=split,
                  group=f'{split}-{n % groups}', input=f'{split} variant {n}', success='accurate')
             for split in ('dev', 'calibration', 'holdout') for n in range(10)]
    file = tmp_path / 'grouped.jsonl'; file.write_text('\n'.join(map(json.dumps, cases)))
    dataset = db.save('dataset', load_cases(file))
    rubric = db.save('rubric', {'dataset': dataset, 'operation': 'writing'})
    runs = {}
    for split in ('dev', 'calibration', 'holdout'):
        rid = runner.make_run(db, cfg, dataset, rubric, ['good', 'bad'], 'good', split, 1, 42)
        runs[split] = rid
        run = db.get('run', rid)
        for cid, worker, trial in runner.trials(run):
            aid = runner.trial_key(run, cid, worker, trial)
            db.save('attempt', {'status': 'ok', 'cost': 0, 'elapsed': 1}, aid)
            db.save('judgment', {'passed': worker == 'good', 'score': int(worker == 'good')}, runner.judgment_key(run, aid))
    labels = [dict(case_id=f'calibration-{n}', worker=w, trial=0, passed=w == 'good')
              for n in range(10) for w in ('good', 'bad')]
    return runs, calibrate(db, runs['calibration'], labels)


@pytest.mark.parametrize('groups', [1, 10])
def test_publish_counts_source_groups_not_variants(isolated, tmp_path, groups):
    runs, cal = grouped_experiment(isolated, tmp_path, groups)
    stats = report(isolated, runs['dev'])
    assert stats['workers']['good']['cases'] == 10
    assert stats['workers']['good']['independent_groups'] == groups
    assert stats['pairs'][0]['paired_groups'] == groups
    assert isolated.get('calibration', cal)['independent_groups'] == groups
    if groups == 1:
        with pytest.raises(ValueError, match='calibration gate'):
            publish(isolated, runs['dev'], 'project-a', cal, runs['holdout'])
    else:
        assert publish(isolated, runs['dev'], 'project-a', cal, runs['holdout'])


def test_failed_evaluation_keeps_partial_artifact_and_steps(isolated, monkeypatch):
    cfg = AppConfig(workers_local=[WorkerEntry('w')]); cfg.privacy.enabled = False
    case = dict(case_id='c', input='write', operation='changelog', split='dev', success='write',
                draft='out.md', fixtures={}, contains=[], file_contains=[])
    dataset = isolated.save('dataset', [case])
    rubric = isolated.save('rubric', {'dataset': dataset, 'operation': 'changelog', 'spec': {}})
    rid = runner.make_run(isolated, cfg, dataset, rubric, ['w'], 'w', 'dev', 1, 42)
    worker = AsyncMock()
    worker.chat.side_effect = [response({'tool': 'write_draft', 'args': {'path': 'out.md', 'content': 'partial draft'}}),
                              RuntimeError('failure after write')]
    monkeypatch.setattr(runner, 'adapter', lambda *a: worker)
    asyncio.run(runner.run_matrix(isolated, cfg, rid))
    run = isolated.get('run', rid)
    attempt = isolated.get('attempt', runner.trial_key(run, 'c', 'w', 0))
    assert attempt['artifact'] == 'partial draft'
    assert attempt['error'] == 'failure after write' and attempt['objective'] is False
    assert any(step.get('name') == 'write_draft' for step in attempt['steps'])


def runtime(monkeypatch, tmp_path, timeout=.05):
    cfg = AppConfig(workers_local=[WorkerEntry('w')]); cfg.privacy.enabled = False
    cfg.monitor.timeout_threshold_s = timeout
    cfg.monitor.max_retries = 0
    leader = AsyncMock(model=cfg.leader.model); leader.ping.return_value = True
    monkeypatch.setattr(orch, '_create_leader_worker', lambda c: leader)
    monkeypatch.setattr(orch, 'select_user_preferences', AsyncMock(return_value=''))
    monkeypatch.setattr(orch.Orchestrator, '_auto_update_user_profile', AsyncMock())
    monkeypatch.setattr(task_history, 'DB_PATH', tmp_path / 'history.sqlite')
    monkeypatch.setattr(task_history, '_engine', None)
    monkeypatch.setattr(task_history, '_SessionLocal', None)
    return cfg, leader


@pytest.mark.parametrize('cancel', [False, True])
def test_review_timeout_or_cancel_resumes_without_regenerating(isolated, monkeypatch, tmp_path, cancel):
    cfg, leader = runtime(monkeypatch, tmp_path, timeout=1 if cancel else .01)
    entered = asyncio.Event()
    async def stalled(*a, **kw):
        entered.set()
        await asyncio.Event().wait()
    leader.chat.side_effect = stalled
    worker = AsyncMock(); worker.chat.return_value = response('done')
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg)
    plan = TaskPlan('plan', [Subtask('a', 'a', 'a')])
    async def first():
        task = asyncio.create_task(setup.run('task', precomputed_plan=plan))
        if cancel:
            await entered.wait(); task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
    asyncio.run(first())
    assert setup.state == (orch.TaskState.PAUSED if cancel else orch.TaskState.TIMED_OUT)
    saved = orch.SessionSnapshot.load(setup.session_id)
    assert saved.subtasks[0]['status'] == 'completed'
    leader.chat.side_effect = [response({'quality_score': 9, 'passed': True}), response('integrated')]
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    assert asyncio.run(resumed.resume()).final_output == 'integrated'
    assert worker.chat.await_count == 1


def test_retry_failed_preserves_success_and_prior_evidence(isolated, monkeypatch, tmp_path):
    cfg, leader = runtime(monkeypatch, tmp_path, timeout=1)
    async def review(messages, **kw):
        return response({'quality_score': 9, 'passed': True}) if 'quality_score' in messages[0]['content'] else response('integrated')
    leader.chat.side_effect = review
    worker = AsyncMock(); failed = True; calls = []
    async def generate(messages, **kw):
        content = messages[-1]['content']; calls.append(content)
        if 'bad-step' in content and failed:
            raise RuntimeError('temporary failure')
        return response('done')
    worker.chat.side_effect = generate
    monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
    setup = orch.Orchestrator(cfg)
    plan = TaskPlan('plan', [Subtask('a', 'good', 'good-step'), Subtask('b', 'bad', 'bad-step')])
    asyncio.run(setup.run('task', precomputed_plan=plan))
    assert setup.state == orch.TaskState.PARTIAL_SUCCESS
    old = isolated.get('runtime_outcome', setup.session_id + ':b')
    failed = False
    resumed = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(resumed.resume(retry_failed=True))
    assert resumed.state == orch.TaskState.DELIVERED and len(calls) == 3
    assert isolated.get('runtime_outcome', setup.session_id + ':b') == old
    assert isolated.get('runtime_outcome', setup.session_id + ':b:retry1')['passed']


def test_explicit_chat_preference_is_saved_without_model_call(isolated):
    leader = AsyncMock()
    result = interactive._handle_single('记住：请一直用中文回答', [], AppConfig(), leader, asyncio.run)
    assert result['action'] == 'remember'
    assert '中文' in preferences.scoped_profile('project-a')['natural_language_summary']
    leader.chat.assert_not_called()


def test_cli_switch_and_ask_clarification_exit(isolated, monkeypatch):
    cli = CliRunner()
    result = cli.invoke(app, ['leader', 'switch', '--model', 'new'])
    assert result.exit_code != 0 and '/leader' in result.output
    monkeypatch.setattr('src.cli.main.load_config', lambda: AppConfig())
    monkeypatch.setattr(interactive, '_handle_single', lambda *a, **kw: {'action': 'clarify'})
    result = cli.invoke(app, ['ask', 'email', '--project', 'temporary'])
    assert result.exit_code == 2
    from src.models.gateway import project_scope
    assert project_scope() == 'project-a'


def test_structured_local_calls_send_schema(monkeypatch):
    from src.models.bounded import BoundedWorker, json_chat
    from src.models.contracts import INTENT
    worker = OllamaWorker('qwen')
    request = AsyncMock(return_value={'message': {'content': '{}'}})
    monkeypatch.setattr(worker, '_request', request)
    asyncio.run(json_chat(BoundedWorker(worker, 1), [], schema=INTENT))
    assert request.call_args.kwargs['json']['format'] == INTENT
    assert request.call_args.kwargs['json']['think'] is False


def test_plan_rejects_object_dependencies_before_execution():
    from src.leader.task_planner import plan_task
    leader = AsyncMock()
    leader.chat.return_value = response({'analysis': 'a', 'subtasks': [
        {'id': 'a', 'title': 'a', 'description': 'a', 'operation': 'writing', 'importance': 5,
         'estimated_tokens': 10, 'required_skills': [], 'depends_on': [{'id': 'other'}]}
    ]})
    with pytest.raises(ValueError, match='计划字段无效'):
        asyncio.run(plan_task(leader, 'task'))


def test_classifier_separates_rules_from_latest_message():
    from src.leader.query_router import classify
    leader = AsyncMock()
    leader.chat.return_value = response({'action': 'delegate', 'operation': 'writing'})
    context = '历史：帮我写邮件；助手：收件人是谁？\n【当前用户消息】\n收件人是团队，通知周五开会。'
    assert asyncio.run(classify(leader, context)).action == 'delegate'
    messages = leader.chat.call_args.args[0]
    assert messages[0]['role'] == 'system' and messages[-1]['content'].endswith(context)


def test_named_evaluation_workflow_preserves_labels_and_resumes(isolated, monkeypatch, tmp_path):
    from src.evals import workflow
    from tests.test_evidence_pipeline import RUBRIC
    cfg = AppConfig(workers_local=[WorkerEntry('good'), WorkerEntry('bad')])
    cfg.privacy.enabled = False
    monkeypatch.setattr(config, 'load_config', lambda: cfg)
    calls = []
    def factory(cfg, name, *args):
        worker = AsyncMock()
        async def chat(messages, **kw):
            calls.append(name)
            if messages[0]['content'] == runner.AUTHOR:
                return response(RUBRIC)
            if messages[0]['content'] == runner.JUDGE:
                passed = json.loads(messages[-1]['content'])['answer'] == 'supported'
                return response({'grades': {'accuracy': {'score': int(passed), 'evidence': 'checked answer'}}})
            return response('supported' if name == 'good' else 'wrong')
        worker.chat = chat
        return worker
    monkeypatch.setattr(runner, 'adapter', factory)
    file = tmp_path / 'workflow.jsonl'
    file.write_text('\n'.join(json.dumps(dict(case_id=s, operation='writing', input=s+' task', split=s, success='supported'))
                              for s in ('dev', 'calibration', 'holdout')))
    workflow.wizard('demo', file, 'good', 'good,bad', 'good')
    directory = config.DATA_DIR / 'experiments' / 'demo'
    assert (directory / 'rubric-1.json').exists()
    assert len(calls) == 1  # generating a rubric does not approve or execute candidates
    workflow.wizard('demo', run=True)
    labels = json.loads((directory / 'labels-1.json').read_text())
    for row in labels:
        row['passed'] = row['worker'] == 'good'
    (directory / 'labels-1.json').write_text(json.dumps(labels))
    previous = len(calls)
    workflow.wizard('demo', run=True)
    assert len(calls) == previous
    assert json.loads((directory / 'labels-1.json').read_text()) == labels
    with pytest.raises(ValueError, match='calibration gate'):
        workflow.wizard('demo', project='project-a')
    assert isolated.current('project-a', 'writing')[0] is None


def test_update_worker_preserves_unmodified_fields(isolated, monkeypatch, tmp_path):
    cfg = AppConfig(workers_local=[WorkerEntry('w', strengths=['writing'], revision='old')])
    cfg._config_path = tmp_path / 'config.yaml'
    monkeypatch.setattr('src.cli.main.load_config', lambda: cfg)
    result = CliRunner().invoke(app, ['config', 'update-worker', 'w', '--revision', 'new'])
    assert result.exit_code == 0
    assert cfg.workers_local[0].revision == 'new' and cfg.workers_local[0].strengths == ['writing']
    assert '旧能力证据不再适用' in result.output


def test_missing_information_overrides_unsafe_delegation(isolated, monkeypatch):
    leader = AsyncMock()
    leader.chat.return_value = response({'action': 'delegate', 'operation': 'writing',
                                        'missing_information': ['收件人', '邮件目的']})
    perform = AsyncMock()
    monkeypatch.setattr(interactive, 'execute', perform)
    result = interactive._handle_single('写邮件', [], AppConfig(), leader, asyncio.run)
    assert result['action'] == 'clarify' and '收件人' in result['question']
    perform.assert_not_called()


def test_team_returns_verified_artifact(isolated, monkeypatch, tmp_path):
    from src.leader.integrator import IntegrationResult
    monkeypatch.setenv('OURAGENTTEAMS_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('OURAGENTTEAMS_DRAFT', 'team.md')
    cfg, leader = runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg)
    async def run(*args, **kwargs):
        (tmp_path / 'team.md').write_text('actual artifact')
        setup.artifacts['team.md'] = fingerprint('actual artifact')
        setup.state = orch.TaskState.DELIVERED
        return IntegrationResult('done', [])
    setup.run = run
    monkeypatch.setattr(interactive, 'Orchestrator', lambda cfg: setup)
    monkeypatch.setattr(interactive.subprocess, 'Popen', lambda *a, **kw: None)
    monkeypatch.setattr(interactive, 'select_user_preferences', AsyncMock(return_value=''))
    monkeypatch.setattr(interactive, 'plan_task', AsyncMock(return_value=TaskPlan('p', [Subtask('a', 'a', 'a')])))
    result = interactive._handle_team('write', [], cfg, leader, asyncio.run, AsyncMock(), review_plan=False)
    assert result['artifact']['path'] == str(tmp_path / 'team.md')
    assert result['artifact']['digest'] == fingerprint('actual artifact')


@pytest.mark.parametrize('retry', [False, True])
def test_resume_preserves_partial_file(isolated, monkeypatch, tmp_path, retry):
    cfg, leader = runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg)
    setup.workspace, setup.draft = str(tmp_path), 'draft.md'
    setup.plan = TaskPlan('p', [Subtask('a', 'write', 'write', operation='changelog',
                                     status='failed' if retry else 'pending')])
    setup.state = orch.TaskState.FAILED if retry else orch.TaskState.PAUSED
    (tmp_path / 'draft.md').write_text('keep this partial result')
    setup._snapshot().save()
    setup._run = AsyncMock()
    asyncio.run(setup.resume(retry_failed=retry))
    assert setup.draft == 'draft.v2.md'
    assert (tmp_path / 'draft.md').read_text() == 'keep this partial result'
    assert setup.plan.subtasks[0].status == 'pending'


@pytest.mark.parametrize('command', [['start', 'task', '--no-watchdog'], ['resume', 'existing']])
def test_partial_cli_delivery_has_nonzero_exit(isolated, monkeypatch, tmp_path, command):
    from src.leader.integrator import IntegrationResult
    from src.cli import main
    cfg, leader = runtime(monkeypatch, tmp_path)
    setup = orch.Orchestrator(cfg)
    setup.state = orch.TaskState.PARTIAL_SUCCESS
    setup.run = AsyncMock(return_value=IntegrationResult('one step failed', []))
    setup.resume = AsyncMock(return_value=IntegrationResult('one step failed', []))
    factory = lambda cfg: setup
    factory.from_snapshot = lambda *a, **kw: setup
    monkeypatch.setattr(main, 'Orchestrator', factory)
    monkeypatch.setattr(main, 'load_config', lambda: cfg)
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 1 and 'one step failed' in result.output


@pytest.mark.parametrize('team', [False, True])
def test_display_is_the_actual_file_not_model_claims(isolated, monkeypatch, tmp_path, team):
    cfg, leader = runtime(monkeypatch, tmp_path, timeout=1)
    monkeypatch.setenv('OURAGENTTEAMS_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('OURAGENTTEAMS_DRAFT', 'out.md')
    worker = AsyncMock(); worker.model = 'w'
    worker.chat.side_effect = [response({'tool': 'write_draft', 'args': {'path': 'out.md', 'content': 'verified facts'}}),
                              response('Invented new version and unsupported benefits')]
    if team:
        leader.chat.return_value = response({'quality_score': 9, 'passed': True})
        monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
        integrate = AsyncMock()
        monkeypatch.setattr(orch, 'integrate_results', integrate)
        setup = orch.Orchestrator(cfg)
        plan = TaskPlan('p', [Subtask('a', 'a', 'write', operation='changelog')])
        output = asyncio.run(setup.run('write', precomputed_plan=plan)).final_output
        integrate.assert_not_called()
    else:
        leader.chat.return_value = response({'action': 'delegate', 'operation': 'changelog'})
        monkeypatch.setattr(interactive, 'adapter', lambda *a, **kw: worker)
        monkeypatch.setattr(orch, 'adapter', lambda *a, **kw: worker)
        async def judge(messages, **kwargs):
            text = str(messages)
            if '目标验收员' in text:
                return response({'passed': True, 'unmet': [], 'evidence': ['verified facts'], 'question': ''})
            if 'quality_score' in text:
                return response({'quality_score': 9, 'passed': True})
            return response({'action': 'delegate', 'operation': 'changelog'})
        leader.chat.side_effect = judge
        output = interactive._handle_single('write', [], cfg, leader, asyncio.run)['output']
    assert output == 'verified facts\n\n已核验文件：' + str(tmp_path / 'out.md')


@pytest.mark.parametrize('operation', ['editor', 'changelog'])
def test_published_scope_blocks_unmeasured_write_operation(isolated, operation):
    from tests.test_release_guards import snapshot, events
    from src.leader.policy import choose, enforce_write_gate, QualityBlocked
    worker = WorkerEntry('w')
    # A different operation's score is neither inherited nor a cold-start bypass.
    snapshot(isolated, 'changelog' if operation == 'editor' else 'writing', [(worker, .9, 0)])
    cfg = AppConfig(workers_local=[worker])
    with pytest.raises(QualityBlocked):
        choose(cfg, operation, set())
    with pytest.raises(QualityBlocked):
        enforce_write_gate(isolated, 'project-a', operation, worker)
    assert events(isolated, 'write_blocked')[-1]['operation'] == operation
    # A genuinely fresh project retains explicitly authorized bootstrap access.
    assert choose(cfg, operation, set(), project='new-project').model == 'w'


def test_plan_cannot_invent_dotted_tool_operations():
    from src.leader.task_planner import plan_task
    leader = AsyncMock()
    leader.chat.return_value = response({'analysis': 'p', 'subtasks': [
        {'id': 'a', 'title': 'a', 'description': 'a', 'operation': 'editor.write_draft', 'importance': 5,
         'estimated_tokens': 10, 'required_skills': [], 'depends_on': []}
    ]})
    with pytest.raises(ValueError, match='计划字段无效'):
        asyncio.run(plan_task(leader, 'write'))


def test_read_role_requires_observed_read_not_clarification(tmp_path):
    (tmp_path / 'facts.txt').write_text('abc123 exact fact')
    worker = AsyncMock()
    worker.chat.side_effect = [response('I cannot access the file. Please paste its contents.'),
                              response({'tool': 'read_file', 'args': {'path': 'facts.txt'}}),
                              response('abc123 exact fact')]
    steps = []
    result = asyncio.run(execute(worker, 'research', [{'role': 'user', 'content': 'Read facts.txt'}],
                                 workspace=tmp_path, record=steps.append))
    assert result.content == 'abc123 exact fact'
    assert any(s.get('name') == 'read_file' for s in steps)


def test_local_tool_schema_excludes_git_for_plain_workspace(tmp_path, monkeypatch):
    from src.leader.roles import tool_description
    worker = OllamaWorker('qwen')
    request = AsyncMock(side_effect=[{'message': {'content': '{"tool":"read_file","args":{"path":"facts.txt"}}'}},
                                     {'message': {'content': 'actual fact'}}])
    monkeypatch.setattr(worker, '_request', request)
    (tmp_path / 'facts.txt').write_text('actual fact')
    assert asyncio.run(execute(worker, 'git_summary', [], workspace=tmp_path)).content == 'actual fact'
    schema = request.call_args_list[0].kwargs['json']['format']
    assert [option['properties']['tool']['const'] for option in schema['anyOf']] == ['read_file']
    assert 'git_log' not in tool_description(tmp_path)


def test_plan_repairs_missing_file_operation_with_bounded_retry():
    from src.leader.task_planner import plan_task
    leader = AsyncMock()
    def plan(operation):
        return response({'analysis': 'p', 'subtasks': [
            {'id': 'a', 'title': 'a', 'description': 'a', 'operation': operation, 'importance': 5,
             'estimated_tokens': 10, 'required_skills': [], 'depends_on': []}
        ]})
    leader.chat.side_effect = [plan('writing'), plan('changelog')]
    result = asyncio.run(plan_task(leader, 'write out.md', required_draft='out.md'))
    assert result.subtasks[0].operation == 'changelog' and leader.chat.await_count == 2
    leader.chat.reset_mock()
    leader.chat.side_effect = [plan('writing'), plan('writing')]
    with pytest.raises(ValueError, match='未执行任何子任务'):
        asyncio.run(plan_task(leader, 'write out.md', required_draft='out.md'))
    assert leader.chat.await_count == 2
