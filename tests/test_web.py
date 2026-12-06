"""Exercise the real HTTP/process boundary without contacting model servers."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx
import pytest

ROOT=Path(__file__).resolve().parents[1]


@pytest.fixture
def web(tmp_path):
    env={**os.environ,'OURAGENTTEAMS_HOME':str(tmp_path/'home'),'OURAGENTTEAMS_LOCAL_ONLY':'1','OURAGENTTEAMS_DISABLE_RAG':'1','PYTHONUTF8':'1'}
    # Configure through the existing CLI, with no server or generation needed.
    subprocess.run([sys.executable,'-m','src.cli.main','init','--configure-only','--yes','--model','offline',
        '--base-url','http://127.0.0.1:9'],cwd=ROOT,env=env,check=True,capture_output=True)
    log=tmp_path/'server.log'
    with log.open('w') as stream:
        process=subprocess.Popen([sys.executable,'-m','src.cli.main','web','--port','0','--no-open'],cwd=ROOT,env=env,stdout=stream,stderr=subprocess.STDOUT)
    try:
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            match=re.search(r'(http://127\.0\.0\.1:\d+)/#token=([\w-]+)',log.read_text())
            if match: break
            assert process.poll() is None,log.read_text()
            time.sleep(.1)
        else: raise AssertionError(log.read_text())
        with httpx.Client(base_url=match[1],headers={'Authorization':'Bearer '+match[2]},trust_env=False,timeout=10) as client:
            client.home=tmp_path/'home'
            yield client
    finally:
        process.terminate()
        process.wait(timeout=10)


def finish(client,job):
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        row=next(j for j in client.get('/api/state').json()['jobs'] if j['id']==job['id'])
        if row['status'] in {'completed','failed','paused','interrupted'}: return row
        time.sleep(.1)
    raise AssertionError('job did not terminate')


def test_http_boundary_and_packaged_page(web):
    assert web.get('/').status_code==200
    assert 'frame-ancestors' in web.get('/').headers['content-security-policy']
    assert web.get('/app.js').status_code==200
    assert web.get('/api/state',headers={'Authorization':''}).status_code==401
    assert web.get('/api/state',headers={'Host':'attacker.test'}).status_code==403
    assert web.post('/api/sample',json={},headers={'Origin':'https://attacker.test'}).status_code==403
    assert web.get('/api/sessions/..%2f..%2fconfig').status_code==400
    assert web.post('/api/task',json={'task':'hello','shell':'rm'}).status_code==400
    assert web.post('/api/discover',json={'provider':'ollama','base_url':'https://example.com','remote':True}).status_code==400
    assert web.get('/anything.txt').status_code==404


def test_goal_clarification_uses_engine_snapshot_and_budget_survives_resume(web):
    sample=web.post('/api/sample',json={}).json()
    payload={**sample,'acceptance':{'required_inputs':{'audience':'面向谁？'}},'max_calls':1,'project':'published-project'}
    response=web.post('/api/task',json=payload)
    assert response.status_code==202,response.text
    job=finish(web,response.json())
    assert job['status']=='completed'
    view=web.get('/api/sessions/'+job['session']).json()
    assert view['state']=='waiting_input' and view['goal']['calls']==0
    assert view['project']=='published-project'
    assert view['goal']['contract']['required_inputs']=={'audience':'面向谁？'}
    assert 'placeholder_map' not in view
    # No answer: still waiting, no new model call or budget reset.
    resume=finish(web,web.post('/api/resume',json={'session':job['session']}).json())
    assert resume['session']==job['session']
    after=web.get('/api/sessions/'+job['session']).json()
    assert after['state']=='waiting_input' and after['goal']['max_calls']==1 and after['goal']['calls']==0
    assert web.post('/api/task',json={'task':'escape','workspace':sample['workspace'],'draft':'../outside.md'}).status_code==202
    escape=finish(web,web.get('/api/state').json()['jobs'][0])
    assert escape['status']=='failed' and not (Path(sample['workspace']).parent/'outside.md').exists()


def test_model_changes_preserve_leader_and_revision_identity(web):
    result=finish(web,web.post('/api/model_save',json={'model':'second','provider':'ollama','base_url':'http://127.0.0.1:9','roles':['writer'],'revision':'v1'}).json())
    assert result['status']=='completed'
    before=next(w for w in web.get('/api/state').json()['config']['workers'] if w['model']=='second')
    assert finish(web,web.post('/api/model_save',json={'model':'second','provider':'ollama','revision':'v2','roles':['writer']}).json())['status']=='completed'
    after=next(w for w in web.get('/api/state').json()['config']['workers'] if w['model']=='second')
    assert before['version']!=after['version']
    assert finish(web,web.post('/api/model_remove',json={'model':'offline'}).json())['status']=='failed'
    cfg=web.get('/api/state').json()['config']
    assert cfg['leader']=='offline'
    assert all('api_key' not in w for w in cfg['workers'])


def test_busy_requests_and_pause_marker_are_persistent(web):
    directory=web.home/'data/web/jobs/busy';directory.mkdir(parents=True)
    path=directory/'state.json'
    path.write_text(json.dumps({'id':'busy','action':'task','status':'running','created':time.time()}))
    try:
        assert web.post('/api/sample',json={}).status_code==409
        assert web.post('/api/team_save',json={'leader':'offline','budget':1,'privacy':'balanced','timeout':20}).status_code==409
        assert web.post('/api/pause',json={'job':'busy'}).status_code==200
        assert (directory/'pause').exists()
    finally:
        path.write_text(json.dumps({'id':'busy','action':'task','status':'interrupted','created':time.time()}))


def test_failed_setup_never_reports_ready(web):
    job=finish(web,web.post('/api/setup',json={'timeout':1}).json())
    assert job['status']=='failed'
    setup=web.get('/api/state').json()['setup']
    assert setup.get('status')!='ready'


def test_session_artifact_checks_bytes_not_model_claim(web):
    workspace=web.home/'artifact';workspace.mkdir()
    (workspace/'release.md').write_text('verified')
    from src.memory.evidence import fingerprint
    row={'session_id':'fixture','original_task':'task','sanitized_task':'task','subtasks':[],
         'cost_used_usd':0,'leader_model':'offline','state':'delivered','workspace':str(workspace),
         'draft':'release.md','artifacts':{'release.md':fingerprint('verified')},'placeholder_map':{'PRIVATE':'secret'}}
    path=web.home/'data/sessions/fixture/state.json';path.parent.mkdir(parents=True);path.write_text(json.dumps(row))
    view=web.get('/api/sessions/fixture').json()
    assert view['artifact']['verified'] and view['artifact']['content']=='verified'
    assert 'placeholder_map' not in view
    (workspace/'release.md').write_text('changed')
    assert not web.get('/api/sessions/fixture').json()['artifact']['verified']


def test_credentials_stay_in_memory_and_stale_setup_is_not_ready(web):
    secret='example-only-browser-credential'
    job=finish(web,web.post('/api/model_save',json={'model':'second','provider':'ollama','base_url':'http://127.0.0.1:9',
        'key_env':'OAT_TEST_API_KEY','credential':secret}).json())
    assert job['status']=='completed'
    state=web.get('/api/state').json()
    assert secret not in json.dumps(state)
    entry=next(w for w in state['config']['workers'] if w['model']=='second')
    assert entry['credential_present']
    for path in web.home.rglob('*'):
        if path.is_file(): assert secret.encode() not in path.read_bytes()
    setup=web.home/'data/onboarding/state.json';setup.parent.mkdir(parents=True,exist_ok=True)
    setup.write_text(json.dumps({'status':'ready','fingerprint':'old','session':'old'}))
    assert web.get('/api/state').json()['setup']['status']=='needs_verification'


def test_pause_cancels_inflight_provider_and_resume_keeps_call_budget(web):
    import threading
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    entered=threading.Event()
    release=threading.Event()
    class SlowProvider(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            entered.set()
            release.wait(15)
            self.send_response(200)
            self.end_headers()
        def log_message(self,*args): pass
    provider=ThreadingHTTPServer(('127.0.0.1',0),SlowProvider)
    thread=threading.Thread(target=provider.serve_forever,daemon=True);thread.start()
    try:
        saved=finish(web,web.post('/api/model_save',json={'model':'offline','provider':'ollama',
            'base_url':f'http://127.0.0.1:{provider.server_port}'}).json())
        assert saved['status']=='completed'
        job=web.post('/api/task',json={'task':'Write a short greeting','max_calls':3}).json()
        assert entered.wait(10)
        assert web.post('/api/pause',json={'job':job['id']}).status_code==200
        paused=finish(web,job)
        assert paused['status']=='paused'
        before=web.get('/api/sessions/'+paused['session']).json()
        assert before['state']=='paused' and before['goal']['calls']==1
        entered.clear()
        resumed=web.post('/api/resume',json={'session':paused['session']}).json()
        assert entered.wait(10)
        web.post('/api/pause',json={'job':resumed['id']})
        assert finish(web,resumed)['status']=='paused'
        after=web.get('/api/sessions/'+paused['session']).json()
        assert after['goal']['calls']==2 and after['goal']['max_calls']==3
    finally:
        release.set();provider.shutdown();provider.server_close();thread.join(timeout=5)


def test_loopback_startup_does_not_wait_for_reverse_dns(monkeypatch):
    import socket
    from src.web.server import Workbench
    def forbidden(*args, **kwargs):
        raise AssertionError("Loopback Web startup must not query reverse DNS")
    monkeypatch.setattr(socket, 'getfqdn', forbidden)
    server = Workbench(0)
    try:
        assert server.server_name == '127.0.0.1'
        assert server.server_port > 0
    finally:
        server.server_close()
