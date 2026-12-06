import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from typer.testing import CliRunner

from src import config
from src.cli.main import app
from src.cli import setup_flow as flow, onboarding
from src.config import AppConfig, WorkerEntry
from src.leader import orchestrator as orch
from src.leader.task_planner import TaskPlan, Subtask
from src.memory.evidence import fingerprint
from tests.test_onboarding import home


@pytest.fixture
def cfg(home, monkeypatch):
    monkeypatch.setattr(orch, 'DATA_DIR', home / 'data')
    cfg = AppConfig(workers_local=[WorkerEntry(flow.KNOWN_LEADER)])
    cfg.leader.model = flow.KNOWN_LEADER
    return cfg


def models():
    return [{'model':'gemma4:e2b', 'revision':'other'}, {'model':flow.KNOWN_LEADER, 'revision':flow.KNOWN_DIGEST}]


async def complete(self, *args, **kwargs):
    root = Path(self.workspace)
    (root / self.draft).write_text(flow.FACTS, encoding='utf-8')
    self.artifacts[self.draft] = fingerprint(flow.FACTS)
    self.state = orch.TaskState.DELIVERED
    self._original_task = flow.TASK
    self.plan = TaskPlan('sample', [Subtask('one', 'sample', flow.TASK, status='completed', result=flow.FACTS)])
    self.goal.update(phase='delivered', history=[{'passed':True}], calls=3)
    self._snapshot().save()


def test_discovery_is_bounded_to_known_loopback_addresses(home, monkeypatch):
    calls=[]
    async def discover(provider, url):
        calls.append((provider,url))
        return {'provider':provider,'base_url':url,'status':'service_unreachable','models':[]}
    monkeypatch.setattr(flow, 'discover_service', discover)
    monkeypatch.setenv('OLLAMA_BASE_URL', 'https://private.example')
    asyncio.run(flow.discover_local())
    assert len(calls)==4 and all('127.0.0.1' in url for _,url in calls)


def test_recommendation_distinguishes_recorded_deployment_and_unknown():
    assert flow.recommend(models())['model'] == flow.KNOWN_LEADER
    assert '真实示例' in flow.recommend(models())['reason']
    assert '未通过' in flow.recommend([{'model':'mine'}])['reason']
    with pytest.raises(ValueError):
        flow.recommend([{'model':'cloud','remote':True}])


def test_discovery_preserves_digest_and_classifies_no_models(monkeypatch):
    client = httpx.AsyncClient
    responses=[{'models':[{'name':'m','digest':'digest','size':42}]}, {'models':[]}]
    def fake(**kwargs):
        assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
        return client(**kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(200,json=responses.pop(0))))
    monkeypatch.setattr(httpx,'AsyncClient',fake)
    result=asyncio.run(flow.discover_service('ollama','http://127.0.0.1:11434'))
    assert result['models'][0]['revision']=='digest'
    assert asyncio.run(flow.discover_service('ollama','http://127.0.0.1:11434'))['status']=='no_models'


def test_init_auto_recommends_without_registering_every_model(home, monkeypatch):
    monkeypatch.setattr(flow,'discover_local',AsyncMock(return_value=[{'provider':'ollama','base_url':'http://127.0.0.1:11434','status':'ok','models':models()}]))
    finish=[]
    monkeypatch.setattr(onboarding,'finish_setup',lambda cfg,**kwargs: finish.append(cfg))
    result=CliRunner().invoke(app,['init','--yes'])
    assert result.exit_code==0,result.output
    assert finish[0].leader.model==flow.KNOWN_LEADER and len(finish[0].all_workers)==1
    assert finish[0].all_workers[0].revision==flow.KNOWN_DIGEST
    assert '减少内存' in result.output


def test_missing_service_does_not_save_misleading_default_config(home, monkeypatch):
    monkeypatch.setattr(flow,'discover_local',AsyncMock(return_value=[]))
    result=CliRunner().invoke(app,['init','--yes'])
    assert result.exit_code==1 and 'ollama pull' in result.output
    assert not (home/'config/config.yaml').exists()


def test_existing_init_continues_without_overwriting(home, monkeypatch):
    cli=CliRunner()
    assert cli.invoke(app,['init','--yes','--configure-only','--model','mine']).exit_code==0
    path=home/'config/config.yaml'; before=path.read_bytes()
    finish=[];monkeypatch.setattr(onboarding,'finish_setup',lambda cfg,**kwargs: finish.append(cfg))
    result=cli.invoke(app,['init','--yes'])
    assert result.exit_code==0 and finish[0].leader.model=='mine' and path.read_bytes()==before
    assert cli.invoke(app,['init','--yes','--model','different']).exit_code==2


def test_real_delivery_confirmation_requires_receipt_and_original_input(cfg, home, monkeypatch):
    monkeypatch.setattr(orch.Orchestrator,'run',complete)
    state=asyncio.run(flow.deliver_example(cfg,{}))
    assert state['status']=='ready' and flow.confirmed_delivery(state)
    path=Path(state['artifact']['path']);path.write_text('edited')
    assert flow.confirmed_delivery(state) is None
    path.write_text(flow.FACTS,encoding='utf-8')
    (Path(state['workspace'])/'facts.txt').write_text('other facts')
    assert flow.confirmed_delivery(state) is None


