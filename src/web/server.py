"""Loopback-only HTTP adapter. No shell execution, public bind, or arbitrary file serving."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import urlsplit
import uuid

from src import config
from src.web.contracts import validate
from src.web.state import atomic, read, identifier, configuration, sessions, session_view, TERMINAL


class Busy(ValueError):
    pass


class Jobs:
    def __init__(self):
        self.root=config.DATA_DIR/'web'/'jobs'
        self.root.mkdir(parents=True,exist_ok=True)
        self.mutex=threading.RLock()
        self.processes={}
        self.credentials={}

    def records(self):
        rows=[]
        for path in sorted(self.root.glob('*/state.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]:
            value=read(path)
            if value: rows.append(value)
        return rows

    def recover(self):
        # If an orphan child still owns the lock, preserve it and let the UI follow it.
        from src.evals.runner import lock
        from src.memory.evidence import Evidence
        try:
            with lock(Evidence(),'web-job'):
                for row in self.records():
                    if row['status'] not in TERMINAL:
                        row.update(status='interrupted',error='上次进程已结束；请从保存的会话继续。')
                        atomic(self.root/row['id']/'state.json',row)
        except ValueError:
            pass

    def reap(self):
        for key,process in list(self.processes.items()):
            if process.poll() is not None:
                row=read(self.root/key/'state.json',{})
                if row.get('status') not in TERMINAL:
                    row.update(status='interrupted',error='后台进程已结束；检查点保留，可恢复会话。')
                    atomic(self.root/key/'state.json',row)
                del self.processes[key]

    def idle(self):
        self.reap()
        if any(row['status'] not in TERMINAL for row in self.records()):
            raise Busy('当前有操作正在执行，请先完成或暂停，再修改队伍或提交新任务。')

    def submit(self,action,data):
        with self.mutex:
            self.idle()
            data=dict(data)
            secret=data.pop('credential', '')
            if secret:
                key=data.get('key_env','')
                if not re.fullmatch(r'[A-Z][A-Z0-9_]*(?:API_KEY|TOKEN)',key):
                    raise ValueError('页面输入凭据时，环境变量名须以 API_KEY 或 TOKEN 结尾，例如 OAT_MODEL_API_KEY')
                self.credentials[key]=secret
            job_id=uuid.uuid4().hex
            directory=self.root/job_id
            directory.mkdir(mode=0o700)
            row={'id':job_id,'action':action,'status':'queued','created':time.time(),'session':data.get('session')}
            atomic(directory/'request.json',{'action':action,'data':data})
            atomic(directory/'state.json',row)
            env={**os.environ,**self.credentials,'OURAGENTTEAMS_HOME':str(config.HOME_DIR.resolve()),'PYTHONUTF8':'1','PYTHONUNBUFFERED':'1','NO_COLOR':'1'}
            for name in ('OURAGENTTEAMS_WORKSPACE','OURAGENTTEAMS_DRAFT','OURAGENTTEAMS_PROJECT','OURAGENTTEAMS_WORKER','OURAGENTTEAMS_SHADOW'):
                env.pop(name,None)
            # Use the installed interpreter/package. Keep source-checkout launches working
            # without inheriting an unrelated PYTHONPATH or the user's task directory.
            cwd=Path(__file__).resolve().parents[2]
            env.pop('PYTHONPATH',None)
            try:
                with (directory/'output.log').open('wb') as output:
                    self.processes[job_id]=subprocess.Popen([sys.executable,'-m','src.web.worker',str(directory)],
                        cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT)
            except Exception:
                row.update(status='failed',error='无法启动后台进程')
                atomic(directory/'state.json',row)
                raise
            return row

    def pause(self,job):
        with self.mutex:
            job=identifier(job)
            row=read(self.root/job/'state.json')
            if not row: raise ValueError('操作不存在')
            if row['status'] not in TERMINAL: (self.root/job/'pause').touch()
            return {'message':'已请求暂停；等待当前调用退出并保存检查点。'}

    def public(self):
        with self.mutex:
            self.reap()
            rows=self.records()
            for row in rows[:10]:
                log=self.root/row['id']/'output.log'
                if log.exists():
                    with log.open('rb') as handle:
                        handle.seek(max(0,log.stat().st_size-24000))
                        content=handle.read().decode('utf-8',errors='replace')
                    for value in self.credentials.values(): content=content.replace(value,'[redacted]')
                    row['log']=re.sub(r'\x1b\[[0-9;]*[a-zA-Z]','',content)
            return rows

    def close(self):
        with self.mutex:
            active=[row for row in self.records() if row['status'] not in TERMINAL]
            for row in active: self.pause(row['id'])
        deadline=time.monotonic()+12
        for process in list(self.processes.values()):
            try: process.wait(timeout=max(.1,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                process.terminate()
                try: process.wait(timeout=3)
                except subprocess.TimeoutExpired: process.kill(); process.wait()


class Workbench(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,port=0,token=None):
        self.token=token or secrets.token_urlsafe(32)
        self.jobs=Jobs()
        super().__init__(('127.0.0.1',port),Handler)
        self.origin=f'http://127.0.0.1:{self.server_port}'
        self.jobs.recover()

    def server_bind(self):
        # HTTPServer normally reverse-resolves the bind address. The fixed local
        # interface needs no DNS and must start even when host DNS is unavailable.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def view(self):
        from src.cli.setup_flow import read_state
        jobs=self.jobs.public()
        setup=read_state()
        # Current sample is associated with the setup job while it is still running.
        for row in jobs:
            if row['action']=='setup' and row['status'] not in TERMINAL:
                row['session']=setup.get('session')
        cfg=configuration()
        if setup.get('status')=='ready':
            from src.cli.setup_flow import setup_fingerprint, confirmed_delivery
            try:
                valid=setup.get('fingerprint')==setup_fingerprint(config.load_config()) and confirmed_delivery(setup)
            except Exception:
                valid=False
            if not valid:
                setup={**setup,'status':'needs_verification','reason':'模型、队伍设置或示例文件已变化，请重新验证当前队伍。'}
        for entry in cfg.get('workers',[]):
            if entry.get('key_env') in self.jobs.credentials: entry['credential_present']=True
        return {'config':cfg,'home':str(config.HOME_DIR),'setup':setup,'jobs':jobs,'sessions':sessions()}


class Handler(BaseHTTPRequestHandler):
    server: Workbench
    def log_message(self,*args):
        pass  # Do not log bearer tokens, query strings, tasks, or user file paths.

    def respond(self,status,body,kind='application/json; charset=utf-8'):
        encoded=json.dumps(body,ensure_ascii=False).encode() if kind.startswith('application/json') else body
        self.send_response(status)
        self.send_header('Content-Type',kind)
        self.send_header('Content-Length',str(len(encoded)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        try: self.wfile.write(encoded)
        except (BrokenPipeError,ConnectionResetError): pass

    def allowed(self,api=False):
        if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
            self.respond(403,{'error':'请使用启动时显示的 127.0.0.1 地址'})
            return False
        origin=self.headers.get('Origin')
        if origin and origin!=self.server.origin:
            self.respond(403,{'error':'不允许跨站请求'})
            return False
        if api and not secrets.compare_digest(self.headers.get('Authorization',''), 'Bearer '+self.server.token):
            self.respond(401,{'error':'工作台连接已失效，请重新打开终端打印的完整链接'})
            return False
        return True

    def do_GET(self):
        path=urlsplit(self.path).path
        if not self.allowed(path.startswith('/api/')): return
        try:
            if path=='/api/workflows':
                from src.web.workflow_store import listing
                self.respond(200, listing()); return
            if path.startswith('/api/workflows/'):
                from src.web.workflow_store import get
                parts = path.split('/')
                if len(parts) != 5: raise ValueError('无效模板路径')
                self.respond(200, get(parts[3], int(parts[4]))); return
            if path=='/api/state': self.respond(200,self.server.view()); return
            if path.startswith('/api/sessions/'):
                self.respond(200,session_view(path.removeprefix('/api/sessions/'))); return
            assets={'/':('index.html','text/html; charset=utf-8'),'/app.js':('app.js','text/javascript; charset=utf-8'),'/workflow.js':('workflow.js','text/javascript; charset=utf-8'),'/style.css':('style.css','text/css; charset=utf-8')}
            if path in assets:
                name,kind=assets[path]
                self.respond(200,(Path(__file__).parent/'static'/name).read_bytes(),kind); return
            self.respond(404,{'error':'页面不存在'})
        except ValueError as exc: self.respond(400,{'error':str(exc)})
        except Exception: self.respond(500,{'error':'记录无法读取，请检查数据目录或在终端运行 doctor'})

    def do_POST(self):
        if not self.allowed(True): return
        try:
            if self.headers.get('Content-Type','').split(';')[0]!='application/json':
                raise ValueError('需要 JSON 请求')
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=100000: raise ValueError('请求为空或过大')
            data=json.loads(self.rfile.read(length))
            path=urlsplit(self.path).path
            action=path.removeprefix('/api/')
            if path!='/api/'+action: raise ValueError('未知接口')
            validate(action,data)
            if action=='workflow_save':
                from src.web.workflow_store import save
                self.respond(200, save(data['definition'], data.get('template'), data.get('base_version'))); return
            if action=='pause': self.respond(200,self.server.jobs.pause(data['job'])); return
            if action=='discover':
                self.respond(200,self.discover(data)); return
            if action=='sample':
                with self.server.jobs.mutex:
                    self.server.jobs.idle()
                    from src.cli.setup_flow import FACTS,TASK,CONTRACT
                    directory=config.DATA_DIR/'workspaces'/('first-task-'+uuid.uuid4().hex[:8])
                    directory.mkdir(parents=True)
                    (directory/'facts.txt').write_text(FACTS,encoding='utf-8')
                    self.respond(200,{'workspace':str(directory.resolve()),'task':TASK,'draft':'release.md','acceptance':CONTRACT})
                return
            self.respond(202,self.server.jobs.submit(action,data))
        except Busy as exc: self.respond(409,{'error':str(exc)})
        except (ValueError,TypeError) as exc:
            message = str(exc) if urlsplit(self.path).path in {'/api/workflow_save','/api/workflow_run'} else '请求未接受：请检查字段、配置、服务地址或是否有操作正在运行。'
            self.respond(400,{'error':message})
        except Exception: self.respond(500,{'error':'操作未完成，请检查本机配置与数据目录权限'})

    def discover(self,data):
        from src.cli.setup_flow import discover_local, discover_service
        from src.models.registry import endpoint,is_loopback
        from src.models.gateway import only_local
        if not data.get('base_url'):
            return {'services':asyncio.run(discover_local())}
        url=endpoint(data['base_url'])
        if not is_loopback(url):
            if not data.get('remote'): raise ValueError('远端发现需明确授权')
            if only_local(config.load_config() if (config.CONFIG_DIR/'config.yaml').exists() else config.AppConfig()):
                raise ValueError('本机限制禁止远端发现')
        provider=data.get('provider','ollama')
        if provider not in {'ollama','openai-compatible'}: raise ValueError('该协议没有模型发现接口')
        key=data.get('credential') or self.server.jobs.credentials.get(data.get('key_env','')) or os.environ.get(data.get('key_env',''))
        return {'services':[asyncio.run(discover_service(provider,url,key=key,timeout=5))]}


def serve(port=8765,open_browser=True):
    import webbrowser
    from src.evals.runner import lock
    from src.memory.evidence import Evidence
    with lock(Evidence(),'web-workbench'):
        server=Workbench(port)
        url=server.origin+'/#token='+server.token
        print('本机 Web 工作台：'+url,flush=True)
        print('仅监听 127.0.0.1；链接含本次访问凭据，请勿分享。Ctrl+C 保存检查点并停止。',flush=True)
        if open_browser: webbrowser.open(url)
        try: server.serve_forever(poll_interval=.2)
        except KeyboardInterrupt: pass
        finally:
            server.jobs.close()
            server.server_close()
