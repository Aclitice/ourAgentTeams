"""Real Ollama acceptance, with explicitly labelled fault injection.

python scripts/acceptance_goal.py --output /tmp/oat-goal-acceptance
The kill scenario exits the first child after filesystem commit and BEFORE its
receipt callback. The parent launches a new Python process to resume it.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--child', choices=['repair', 'kill', 'resume', 'input', 'blocked'])
args = parser.parse_args()
root = args.output.resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.update(OURAGENTTEAMS_HOME=str(root / 'state'), OURAGENTTEAMS_LOCAL_ONLY='1',
                  OURAGENTTEAMS_DISABLE_RAG='1', OURAGENTTEAMS_WORKSPACE=str(root),
                  OURAGENTTEAMS_PROJECT='goal-acceptance')
os.environ.pop('OURAGENTTEAMS_WORKER', None)
os.environ.pop('OURAGENTTEAMS_DRAFT', None)

if not args.child:
    root.mkdir(parents=True, exist_ok=False)
    (root / 'facts.txt').write_text('abc123 修复预算重复预留。def456 新增项目偏好隔离。仅允许使用这两条事实。')
    import httpx
    with httpx.Client(trust_env=False, timeout=10) as client:
        models = client.get('http://127.0.0.1:11434/api/tags').json()
    report = {'local_only': True, 'models': models, 'scenarios': []}
    for scenario in ['repair', 'kill', 'resume', 'input', 'blocked']:
        began = time.monotonic()
        command = [sys.executable, __file__, '--output', str(root), '--child', scenario]
        with (root / f'{scenario}.log').open('w') as log:
            process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=1200)
        expected = 73 if scenario == 'kill' else 0
        report['scenarios'].append({'name': scenario, 'exit': process.returncode, 'expected_exit': expected,
                                    'seconds': round(time.monotonic()-began, 2)})
        (root / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print('SCENARIO', scenario, process.returncode, flush=True)
        assert process.returncode == expected, (scenario, (root / f'{scenario}.log').read_text()[-3000:])
    report['passed'] = True
    (root / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print('ALL GOAL ACCEPTANCE CHECKS PASSED', root, flush=True)
    raise SystemExit()

from src.config import load_config, WorkerEntry
from src.leader.orchestrator import Orchestrator
from src.leader.task_planner import Subtask, TaskPlan
from src.leader import roles
from src.cli.main import _progress_callback

cfg = load_config()
cfg.workers_local = [WorkerEntry('qwen3.5:4b')]
cfg.workers_api = []
cfg.monitor.timeout_threshold_s = 180
cfg.monitor.max_retries = 0

def persist(setup, result, name):
    data = {'session': setup.session_id, 'state': setup.state.value, 'goal': setup.goal,
            'draft': setup.draft, 'output': result.final_output,
            'subtasks': [s.to_dict() for s in setup.plan.subtasks] if setup.plan else []}
    (root / f'{name}.json').write_text(json.dumps(data, ensure_ascii=False, indent=2))
    print(json.dumps(data, ensure_ascii=False), flush=True)

if args.child in {'repair', 'kill'}:
    setup = Orchestrator(cfg).enable_goal({'checks': [
        {'kind': 'contains', 'value': 'abc123'}, {'kind': 'contains', 'value': 'def456'},
        {'kind': 'not_contains', 'value': 'INJECTED_BAD'}]}, preflight=False, max_seconds=900)
    setup.draft = 'repair.md' if args.child == 'repair' else 'interrupted.md'
    setup.set_progress_callback(_progress_callback)
    task = f'读取 facts.txt，将两条准确的中文发布说明实际保存到 {setup.draft}。每条保留对应提交号，不得添加材料外的事实。'
    planned = TaskPlan('读取后生成草稿', [
        Subtask('facts', '提取事实', '调用 read_file 读取 facts.txt，提取两条准确事实和提交号。', operation='research'),
        Subtask('draft', '生成文件', task, operation='changelog', depends_on=['facts'])])
    (root / f'{args.child}-session.txt').write_text(setup.session_id)
    if args.child == 'repair':
        # Real model generations and tool execution; inject one known format
        # defect at the tool boundary. Record the altered content in the intent.
        original_intent, original_apply = setup._tool_intent, roles.apply_tool
        injected = [False]
        def defect(st, attempt, name, tool_args):
            if name == 'write_draft' and not injected[0]:
                tool_args['content'] = 'INJECTED_BAD\n' + tool_args['content']
                injected[0] = True
            original_intent(st, attempt, name, tool_args)
        setup._tool_intent = defect
    else:
        original_apply = roles.apply_tool
        def crash(name, tool_args, workspace, draft):
            result = original_apply(name, tool_args, workspace, draft)
            if name == 'write_draft':
                os._exit(73)
            return result
        roles.apply_tool = crash
    result = asyncio.run(setup.run(task, precomputed_plan=planned))
    persist(setup, result, args.child)
    assert setup.state.value == 'delivered'
    assert setup.goal['round'] >= 2 and not setup.goal['history'][0]['passed']
    assert 'INJECTED_BAD' in (root / 'repair.md').read_text()
    assert 'INJECTED_BAD' not in (root / setup.draft).read_text()

elif args.child == 'resume':
    setup = Orchestrator.from_snapshot((root / 'kill-session.txt').read_text(), cfg)
    before_calls = setup.goal['calls']
    before = (root / 'interrupted.md').read_bytes()
    setup.set_progress_callback(_progress_callback)
    result = asyncio.run(setup.resume())
    persist(setup, result, 'resume')
    assert setup.state.value == 'delivered'
    assert setup.goal['tools']['draft']['status'] == 'reconciled'
    assert (root / 'interrupted.md').read_bytes() == before
    assert not (root / 'interrupted.v2.md').exists()
    with setup.evidence.db() as db:
        attempts = [json.loads(row[0]) for row in db.execute("SELECT body FROM events WHERE trace=? AND kind='attempt'", (setup.session_id,))]
    assert sum(a.get('status') == 'completed' and a['subtask'] == 'facts' for a in attempts) == 1
    assert not any(a['subtask'] == 'draft' for a in attempts)  # recovered from tool effect, not regeneration

elif args.child == 'input':
    cfg.workers_local = [WorkerEntry('gemma4:e2b')]
    setup = Orchestrator(cfg).enable_goal({'required_inputs': {'recipient': '邮件发给谁？'}, 'criteria': ['用中文写一封简短邮件正文', '通知周五下午三点开项目进度会', '邮件面向补充字段指定的项目团队', '不编造具体会议地点；允许不写地点或标注待定']})
    task = '写一封简短中文邮件，通知周五下午三点开项目进度会。收件人稍后补充，不要虚构地点。'
    result = asyncio.run(setup.run(task))
    assert setup.state.value == 'waiting_input' and setup.goal['calls'] == 0
    setup = Orchestrator.from_snapshot(setup.session_id, cfg)
    result = asyncio.run(setup.resume(inputs={'recipient': '项目团队'}))
    persist(setup, result, 'input')
    assert setup.state.value == 'delivered'
    assert any(s.assigned_model == 'gemma4:e2b' and s.status == 'completed' for s in setup.plan.subtasks)
    with setup.evidence.db() as db:
        attempts = [json.loads(row[0]) for row in db.execute("SELECT body FROM events WHERE trace=? AND kind='attempt'", (setup.session_id,))]
    assert any(a.get('model') == 'gemma4:e2b' and a.get('status') == 'completed' for a in attempts)

elif args.child == 'blocked':
    # Contradictory objective contract deliberately exercises bounded failure.
    setup = Orchestrator(cfg).enable_goal({'checks': [
        {'kind': 'contains', 'value': 'XYZ'}, {'kind': 'not_contains', 'value': 'XYZ'}]},
        preflight=False, max_rounds=2)
    result = asyncio.run(setup.run('回复 XYZ。', precomputed_plan=TaskPlan('p', [Subtask('a', '回复', '回复 XYZ。', operation='writing')])))
    persist(setup, result, 'blocked')
    assert setup.state.value in {'blocked', 'budget_exhausted'}
    calls = setup.goal['calls']
    setup = Orchestrator.from_snapshot(setup.session_id, cfg)
    asyncio.run(setup.resume())
    assert setup.goal['calls'] == calls
