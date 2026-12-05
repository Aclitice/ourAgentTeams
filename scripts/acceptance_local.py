"""Opt-in local-only acceptance. Creates isolated state and real, inspectable artifacts.

Run from the repository: python scripts/acceptance_local.py --output /tmp/oat-acceptance
Requires installed qwen3.5:4b and gemma4:e2b. Never publishes capability evidence.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
root = args.output.resolve()
root.mkdir(parents=True, exist_ok=False)
os.environ.update(OURAGENTTEAMS_HOME=str(root / 'state'), OURAGENTTEAMS_LOCAL_ONLY='1',
                  OURAGENTTEAMS_DISABLE_RAG='1', OURAGENTTEAMS_WORKSPACE=str(root),
                  OURAGENTTEAMS_PROJECT='acceptance')
os.environ.pop('OURAGENTTEAMS_WORKER', None)
os.environ.pop('OURAGENTTEAMS_DRAFT', None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import load_config
from src.cli.interactive import _handle_single
from src.cli.main import _progress_callback
from src.cli.coro import run_coro
from src.leader.orchestrator import Orchestrator
from src.models.local_model import OllamaWorker

cfg = load_config()
leader = OllamaWorker(cfg.leader.model, base_url=cfg.leader.ollama_base_url)
report = {'checks': [], 'state_home': os.environ['OURAGENTTEAMS_HOME']}


def save(name, result, began):
    report['checks'].append({'name': name, 'seconds': round(time.monotonic() - began, 1), 'result': result})
    (root / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print('ACCEPTANCE', name, json.dumps(result, ensure_ascii=False), flush=True)


t = time.monotonic()
out = _handle_single('你好，请用一句话介绍你能帮我做什么。', [], cfg, leader, run_coro, review_plan=False)
save('greeting', out, t)
assert out['action'] == 'chat' and out['output']

t = time.monotonic(); transcript = []
out = _handle_single('帮我写一封邮件。', transcript, cfg, leader, run_coro, review_plan=False)
save('clarify', out, t)
assert out['action'] == 'clarify' and out['valid']
t = time.monotonic()
out = _handle_single('收件人是项目团队，目的是通知周五下午三点开进度会。请写两句话的中文邮件正文。', transcript, cfg, leader, run_coro, review_plan=False)
save('clarification_followup', out, t)
assert out['action'] in {'chat', 'delegate'} and any(s in out.get('output', '') for s in ('三点', '3', '三时', '15'))

(root / 'facts.txt').write_text('abc123 修复预算重复预留。def456 新增项目偏好隔离。只允许引用这两条事实。')
os.environ['OURAGENTTEAMS_DRAFT'] = 'changes.md'
t = time.monotonic()
out = _handle_single('读取 facts.txt，写出两条中文发布说明，每条引用对应提交号，实际保存为 changes.md。只做这一个文件任务。', [], cfg, leader, run_coro, review_plan=False)
save('single_artifact', out, t)
assert out.get('artifact') and all(s in (root / 'changes.md').read_text() for s in ('abc123', 'def456'))
assert out['output'].startswith((root / 'changes.md').read_text())

os.environ['OURAGENTTEAMS_DRAFT'] = 'release.md'
setup = Orchestrator(cfg)
interrupted = False


async def progress(kind, data):
    global interrupted
    await _progress_callback(kind, data)
    if kind == 'stage' and not interrupted:
        interrupted = True
        raise asyncio.CancelledError()


setup.set_progress_callback(progress)
task = '必须分成两个有依赖的子任务：第一步读取 facts.txt，提取两个提交号及其准确事实；第二步依赖第一步的结果，将两条简洁中文发布说明实际写入 release.md。不要引入材料之外的信息。'
t = time.monotonic()
try:
    asyncio.run(setup.run(task))
except asyncio.CancelledError:
    print('INTERRUPTED', setup.session_id, setup.state.value, flush=True)
assert interrupted and setup.state.value == 'paused'
resumed = Orchestrator.from_snapshot(setup.session_id, cfg)
resumed.set_progress_callback(_progress_callback)
result = asyncio.run(resumed.resume())
content = (root / 'release.md').read_text()
assert resumed.state.value == 'delivered' and all(s in content for s in ('abc123', 'def456'))
assert result.final_output.startswith(content)
assert len(resumed.plan.subtasks) >= 2 and any(s.depends_on for s in resumed.plan.subtasks)
with resumed.evidence.db() as db:
    attempts = [json.loads(r[0]) for r in db.execute("SELECT body FROM events WHERE trace=? AND kind='attempt'", (setup.session_id,))]
first = resumed.plan.subtasks[0].id
assert sum(a['subtask'] == first and a['status'] == 'completed' for a in attempts) == 1
save('team_interrupt_resume', {'session': setup.session_id, 'state': resumed.state.value,
      'plan': [s.to_dict() for s in resumed.plan.subtasks], 'attempts': attempts,
      'output': result.final_output, 'artifact': content}, t)

t = time.monotonic()
out = _handle_single('读取已有 release.md，将两条更新内容合并为一句中文，必须保留两条事实的完整含义及两个提交号，不能只列出提交号；写入本次授权的新版本文件。', [], cfg, leader, run_coro, review_plan=False)
save('draft_revision', out, t)
assert (root / 'release.md').read_text() == content
assert out.get('artifact') and all(s in (root / 'release.v2.md').read_text() for s in ('abc123', 'def456', '预算', '偏好'))
assert out['output'].startswith((root / 'release.v2.md').read_text())
report['passed'] = True
(root / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
print('ALL ACCEPTANCE CHECKS PASSED', root, flush=True)
