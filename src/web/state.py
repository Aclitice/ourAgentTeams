"""Persistent job records and safe browser views of existing engine snapshots."""
import json
import os
from pathlib import Path
import re
import tempfile
from dataclasses import asdict

from src import config

TERMINAL = {'completed', 'failed', 'paused', 'interrupted'}


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as f:
        json.dump(value, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return default


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value):
        raise ValueError('无效记录编号')
    return value


def snapshot(session):
    from src.leader.orchestrator import SessionSnapshot
    snap = SessionSnapshot.load(identifier(session))
    if not snap:
        raise ValueError('会话不存在')
    return snap


def session_view(session):
    from src.leader.delivery import verify_artifact
    snap = snapshot(session)
    goal = snap.goal or {}
    result = {k:getattr(snap, k) for k in ('session_id','original_task','state','workspace','draft','leader_model',
        'subtasks','output','cost_used_usd','reviews','stats','project')}
    result['goal'] = {k:goal.get(k) for k in ('round','calls','max_calls','max_rounds','remaining_seconds','question','reason','history','contract','inputs','answers','workflow','node_verdicts','errors')}
    result['notices'] = []
    for path in (config.DATA_DIR/'web'/'jobs').glob('*/state.json'):
        job=read(path,{})
        if job.get('session')==session:
            for notice in job.get('notices',[]):
                if notice not in result['notices']: result['notices'].append(notice)
    result['artifact'] = None
    if snap.draft and snap.artifacts:
        try:
            artifact = verify_artifact(snap.workspace, snap.draft, snap.artifacts)
            path = Path(artifact['path'])
            if artifact['bytes'] > 2_000_000:
                artifact['content'] = '文件较大，请在本机打开显示的路径。'
            else:
                artifact['content'] = path.read_text(encoding='utf-8')
            artifact['verified'] = True
            result['artifact'] = artifact
        except (OSError, ValueError):
            result['artifact'] = {'verified':False, 'error':'文件不存在或内容与交付凭据不符，请检查原文件。'}
    return result


def sessions():
    rows = []
    directory = config.DATA_DIR / 'sessions'
    for path in sorted(directory.glob('*/state.json'), key=lambda p:p.stat().st_mtime, reverse=True)[:100]:
        data = read(path, {})
        if data:
            rows.append({k:data.get(k) for k in ('session_id','original_task','state','leader_model','cost_used_usd')})
    return rows


def configuration():
    from src.models.registry import validate_config, endpoint
    from src.models.gateway import only_local
    from src.leader.roles import catalog
    if not (config.CONFIG_DIR / 'config.yaml').exists():
        return {'configured':False, 'local_only':os.environ.get('OURAGENTTEAMS_LOCAL_ONLY','').lower() in {'1','true','yes'}}
    try:
        cfg = config.load_config()
        validate_config(cfg)
        roles, operations = catalog()
        workers=[]
        for w in cfg.all_workers:
            row={k:getattr(w,k) for k in ('model','provider','base_url','key_env','roles','strengths','revision',
                'price_input','price_output','structured_output','reasoning_effort')}
            row.update(remote=w in cfg.workers_api, credential_present=bool(w.api_key), version=w.version_id)
            workers.append(row)
        return {'configured':True,'leader':cfg.leader.model,'workers':workers,'roles':roles,'operations':operations,
                'budget':cfg.cost.monthly_budget_usd,'privacy':cfg.privacy.mode,'timeout':cfg.monitor.timeout_threshold_s,
                'local_only':only_local(cfg)}
    except Exception:
        return {'configured':True, 'error':'配置无法读取，请运行 doctor 检查配置和角色文件。'}
