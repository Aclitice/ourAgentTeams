import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from typer.testing import CliRunner

from src import config
from src.config import AppConfig, WorkerEntry, load_config, save_config
from src.cli.main import app
from src.models import gateway
from src.models.registry import resolve, validate_config
from src.models.openai_compatible import OpenAICompatibleWorker
from src.models.local_model import OllamaWorker
from src.models.diagnostics import probe
from src.models.base import ModelResponse
from src.models.bounded import json_chat
from src.memory.evidence import DispatchBlocked, Evidence
from src.leader.orchestrator import _create_leader_worker
from src.leader.roles import deployment_key


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'HOME_DIR', tmp_path)
    monkeypatch.setattr(config, 'CONFIG_DIR', tmp_path / 'config')
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.delenv('OURAGENTTEAMS_LOCAL_ONLY', raising=False)
    monkeypatch.delenv('OLLAMA_BASE_URL', raising=False)
    monkeypatch.setattr('src.privacy.guard._HAS_PRESIDIO', False)
    return tmp_path


def test_init_single_model_idempotence_backup_and_team(home):
    cli = CliRunner()
    args = ['init', '--configure-only', '--yes', '--model', 'mine', '--worker', 'writer']
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    path = home / 'config/config.yaml'
    original = path.read_bytes()
    cfg = load_config(path)
    assert cfg.leader.model == 'mine' and not cfg.leader.fallbacks
    assert [w.model for w in cfg.all_workers] == ['mine', 'writer']
    assert (home / 'config/agents.json').is_file()
    assert cli.invoke(app, args).exit_code == 1
    assert path.read_bytes() == original
    assert cli.invoke(app, ['init', '--configure-only', '--yes', '--model', 'new', '--force']).exit_code == 0
    assert next(path.parent.glob('*.bak.yaml')).read_bytes() == original


def test_interactive_init_discovers_installed_models(home, monkeypatch):
    monkeypatch.setattr('src.cli.setup_flow.discover_service', AsyncMock(return_value={'status':'ok', 'models':[{'model':'small:1b'}]}))
    result = CliRunner().invoke(app, ['init', '--configure-only', '--provider', 'ollama'], input='small:1b\n')
    assert result.exit_code == 0, result.output
    assert 'small:1b' in result.output
    assert load_config(home / 'config/config.yaml').leader.model == 'small:1b'


@pytest.mark.parametrize('args', [
    ['--provider', 'unknown'], ['--provider', 'openai-compatible'],
    ['--base-url', 'https://remote.example'],
    ['--base-url', 'http://name:secret@localhost:11434'],
    ['--base-url', 'http://localhost:11434?token=secret'],
])
def test_invalid_init_never_writes_config(home, args):
    result = CliRunner().invoke(app, ['init', '--configure-only', '--yes', '--model', 'x', *args])
    assert result.exit_code != 0
    assert not (home / 'config/config.yaml').exists()
    assert 'secret' not in result.output


def test_endpoint_provider_and_format_invalidate_evidence(home):
    w = WorkerEntry('m', base_url='http://127.0.0.1:11434')
    versions = {deployment_key(w, 'changelog')}
    for attr, value in [('base_url', 'http://127.0.0.1:8000/v1'), ('provider', 'openai-compatible'),
                        ('structured_output', False), ('revision', 'v2')]:
        setattr(w, attr, value)
        versions.add(deployment_key(w, 'changelog'))
    assert len(versions) == 5
    cfg = AppConfig(workers_local=[w]); cfg.leader.model = 'm'
    save_config(cfg, home / 'roundtrip.yaml')
    assert load_config(home / 'roundtrip.yaml').workers_local[0].version_id == w.version_id


def test_legacy_endpoint_migrates_into_worker_version(home):
    path = home / 'legacy.yaml'
    path.write_text('leader: {model: m, ollama_base_url: "http://localhost:9999"}\nworkers: {local: [{model: m}]}')
    cfg = load_config(path)
    assert cfg.workers_local[0].base_url == 'http://localhost:9999'
    assert gateway.adapter(cfg, 'm', 't')._base_url == 'http://localhost:9999'


