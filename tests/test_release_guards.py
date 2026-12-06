import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from typer.testing import CliRunner

from src import config
from src.cli.main import app
from src.config import AppConfig, WorkerEntry
from src.evals import analysis, runner
from src.leader import orchestrator as orch
from src.leader.policy import QualityBlocked, choose, enforce_write_gate
from src.leader.query_router import ClassifyResult, route
from src.leader.roles import deployment_key
from src.leader.task_planner import Subtask, TaskPlan
from src.memory.evidence import Evidence
from src.memory import preferences
from src.models.base import ModelResponse
from src.models.local_model import OllamaWorker


def response(value):
    return ModelResponse(value if isinstance(value, str) else json.dumps(value), 'fixture')


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    from src.leader import monitor
    monkeypatch.setattr('src.privacy.guard._HAS_PRESIDIO', False)
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(config, 'CONFIG_DIR', tmp_path / 'config')
    monkeypatch.setattr(orch, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(monitor, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(monitor, 'HEARTBEAT_DIR', tmp_path / 'data' / 'tasks')
    monkeypatch.setenv('OURAGENTTEAMS_DISABLE_RAG', '1')
    monkeypatch.setenv('OURAGENTTEAMS_PROJECT', 'project-a')
    for key in ('OURAGENTTEAMS_WORKER', 'OURAGENTTEAMS_SHADOW', 'OURAGENTTEAMS_WORKSPACE', 'OURAGENTTEAMS_DRAFT'):
        monkeypatch.delenv(key, raising=False)
    return Evidence()


def snapshot(db, operation, entries, project='project-a'):
    workers = {deployment_key(w, operation): {'lower': lower, 'cost_per_success': cost, 'p95': 1}
               for w, lower, cost in entries}
    key = db.save('snapshot', {'project': project, 'operation': operation,
                              'workers': workers, 'min_success': .5})
    db.activate(project, operation, key)
    return key


def events(db, kind):
    with db.db() as conn:
        return [json.loads(row[0]) for row in conn.execute('SELECT body FROM events WHERE kind=? ORDER BY seq', (kind,))]


def test_version_change_prefers_qualified_baseline_and_never_inherits_score(isolated):
    baseline = WorkerEntry('baseline', strengths=['writing'])
    candidate = WorkerEntry('candidate')
    cfg = AppConfig(workers_local=[baseline, candidate])
    snapshot(isolated, 'writing', [(baseline, .6, 1), (candidate, .9, 0)])
    assert choose(cfg, 'writing', {'writing'}).model == 'candidate'
    old = deployment_key(candidate, 'writing')
    candidate.revision = 'v2'
    assert deployment_key(candidate, 'writing') != old
    assert choose(cfg, 'writing', {'writing'}).model == 'baseline'
    assert events(isolated, 'route')[-1]['candidates'][1]['evidence_status'] == 'unmeasured'


@pytest.mark.parametrize('evidence', ['absent', 'failed', 'unknown_cost'])
def test_single_write_candidate_manual_override_and_shadow_fail_closed(isolated, monkeypatch, evidence):
    worker = WorkerEntry('writer')
    cfg = AppConfig(workers_local=[worker])
    entries = [] if evidence == 'absent' else [(worker, .1 if evidence == 'failed' else .9,
                                               None if evidence == 'unknown_cost' else 0)]
    snapshot(isolated, 'changelog', entries)
    monkeypatch.setenv('OURAGENTTEAMS_WORKER', 'writer')
    monkeypatch.setenv('OURAGENTTEAMS_SHADOW', '1')
    with pytest.raises(QualityBlocked):
        choose(cfg, 'changelog', set())
    result = route(ClassifyResult(operation='changelog'), cfg)
    assert result.blocked and result.worker is None
    with pytest.raises(QualityBlocked):
        enforce_write_gate(isolated, 'project-a', 'changelog', worker)
    assert events(isolated, 'route_blocked')[-1]['candidates']['writer'] == 'published write quality gate'
    assert events(isolated, 'write_blocked')[-1]['reason']


def test_first_run_and_all_failed_text_have_visible_notices(isolated):
    worker = WorkerEntry('writer')
    cfg = AppConfig(workers_local=[worker])
    result = route(ClassifyResult(operation='changelog'), cfg)
    assert not result.blocked and '首次运行' in result.hint
    snapshot(isolated, 'writing', [(worker, .1, None)])
    result = route(ClassifyResult(operation='writing'), cfg)
    assert result.worker == worker and '纯文本降级' in result.hint and '未达' in result.hint
    assert events(isolated, 'route')[-1]['degraded']


@pytest.mark.parametrize('resuming', [False, True])
def test_preassigned_or_resumed_write_is_blocked_before_provider(isolated, monkeypatch, tmp_path, resuming):
    cfg = AppConfig(workers_local=[WorkerEntry('writer')])
    cfg.privacy.enabled = False
    leader = AsyncMock()
    leader.ping.return_value = True
    monkeypatch.setattr(orch, '_create_leader_worker', lambda cfg: leader)
    monkeypatch.setattr(orch, 'select_user_preferences', AsyncMock(return_value=''))
    monkeypatch.setattr(orch.Orchestrator, '_record_to_memory', AsyncMock())
    provider = AsyncMock()
    monkeypatch.setattr(orch, 'adapter', provider)
    setup = orch.Orchestrator(cfg)
    setup.workspace, setup.draft = str(tmp_path), 'release.md'
    setup._original_task = 'write a release draft'
    setup.plan = TaskPlan('write', [Subtask('s', 'write', 'write', operation='changelog', assigned_model='writer')])
    if resuming:
        setup._snapshot().save()
        monkeypatch.setenv('OURAGENTTEAMS_PROJECT', 'different-project')
        setup = orch.Orchestrator.from_snapshot(setup.session_id, cfg)
        assert setup.run_project == 'project-a'
    snapshot(isolated, 'changelog', [(cfg.workers_local[0], .1, 0)])
    with pytest.raises(RuntimeError, match='All subtasks failed'):
        asyncio.run(setup.resume() if resuming else setup.run('write', precomputed_plan=setup.plan))
    provider.assert_not_called()
    assert not (tmp_path / 'release.md').exists()
    assert events(isolated, 'attempt')[-1]['status'] == 'QualityBlocked'
    assert 'no qualifying' in events(isolated, 'attempt')[-1]['reason']


def test_failed_writer_cannot_fail_over_to_unqualified_worker(isolated, monkeypatch, tmp_path):
    cfg = AppConfig(workers_local=[WorkerEntry('good'), WorkerEntry('bad')])
    cfg.privacy.enabled = False
    snapshot(isolated, 'changelog', [(cfg.workers_local[0], .9, 0), (cfg.workers_local[1], .1, 0)])
    leader = AsyncMock()
    leader.ping.return_value = True
    monkeypatch.setattr(orch, '_create_leader_worker', lambda cfg: leader)
    monkeypatch.setattr(orch, 'select_user_preferences', AsyncMock(return_value=''))
    monkeypatch.setattr(orch.Orchestrator, '_record_to_memory', AsyncMock())
    called = []
    def provider(cfg, name, *args, **kwargs):
        called.append(name)
        worker = AsyncMock()
        worker.chat.side_effect = RuntimeError('transport failed')
        return worker
    monkeypatch.setattr(orch, 'adapter', provider)
    setup = orch.Orchestrator(cfg)
    setup.workspace, setup.draft = str(tmp_path), 'release.md'
    plan = TaskPlan('write', [Subtask('s', 'write', 'write', operation='changelog')])
    with pytest.raises(RuntimeError, match='All subtasks failed'):
        asyncio.run(setup.run('write', precomputed_plan=plan))
    assert called == ['good'] and not (tmp_path / 'release.md').exists()
    assert events(isolated, 'route_blocked')[-1]['candidates']['bad'] == 'published write quality gate'


def replay_fixture(db):
    cfg = AppConfig(workers_local=[WorkerEntry('worker')])
    cases = [
        {'case_id': 'ask', 'input': 'Write for my audience', 'success': 'ask audience',
         'operation': 'writing', 'split': 'holdout', 'acceptable_actions': ['clarify'],
         'clarification_points': ['audience']},
        {'case_id': 'write', 'input': 'Write for engineers', 'success': 'write',
         'operation': 'writing', 'split': 'holdout', 'acceptable_actions': ['delegate'],
         'acceptable_workers': ['worker']},
    ]
    dataset = db.save('dataset', cases)
    rubric = db.save('rubric', {'dataset': dataset, 'operation': 'writing'})
    rid = runner.make_run(db, cfg, dataset, rubric, ['worker'], 'worker', 'holdout', 1, 42)
    run = db.get('run', rid)
    for case in cases:
        aid = runner.trial_key(run, case['case_id'], 'worker', 0)
        db.save('attempt', {'status': 'ok', 'cost': 0, 'elapsed': 1}, aid)
        db.save('judgment', {'passed': True}, runner.judgment_key(run, aid))
    return cfg, rid


@pytest.mark.parametrize('action,question,action_accuracy,clarification_accuracy,coverage', [
    ('delegate', '', .5, 0, 1),
    ('clarify', 'Which audience?', 1, 1, .5),
    ('clarify', 'What deadline?', 1, 0, .5),
    ('clarify', '', 1, 0, .5),
])
def test_replay_action_clarification_worker_and_unmeasured_delivery(isolated, monkeypatch, action, question,
                                                                action_accuracy, clarification_accuracy, coverage):
    cfg, rid = replay_fixture(isolated)
    leader = AsyncMock()
    leader.chat.side_effect = [response({'operation': 'writing', 'action': action, 'question': question}),
                               response({'operation': 'writing', 'action': 'delegate'})]
    monkeypatch.setattr(analysis, 'adapter', lambda *a: leader)
    result = isolated.get('replay', asyncio.run(analysis.replay(isolated, cfg, rid, 'project-a')))
    summary = result['summary']
    assert summary['action'] == {'count': 2, 'coverage': 1, 'accuracy': action_accuracy}
    assert summary['clarification'] == {'count': 1, 'coverage': .5, 'accuracy': clarification_accuracy}
    assert summary['worker'] == {'count': 1, 'coverage': .5, 'accuracy': 1}
    assert summary['delivery'] == {'count': 0, 'provided': 0, 'coverage': 0, 'success': None}
    assert summary['policy']['coverage'] == coverage
    if action == 'delegate':
        assert summary['fixed']['worker']['success'] == 1
        assert summary['policy']['success'] == .5
        assert result['rows'][0]['action_correct'] is False


def test_replay_delivery_requires_matching_action_worker_and_run(isolated, monkeypatch, tmp_path):
    cfg, rid = replay_fixture(isolated)
    leader = AsyncMock()
    leader.chat.return_value = response({'operation': 'writing', 'action': 'delegate'})
    monkeypatch.setattr(analysis, 'adapter', lambda *a: leader)
    path = tmp_path / 'outcomes.jsonl'
    rows = [dict(run=rid, case_id='ask', action='clarify', trace='t1', success=True),
            dict(run=rid, case_id='write', action='delegate', worker='worker', trace='t2', success=False)]
    path.write_text('\n'.join(map(json.dumps, rows)))
    result = isolated.get('replay', asyncio.run(analysis.replay(isolated, cfg, rid, 'project-a', path)))
    assert result['summary']['delivery'] == {'count': 1, 'provided': 2, 'coverage': .5, 'success': 0}
    rows[0]['run'] = 'wrong-run'
    path.write_text('\n'.join(map(json.dumps, rows)))
    with pytest.raises(ValueError, match='observation'):
        asyncio.run(analysis.replay(isolated, cfg, rid, 'project-a', path))
    cfg.workers_local[0].revision = 'v2'
    with pytest.raises(ValueError, match='version changed'):
        asyncio.run(analysis.replay(isolated, cfg, rid, 'project-a'))


def test_preferences_confirmation_revocation_isolation_and_legacy(isolated):
    config.save_user_profile({'natural_language_summary': 'Legacy global preference', 'dimensions': {'tone': 'brief'}})
    cli = CliRunner()
    result = cli.invoke(app, ['profile', 'remember', 'Use Chinese', '--project', 'project-a'])
    assert result.exit_code == 0
    explicit = result.output.strip()
    inferred = preferences.remember('Use bullet points', 'project-a', origin='inferred', source='session-123')
    assert 'Use Chinese' in preferences.scoped_profile('project-a')['natural_language_summary']
    assert 'Use bullet' not in preferences.scoped_profile('project-a')['natural_language_summary']
    assert cli.invoke(app, ['profile', 'confirm', inferred]).exit_code == 0
    assert 'Use bullet' in preferences.scoped_profile('project-a')['natural_language_summary']
    assert preferences.scoped_profile('project-b')['natural_language_summary'] == 'Legacy global preference'
    assert cli.invoke(app, ['profile', 'forget', inferred]).exit_code == 0
    assert cli.invoke(app, ['profile', 'forget', explicit]).exit_code == 0
    assert 'Use bullet' not in preferences.scoped_profile('project-a')['natural_language_summary']
    with pytest.raises(ValueError, match='revoked'):
        preferences.set_status(inferred, 'active')
    record = next(r for r in preferences.records('project-a') if r['id'] == inferred)
    assert record['source'] == 'session-123' and record['origin'] == 'inferred'
    assert config.load_user_profile()['dimensions'] == {'tone': 'brief'}


def test_task_inference_only_proposes_project_preferences(isolated, monkeypatch):
    leader = AsyncMock()
    leader.chat.return_value = response({'preferences': ['Prefer concise answers']})
    monkeypatch.setattr(orch, '_create_leader_worker', lambda cfg: leader)
    setup = orch.Orchestrator(AppConfig())
    setup.state = orch.TaskState.DELIVERED
    setup.integration = orch.IntegrationResult('done', [])
    setup._original_task = 'Please keep answers concise'
    asyncio.run(setup._auto_update_user_profile())
    row = preferences.records('project-a')[0]
    assert row['status'] == 'proposed' and row['source'] == setup.session_id
    assert 'concise' not in preferences.scoped_profile('project-a')['natural_language_summary']
    assert preferences.records('project-b') == []


@pytest.mark.parametrize('url,trust_env', [('http://127.0.0.1:11434', False),
                                         ('http://localhost:11434', False),
                                         ('http://[::1]:11434', False),
                                         ('http://ollama.example:11434', True)])
def test_ollama_proxy_policy_and_real_http_protocol(monkeypatch, url, trust_env):
    original = httpx.AsyncClient
    settings, requests = [], []
    def handler(request):
        requests.append(request)
        if request.url.path == '/api/tags':
            return httpx.Response(200, json={'models': [{'name': 'model:latest'}]})
        assert json.loads(request.content)['stream'] is False
        return httpx.Response(200, json={'message': {'content': 'PONG'}, 'prompt_eval_count': 2, 'eval_count': 1})
    def client(**kwargs):
        settings.append(kwargs['trust_env'])
        return original(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setenv('ALL_PROXY', 'socks5://127.0.0.1:9')
    monkeypatch.setattr(httpx, 'AsyncClient', client)
    worker = OllamaWorker('model', base_url=url)
    assert asyncio.run(worker.diagnose(infer=True)) == 'ok'
    assert settings == [trust_env, trust_env] and len(requests) == 2


@pytest.mark.parametrize('failure,expected', [('connect', 'service_unreachable'), ('missing', 'model_missing'),
                                           ('discovery_timeout', 'discovery_timeout'), ('infer_timeout', 'inference_timeout')])
def test_ollama_diagnostics_distinguish_failure_stages(monkeypatch, failure, expected):
    worker = OllamaWorker('model:latest')
    async def request(method, path, **kwargs):
        if failure == 'connect':
            raise httpx.ConnectError('offline')
        if failure == 'discovery_timeout' or (failure == 'infer_timeout' and method == 'POST'):
            raise httpx.ReadTimeout('timeout')
        return {'models': [{'name': 'different:latest' if failure == 'missing' else 'model:latest'}]}
    monkeypatch.setattr(worker, '_request', request)
    assert asyncio.run(worker.diagnose(infer=True)) == expected


def test_workspace_scope_matches_chat_team_preferences_and_evidence(isolated, monkeypatch, tmp_path):
    from src.models.gateway import project_scope
    monkeypatch.delenv('OURAGENTTEAMS_PROJECT')
    monkeypatch.setenv('OURAGENTTEAMS_WORKSPACE', str(tmp_path))
    assert project_scope() == str(tmp_path.resolve())
    assert orch.Orchestrator(AppConfig()).run_project == project_scope()
    worker = WorkerEntry('writer')
    snapshot(isolated, 'changelog', [], project=project_scope())
    assert route(ClassifyResult(operation='changelog'), AppConfig(workers_local=[worker])).blocked


def test_interactive_chat_cannot_bypass_write_gate(isolated, monkeypatch):
    from src.cli import interactive
    cfg = AppConfig(workers_local=[WorkerEntry('writer')])
    snapshot(isolated, 'changelog', [])
    leader = AsyncMock()
    leader.chat.return_value = response({'action': 'chat', 'operation': 'changelog'})
    execute = AsyncMock()
    monkeypatch.setattr(interactive, 'execute', execute)
    interactive._handle_single('write changes.md', [], cfg, leader, asyncio.run)
    execute.assert_not_called()
    assert events(isolated, 'route_blocked')


def test_replay_unlabeled_and_invalid_intent_never_claims_accuracy(isolated, monkeypatch):
    cfg, rid = replay_fixture(isolated)
    run = isolated.get('run', rid)
    cases = isolated.get('dataset', run['dataset'])
    for case in cases:
        for field in ('acceptable_actions', 'acceptable_workers', 'clarification_points'):
            case.pop(field, None)
    dataset = isolated.save('dataset', cases)
    new_run = {**run, 'dataset': dataset}
    new_id = isolated.save('run', new_run)
    for cid in run['cases']:
        old = runner.trial_key(run, cid, 'worker', 0)
        new = runner.trial_key(new_run, cid, 'worker', 0)
        isolated.save('attempt', isolated.get('attempt', old), new)
        isolated.save('judgment', {'passed': True}, runner.judgment_key(new_run, new))
    leader = AsyncMock()
    leader.chat.return_value = response('invalid JSON')
    monkeypatch.setattr(analysis, 'adapter', lambda *a: leader)
    result = isolated.get('replay', asyncio.run(analysis.replay(isolated, cfg, new_id, 'project-a')))['summary']
    for metric in ('action', 'clarification', 'worker'):
        assert result[metric] == {'count': 0, 'coverage': 0, 'accuracy': None}
    assert result['intent_accuracy'] == 0 and result['policy']['success'] is None
    assert result['policy']['coverage'] == 0


def test_published_snapshot_keeps_failed_holdout_evidence(isolated):
    from src.evals.report import publish, calibrate
    cfg = AppConfig(workers_local=[WorkerEntry('winner'), WorkerEntry('regressed')])
    cases = [{'case_id': f'{split}-{n}', 'operation': 'changelog', 'split': split}
             for split in ('dev', 'calibration', 'holdout') for n in range(3)]
    dataset = isolated.save('dataset', cases)
    rubric = isolated.save('rubric', {'dataset': dataset, 'operation': 'changelog'})
    runs = {}
    for split in ('dev', 'calibration', 'holdout'):
        rid = runner.make_run(isolated, cfg, dataset, rubric, ['winner', 'regressed'], 'winner', split, 1, 42)
        runs[split] = rid
        run = isolated.get('run', rid)
        for cid, name, trial in runner.trials(run):
            aid = runner.trial_key(run, cid, name, trial)
            passed = name == 'winner' or split == 'dev'
            isolated.save('attempt', {'status': 'ok', 'cost': 0 if name == 'winner' else 1, 'elapsed': 1}, aid)
            isolated.save('judgment', {'passed': passed, 'score': int(passed)}, runner.judgment_key(run, aid))
    labels = [{'case_id': f'calibration-{n}', 'worker': name, 'trial': 0, 'passed': name == 'winner'}
              for n in range(3) for name in ('winner', 'regressed')]
    cal = calibrate(isolated, runs['calibration'], labels)
    key = publish(isolated, runs['dev'], 'project-a', cal, runs['holdout'], min_cases=3, min_success=.3)
    profile = isolated.get('snapshot', key)
    regressed = profile['workers'][deployment_key(cfg.workers_local[1], 'changelog')]
    assert regressed['success'] == 1 and regressed['holdout']['success'] == 0
    assert regressed['lower'] < .3 and regressed['cost_per_success'] is None
    with pytest.raises(QualityBlocked):
        choose(cfg, 'changelog', set(), exclude={'winner'})


@pytest.mark.parametrize('labels', [{'acceptable_actions': ['invented']},
                                   {'acceptable_actions': ['delegate'], 'clarification_points': ['audience']},
                                   {'acceptable_actions': ['clarify'], 'acceptable_workers': ['worker']}])
def test_import_rejects_inconsistent_replay_labels(tmp_path, labels):
    from src.evals.datasets import load_cases
    p = tmp_path / 'case.jsonl'
    p.write_text(json.dumps(dict(case_id='c', operation='writing', input='hello', success='world', **labels)))
    with pytest.raises(ValueError):
        load_cases(p)


def test_config_verify_propagates_infer_and_failure_exit(isolated, monkeypatch):
    cfg = AppConfig(workers_local=[WorkerEntry('worker')])
    monkeypatch.setattr('src.cli.main.load_config', lambda: cfg)
    diagnose = AsyncMock(side_effect=['ok', 'inference_timeout'])
    monkeypatch.setattr(OllamaWorker, 'diagnose', diagnose)
    result = CliRunner().invoke(app, ['config', 'verify', '--infer', '--timeout', '3'])
    assert result.exit_code == 1 and 'INFERENCE_TIMEOUT' in result.output
    assert all(call.kwargs == {'infer': True, 'timeout': 3} for call in diagnose.await_args_list)
