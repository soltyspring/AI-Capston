"""HTTP API for the QLess solution console. Mounted at /api/console when AICAP_CONSOLE=1."""
import asyncio
import os
import re
import time
from collections import defaultdict
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from backend import console_engine as engine
from backend import console_rag as rag
from backend import console_store as store

COOKIE = 'qless_console'
QLESS_URL = os.environ.get('AICAP_QLESS_URL', 'https://qless.bluecl.cloud/aicap')
QLESS_PROMPT_LIMIT = 990  # the QLess control API accepts prompts up to 1,000 characters
EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
HOST = re.compile(r'^[A-Za-z0-9.\-:\[\]]{1,253}$')
NAME = re.compile(r'^[A-Za-z0-9가-힣_.\- ]{1,40}$')
failures = defaultdict(list)
tasks = set()


def spawn(coroutine):
    task = asyncio.get_running_loop().create_task(coroutine)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def current(request: Request):
    engine.ensure_monitor()
    if request.method not in ('GET', 'HEAD') and request.headers.get('x-qless-console') != '1':
        raise HTTPException(403, '콘솔 요청 헤더가 없습니다.')
    with store.connect() as db:
        session = store.session_for(db, request.cookies.get(COOKIE))
    if not session:
        raise HTTPException(401, '로그인이 필요합니다.')
    return session


def csrf(request: Request):
    if request.headers.get('x-qless-console') != '1':
        raise HTTPException(403, '콘솔 요청 헤더가 없습니다.')


# ---------- models ----------

class Signup(BaseModel):
    email: str = Field(max_length=120)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=40)
    company: str = Field(min_length=1, max_length=80)
    title: str = Field(default='', max_length=40)

    @field_validator('email')
    @classmethod
    def valid_email(cls, value):
        if not EMAIL.match(value.strip()):
            raise ValueError('이메일 형식이 올바르지 않습니다.')
        return value.strip()


class Login(BaseModel):
    email: str = Field(max_length=120)
    password: str = Field(max_length=128)


class Approval(BaseModel):
    role: str = Field(max_length=20)
    name: str = Field(default='', max_length=30)
    title: str = Field(default='', max_length=30)


class Profile(BaseModel):
    company_name: str = Field(default='', max_length=80)
    company_name_en: str = Field(default='', max_length=80)
    department: str = Field(default='', max_length=60)
    author_name: str = Field(default='', max_length=40)
    author_title: str = Field(default='', max_length=40)
    author_email: str = Field(default='', max_length=120)
    author_phone: str = Field(default='', max_length=30)
    report_recipient: str = Field(default='', max_length=80)
    document_prefix: str = Field(default='OPS', max_length=20)
    classification: Literal['공개', '사내 한정', '대외비', '기밀'] = '사내 한정'
    approval_line: list[Approval] = Field(default_factory=list, max_length=5)
    footer_note: str = Field(default='', max_length=200)
    logo_data_url: str = Field(default='', max_length=300_000)

    @field_validator('logo_data_url')
    @classmethod
    def image_only(cls, value):
        if value and not re.match(r'^data:image/(png|jpeg|svg\+xml|webp);base64,[A-Za-z0-9+/=]+$', value):
            raise ValueError('로고는 PNG·JPEG·SVG·WEBP 이미지만 사용할 수 있습니다.')
        return value


class AlertRules(BaseModel):
    server_down: bool = True
    server_recovered: bool = True
    latency: bool = True
    latency_p95_ms: int = Field(default=8000, ge=200, le=300_000)
    error_rate: bool = True
    error_rate_pct: int = Field(default=10, ge=1, le=100)
    jobs: bool = True
    health_interval_seconds: int = Field(default=10, ge=3, le=600)
    down_after_checks: int = Field(default=2, ge=1, le=10)


class ClusterIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    model: str = Field(default=engine.MODELS[0], max_length=120)
    policy: Literal['qless_predicted', 'least_connections', 'round_robin', 'weighted'] = 'qless_predicted'
    max_per_server: int = Field(default=4, ge=1, le=64)


class ClusterPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    model: str | None = Field(default=None, max_length=120)
    policy: Literal['qless_predicted', 'least_connections', 'round_robin', 'weighted'] | None = None
    max_per_server: int | None = Field(default=None, ge=1, le=64)
    lb_server_id: int | None = None