def test_leader_worker_eval_resolve_same_provider(home):
    from src.evals.runner import entry
    cfg = AppConfig(workers_local=[WorkerEntry('m', provider='openai-compatible', base_url='http://localhost:8000/v1')])
    cfg.leader.model = 'm'
    assert isinstance(_create_leader_worker(cfg), OpenAICompatibleWorker)
    assert isinstance(gateway.adapter(cfg, 'm', 'eval', 'eval'), OpenAICompatibleWorker)
    assert entry(cfg, 'm') is resolve(cfg, 'm')
    # Registration wins over stale legacy leader.provider.
    assert cfg.leader.provider == 'ollama'


def test_remote_leader_structured_calls_scrub_and_charge(home, monkeypatch):
    w = WorkerEntry('api', provider='openai-compatible', base_url='https://api.example/v1', price_input=1, price_output=1)
    cfg = AppConfig(workers_api=[w]); cfg.leader.model = 'api'
    captured = []
    async def chat(self, messages, **kwargs):
        captured.append((messages, kwargs))
        return ModelResponse('true', 'api', prompt_tokens=10, completion_tokens=1, total_tokens=11)
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat_json', chat)
    leader = _create_leader_worker(cfg)
    gateway.bind_run(leader, 'session', .1)
    asyncio.run(json_chat(leader, [{'role': 'user', 'content': 'Write to me@example.com'}], schema={'type': 'boolean'}))
    assert 'me@example.com' not in str(captured)
    assert captured[0][1]['schema'] == {'type': 'boolean'}
    assert Evidence().remaining('runtime', 20) < 20
    monkeypatch.setenv('OURAGENTTEAMS_LOCAL_ONLY', '1')
    with pytest.raises(DispatchBlocked):
        asyncio.run(leader.chat([{'role': 'user', 'content': 'secret'}]))
    assert len(captured) == 1


def test_run_budget_prevents_remote_leader_dispatch(home, monkeypatch):
    w = WorkerEntry('api', provider='openai-compatible', base_url='https://api.example/v1', price_input=1, price_output=1)
    cfg = AppConfig(workers_api=[w]); cfg.leader.model = 'api'
    call = AsyncMock()
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat', call)
    leader = _create_leader_worker(cfg)
    gateway.bind_run(leader, 'session', 0)
    with pytest.raises(DispatchBlocked):
        asyncio.run(leader.chat([{'role': 'user', 'content': 'hi'}]))
    call.assert_not_called()


def test_compatible_http_protocol_proxy_bypass_and_json(home, monkeypatch):
    requests, options = [], []
    real_client = httpx.AsyncClient
    def handler(request):
        requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'm'}]})
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"ready": true}'}}], 'usage': {'prompt_tokens': 4, 'completion_tokens': 3}})
    def client(**kwargs):
        options.append(kwargs)
        return real_client(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, 'AsyncClient', client)
    worker = OpenAICompatibleWorker('m', base_url='http://127.0.0.1:11434/v1')
    assert asyncio.run(worker.ping())
    result = asyncio.run(worker.chat_json([{'role': 'user', 'content': 'json'}], schema={'type': 'object'}))
    assert requests[-1].url.path == '/v1/chat/completions'
    assert json.loads(requests[-1].content)['response_format']['type'] == 'json_schema'
    assert all(o['trust_env'] is False and o['follow_redirects'] is False for o in options)
    assert result.total_tokens == 7
    worker.structured_output = False
    asyncio.run(worker.chat_json([], schema={'type': 'object'}))
    assert 'response_format' not in json.loads(requests[-1].content)


def test_doctor_not_initialized_and_no_secret_disclosure(home):
    cli = CliRunner()
    result = cli.invoke(app, ['doctor', '--json'])
    assert result.exit_code == 1 and 'Not initialized' in result.output
    assert not (home / 'config').exists()
    (home / 'config').mkdir()
    (home / 'config/config.yaml').write_text('bad: [secret\n')
    result = cli.invoke(app, ['doctor', '--json'])
    assert result.exit_code == 1 and 'secret' not in result.output
    assert json.loads(result.output)['errors']


@pytest.mark.parametrize('failure,status', [
    (httpx.ConnectError('secret'), 'service_unreachable'),
    (httpx.ReadTimeout('secret'), 'discovery_timeout'),
])
def test_probe_classifies_transport_failure(home, monkeypatch, failure, status):
    cfg = AppConfig(workers_local=[WorkerEntry('m', provider='openai-compatible', base_url='http://localhost:8000/v1')])
    monkeypatch.setattr(OpenAICompatibleWorker, 'list_models', AsyncMock(side_effect=failure))
    result = asyncio.run(probe(cfg, 'm'))
    assert result['status'] == status and 'secret' not in str(result)


