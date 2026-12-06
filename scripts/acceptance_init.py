"""Real first-run qualification from an already-installed, isolated Python environment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--python',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    root=Path(args.output).resolve();root.mkdir(parents=True,exist_ok=False)
    results=[]
    for scenario in ['automatic','interrupt-resume']:
        case=root/scenario;case.mkdir()
        env={**os.environ,'OURAGENTTEAMS_HOME':str(case/'home'),'OURAGENTTEAMS_LOCAL_ONLY':'1','PYTHONUTF8':'1'}
        env.pop('PYTHONPATH',None)
        env.pop('OLLAMA_BASE_URL',None)
        command=[args.python,'-m','src.cli.main','init','--yes']
        records=[]
        report_path=case/'home/data/onboarding/state.json'
        def load():
            return json.loads(report_path.read_text()) if report_path.exists() else {}
        def run(interrupt=False):
            start=time.monotonic(); sent=False; sid=None
            log=case/f'command-{len(records)+1}.log'
            with log.open('w',encoding='utf-8') as output:
                proc=subprocess.Popen(command,cwd=case,env=env,stdout=output,stderr=subprocess.STDOUT)
                while proc.poll() is None:
                    state=load()
                    if interrupt and not sent and state.get('session'):
                        snapshot=case/'home/data/sessions'/state['session']/'state.json'
                        if snapshot.exists():
                            data=json.loads(snapshot.read_text())
                            if (data.get('goal') or {}).get('calls',0)>=3 and data['state']!='delivered':
                                sid=state['session'];proc.send_signal(signal.SIGINT);sent=True
                    if time.monotonic()-start>720:
                        proc.kill();proc.wait();raise TimeoutError('init did not finish within its qualification deadline')
                    time.sleep(.2)
            records.append({'command':command,'exit':proc.returncode,'seconds':round(time.monotonic()-start,2),
                            'log':log.read_text(encoding='utf-8'),'interrupted':sent})
            (case/'commands.json').write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf-8')
            if interrupt:
                assert sent and proc.returncode==130 and load()['status']=='paused',records[-1]
                return sid
            assert proc.returncode==0,records[-1]
        original_sid=run(interrupt=True) if scenario=='interrupt-resume' else None
        run()
        state=load()
        assert state['status']=='ready' and state['artifact']
        if original_sid:
            assert state['session']==original_sid
        draft=Path(state['artifact']['path'])
        before=draft.read_bytes();snapshot_path=case/'home/data/sessions'/state['session']/'state.json'
        snapshot=json.loads(snapshot_path.read_text())
        assert snapshot['state']=='delivered' and snapshot['goal']['history'][-1]['passed']
        calls=snapshot['goal']['calls']
        run()  # No duplicate generation when the verified artifact and deployment are unchanged.
        after=json.loads(snapshot_path.read_text())
        assert after['goal']['calls']==calls and draft.read_bytes()==before and load()['session']==state['session']
        result={'scenario':scenario,'commands':records,'state':load(),'snapshot':snapshot,
                'draft':before.decode('utf-8'),'sha256':hashlib.sha256(before).hexdigest(),'repeat_no_new_calls':True}
        results.append(result)
        (root/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({'scenario':scenario,'status':state['status'],'calls':calls,'seconds':[c['seconds'] for c in records]}),flush=True)


if __name__=='__main__':
    main()