class ServerIn(BaseModel):
    name: str = Field(max_length=40)
    host: str = Field(max_length=253)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(default='ubuntu', max_length=32, pattern=r'^[a-z_][a-z0-9_-]*$')
    role: Literal['lb', 'worker'] = 'worker'
    gpu: str = Field(default='', max_length=40)
    gpu_count: int = Field(default=1, ge=0, le=16)
    weight: float = Field(default=1, gt=0, le=100)
    endpoint: str = Field(default='', max_length=200)
    preinstalled: bool = False

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        if not NAME.match(value.strip()):
            raise ValueError('서버 이름은 한글·영문·숫자·공백·_.- 만 사용할 수 있습니다.')
        return value.strip()

    @field_validator('host')
    @classmethod
    def valid_host(cls, value):
        if not HOST.match(value.strip()):
            raise ValueError('호스트는 IP 주소나 도메인으로 입력해 주세요.')
        return value.strip()

    @field_validator('endpoint')
    @classmethod
    def valid_endpoint(cls, value):
        value = value.strip()
        if value and not re.match(r'^https?://[A-Za-z0-9.\-:\[\]]+(/[\w./-]*)?$', value):
            raise ValueError('엔드포인트는 http(s)://주소:포트 형식이어야 합니다.')
        return value.rstrip('/')


class ServerPatch(BaseModel):
    name: str | None = None
    host: str | None = None
    ssh_port: int | None = Field(default=None, ge=1, le=65535)
    ssh_user: str | None = Field(default=None, max_length=32, pattern=r'^[a-z_][a-z0-9_-]*$')
    gpu: str | None = Field(default=None, max_length=40)
    gpu_count: int | None = Field(default=None, ge=0, le=16)
    weight: float | None = Field(default=None, gt=0, le=100)
    endpoint: str | None = None
    preinstalled: bool | None = None

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        return value if value is None else ServerIn.valid_name(value)

    @field_validator('host')
    @classmethod
    def valid_host(cls, value):
        return value if value is None else ServerIn.valid_host(value)

    @field_validator('endpoint')
    @classmethod
    def valid_endpoint(cls, value):
        return value if value is None else ServerIn.valid_endpoint(value)


class DeployIn(BaseModel):
    demonstrate: bool = True


class LoadTestIn(BaseModel):
    requests: int = Field(default=24, ge=1, le=200)
    concurrency: int = Field(default=6, ge=1, le=32)
    policies: list[Literal['qless_predicted', 'least_connections', 'round_robin', 'weighted']] = Field(
        default_factory=lambda: ['qless_predicted'], min_length=1, max_length=4)


class ChatIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    policy: Literal['qless_predicted', 'least_connections', 'round_robin', 'weighted'] | None = None


class FaultIn(BaseModel):
    on: bool


class DocumentIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    source: str = Field(default='직접 입력', max_length=40)
    body: str = Field(min_length=10, max_length=200_000)


