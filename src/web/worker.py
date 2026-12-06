"""One isolated job; calls the existing initialization and orchestration engines."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import time

from src import config
from src.web.state import atomic, read
from src.web.contracts import validate


async def cancellable(coro, directory):
    task=asyncio.create_task(coro)
    async def watch():
        while not task.done():
            if (directory/'pause').exists():
                task.cancel()
                return
            await asyncio.sleep(.2)
    watcher=asyncio.create_task(watch())
    try:
        return await task
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


async def execute(action, data, directory, state):
    from src.cli import setup_flow as flow
    from src.leader.orchestrator import Orchestrator
    from src.models.registry import validate_config, validate_entry, resolve
    from src.models.gateway import only_local, pricing
    from src.leader.roles import catalog
    from src.memory.evidence import Evidence
    from src.evals.runner import lock

    def save(**fields):
        state.update(fields)
        atomic(directory/'state.json',state)

    async def progress(event, details):
        # The snapshot is authoritative. A short event label helps before a plan exists.
        if event=='routing_notice':
            notices=state.setdefault('notices',[])
            if details.get('notice') not in notices: notices.append(details['notice'])
        save(event=event)

    if action == 'setup':
        # Invoke the same Click command as the terminal, including discovery, validation,
        # backup semantics and version-bound first delivery. Its coroutine bridge is
        # replaced only inside this isolated child to support cooperative browser pause.
        from src.cli import onboarding
        from src.cli.main import app
        from typer.main import get_command
        def bridge(coro):
            return asyncio.run(cancellable(coro,directory))
        def invoke():
            onboarding.run_coro=bridge
            args=['init','--yes']
            existing=(config.CONFIG_DIR/'config.yaml').exists()
            if not existing or data.get('force'):
                for key in ('provider','model','base_url','key_env','price_input','price_output','revision','reasoning_effort'):
                    if data.get(key) is not None and data[key] != '':
                        args += ['--'+key.replace('_','-'), str(data[key])]
                for key in ('remote','force'):
                    if data.get(key): args.append('--'+key)
                if data.get('structured_output') is False: args.append('--no-structured-output')
            for key in ('timeout','answer'):
                if data.get(key): args += ['--'+key,str(data[key])]
            if data.get('recheck'): args.append('--recheck')
            code=get_command(app).main(args=args, standalone_mode=False)
            if isinstance(code,int) and code:
                result=flow.read_state()
                if result.get('status')=='waiting_input': return
                raise ValueError(result.get('reason') or '初始化尚未完成，请查看诊断日志并修复后重试。')
        # This function owns no running event loop in the thread that executes init.
        try:
            await asyncio.to_thread(invoke)
        finally:
            result=flow.read_state()
            save(session=result.get('session'), result={'setup':result})
        return

    if not (config.CONFIG_DIR/'config.yaml').exists():
        raise ValueError('请先完成初始化')
    cfg=config.load_config()
    validate_config(cfg)
    if action in {'task','resume','workflow_run'}:
        revision = None
        if action=='workflow_run':
            from src.web.workflow_store import get
            revision = get(data['template'], data['version'])
            data = {**data, 'task': revision['definition']['task'], 'acceptance': revision['definition'].get('acceptance'), 'max_rounds': 1}
        if action=='resume':
            orch=Orchestrator.from_snapshot(data['session'],cfg)
        else:
            orch=Orchestrator(cfg).enable_goal(data.get('acceptance'),
                max_rounds=data.get('max_rounds',3),max_calls=data.get('max_calls',80),max_seconds=data.get('max_seconds',900))
            # No inherited CLI grants or pins: the browser request supplies scope explicitly.
            orch.workspace=str(Path(data['workspace']).expanduser().resolve(strict=True)) if data.get('workspace') else None
            if orch.workspace and not Path(orch.workspace).is_dir(): raise ValueError('工作区必须是已有目录')
            orch.run_project=data.get('project') or orch.workspace or 'web:general'
            from src.leader.delivery import next_draft
            orch.draft=next_draft(orch.workspace,data['draft']) if data.get('draft') else None
            if 'budget' in data: orch.cost_tracker.budget_usd=data['budget']
            if revision:
                from src.leader.workflows import prepare
                prepare(orch, revision)
            orch._original_task=data['task']
            orch._snapshot().save()
        save(session=orch.session_id)
        orch.set_progress_callback(progress)
        await (orch.resume(answer=data.get('answer'),inputs=data.get('inputs')) if action=='resume' else orch.run(data['task'], precomputed_plan=orch.plan))
        save(result={'session':orch.session_id,'state':orch.state.value})
    elif action=='diagnose':
        from src.models.diagnostics import probe
        result=[]
        for name in dict.fromkeys([cfg.leader.model,*(w.model for w in cfg.all_workers)]):
            result.append(await probe(cfg,name,infer=data.get('infer',False),timeout=cfg.monitor.timeout_threshold_s))
        save(result={'checks':result})
    elif action in {'model_save','model_remove','team_save'}:
        from src.config import WorkerEntry
        if action=='model_save':
            remote=data.get('remote',False)
            if remote and only_local(cfg): raise ValueError('本机限制或 strict 隐私策略禁止远端，请在启动前调整策略')
            old=next((w for w in cfg.all_workers if w.model==data['model']),None)
            from dataclasses import replace
            entry=replace(old) if old else WorkerEntry(data['model'])
            for key in ('model','provider','base_url','key_env','revision','price_input','price_output','roles','strengths','structured_output','reasoning_effort'):
                if key in data: setattr(entry,key,data[key] if data[key]!='' else None)
            entry.revision=entry.revision or 'default'
            if entry.provider=='auto': raise ValueError('注册 Worker 时请选择实际协议')
            if set(entry.roles)-set(catalog()[0]): raise ValueError('请选择已注册角色')
            validate_entry(entry,cfg,local=not remote)
            if remote: pricing(entry)
            cfg.workers_local=[w for w in cfg.workers_local if w.model!=entry.model]
            cfg.workers_api=[w for w in cfg.workers_api if w.model!=entry.model]
            (cfg.workers_api if remote else cfg.workers_local).append(entry)
        elif action=='model_remove':
            if data['model']==cfg.leader.model: raise ValueError('请先选择其他 Leader，再移除此模型')
            cfg.workers_local=[w for w in cfg.workers_local if w.model!=data['model']]
            cfg.workers_api=[w for w in cfg.workers_api if w.model!=data['model']]
        else:
            cfg.leader.model=data['leader']
            cfg.leader.provider=resolve(cfg,data['leader']).provider
            cfg.cost.monthly_budget_usd=data['budget']
            cfg.privacy.mode=data['privacy']
            cfg.monitor.timeout_threshold_s=data['timeout']
        validate_config(cfg)
        config.save_config(cfg)
        save(result={'message':'配置已保存。部署或角色变化后，旧验证可能失效；请重新验证团队。'})
    else:
        raise ValueError('未知后台操作')


def main():
    directory=Path(sys.argv[1])
    state=read(directory/'state.json')
    request=read(directory/'request.json')
    from src.evals.runner import lock
    from src.memory.evidence import Evidence
    try:
        validate(request['action'], request['data'])
        with lock(Evidence(),'web-job'):
            state.update(status='running',started=time.time())
            atomic(directory/'state.json',state)
            if (directory/'pause').exists(): raise asyncio.CancelledError()
            # setup provides its own cooperative watcher inside its CLI coroutine bridge.
            coro=execute(request['action'],request['data'],directory,state)
            asyncio.run(coro if request['action']=='setup' else cancellable(coro,directory))
            state['status']='completed'
    except (asyncio.CancelledError,KeyboardInterrupt):
        state.update(status='paused',error='已暂停，检查点已保留。')
    except Exception as exc:
        # Existing configs may contain legacy inline secrets. Never serialize raw exceptions.
        import typer
        reason=exc.format_message() if isinstance(exc,typer.BadParameter) else str(exc) if isinstance(exc,ValueError) else type(exc).__name__
        for key,value in os.environ.items():
            if value and (key.endswith('_API_KEY') or key.endswith('_TOKEN')): reason=reason.replace(value,'[redacted]')
        state.update(status='failed',error=reason[:1000])
    finally:
        state['finished']=time.time()
        atomic(directory/'state.json',state)


if __name__=='__main__':
    main()