def test_probe_missing_model_empty_reply_and_inference_timeout(home, monkeypatch):
    cfg = AppConfig(workers_local=[WorkerEntry('m', provider='openai-compatible', base_url='http://localhost:8000/v1')])
    monkeypatch.setattr(OpenAICompatibleWorker, 'list_models', AsyncMock(return_value=[]))
    assert asyncio.run(probe(cfg, 'm'))['status'] == 'model_missing'
    monkeypatch.setattr(OpenAICompatibleWorker, 'list_models', AsyncMock(return_value=['m']))
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat_json', AsyncMock(return_value=ModelResponse('', 'm')))
    assert asyncio.run(probe(cfg, 'm', infer=True))['status'] == 'empty_reply'
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat_json', AsyncMock(side_effect=asyncio.TimeoutError))
    assert asyncio.run(probe(cfg, 'm', infer=True))['status'] == 'inference_timeout'


def test_remote_diagnostic_never_generates_without_infer(home, monkeypatch):
    cfg = AppConfig(workers_api=[WorkerEntry('api', provider='openai-compatible', base_url='https://api.example/v1', price_input=1, price_output=1)])
    monkeypatch.setattr(OpenAICompatibleWorker, 'list_models', AsyncMock(return_value=['api']))
    generation = AsyncMock()
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat_json', generation)
    assert asyncio.run(probe(cfg, 'api'))['status'] == 'ok'
    generation.assert_not_called()
    cfg.workers_api[0].key_env = 'ABSENT_TEST_CREDENTIAL'
    assert asyncio.run(probe(cfg, 'api'))['status'] == 'credential_missing'


def test_key_environment_reference_roundtrips_without_value(home, monkeypatch):
    monkeypatch.setenv('MY_TEST_KEY', 'private-test-value')
    result = CliRunner().invoke(app, ['init', '--configure-only', '--yes', '--model', 'api', '--provider', 'openai-compatible',
        '--base-url', 'https://api.example/v1', '--remote', '--key-env', 'MY_TEST_KEY', '--price-input', '1', '--price-output', '2'])
    assert result.exit_code == 0, result.output
    path = home / 'config/config.yaml'
    assert 'private-test-value' not in path.read_text() + result.output
    assert load_config(path).workers_api[0].api_key == 'private-test-value'


def test_explicit_free_remote_is_distinct_from_unknown_price(home, monkeypatch):
    w = WorkerEntry('self-hosted', provider='openai-compatible', base_url='http://server.example/v1')
    cfg = AppConfig(workers_api=[w]); cfg.leader.model = w.model
    with pytest.raises(DispatchBlocked):
        gateway.pricing(w)
    w.price_input, w.price_output = 0, 0
    assert gateway.pricing(w) == (0, 0)
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat', AsyncMock(return_value=ModelResponse('done', w.model, total_tokens=4)))
    leader = _create_leader_worker(cfg)
    gateway.bind_run(leader, 'free-session', 0)
    assert asyncio.run(leader.chat([{'role':'user','content':'hi'}])).content == 'done'
    assert Evidence().remaining('runtime', 20) == 20
    monkeypatch.setenv('OURAGENTTEAMS_LOCAL_ONLY', '1')
    with pytest.raises(DispatchBlocked):
        asyncio.run(leader.chat([{'role':'user','content':'hi'}]))


def test_cloud_health_check_never_generates(home, monkeypatch):
    w = WorkerEntry('api', provider='openai-compatible', base_url='https://api.example/v1', price_input=1, price_output=1)
    cfg = AppConfig(workers_api=[w]); cfg.leader.model = 'api'
    generation = AsyncMock()
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat', generation)
    monkeypatch.setattr(OpenAICompatibleWorker, 'ping', AsyncMock(return_value=True))
    assert asyncio.run(_create_leader_worker(cfg).ping())
    generation.assert_not_called()