def test_repeated_init_checks_artifact_without_more_generation(cfg, home, monkeypatch):
    monkeypatch.setattr(orch.Orchestrator,'run',complete)
    state=asyncio.run(flow.deliver_example(cfg,{}))
    diagnosis=[]
    def report(cfg,**kw):
        diagnosis.append(kw)
        return [{'model':cfg.leader.model,'status':'ok','hint':'OK'}]
    monkeypatch.setattr(onboarding,'report',report)
    monkeypatch.setattr(flow,'refresh_revisions',AsyncMock(return_value=[]))
    generation=AsyncMock(side_effect=AssertionError('must not run another task'))
    monkeypatch.setattr(flow,'deliver_example',generation)
    onboarding.finish_setup(cfg,timeout=3,recheck=False,answer=None,environment={})
    assert diagnosis[0]['infer'] is False and flow.read_state()['status']=='ready'
    generation.assert_not_called()
    cfg.workers_local[0].revision='new'
    assert flow.setup_fingerprint(cfg)!=state['fingerprint']


def test_interrupted_example_resumes_saved_session_and_restores_scope(cfg, home, monkeypatch):
    async def pause(self,*args,**kwargs):
        self._original_task=flow.TASK
        self.state=orch.TaskState.PAUSED
        self._snapshot().save()
        raise asyncio.CancelledError()
    monkeypatch.setattr(orch.Orchestrator,'run',pause)
    monkeypatch.setenv('OURAGENTTEAMS_PROJECT','real-project')
    monkeypatch.setenv('OURAGENTTEAMS_WORKER','pinned-worker')
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(flow.deliver_example(cfg,{}))
    state=flow.read_state(); sid=state['session']
    assert state['status']=='paused'
    monkeypatch.setattr(orch.Orchestrator,'resume',complete)
    resumed=asyncio.run(flow.deliver_example(cfg,state))
    assert resumed['status']=='ready' and resumed['session']==sid
    import os
    assert os.environ['OURAGENTTEAMS_PROJECT']=='real-project' and os.environ['OURAGENTTEAMS_WORKER']=='pinned-worker'


def test_failed_demo_does_not_reset_budget_without_recheck(cfg, home, monkeypatch):
    async def stop(self,*args,**kwargs):
        self._original_task=flow.TASK
        self.state=orch.TaskState.BUDGET_EXHAUSTED
        self.goal.update(phase='budget_exhausted',reason='limit reached',calls=40)
        self._snapshot().save()
    run=AsyncMock(side_effect=stop)
    # Patch a real function so Python binds self, and count separately.
    counter=[]
    async def tracked(self,*args,**kwargs):
        counter.append(1);await stop(self)
    monkeypatch.setattr(orch.Orchestrator,'run',tracked)
    state=asyncio.run(flow.deliver_example(cfg,{}));sid=state['session']
    again=asyncio.run(flow.deliver_example(cfg,state))
    assert len(counter)==1 and again['session']==sid and again['status']=='budget_exhausted'
    monkeypatch.setattr(orch.Orchestrator,'run',complete)
    retried=asyncio.run(flow.deliver_example(cfg,again,recheck=True))
    assert retried['status']=='ready' and retried['session']!=sid


def test_failed_diagnosis_never_runs_demo_or_claims_ready(cfg, home, monkeypatch):
    monkeypatch.setattr(onboarding,'report',lambda *a,**kw:[{'model':'m','status':'model_missing','hint':'install it'}])
    monkeypatch.setattr(flow,'refresh_revisions',AsyncMock(return_value=[]))
    run=AsyncMock();monkeypatch.setattr(flow,'deliver_example',run)
    import typer
    with pytest.raises(typer.Exit) as exc:
        onboarding.finish_setup(cfg,timeout=1,recheck=False,answer=None,environment={})
    assert exc.value.exit_code==1 and flow.read_state()['status']=='diagnostic_failed'
    run.assert_not_called()


def test_changed_model_tag_updates_version_before_reusing_readiness(cfg, monkeypatch):
    old=flow.setup_fingerprint(cfg)
    monkeypatch.setattr(flow,'discover_service',AsyncMock(return_value={
        'status':'ok','models':[{'model':flow.KNOWN_LEADER,'revision':'a'*64}]}))
    assert asyncio.run(flow.refresh_revisions(cfg))==[flow.KNOWN_LEADER]
    assert old!=flow.setup_fingerprint(cfg)
    assert asyncio.run(flow.refresh_revisions(cfg))==[]
    cfg.workers_local[0].revision='human-label'
    asyncio.run(flow.refresh_revisions(cfg))
    assert cfg.workers_local[0].revision=='human-label@sha256:'+'a'*64


def test_local_model_switched_to_cloud_cannot_keep_ready_status(cfg, monkeypatch):
    flow.setup_fingerprint(cfg)
    monkeypatch.setattr(flow,'discover_service',AsyncMock(return_value={
        'status':'ok','models':[{'model':flow.KNOWN_LEADER,'revision':'a'*64,'remote':True}]}))
    with pytest.raises(ValueError,match='云端'):
        asyncio.run(flow.refresh_revisions(cfg))


def test_init_invalid_existing_config_is_preserved_and_redacted(home):
    path=home/'config/config.yaml';path.parent.mkdir()
    path.write_text('legacy: [private-test-value\n')
    original=path.read_bytes()
    result=CliRunner().invoke(app,['init','--yes'])
    assert result.exit_code==2 and 'private-test-value' not in result.output
    assert path.read_bytes()==original
