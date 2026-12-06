"""Real versioned workflow qualification using an installed interpreter, outside checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import httpx


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--python',required=True)
    parser.add_argument('--output',required=True)
    parser.add_argument('--writer',default='qwen3.5:4b')
    args=parser.parse_args()
    root=Path(args.output).resolve();root.mkdir(parents=True,exist_ok=False)
    env={**os.environ,'OURAGENTTEAMS_HOME':str(root/'home'),'OURAGENTTEAMS_LOCAL_ONLY':'1','OURAGENTTEAMS_DISABLE_RAG':'1','PYTHONUTF8':'1'}
    env.pop('PYTHONPATH',None)
    results=[]
    process=None
    client=None
    def start():
        nonlocal process,client
        log=root/f'server-{len(results)}.log'
        with log.open('w') as output:
            process=subprocess.Popen([args.python,'-m','src.cli.main','web','--port','0','--no-open'],
                cwd=root,env=env,stdout=output,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            match=re.search(r'(http://127\.0\.0\.1:\d+)/#token=([\w-]+)',log.read_text())
            if match:break
            if process.poll() is not None:raise RuntimeError('Workbench failed to start')
            time.sleep(.1)
        else:raise TimeoutError('No local workbench URL')
        client=httpx.Client(base_url=match[1],headers={'Authorization':'Bearer '+match[2]},trust_env=False,timeout=15)
    def stop():
        if client:client.close()
        if process and process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:process.wait(timeout=20)
            except subprocess.TimeoutExpired:process.kill();process.wait();raise
    def post(action,data):
        response=client.post('/api/'+action,json=data);response.raise_for_status();return response.json()
    def state():
        response=client.get('/api/state');response.raise_for_status();return response.json()
    def session(sid):
        response=client.get('/api/sessions/'+sid);response.raise_for_status();return response.json()
    def finish(job):
        deadline=time.monotonic()+720
        while time.monotonic()<deadline:
            result=next(r for r in state()['jobs'] if r['id']==job['id'])
            if result['status'] in {'completed','failed','paused','interrupted'}:
                results.append(result)
                (root/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
                print(json.dumps({k:result.get(k) for k in ['action','status','session','error']},ensure_ascii=False),flush=True)
                return result
            time.sleep(.5)
        raise TimeoutError('Workbench job exceeded acceptance deadline')
    try:
        start()
        setup=finish(post('setup',{'provider':'ollama','base_url':'http://127.0.0.1:11434','model':'qwen3.5:4b'}))
        assert setup['status']=='completed' and state()['setup']['status']=='ready'
        sample=post('sample',{})
        if args.writer!='qwen3.5:4b':
            assert finish(post('model_save',{'model':args.writer,'provider':'ollama','base_url':'http://127.0.0.1:11434','roles':['writer']}))['status']=='completed'
        definition=json.loads((Path(__file__).resolve().parents[1]/'examples/workflows/release-notes.json').read_text())
        definition['acceptance']['required_inputs']={'audience':'这份发布说明面向谁？'}
        for node in definition['nodes']:node['worker']=args.writer if node['operation']=='writing' else 'qwen3.5:4b'
        template=post('workflow_save',{'definition':definition})
        waiting=finish(post('workflow_run',{'template':template['id'],'version':1,'workspace':sample['workspace'],
            'draft':sample['draft'],'max_calls':60,'max_seconds':900,'project':'workflow-acceptance'}));sid=waiting['session']
        definition['name']='Edited after launch'
        changed=post('workflow_save',{'definition':definition,'template':template['id'],'base_version':1})
        assert changed['version']==2 and session(sid)['goal']['workflow']['version']==1
        assert session(sid)['state']=='waiting_input' and session(sid)['goal']['calls']==0
        job=post('resume',{'session':sid,'inputs':{'audience':'项目使用者；简洁中文说明。'}})
        deadline=time.monotonic()+180
        while time.monotonic()<deadline:
            current=session(sid)
            if current['goal'].get('node_verdicts',{}).get('read',{}).get('passed') and current['state']!='delivered':break
            assert current['state'] not in {'blocked','budget_exhausted'},current
            time.sleep(.2)
        else:raise AssertionError('Did not reach a live model call to interrupt')
        post('pause',{'job':job['id']})
        paused=finish(job);before=session(sid)
        assert paused['status']=='paused' and before['state']=='paused'
        stop();start()  # New token and server process, same durable session and budget.
        assert session(sid)['goal']['calls']==before['goal']['calls']
        delivered=finish(post('resume',{'session':sid}))
        result=session(sid)
        assert delivered['status']=='completed' and result['state']=='delivered',result
        assert result['artifact']['verified'] and result['goal']['history'][-1]['passed']
        assert result['goal']['workflow']['version']==1
        assert [n['id'] for n in result['subtasks']]==[n['id'] for n in template['definition']['nodes']]
        assert all(v['passed'] for v in result['goal']['node_verdicts'].values())
        assert len(result['goal']['node_verdicts'])==3
        assert next(n for n in result['subtasks'] if n['id']=='write')['assigned_model']==args.writer
        assert result['stats']['read']['attempt']==before['stats']['read']['attempt']
        count=result['goal']['calls'];content=result['artifact']['content']
        finish(post('resume',{'session':sid}))
        repeated=session(sid)
        assert repeated['goal']['calls']==count and repeated['artifact']['content']==content
        report={'python':args.python,'leader':'qwen3.5:4b','writer':args.writer,'local_only':True,'jobs':results,
                'paused':before,'delivered':result,'repeat_no_new_calls':True,
                'artifact_sha256':hashlib.sha256(content.encode()).hexdigest()}
        (root/'acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
        print('Real workflow version isolation, selected Workers, node acceptance, pause/restart, delivery and idempotent resume passed.',flush=True)
    finally:stop()


if __name__=='__main__':main()