def test_update_endpoint_and_select_registered_leader(home, monkeypatch):
    cli = CliRunner()
    assert cli.invoke(app, ['init', '--configure-only', '--yes', '--model', 'mine']).exit_code == 0
    monkeypatch.setattr('src.cli.main.load_config', lambda: load_config(home / 'config/config.yaml'))
    result = cli.invoke(app, ['config', 'update-worker', 'mine', '--provider', 'openai-compatible', '--base-url', 'http://localhost:8000/v1'])
    assert result.exit_code == 0, result.output
    assert '旧能力证据' in result.output
    result = cli.invoke(app, ['leader', 'use', 'missing'])
    assert result.exit_code == 2 and 'Register' in result.output
    assert cli.invoke(app, ['leader', 'use', 'mine']).exit_code == 0
    assert load_config(home / 'config/config.yaml').leader.provider == 'openai-compatible'


def test_structured_schema_counts_toward_cloud_context(home, monkeypatch):
    w = WorkerEntry('api', provider='openai-compatible', base_url='https://api.example/v1',
                    max_context=200, price_input=1, price_output=1)
    cfg = AppConfig(workers_api=[w]); cfg.leader.model = w.model
    generation = AsyncMock()
    monkeypatch.setattr(OpenAICompatibleWorker, 'chat_json', generation)
    with pytest.raises(DispatchBlocked, match='context'):
        asyncio.run(json_chat(_create_leader_worker(cfg), [{'role': 'user', 'content': 'hi'}],
            schema={'type': 'string', 'description': 'x' * 300}, max_tokens=10))
    generation.assert_not_called()


def test_force_init_preserves_privacy_and_budget_policy(home):
    cli = CliRunner()
    assert cli.invoke(app, ['init', '--configure-only', '--yes', '--model', 'old']).exit_code == 0
    path = home / 'config/config.yaml'
    cfg = load_config(path)
    cfg.privacy.mode = 'strict'
    cfg.cost.monthly_budget_usd = 3
    save_config(cfg, path)
    assert cli.invoke(app, ['init', '--configure-only', '--yes', '--model', 'new', '--force']).exit_code == 0
    updated = load_config(path)
    assert updated.privacy.mode == 'strict' and updated.cost.monthly_budget_usd == 3


def test_invalid_dependency_gets_one_repair_and_still_fails_closed():
    from src.leader.task_planner import plan_task
    def reply(deps):
        return ModelResponse(json.dumps({'analysis': 'p', 'subtasks': [{'id': 'a', 'title': 'a',
            'description': 'a', 'operation': 'writing', 'importance': 5, 'estimated_tokens': 10,
            'required_skills': [], 'depends_on': deps}]}), 'm')
    leader = AsyncMock()
    leader.chat.side_effect = [reply(['none']), reply([])]
    plan = asyncio.run(plan_task(leader, 'Write a short note'))
    assert plan.subtasks[0].depends_on == [] and leader.chat.await_count == 2
    assert 'none' in str(leader.chat.await_args.args[0])
    leader.chat.reset_mock()
    leader.chat.side_effect = [reply(['none']), reply(['none'])]
    with pytest.raises(ValueError, match='non-existent'):
        asyncio.run(plan_task(leader, 'Write a short note'))
    assert leader.chat.await_count == 2


def test_cannot_remove_current_leader_and_break_configuration(home, monkeypatch):
    cli = CliRunner()
    assert cli.invoke(app, ['init', '--configure-only', '--yes', '--model', 'mine']).exit_code == 0
    path = home / 'config/config.yaml'
    original = path.read_bytes()
    monkeypatch.setattr('src.cli.main.load_config', lambda: load_config(path))
    result = cli.invoke(app, ['config', 'remove-worker', '--model', 'mine'])
    assert result.exit_code == 2 and path.read_bytes() == original


def test_compatible_reasoning_and_truncation_are_explicit(home, monkeypatch):
    from src.models.openai_compatible import ModelOutputError
    worker = OpenAICompatibleWorker('m', base_url='http://localhost:11434/v1', reasoning_effort='none')
    request = AsyncMock(return_value={'choices':[{'message':{'content':''},'finish_reason':'length'}]})
    monkeypatch.setattr(worker, '_request', request)
    with pytest.raises(ModelOutputError, match='output_token_limit'):
        asyncio.run(worker.chat([{'role':'user','content':'hi'}]))
    assert request.call_args.kwargs['json']['reasoning_effort'] == 'none'
    entry = WorkerEntry('m', provider='openai-compatible', base_url='http://localhost:11434/v1')
    old = entry.version_id
    entry.reasoning_effort = 'none'
    assert entry.version_id != old
