"""Workflow templates must constrain the real engine, not just draw a graph."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from src.leader import orchestrator as orch, goal, workflows
from tests.test_web import web, finish
from tests.test_release_guards import isolated, response, snapshot
from tests.test_goal_loop import setup_runtime


def definition(worker='w'):
    return {'name': 'Release', 'task': 'Return FINAL using source facts', 'acceptance': {'checks': [{'kind': 'contains', 'value': 'FINAL'}]},
            'nodes': [dict(id='source', title='Source', description='Return source facts', operation='general', depends_on=[], worker=worker, x=40, y=30),
                      dict(id='draft', title='Draft', description='Return FINAL from upstream facts', operation='writing', depends_on=['source'], worker=worker, x=340, y=30)]}


def revision(value):
    return {'id': 'fixture', 'version': 1, 'definition': value, 'digest': 'test'}


@pytest.mark.parametrize('bad', ['cycle', 'missing', 'duplicate', 'unknown_operation'])
def test_reject_invalid_graph_before_submission(web, bad):
    value=definition('offline')
    if bad=='cycle': value['nodes'][0]['depends_on']=['draft']
    if bad=='missing': value['nodes'][1]['depends_on']=['absent']
    if bad=='duplicate': value['nodes'][1]['id']='source'
    if bad=='unknown_operation': value['nodes'][0]['operation']='run_shell'
    reply=web.post('/api/workflow_save',json={'definition':value})
    assert reply.status_code==400,reply.text
    assert not web.get('/api/state').json()['jobs']


def test_revision_save_conflict_and_running_snapshot_isolation(web):
    value=definition('offline');value['acceptance']['required_inputs']={'recipient':'Who?'}
    first=web.post('/api/workflow_save',json={'definition':value}).json()
    job=finish(web,web.post('/api/workflow_run',json={'template':first['id'],'version':1,'max_calls':3}).json())
    before=web.get('/api/sessions/'+job['session']).json()
    assert before['state']=='waiting_input' and before['goal']['calls']==0
    value['nodes'][0]['title']='Changed source'
    second=web.post('/api/workflow_save',json={'definition':value,'template':first['id'],'base_version':1}).json()
    assert second['version']==2
    assert web.post('/api/workflow_save',json={'definition':value,'template':first['id'],'base_version':1}).status_code==400
    after=web.get('/api/sessions/'+job['session']).json()
    assert after['goal']['workflow']['version']==1
    assert after['goal']['workflow']['definition']['nodes'][0]['title']=='Source'
    assert web.get('/api/workflows/'+first['id']+'/1').json()==first
    assert web.get('/api/workflows').json()[0]['versions']==[2,1]
    assert web.get('/workflow.js').status_code==200


def test_worker_role_and_file_authorization_are_not_granted_by_template(web):
    finish(web,web.post('/api/model_save',json={'model':'writer','provider':'ollama','roles':['writer']}).json())
    value=definition('writer');value['nodes'][0]['operation']='research'
    assert web.post('/api/workflow_save',json={'definition':value}).status_code==400
    value=definition('offline');value['nodes'][1]['operation']='changelog'
    row=web.post('/api/workflow_save',json={'definition':value}).json()
    job=finish(web,web.post('/api/workflow_run',json={'template':row['id'],'version':1}).json())
    assert job['status']=='failed' and '授权' in job['error']
    assert not job.get('session')


def test_node_acceptance_blocks_downstream_and_never_replans(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    worker=AsyncMock(model='w');worker.chat.return_value=response('wrong')
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    replan=AsyncMock();monkeypatch.setattr(goal,'plan_task',replan)
    value=definition();value['nodes'][0]['acceptance']={'checks':[{'kind':'contains','value':'REQUIRED'}]}
    o=orch.Orchestrator(cfg).enable_goal(value['acceptance'],preflight=False)
    workflows.prepare(o,revision(value))
    asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='blocked' and worker.chat.call_count==1
    assert not o.goal['node_verdicts']['source']['passed']
    assert o.goal['errors']['draft']['kind']=='DependencyBlocked'
    assert [s.id for s in o.plan.subtasks]==['source','draft']
    replan.assert_not_called()


def test_pinned_failure_and_deployment_change_cannot_fallback(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    worker=AsyncMock(model='w');worker.chat.side_effect=RuntimeError('provider down')
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    fallback=AsyncMock();monkeypatch.setattr(orch,'get_fallback_worker',fallback)
    value=definition();o=orch.Orchestrator(cfg).enable_goal(preflight=False)
    workflows.prepare(o,revision(value));asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='blocked' and worker.chat.call_count==1
    fallback.assert_not_called()
    o2=orch.Orchestrator(cfg).enable_goal(preflight=False);workflows.prepare(o2,revision(value))
    o2._original_task=value['task'];o2._snapshot().save()
    cfg.workers_local[0].revision='changed'
    worker.chat.reset_mock()
    restored=orch.Orchestrator.from_snapshot(o2.session_id,cfg)
    asyncio.run(restored.resume())
    assert restored.state.value=='blocked' and worker.chat.call_count==0
    assert '部署' in restored.goal['errors']['source']['reason']


def test_workflow_pin_does_not_bypass_published_write_gate(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    snapshot(isolated,'changelog',[])
    worker=AsyncMock(model='w');monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    value=definition();value['nodes']=value['nodes'][:1];value['nodes'][0]['operation']='changelog'
    o=orch.Orchestrator(cfg).enable_goal(preflight=False);o.workspace=str(tmp_path);o.draft='out.md'
    workflows.prepare(o,revision(value));asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='blocked' and not (tmp_path/'out.md').exists()
    worker.chat.assert_not_called()


def test_pause_after_node_verdict_resumes_same_graph_without_repeating_source(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    worker=AsyncMock(model='w');worker.chat.side_effect=[response('FACT'),response('FINAL')]
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    value=definition();o=orch.Orchestrator(cfg).enable_goal(value['acceptance'],preflight=False)
    workflows.prepare(o,revision(value))
    async def pause(event,data):
        if event=='subtask_start' and data['subtask_id']=='draft':raise asyncio.CancelledError()
    o.set_progress_callback(pause)
    with pytest.raises(asyncio.CancelledError):asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.goal['node_verdicts']['source']['passed']
    resumed=orch.Orchestrator.from_snapshot(o.session_id,cfg)
    asyncio.run(resumed.resume())
    assert resumed.state.value=='delivered' and worker.chat.call_count==2
    assert 'FACT' in str(worker.chat.call_args)
    before=resumed.goal['calls'];asyncio.run(resumed.resume())
    assert resumed.goal['calls']==before and worker.chat.call_count==2


def test_semantic_node_rejection_is_independent_of_generic_review(isolated, monkeypatch, tmp_path):
    cfg,leader=setup_runtime(monkeypatch,tmp_path)
    async def judge(messages,**kwargs):
        if '逐项验收当前工作流节点' in str(messages):return response({'c0':{'passed':False,'evidence':'missing required fact'}})
        return response({'quality_score':9,'passed':True})
    leader.chat.side_effect=judge
    worker=AsyncMock(model='w');worker.chat.return_value=response('FINAL')
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    value=definition();value['nodes'][0]['acceptance']={'criteria':['Must include fact']}
    o=orch.Orchestrator(cfg).enable_goal(value['acceptance'],preflight=False);workflows.prepare(o,revision(value))
    asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='blocked' and worker.chat.call_count==1
    assert not o.goal['node_verdicts']['source']['criteria']['c0']['passed']


def test_write_node_acceptance_uses_actual_file_not_worker_claim(isolated, monkeypatch, tmp_path):
    from src.memory.evidence import fingerprint
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    value=definition();value['nodes']=value['nodes'][:1];value['nodes'][0].update(operation='changelog',acceptance={'checks':[{'kind':'contains','value':'FINAL'}]})
    o=orch.Orchestrator(cfg).enable_goal(value['acceptance'],preflight=False);o.workspace=str(tmp_path);o.draft='out.md'
    workflows.prepare(o,revision(value));(tmp_path/'out.md').write_text('BAD')
    o.artifacts={'out.md':fingerprint('BAD')};o.plan.subtasks[0].result='FINAL'
    assert not asyncio.run(workflows.check_node(o,o.plan.subtasks[0]))['passed']


def test_workflow_rejects_bad_write_before_commit_and_same_worker_corrects(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    worker=AsyncMock(model='w');worker.chat.side_effect=[
        response({'tool':'write_draft','args':{'path':'out.md','content':'BAD'}}),
        response({'tool':'write_draft','args':{'path':'out.md','content':'FINAL'}}),response('written')]
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    value=definition();value['nodes']=value['nodes'][:1];value['nodes'][0].update(operation='changelog',acceptance={'checks':[{'kind':'contains','value':'FINAL'}]})
    o=orch.Orchestrator(cfg).enable_goal(value['acceptance'],preflight=False);o.workspace=str(tmp_path);o.draft='out.md'
    workflows.prepare(o,revision(value));asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='delivered' and (tmp_path/'out.md').read_text()=='FINAL'
    assert worker.chat.call_count==3
    assert '拟写入内容未满足验收条件' in str(worker.chat.call_args_list[1])
    assert not (tmp_path/'out.v2.md').exists()


def test_node_judge_generation_schema_avoids_large_bounded_string_grammar(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    value=definition();value['nodes'][0]['acceptance']={'criteria':['A fact']}
    o=orch.Orchestrator(cfg).enable_goal(preflight=False);workflows.prepare(o,revision(value))
    captured={}
    async def judge(worker, messages, *, schema, **kwargs):
        captured.update(schema)
        return response({'c0':{'passed':True,'evidence':'FACT'}})
    monkeypatch.setattr('src.models.bounded.json_chat',judge)
    o.plan.subtasks[0].result='FACT'
    assert asyncio.run(workflows.check_node(o,o.plan.subtasks[0]))['passed']
    assert 'maxLength' not in captured['properties']['c0']['properties']['evidence']


def test_node_judge_transport_failure_is_visible_on_node_and_blocks_descendants(isolated, monkeypatch, tmp_path):
    cfg,_=setup_runtime(monkeypatch,tmp_path)
    worker=AsyncMock(model='w');worker.chat.return_value=response('FACT')
    monkeypatch.setattr(orch,'adapter',lambda *a,**kw:worker)
    monkeypatch.setattr(workflows,'check_node',AsyncMock(side_effect=RuntimeError('judge connection failed')))
    value=definition();o=orch.Orchestrator(cfg).enable_goal(preflight=False);workflows.prepare(o,revision(value))
    asyncio.run(o.run(value['task'],precomputed_plan=o.plan))
    assert o.state.value=='blocked' and worker.chat.call_count==1
    assert o.plan.subtasks[0].status=='failed'
    assert o.goal['errors']['source']['reason']=='judge connection failed'
    assert o.goal['errors']['draft']['kind']=='DependencyBlocked'