class AskIn(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    cluster_id: int | None = None


# ---------- helpers ----------

def owned_cluster(db, session, cluster_id):
    found = store.cluster(db, session['workspace_id'], cluster_id)
    if not found:
        raise HTTPException(404, '클러스터를 찾을 수 없습니다.')
    return found


def owned_server(db, session, server_id):
    found = store.server(db, session['workspace_id'], server_id)
    if not found:
        raise HTTPException(404, '서버를 찾을 수 없습니다.')
    return found


def cluster_view(db, cluster):
    rows = store.servers(db, cluster['id'])
    stats = db.execute('''SELECT COUNT(*) AS n, AVG(latency_ms) AS avg_ms, SUM(status!='completed') AS failed
        FROM requests WHERE cluster_id=? AND created_at >= ?''', (cluster['id'], store.now() - 86400)).fetchone()
    state = engine.states.get(cluster['id'])
    for row in rows:
        row['inflight'] = state.inflight.get(row['id'], 0) if state else 0
        row['tokens_per_second'] = round(engine.tps(row), 1) if row['role'] == 'worker' else None
    lb = next((r for r in rows if r['id'] == cluster['lb_server_id']), None)
    return {**cluster, 'policy_label': engine.POLICIES.get(cluster['policy'], cluster['policy']),
            'servers': rows, 'lb': lb['name'] if lb else None,
            'workers': sum(r['role'] == 'worker' for r in rows),
            'healthy_workers': sum(r['role'] == 'worker' and r['health'] == 'healthy' for r in rows),
            'requests_24h': stats['n'], 'avg_latency_ms': round(stats['avg_ms'] or 0, 1), 'failed_24h': stats['failed'] or 0,
            'open_alerts': db.execute("SELECT COUNT(*) FROM alerts WHERE cluster_id=? AND status='open' AND severity!='info'",
                                      (cluster['id'],)).fetchone()[0]}


def onboarding(db, session):
    workspace = session['workspace_id']
    profile = store.workspace_json(db, workspace, 'profile_json', store.DEFAULT_PROFILE)
    clusters = [store.row(c) for c in db.execute('SELECT * FROM clusters WHERE workspace_id=?', (workspace,))]
    ids = [c['id'] for c in clusters] or [0]
    marks = ','.join('?' * len(ids))
    servers = db.execute(f'SELECT role, install_state FROM servers WHERE cluster_id IN ({marks})', ids).fetchall()
    requests = db.execute(f"SELECT source, COUNT(*) FROM requests WHERE cluster_id IN ({marks}) GROUP BY source", ids).fetchall()
    sources = {r[0]: r[1] for r in requests}
    return [
        {'key': 'profile', 'label': '회사·보고서 정보 등록', 'done': bool(profile['company_name'] and profile['author_title'])},
        {'key': 'cluster', 'label': '클러스터 만들기', 'done': bool(clusters)},
        {'key': 'servers', 'label': '로드밸런서와 GPU 서버 등록',
         'done': any(s['role'] == 'lb' for s in servers) and any(s['role'] == 'worker' for s in servers)},
        {'key': 'deploy', 'label': '설치·배포 실행', 'done': any(s['install_state'] == 'ready' for s in servers)},
        {'key': 'loadtest', 'label': '분배 테스트', 'done': bool(sources.get('loadtest') or sources.get('deploy'))},
        {'key': 'chat', 'label': 'AI 요청 보내기', 'done': bool(sources.get('playground'))},
        {'key': 'rag', 'label': '지식베이스로 질문하기',
         'done': bool(db.execute('SELECT 1 FROM documents WHERE workspace_id=? LIMIT 1', (workspace,)).fetchone())},
    ]


def report_data(db, session, days):
    workspace = session['workspace_id']
    end = store.now()
    start, previous = end - days*86400, end - 2*days*86400
    profile = store.workspace_json(db, workspace, 'profile_json', store.DEFAULT_PROFILE)
    clusters = []
    for c in db.execute('SELECT * FROM clusters WHERE workspace_id=? ORDER BY id', (workspace,)):
        view = cluster_view(db, store.row(c))
        per_server = []
        for s in view['servers']:
            if s['role'] != 'worker':
                continue
            def window(a, b):
                rows = db.execute('SELECT latency_ms, queue_ms, status FROM requests WHERE server_id=? AND created_at>=? AND created_at<?',
                                  (s['id'], a, b)).fetchall()
                done = [r['latency_ms'] for r in rows if r['status'] == 'completed']
                return {'requests': len(rows), 'failed': len(rows) - len(done),
                        'p95_ms': engine.percentile(done, .95), 'queue_p95_ms': engine.percentile([r['queue_ms'] for r in rows], .95)}
            per_server.append({'server': s['name'], 'gpu': s['gpu'], 'health': s['health'],
                               'current': window(start, end), 'previous': window(previous, start)})
        incidents = [store.row(a) for a in db.execute('''SELECT a.*, s.name AS server_name FROM alerts a LEFT JOIN servers s ON s.id=a.server_id
            WHERE a.cluster_id=? AND a.created_at>=? AND a.severity!='info' ORDER BY a.created_at''', (c['id'], start))]
        for incident in incidents:
            incident['duration_seconds'] = ((incident['resolved_at'] or end) - incident['created_at'])
        clusters.append({'name': view['name'], 'model': view['model'], 'policy_label': view['policy_label'],
                         'lb': view['lb'], 'workers': view['workers'], 'healthy_workers': view['healthy_workers'],
                         'servers': per_server, 'incidents': incidents})
    seq = db.execute('SELECT COUNT(*) FROM jobs WHERE workspace_id=?', (workspace,)).fetchone()[0] + 1
    return {'profile': profile, 'generated_at': end, 'period': {'start': start, 'end': end, 'days': days},
            'document_number': f"{profile['document_prefix'] or 'OPS'}-{time.strftime('%Y%m%d', time.localtime(end))}-{seq:03d}",
            'clusters': clusters}


# ---------- router ----------

def router():
    api = APIRouter(prefix='/api/console', include_in_schema=False)
    store.init()
    engine.recover_interrupted_jobs()

    @api.post('/auth/signup')
    def signup(body: Signup, response: Response, request: Request):
        csrf(request)
        with store.connect() as db:
            try:
                user_id, workspace_id = store.create_account(db, body.email, body.name, body.password, body.company, body.title)
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
            token = store.create_session(db, user_id, workspace_id)
        set_cookie(response, request, token)
        return {'ok': True}

    @api.post('/auth/login')
    def login(body: Login, response: Response, request: Request):
        csrf(request)
        key = body.email.strip().lower()
        failures[key] = [t for t in failures[key] if time.time() - t < 600]
        if len(failures[key]) >= 5:
            raise HTTPException(429, '로그인 시도가 많습니다. 10분 뒤 다시 시도해 주세요.')
        with store.connect() as db:
            user = store.verify_login(db, body.email, body.password)
            if not user:
                failures[key].append(time.time())
                raise HTTPException(401, '이메일 또는 비밀번호가 맞지 않습니다.')
            workspace = db.execute('SELECT workspace_id FROM members WHERE user_id=? ORDER BY workspace_id LIMIT 1',
                                   (user['id'],)).fetchone()[0]
            token = store.create_session(db, user['id'], workspace)
        failures.pop(key, None)
        set_cookie(response, request, token)
        return {'ok': True}

    @api.post('/auth/logout')
    def logout(request: Request, response: Response):
        csrf(request)
        with store.connect() as db:
            store.drop_session(db, request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path='/')
        return {'ok': True}

    @api.get('/me')
    def me(session=Depends(current)):
        with store.connect() as db:
            unread = db.execute('SELECT COUNT(*) FROM alerts WHERE workspace_id=? AND read=0', (session['workspace_id'],)).fetchone()[0]
            return {'user': session, 'onboarding': onboarding(db, session), 'unread': unread,
                    'policies': engine.POLICIES, 'models': engine.MODELS, 'gpus': list(engine.GPU_TPS),
                    'ssh_enabled': engine.SSH_ENABLED, 'qless_url': QLESS_URL}

    @api.get('/profile')
    def get_profile(session=Depends(current)):
        with store.connect() as db:
            return store.workspace_json(db, session['workspace_id'], 'profile_json', store.DEFAULT_PROFILE)

    @api.put('/profile')
    def put_profile(body: Profile, session=Depends(current)):
        with store.connect() as db:
            value = body.model_dump()
            store.set_workspace_json(db, session['workspace_id'], 'profile_json', value)
            if body.company_name:
                db.execute('UPDATE workspaces SET name=? WHERE id=?', (body.company_name, session['workspace_id']))
            if body.author_title:
                db.execute('UPDATE members SET title=? WHERE workspace_id=? AND user_id=?',
                           (body.author_title, session['workspace_id'], session['user_id']))
            return value

    @api.get('/alert-rules')
    def get_rules(session=Depends(current)):
        with store.connect() as db:
            return store.workspace_json(db, session['workspace_id'], 'alert_rules_json', store.DEFAULT_ALERT_RULES)

    @api.put('/alert-rules')
    def put_rules(body: AlertRules, session=Depends(current)):
        with store.connect() as db:
            store.set_workspace_json(db, session['workspace_id'], 'alert_rules_json', body.model_dump())
            return body.model_dump()

    # clusters
    @api.get('/clusters')
    def list_clusters(session=Depends(current)):
        with store.connect() as db:
            return [cluster_view(db, store.row(c)) for c in
                    db.execute('SELECT * FROM clusters WHERE workspace_id=? ORDER BY id', (session['workspace_id'],))]

    @api.post('/clusters')
    def create_cluster(body: ClusterIn, session=Depends(current)):
        with store.connect() as db:
            cluster_id = db.execute('INSERT INTO clusters (workspace_id,name,model,policy,max_per_server,created_at) VALUES (?,?,?,?,?,?)',
                                    (session['workspace_id'], body.name.strip(), body.model, body.policy, body.max_per_server,
                                     store.now())).lastrowid
            return cluster_view(db, store.cluster(db, session['workspace_id'], cluster_id))

    @api.post('/clusters/preset/{kind}')
    def preset(kind: Literal['qless', 'demo'], session=Depends(current)):
        with store.connect() as db:
            if kind == 'qless':
                cluster_id = db.execute('''INSERT INTO clusters (workspace_id,name,model,policy,max_per_server,gateway_kind,gateway_url,created_at)
                    VALUES (?,?,?,?,?,?,?,?)''', (session['workspace_id'], 'QLess 운영 클러스터', 'Qwen/Qwen3-8B-AWQ',
                                                  'qless_predicted', 4, 'qless', QLESS_URL, store.now())).lastrowid
                rows = [('lb', 'qless-lb', 'qless.bluecl.cloud', '', 0)] + [('worker', name, f'{name}.internal', 'A10G', 1)
                                                                          for name in ('ai', 'ai1', 'ai2')]
            else:
                cluster_id = db.execute('INSERT INTO clusters (workspace_id,name,model,policy,max_per_server,created_at) VALUES (?,?,?,?,?,?)',
                                        (session['workspace_id'], '데모 클러스터', 'Qwen/Qwen2.5-7B-Instruct', 'qless_predicted', 4,
                                         store.now())).lastrowid
                rows = [('lb', 'gateway-01', '10.0.0.10', '', 0), ('worker', 'gpu-a100-01', '10.0.1.11', 'A100', 1),
                        ('worker', 'gpu-l4-01', '10.0.1.12', 'L4', 1), ('worker', 'gpu-l4-02', '10.0.1.13', 'L4', 1)]
            for role, name, host, gpu, count in rows:
                server_id = db.execute('''INSERT INTO servers (cluster_id,name,host,role,gpu,gpu_count,weight,preinstalled,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?)''', (cluster_id, name, host, role, gpu or None, count,
                                                    2.0 if gpu == 'A100' else 1.0, int(kind == 'qless'), store.now())).lastrowid
                if role == 'lb':
                    db.execute('UPDATE clusters SET lb_server_id=? WHERE id=?', (server_id, cluster_id))
            return cluster_view(db, store.cluster(db, session['workspace_id'], cluster_id))

    @api.patch('/clusters/{cluster_id}')
    def patch_cluster(cluster_id: int, body: ClusterPatch, session=Depends(current)):
        with store.connect() as db:
            owned_cluster(db, session, cluster_id)
            values = body.model_dump(exclude_unset=True)
            if 'lb_server_id' in values and values['lb_server_id'] is not None:
                target = owned_server(db, session, values['lb_server_id'])
                if target['cluster_id'] != cluster_id:
                    raise HTTPException(422, '같은 클러스터의 서버만 로드밸런서로 지정할 수 있습니다.')
                db.execute("UPDATE servers SET role='worker' WHERE cluster_id=? AND role='lb'", (cluster_id,))
                db.execute("UPDATE servers SET role='lb' WHERE id=?", (target['id'],))
            for key, value in values.items():
                db.execute(f'UPDATE clusters SET {key}=? WHERE id=?', (value, cluster_id))
            return cluster_view(db, store.cluster(db, session['workspace_id'], cluster_id))

    @api.delete('/clusters/{cluster_id}')
    def delete_cluster(cluster_id: int, session=Depends(current)):
        with store.connect() as db:
            owned_cluster(db, session, cluster_id)
            for table, column in (('servers', 'cluster_id'), ('jobs', 'cluster_id'), ('requests', 'cluster_id'), ('alerts', 'cluster_id')):
                db.execute(f'DELETE FROM {table} WHERE {column}=?', (cluster_id,))
            db.execute('DELETE FROM clusters WHERE id=?', (cluster_id,))
        engine.states.pop(cluster_id, None)
        return {'ok': True}

    # servers
    @api.post('/clusters/{cluster_id}/servers')
    def add_server(cluster_id: int, body: ServerIn, session=Depends(current)):
        with store.connect() as db:
            cluster = owned_cluster(db, session, cluster_id)
            if db.execute('SELECT 1 FROM servers WHERE cluster_id=? AND name=?', (cluster_id, body.name)).fetchone():
                raise HTTPException(409, '같은 이름의 서버가 이미 있습니다.')
            if body.role == 'lb' and cluster['lb_server_id']:
                raise HTTPException(409, '로드밸런서는 클러스터당 한 대입니다. 기존 로드밸런서를 바꾸려면 서버 목록에서 지정하세요.')
            server_id = db.execute('''INSERT INTO servers (cluster_id,name,host,ssh_port,ssh_user,role,gpu,gpu_count,weight,endpoint,
                preinstalled,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                                   (cluster_id, body.name, body.host, body.ssh_port, body.ssh_user, body.role, body.gpu or None,
                                    body.gpu_count, body.weight, body.endpoint or None, int(body.preinstalled), store.now())).lastrowid
            if body.role == 'lb':
                db.execute('UPDATE clusters SET lb_server_id=? WHERE id=?', (server_id, cluster_id))
            return store.server(db, session['workspace_id'], server_id)

    @api.patch('/servers/{server_id}')
    def patch_server(server_id: int, body: ServerPatch, session=Depends(current)):
        with store.connect() as db:
            owned_server(db, session, server_id)
            for key, value in body.model_dump(exclude_unset=True).items():
                if isinstance(value, bool):
                    value = int(value)
                elif key in ('endpoint', 'gpu'):
                    value = value or None
                elif value is None:
                    continue
                db.execute(f'UPDATE servers SET {key}=? WHERE id=?', (value, server_id))
            return store.server(db, session['workspace_id'], server_id)

    @api.delete('/servers/{server_id}')
    def delete_server(server_id: int, session=Depends(current)):
        with store.connect() as db:
            target = owned_server(db, session, server_id)
            db.execute('UPDATE clusters SET lb_server_id=NULL WHERE lb_server_id=?', (server_id,))
            db.execute('DELETE FROM servers WHERE id=?', (server_id,))
            db.execute("UPDATE alerts SET status='resolved', resolved_at=? WHERE server_id=? AND status!='resolved'",
                       (store.now(), server_id))
        return {'ok': True, 'cluster_id': target['cluster_id']}

    @api.post('/servers/{server_id}/fault')
    def fault(server_id: int, body: FaultIn, session=Depends(current)):
        with store.connect() as db:
            owned_server(db, session, server_id)
            db.execute('UPDATE servers SET fault=? WHERE id=?', (int(body.on), server_id))
        return {'ok': True}

    @api.post('/servers/{server_id}/check')
    async def check(server_id: int, session=Depends(current)):
        await engine.health_pass()
        with store.connect() as db:
            return owned_server(db, session, server_id)

    # jobs
    @api.post('/clusters/{cluster_id}/deploy')
    async def deploy(cluster_id: int, body: DeployIn, session=Depends(current)):
        with store.connect() as db:
            cluster = owned_cluster(db, session, cluster_id)
            rows = store.servers(db, cluster_id)
            if not cluster['lb_server_id']:
                raise HTTPException(422, '로드밸런서 서버를 먼저 지정해 주세요.')
            if not any(r['role'] == 'worker' for r in rows):
                raise HTTPException(422, 'GPU 서버를 한 대 이상 등록해 주세요.')
            if db.execute("SELECT 1 FROM jobs WHERE cluster_id=? AND status IN ('queued','running')", (cluster_id,)).fetchone():
                raise HTTPException(409, '이미 진행 중인 작업이 있습니다.')
            steps = engine.plan_steps(cluster, rows)
            job_id = db.execute('''INSERT INTO jobs (workspace_id,cluster_id,kind,status,steps_json,options_json,created_at)
                VALUES (?,?,?,?,?,?,?)''', (session['workspace_id'], cluster_id, 'deploy', 'queued',
                                            engine.json.dumps(steps, ensure_ascii=False),
                                            engine.json.dumps(body.model_dump()), store.now())).lastrowid
        spawn(engine.run_deploy(session['workspace_id'], cluster_id, job_id, body.demonstrate))
        return {'job_id': job_id}

    @api.post('/clusters/{cluster_id}/loadtest')
    async def loadtest(cluster_id: int, body: LoadTestIn, session=Depends(current)):
        with store.connect() as db:
            cluster = owned_cluster(db, session, cluster_id)
            if cluster['status'] not in ('active', 'degraded'):
                raise HTTPException(422, '설치·배포를 마친 클러스터에서만 분배 테스트를 할 수 있습니다.')
            if db.execute("SELECT 1 FROM jobs WHERE cluster_id=? AND status IN ('queued','running')", (cluster_id,)).fetchone():
                raise HTTPException(409, '이미 진행 중인 작업이 있습니다.')
            count, concurrency, policies = body.requests, body.concurrency, list(dict.fromkeys(body.policies))
            if cluster['gateway_kind'] == 'qless':
                count, concurrency, policies = min(count, 6), min(concurrency, 2), ['qless_predicted']
            job_id = db.execute('''INSERT INTO jobs (workspace_id,cluster_id,kind,status,options_json,created_at)
                VALUES (?,?,?,?,?,?)''', (session['workspace_id'], cluster_id, 'loadtest', 'queued',
                                          engine.json.dumps({'requests': count, 'concurrency': concurrency, 'policies': policies}),
                                          store.now())).lastrowid
        spawn(engine.run_loadtest_job(session['workspace_id'], cluster_id, job_id, count, concurrency, policies))
        return {'job_id': job_id, 'limited': cluster['gateway_kind'] == 'qless'}

    @api.get('/jobs/{job_id}')
    def get_job(job_id: int, session=Depends(current)):
        with store.connect() as db:
            found = store.job(db, session['workspace_id'], job_id)
            if not found:
                raise HTTPException(404, '작업을 찾을 수 없습니다.')
            return found

    @api.get('/clusters/{cluster_id}/jobs')
    def cluster_jobs(cluster_id: int, session=Depends(current)):
        with store.connect() as db:
            owned_cluster(db, session, cluster_id)
            ids = [r[0] for r in db.execute('SELECT id FROM jobs WHERE cluster_id=? ORDER BY id DESC LIMIT 10', (cluster_id,))]
            return [store.job(db, session['workspace_id'], i) for i in ids]

    # playground
    @api.post('/clusters/{cluster_id}/chat')
    async def chat(cluster_id: int, body: ChatIn, session=Depends(current)):
        with store.connect() as db:
            cluster = owned_cluster(db, session, cluster_id)
            if cluster['status'] not in ('active', 'degraded'):
                raise HTTPException(422, '설치·배포를 마친 클러스터에서만 요청을 보낼 수 있습니다.')
        try:
            result = await engine.dispatch(session['workspace_id'], cluster_id, body.prompt.strip(), body.policy)
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from None
        await engine.evaluate_latency(session['workspace_id'], cluster_id)
        return result

    @api.get('/clusters/{cluster_id}/requests')
    def recent_requests(cluster_id: int, session=Depends(current)):
        with store.connect() as db:
            owned_cluster(db, session, cluster_id)
            return [store.row(r) for r in db.execute('SELECT * FROM requests WHERE cluster_id=? ORDER BY id DESC LIMIT 40',
                                                     (cluster_id,))]

    # alerts
    @api.get('/alerts')
    def alerts(status: Literal['all', 'open', 'resolved'] = 'all', session=Depends(current)):
        with store.connect() as db:
            where = '' if status == 'all' else " AND a.status='resolved'" if status == 'resolved' else " AND a.status!='resolved'"
            rows = [store.row(r) for r in db.execute(f'''SELECT a.*, c.name AS cluster_name, s.name AS server_name FROM alerts a
                LEFT JOIN clusters c ON c.id=a.cluster_id LEFT JOIN servers s ON s.id=a.server_id
                WHERE a.workspace_id=?{where} ORDER BY a.id DESC LIMIT 200''', (session['workspace_id'],))]
            unread = db.execute('SELECT COUNT(*) FROM alerts WHERE workspace_id=? AND read=0', (session['workspace_id'],)).fetchone()[0]
            return {'alerts': rows, 'unread': unread}

    @api.get('/notifications')
    def notifications(after: int = 0, session=Depends(current)):
        with store.connect() as db:
            rows = [store.row(r) for r in db.execute('''SELECT a.*, c.name AS cluster_name FROM alerts a LEFT JOIN clusters c ON c.id=a.cluster_id
                WHERE a.workspace_id=? AND a.id>? ORDER BY a.id DESC LIMIT 20''', (session['workspace_id'], after))]
            unread = db.execute('SELECT COUNT(*) FROM alerts WHERE workspace_id=? AND read=0', (session['workspace_id'],)).fetchone()[0]
            latest = db.execute('SELECT MAX(id) FROM alerts WHERE workspace_id=?', (session['workspace_id'],)).fetchone()[0] or 0
            return {'alerts': rows, 'unread': unread, 'latest': latest}

    @api.post('/alerts/{alert_id}/{action}')
    def alert_action(alert_id: int, action: Literal['ack', 'resolve', 'read'], session=Depends(current)):
        with store.connect() as db:
            found = db.execute('SELECT id FROM alerts WHERE id=? AND workspace_id=?', (alert_id, session['workspace_id'])).fetchone()
            if not found:
                raise HTTPException(404, '알림을 찾을 수 없습니다.')
            if action == 'ack':
                db.execute("UPDATE alerts SET status='acknowledged', read=1 WHERE id=? AND status='open'", (alert_id,))
            elif action == 'resolve':
                db.execute("UPDATE alerts SET status='resolved', resolved_at=COALESCE(resolved_at, ?), read=1 WHERE id=?",
                           (store.now(), alert_id))
            else:
                db.execute('UPDATE alerts SET read=1 WHERE id=?', (alert_id,))
        return {'ok': True}

    @api.post('/alerts-read-all')
    def read_all(session=Depends(current)):
        with store.connect() as db:
            db.execute('UPDATE alerts SET read=1 WHERE workspace_id=?', (session['workspace_id'],))
        return {'ok': True}

    # knowledge base
    @api.get('/documents')
    def documents(session=Depends(current)):
        with store.connect() as db:
            rows = [store.row(r) for r in db.execute('SELECT id,title,source,sample,created_at,LENGTH(body) AS chars FROM documents '
                                                     'WHERE workspace_id=? ORDER BY sample, id DESC', (session['workspace_id'],))]
            live = [{'id': d['id'], 'title': d['title'], 'source': d['source'], 'chars': len(d['body']), 'live': True}
                    for d in rag.live_documents(db, session['workspace_id'])]
            return {'documents': rows, 'live': live}

    @api.post('/documents')
    def add_document(body: DocumentIn, session=Depends(current)):
        with store.connect() as db:
            if db.execute('SELECT COUNT(*) FROM documents WHERE workspace_id=?', (session['workspace_id'],)).fetchone()[0] >= 300:
                raise HTTPException(422, '문서는 300개까지 등록할 수 있습니다.')
            doc_id = db.execute('INSERT INTO documents (workspace_id,title,source,body,created_at) VALUES (?,?,?,?,?)',
                                (session['workspace_id'], body.title.strip(), body.source.strip(), body.body, store.now())).lastrowid
        return {'id': doc_id}

    @api.delete('/documents/{doc_id}')
    def delete_document(doc_id: int, session=Depends(current)):
        with store.connect() as db:
            db.execute('DELETE FROM documents WHERE id=? AND workspace_id=?', (doc_id, session['workspace_id']))
        return {'ok': True}

    @api.post('/documents-samples')
    def samples(session=Depends(current)):
        with store.connect() as db:
            return {'loaded': rag.load_samples(db, session['workspace_id'])}

    @api.post('/rag/ask')
    async def ask(body: AskIn, session=Depends(current)):
        with store.connect() as db:
            items = rag.corpus(db, session['workspace_id'])
            target = None
            if body.cluster_id:
                target = owned_cluster(db, session, body.cluster_id)
                real = target['gateway_kind'] == 'qless' or any(
                    s['endpoint'] and s['install_state'] == 'ready' for s in store.servers(db, target['id']))
                if target['status'] not in ('active', 'degraded') or not real:
                    target = None
        if not items:
            return {'answer': '검색할 문서가 없습니다. 문서를 등록하거나 샘플 데이터를 불러와 주세요.', 'mode': 'empty', 'hits': []}
        hits = rag.bm25(body.question, items)
        if not hits:
            return {'answer': '질문과 관련된 문서를 찾지 못했습니다. 다른 표현으로 물어보거나 문서를 추가해 주세요.',
                    'mode': 'no_match', 'hits': []}
        answer, mode, served, fallback = None, 'extractive', None, None
        if target:
            limit = QLESS_PROMPT_LIMIT if target['gateway_kind'] == 'qless' else None
            try:
                result = await engine.dispatch(session['workspace_id'], target['id'],
                                               rag.prompt_for(body.question, hits, total=limit), source='rag', max_tokens=320)
                if result['status'] == 'completed' and result['answer'] and not result['simulated']:
                    answer, mode, served = result['answer'].strip(), 'llm', {'cluster': target['name'], 'server': result['server']}
                else:
                    fallback = result.get('detail') or result.get('answer') or '모델 응답이 비어 있습니다.'
            except RuntimeError as error:
                fallback = str(error)
        if answer is None:
            answer = rag.extractive(body.question, hits) or hits[0]['text'][:300] + ' [1]'
        return {'answer': answer, 'mode': mode, 'served_by': served, 'fallback_reason': fallback,
                'hits': [{k: h[k] for k in ('title', 'source', 'text', 'score', 'sample', 'doc_id')} for h in hits]}

    # report
    @api.get('/report')
    def report(days: int = 7, session=Depends(current)):
        if days not in (1, 7, 30):
            raise HTTPException(422, '기간은 1·7·30일 중에서 선택해 주세요.')
        with store.connect() as db:
            return report_data(db, session, days)

    return api


def set_cookie(response, request, token):
    response.set_cookie(COOKIE, token, max_age=store.SESSION_DAYS*86400, httponly=True, samesite='strict',
                        secure=request.url.scheme == 'https', path='/')
