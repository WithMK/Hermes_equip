"""Local-only control UI. One process, one bounded sequential worker, no write tools."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .orchestrator import OrchestratorRequest, RequestKind, StateNotFoundError, TaskStatus
from .projects import ProjectStore, ProjectConflict, ProjectMissing, related_tasks


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    objective: str = Field(min_length=1, max_length=20000)
    session_id: str = Field(default="", max_length=500)
    equipment_id: str | None = Field(default=None, max_length=200)
    domain_id: str | None = None
    subject_id: str | None = Field(default=None, max_length=200)
    request_kind: str | None = None
    retrieval_mode: Literal['required', 'auto'] | None = None
    create_artifact: bool = False
    knowledge_scopes: list[str] = Field(default_factory=list, max_length=8)
    project_id: str = Field(default='', max_length=64)
    use_memory: bool = True
    source_task_id: str = Field(default='', max_length=200)


class TaskWorker:
    """Durable submission/result journal alongside (not instead of) A/O state."""

    def __init__(self, engine, workspace_id: str, path: Path, capacity: int = 20):
        self.engine = engine
        self.store = engine.state_store
        self.workspace_id = workspace_id
        self.path = path
        self.capacity = capacity
        self.cm_status = None
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.lock_path = Path(str(path) + ".worker.lock")
        self.projects = None
        self.default_retrieval_mode = 'required'
        self.candidate_limit = 8

    def db(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Never automatically steal a possibly live worker's lock.
        descriptor = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with closing(self.db()) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS web_config (workspace_id TEXT NOT NULL)')
                configured = db.execute('SELECT workspace_id FROM web_config').fetchone()
                if configured and configured[0] != self.workspace_id:
                    raise ValueError('Web journal is bound to another workspace')
                self.projects = ProjectStore(str(self.store.path) + '.projects.db', self.workspace_id, self.engine.domain.domain_id)
                if not configured:
                    db.execute('INSERT INTO web_config VALUES(?)', (self.workspace_id,))
                db.execute("CREATE TABLE IF NOT EXISTS web_jobs (id TEXT PRIMARY KEY, request TEXT NOT NULL, status TEXT NOT NULL, result TEXT, error TEXT, mode TEXT NOT NULL DEFAULT 'unknown', submitted_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')))")
                if 'project_id' not in {column['name'] for column in db.execute('PRAGMA table_info(web_jobs)')}:
                    db.execute("ALTER TABLE web_jobs ADD COLUMN project_id TEXT NOT NULL DEFAULT ''")
                if 'agent_assignment' not in {column['name'] for column in db.execute('PRAGMA table_info(web_jobs)')}:
                    db.execute('ALTER TABLE web_jobs ADD COLUMN agent_assignment TEXT')
                db.execute('CREATE INDEX IF NOT EXISTS web_jobs_project ON web_jobs(project_id,status)')
                rows = db.execute("SELECT id FROM web_jobs WHERE status IN ('queued','running')").fetchall()
                for row in rows:
                    try:
                        task = self.store.get_task(row['id'])
                        if task.status not in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
                            for run in self.store.list_agent_runs(task.task_id):
                                if run['status'] == 'running':
                                    self.store.finish_agent_run(run['run_id'], status='failed', error='Web worker interrupted')
                            self.store.transition_task(task.task_id, TaskStatus.FAILED, expected_version=task.version, failure_reason='Web worker interrupted; explicit resubmission required')
                    except StateNotFoundError:
                        pass
                db.execute("UPDATE web_jobs SET status='interrupted', error='Worker interrupted; inspect Task before resubmitting' WHERE status IN ('queued','running')")
            self.stop.clear()
            self.thread = threading.Thread(target=self._loop, name="ao-web-worker", daemon=False)
            self.thread.start()
        except BaseException:
            self.lock_path.unlink(missing_ok=True)
            raise

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join()  # adapter timeouts bound in-flight request duration
        self.lock_path.unlink(missing_ok=True)

    def availability(self):
        if self.cm_status is None:
            return 'disabled'
        with closing(self.db()) as db:
            if db.execute("SELECT 1 FROM web_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone():
                return 'busy'
        try:
            data = self.cm_status.get('/v1/status')
            if data.get('status') == 'available' and data.get('available') is True:
                return 'available'
            if data.get('status') == 'busy':
                return 'busy'
        except Exception:
            pass
        return 'unavailable'

    def submit(self, value: TaskInput, *, conversation=(), temperature=0.1, max_tokens=1200):
        if self.cm_status is not None:
            state = self.availability()
            if state == 'busy':
                raise HTTPException(429, '현재 AI가 답변을 생성하고 있습니다. 완료 후 다시 전송해 주세요.')
            if state != 'available':
                raise HTTPException(503, '모델 상태를 확인할 수 없습니다. 잠시 후 다시 전송해 주세요.')
        task_id = 'web-' + uuid4().hex
        subject = value.subject_id or value.equipment_id
        project_memory, knowledge_project, repository = '', None, None
        if value.project_id:
            project, memory = self.projects.snapshot(value.project_id, value.objective)
            if project['status'] != 'active':
                raise ProjectConflict('Archived project does not accept new tasks')
            if subject and project['subject_id'] and subject.strip() != project['subject_id']:
                raise ValueError('Task subject conflicts with project binding')
            subject = subject or project['subject_id'] or None
            knowledge_project = project['knowledge_project'] or None
            repository = project['repository'] or None
            if value.source_task_id:
                self.source_job(value.project_id, value.source_task_id)
            if value.use_memory:
                with closing(self.db()) as db:
                    rows = db.execute("SELECT * FROM web_jobs WHERE project_id=? AND status='completed' AND result IS NOT NULL ORDER BY rowid DESC LIMIT 200", (value.project_id,)).fetchall()
                if value.source_task_id and not any(row['id'] == value.source_task_id for row in rows):
                    rows = [self.source_job(value.project_id, value.source_task_id), *rows]
                memory.extend(related_tasks(value.objective, rows, source_task_id=value.source_task_id))
                # Entire serialized snapshot is bounded, including JSON escaping.
                while len(json.dumps(memory, ensure_ascii=False)) > 12000:
                    memory.pop()
                project_memory = json.dumps(memory, ensure_ascii=False)
        elif value.source_task_id:
            raise ValueError('A source task requires a project')
        if value.source_task_id and not value.use_memory:
            raise ValueError('A source task requires project memory enabled')
        # Project and task identities isolate C/M sessions even when clients reuse a label.
        session = 'project-' + hashlib.sha256(json.dumps([self.workspace_id, value.project_id, task_id, value.session_id]).encode()).hexdigest() if value.project_id else value.session_id
        request = OrchestratorRequest(
            top_k=self.candidate_limit,
            workspace_id=self.workspace_id, task_id=task_id,
            objective=value.objective, session_id=session,
            equipment_id=value.equipment_id,
            conversation=conversation, temperature=temperature, max_tokens=max_tokens,
            domain_id=value.domain_id,
            subject_id=subject,
            request_kind=RequestKind(value.request_kind) if value.request_kind else None,
            create_artifact=value.create_artifact, knowledge_scopes=tuple(value.knowledge_scopes),
            project_id=value.project_id, project_memory=project_memory,
            knowledge_project=knowledge_project, repository=repository,
            retrieval_mode=value.retrieval_mode or self.default_retrieval_mode,
        )
        request = self.engine.validate_request(request)
        if request.create_artifact and self.engine.artifact_store is None:
            raise ValueError('Artifact store is not configured')
        with closing(self.db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            count = db.execute("SELECT count(*) FROM web_jobs WHERE status IN ('queued','running')").fetchone()[0]
            if count >= self.capacity:
                if self.cm_status is not None:
                    raise HTTPException(429, '진행 중인 작업이 있습니다. 완료 후 다시 전송해 주세요.')
                raise HTTPException(429, 'Task queue is full')
            mode = 'specialists' if self.engine.specialists is not None else 'direct'
            db.execute("INSERT INTO web_jobs(id,request,status,mode,project_id) VALUES(?,?,'queued',?,?)", (task_id, json.dumps(asdict(request)), mode, value.project_id))
        self.wake.set()
        return task_id

    def source_job(self, project_id, task_id):
        row = self.job(task_id)
        if not row or row['project_id'] != project_id or row['status'] != 'completed' or not row['result']:
            raise ProjectMissing('Completed source task not found in this project')
        return row

    def job(self, task_id):
        with closing(self.db()) as db:
            row = db.execute('SELECT * FROM web_jobs WHERE id=?', (task_id,)).fetchone()
        return dict(row) if row else None

    def _loop(self):
        from .project_runtime import prepare_project_execution, ProjectExecutionError
        while not self.stop.is_set():
            self.wake.clear()
            with closing(self.db()) as db, db:
                row = db.execute("SELECT * FROM web_jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
                if row:
                    db.execute("UPDATE web_jobs SET status='running' WHERE id=?", (row['id'],))
            if not row:
                self.wake.wait(1)
                continue
            try:
                data = json.loads(row['request'])
                if data['request_kind']:
                    data['request_kind'] = RequestKind(data['request_kind'])
                local_engine, assignment = prepare_project_execution(self.engine, self.projects, data.get('project_id', ''))
                with closing(self.db()) as db, db:
                    db.execute('UPDATE web_jobs SET agent_assignment=?, mode=? WHERE id=?',
                               (json.dumps(assignment), 'project' if assignment and assignment['runtime_applied'] else row['mode'], row['id']))
                result = local_engine.run(OrchestratorRequest(**data))
                status, output, error = 'completed', json.dumps(asdict(result)), None
            except Exception as exc:
                # Upstream error bodies may contain credentials; never expose them in API.
                status, output, error = 'failed', None, type(exc).__name__ + ': execution failed'
                cause = exc if isinstance(exc, ProjectExecutionError) else exc.__cause__
                if isinstance(cause, ProjectExecutionError):
                    error = str(cause)
            with closing(self.db()) as db, db:
                db.execute('UPDATE web_jobs SET status=?,result=?,error=? WHERE id=?', (status, output, error, row['id']))


def create_app(engine, workspace_id: str, *, agents: list[dict] | None = None,
               health_checks: dict | None = None, queue_capacity: int = 20, cm_status=None,
               openai_api_key: str = "", chat_wait_seconds: float = 600,
               agent_manager=None, managed_dispatcher=None, material_client=None,
               material_watch_entries=None, material_watch_interval=10, retrieval_mode='required', candidate_limit=8):
    store = engine.state_store
    workspace = store.get_workspace(workspace_id)
    if workspace['domain_id'] != engine.domain.domain_id:
        raise ValueError('workspace domain differs from configured domain')
    worker = TaskWorker(engine, workspace_id, Path(str(store.path) + '.web.db'), 1 if cm_status is not None else queue_capacity)
    worker.cm_status = cm_status
    if retrieval_mode not in {'required', 'auto'}:
        raise ValueError('retrieval_mode must be required or auto')
    if not 1 <= candidate_limit <= 20:
        raise ValueError("candidate limit must be 1..20")
    worker.candidate_limit = candidate_limit
    worker.default_retrieval_mode = retrieval_mode
    static = Path(__file__).parent / 'web_static'
    agents = agents or []
    health_checks = health_checks or {}

    @asynccontextmanager
    async def lifespan(app):
        worker.start()
        watcher = None
        try:
            if material_watch_entries:
                from .material_watch import MaterialWatcher
                watcher = MaterialWatcher(str(store.path) + '.material-watches.db', worker.projects,
                                          material_client, material_watch_entries, interval=material_watch_interval)
                app.state.material_watcher = watcher
                watcher.start()
            yield
        finally:
            if watcher is not None:
                await asyncio.to_thread(watcher.close)
            await asyncio.to_thread(worker.close)

    app = FastAPI(title='Hermes A/O Control', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.worker = worker
    # Routes resolve the catalog after lifespan initializes it under the worker lock.
    from .project_api import install_project_routes
    install_project_routes(app, worker)
    from .project_agents import install_project_agent_routes
    install_project_agent_routes(app, worker, agent_manager, execution_enabled=engine.specialists is not None)
    from .material_api import install_material_routes, MAX_BODY_BYTES
    install_material_routes(app, worker, material_client)
    if agent_manager is not None:
        if managed_dispatcher is None:
            raise ValueError('managed dispatcher is required for Agent management')
        if agent_manager.workspace_id != workspace_id or managed_dispatcher.manager is not agent_manager:
            raise ValueError('Agent manager workspace or dispatcher mismatch')
        if engine.specialists is not None and engine.specialists is not managed_dispatcher:
            raise ValueError('Agent management must configure the active dispatcher')
        if set(agent_manager.templates) - set(engine.domain.allowed_agents):
            raise ValueError('Agent templates exceed domain roles')
        from .agent_api import install_agent_routes
        install_agent_routes(app, agent_manager, managed_dispatcher)
    if openai_api_key:
        from .openai_api import install_openai_api
        install_openai_api(app, worker, openai_api_key, chat_wait_seconds)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost', '[::1]'])

    @app.middleware('http')
    async def local_boundary(request: Request, call_next):
        origin = request.headers.get('origin')
        expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
        if (origin and origin != expected) or request.headers.get('sec-fetch-site') == 'cross-site':
            return JSONResponse({'detail': 'Cross-origin access forbidden'}, status_code=403)
        if request.method not in {'GET', 'HEAD'}:
            if request.url.path != '/v1/chat/completions' and request.headers.get('x-ao-request') != '1':
                return JSONResponse({'detail': 'X-AO-Request required'}, status_code=403)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                limit = MAX_BODY_BYTES if request.method == 'POST' and request.url.path.startswith('/v1/projects/') and request.url.path.endswith('/materials') else 65536
                if len(body) > limit:
                    return JSONResponse({'detail': 'Request too large'}, status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/')
    def index():
        return FileResponse(static / 'index.html')

    @app.get('/assets/{name}')
    def asset(name: str):
        if name not in {'app.js', 'app.css'}:
            raise HTTPException(404)
        return FileResponse(static / name)

    @app.get('/health')
    def health():
        return {'status': 'ok', 'mode': 'local-single-user', 'worker_alive': bool(worker.thread and worker.thread.is_alive())}

    @app.get('/v1/inference-status')
    def inference_status():
        return {'status': worker.availability()}

    @app.get('/v1/workspace')
    def workspace_info():
        return {'workspace_id': workspace_id, 'name': workspace['name'],
                'cm_interactive': cm_status is not None,
                'material_uploads_enabled': material_client is not None,
                'default_retrieval_mode': worker.default_retrieval_mode,
                'domain_id': engine.domain.domain_id,
                'subject_label': engine.domain.subject_label,
                'allowed_request_kinds': engine.domain.allowed_kinds,
                'agent_management_enabled': agent_manager is not None,
                'project_management_enabled': True,
                'specialists_enabled': engine.specialists is not None,
                'artifacts_enabled': engine.artifact_store is not None}

    @app.get('/v1/agents')
    def agent_list():
        return agent_manager.list() if agent_manager is not None else agents

    @app.get('/v1/agents/{agent_id}/health')
    def agent_health(agent_id: str):
        current = agent_list()
        entry = next((a for a in current if a['agent_id'] == agent_id), None)
        if entry is None:
            raise HTTPException(404)
        role = entry['role'] if agent_manager is not None else agent_id
        if role not in health_checks or (agent_manager is not None and not entry.get('enabled', False)):
            return {'status': 'disabled', 'inference_verified': False}
        try:
            health_checks[role]()
            return {'status': 'reachable', 'inference_verified': False}
        except Exception:
            return {'status': 'unavailable', 'inference_verified': False}

    @app.post('/v1/tasks', status_code=202)
    def submit(value: TaskInput):
        try:
            task_id = worker.submit(value)
        except ProjectMissing as exc:
            raise HTTPException(404, str(exc)) from exc
        except ProjectConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'task_id': task_id, 'status': 'accepted'}

    def task_data(task_id):
        job = worker.job(task_id)
        try:
            task = store.get_task(task_id)
            if task.workspace_id != workspace_id:
                raise HTTPException(404)
            data = asdict(task)
            if data['failure_reason']:
                data['failure_reason'] = 'Execution failed; inspect operator-side logs/state'
            # Paths are not download capabilities; expose registered index URLs only.
            data['artifacts'] = [{'artifact_type': a.artifact_type, 'sha256': a.sha256,
                'download_url': f'/v1/tasks/{task_id}/artifacts/{i}'} for i, a in enumerate(task.artifacts)]
        except StateNotFoundError:
            if not job:
                raise HTTPException(404)
            value = json.loads(job['request'])
            data = {'task_id': task_id, 'objective': value['objective'], 'status': job['status'], 'evidence': [], 'artifacts': []}
        checkpoint = store.latest_checkpoint(task_id) if 'version' in data else None
        data['agent_profiles'] = (checkpoint or {}).get('payload', {}).get('agent_profiles', [])
        data['answer'] = (checkpoint or {}).get('payload', {}).get('answer', '')
        data['submission_status'] = job['status'] if job else None
        data['error'] = job['error'] if job else None
        result = json.loads(job['result']) if job and job['result'] else {}
        data['finish_reason'] = result.get('finish_reason', '')
        data['delegation_mode'] = job['mode'] if job else 'unknown (CLI task)'
        data['created_at'] = data.get('created_at') or (job['submitted_at'] if job else '')
        data['session_id'] = json.loads(job['request'])['session_id'] if job else ''
        data['project_id'] = job['project_id'] if job else ''
        data['project_memory'] = json.loads(job['request']).get('project_memory', '') if job else ''
        data['retrieval_mode'] = json.loads(job['request']).get('retrieval_mode', 'auto') if job else 'unknown'
        data['agent_assignment'] = json.loads(job['agent_assignment']) if job and job.get('agent_assignment') else None
        return data

    @app.get('/v1/tasks')
    def tasks(limit: int = 50, project_id: str | None = None):
        if not 1 <= limit <= 100:
            raise HTTPException(422, 'limit must be 1-100')
        if project_id:
            try:
                worker.projects.get(project_id)
            except ProjectMissing as exc:
                raise HTTPException(404, str(exc)) from exc
        with closing(store._connect()) as db:
            rows = db.execute('SELECT task_id FROM tasks WHERE workspace_id=? ORDER BY rowid DESC LIMIT ?', (workspace_id, limit)).fetchall() if project_id is None else []
        with closing(worker.db()) as db:
            jobs = db.execute('SELECT id FROM web_jobs ORDER BY rowid DESC LIMIT ?', (limit,)).fetchall() if project_id is None else db.execute('SELECT id FROM web_jobs WHERE project_id=? ORDER BY rowid DESC LIMIT ?', (project_id, limit)).fetchall()
        ids = list(dict.fromkeys([r['id'] for r in jobs] + [r['task_id'] for r in rows]))
        return sorted([task_data(i) for i in ids], key=lambda item: item['created_at'], reverse=True)[:limit]

    @app.get('/v1/tasks/{task_id}')
    def task(task_id: str):
        return task_data(task_id)

    @app.get('/v1/tasks/{task_id}/runs')
    def runs(task_id: str):
        data = task_data(task_id)
        if 'version' not in data:
            return []
        values = store.list_agent_runs(task_id)
        for value in values:
            if value.get('error'):
                value['error'] = 'Agent execution failed'
        return values

    @app.get('/v1/tasks/{task_id}/evidence')
    def evidence(task_id: str):
        return task_data(task_id)['evidence']

    @app.get('/v1/tasks/{task_id}/artifacts')
    def artifacts(task_id: str):
        return task_data(task_id)['artifacts']

    @app.get('/v1/tasks/{task_id}/artifacts/{index}')
    def download(task_id: str, index: int):
        data = task_data(task_id)
        if not 0 <= index < len(data['artifacts']) or engine.artifact_store is None:
            raise HTTPException(404)
        artifact = store.get_task(task_id).artifacts[index]
        try:
            path = Path(artifact.path).resolve(strict=True)
            path.relative_to(engine.artifact_store.root.resolve())
            if path.stat().st_size > 2_000_000:
                raise ValueError('too large')
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != artifact.sha256:
                raise ValueError('hash mismatch')
        except (OSError, ValueError):
            raise HTTPException(409, 'Artifact unavailable or integrity check failed')
        return Response(content, media_type='text/plain; charset=utf-8', headers={'Content-Disposition': 'attachment; filename="report.md"'})

    return app
