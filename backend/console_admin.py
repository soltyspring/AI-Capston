"""Team, SSH keys, job logs, notification channels and API keys for the console, plus the public
OpenAI-compatible gateway (`/api/gateway/v1/...`) that customer services call with an API key."""
import asyncio
import hashlib
import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from backend import console_engine as engine
from backend import console_mail as mail
from backend import console_notify as notify
from backend import console_secrets as secrets_store
from backend import console_store as store

INVITE_DAYS = 7
rate_windows = defaultdict(deque)
OPS_REPORT_PARALLEL = 2        # the report scans the operating DB; keep the web host responsive
OPS_REPORT_KEEP = 1800         # finished PDFs are kept for 30 minutes
OPS_REPORT_TIMEOUT = 900       # give up on a report after 15 minutes
ops_reports = {}
ops_lock = threading.Lock()


def expire_ops_reports():
    now = time.time()
    for key in [k for k, j in ops_reports.items() if j['status'] != 'running' and now - j['started'] > OPS_REPORT_KEEP]:
        del ops_reports[key]


def run_ops_report(report_id, request):
    """Waits in a thread for a worker process, so a minutes-long report never blocks console requests."""
    from concurrent.futures.process import BrokenProcessPool
    from backend import ops_report_worker
    try:
        future = ops_report_worker.pool(OPS_REPORT_PARALLEL).submit(ops_report_worker.build_pdf, request.model_dump())
        update = {'status': 'done', 'pdf': future.result(timeout=OPS_REPORT_TIMEOUT)}
    except BrokenProcessPool:
        ops_report_worker.reset()
        update = {'status': 'failed', 'error': '보고서 작업 프로세스가 멈췄습니다. 다시 시도해 주세요.'}
    except Exception as error:  # report the failure to the waiting page instead of losing it in the thread
        update = {'status': 'failed', 'error': f'보고서를 만들지 못했습니다: {type(error).__name__}'}
    with ops_lock:
        if report_id in ops_reports:
            ops_reports[report_id].update(update)


def need(level):
    from backend.console_api import current

    async def dependency(session=Depends(current)):
        if store.ROLES.get(session['role'], -1) < store.ROLES[level]:
            raise HTTPException(403, f'{store.ROLE_LABELS[level]} 이상 권한이 필요합니다.')
        return session
    return dependency


VIEW, OPERATE, ADMIN, OWNER = need('viewer'), need('operator'), need('admin'), need('owner')


class InviteIn(BaseModel):
    email: str = Field(max_length=120)
    role: Literal['admin', 'operator', 'viewer'] = 'operator'


class RoleIn(BaseModel):
    role: Literal['owner', 'admin', 'operator', 'viewer']


class AcceptIn(BaseModel):
    token: str = Field(min_length=20, max_length=100)
    name: str | None = Field(default=None, max_length=40)
    password: str | None = Field(default=None, min_length=8, max_length=128)
    title: str = Field(default='', max_length=40)


class OpsReportIn(BaseModel):
    source: Literal['local', 'example'] = 'example'
    period: Literal['day', 'week', 'month'] = 'week'
    header: dict = Field(default_factory=dict)


class MailTestIn(BaseModel):
    to: str | None = Field(default=None, max_length=120)


def console_base(request):
    """Absolute console URL for links in e-mails. AICAP_CONSOLE_PUBLIC_URL wins (it is what users open);
    otherwise the address the request came in on."""
    configured = os.environ.get('AICAP_CONSOLE_PUBLIC_URL', '').strip()
    return (configured or str(request.base_url)).rstrip('/')


def send_invite_mail(request, session, email, role, token):
    if not mail.available():
        return {'status': 'disabled'}
    url = f"{console_base(request)}/#console/invite/{token}"
    subject, text, rich = mail.invite_message(session['workspace'], session.get('name') or session['email'],
                                              store.ROLE_LABELS.get(role, role), url, INVITE_DAYS)
    try:
        mail.send(email, subject, text, rich)
    except mail.MailError as error:
        return {'status': 'failed', 'detail': str(error)}
    return {'status': 'sent'}


class SwitchIn(BaseModel):
    workspace_id: int


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    private_key: str | None = Field(default=None, max_length=20000)


class ChannelIn(BaseModel):
    kind: Literal['slack', 'discord', 'webhook', 'email', 'sms']
    name: str = Field(min_length=1, max_length=40)
    url: str = Field(default='', max_length=500)
    to: str = Field(default='', max_length=120)
    min_severity: Literal['info', 'warning', 'critical'] = 'warning'


class ChannelPatch(BaseModel):
    enabled: bool | None = None
    min_severity: Literal['info', 'warning', 'critical'] | None = None


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    cluster_id: int
    rpm_limit: int = Field(default=60, ge=1, le=6000)
    monthly_limit: int = Field(default=10000, ge=1, le=10_000_000)


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def month_prefix(at=None):
    return time.strftime('%Y-%m', time.localtime(at or time.time()))


def router(set_cookie, csrf):
    # Nested into the console router, which already carries the /api/console prefix.
    api = APIRouter(include_in_schema=False)

    # ---------- workspaces & team ----------
    @api.get('/workspaces')
    def workspaces(session=Depends(VIEW)):
        with store.connect() as db:
            return [store.row(r) for r in db.execute('''SELECT w.id, w.name, m.role FROM members m JOIN workspaces w ON w.id=m.workspace_id
                WHERE m.user_id=? ORDER BY w.id''', (session['user_id'],))]

    @api.post('/workspaces/switch')
    def switch(body: SwitchIn, request: Request, response: Response, session=Depends(VIEW)):
        with store.connect() as db:
            if not db.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?', (body.workspace_id, session['user_id'])).fetchone():
                raise HTTPException(404, '소속된 회사가 아닙니다.')
            from backend.console_api import COOKIE
            store.drop_session(db, request.cookies.get(COOKIE))
            token = store.create_session(db, session['user_id'], body.workspace_id)
        set_cookie(response, request, token)
        return {'ok': True}

    @api.get('/members')
    def members(session=Depends(VIEW)):
        with store.connect() as db:
            people = [store.row(r) for r in db.execute('''SELECT u.id, u.email, u.name, m.role, m.title, u.created_at
                FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? ORDER BY
                CASE m.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 WHEN 'operator' THEN 2 ELSE 3 END, u.id''',
                                                    (session['workspace_id'],))]
            invites = [store.row(r) for r in db.execute('''SELECT id, email, role, created_at, expires_at FROM invites
                WHERE workspace_id=? AND accepted_at IS NULL AND revoked=0 AND expires_at>? ORDER BY id DESC''',
                                                     (session['workspace_id'], store.now()))] \
                if store.ROLES[session['role']] >= store.ROLES['admin'] else []
        return {'members': people, 'invites': invites, 'roles': store.ROLE_LABELS}

    @api.post('/invites')
    def invite(body: InviteIn, request: Request, session=Depends(ADMIN)):
        email = body.email.strip().lower()
        from backend.console_api import EMAIL
        if not EMAIL.match(email):
            raise HTTPException(422, '초대할 이메일 형식이 올바르지 않습니다.')
        if store.ROLES[body.role] > store.ROLES[session['role']]:
            raise HTTPException(403, '자신보다 높은 권한으로 초대할 수 없습니다.')
        token = secrets.token_urlsafe(24)
        with store.connect() as db:
            if db.execute('''SELECT 1 FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND u.email=?''',
                          (session['workspace_id'], email)).fetchone():
                raise HTTPException(409, '이미 팀원인 이메일입니다.')
            db.execute('UPDATE invites SET revoked=1 WHERE workspace_id=? AND email=? AND accepted_at IS NULL',
                       (session['workspace_id'], email))
            db.execute('''INSERT INTO invites (workspace_id,email,role,token_hash,created_by,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?)''', (session['workspace_id'], email, body.role, hash_token(token), session['user_id'],
                                            store.now(), store.now() + INVITE_DAYS*86400))
        # The invite stands even when mail fails; the console keeps showing the copyable link.
        sent = send_invite_mail(request, session, email, body.role, token)
        return {'token': token, 'path': f'#console/invite/{token}', 'expires_days': INVITE_DAYS, 'email': sent}

    @api.delete('/invites/{invite_id}')
    def revoke_invite(invite_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            db.execute('UPDATE invites SET revoked=1 WHERE id=? AND workspace_id=?', (invite_id, session['workspace_id']))
        return {'ok': True}

    @api.patch('/members/{user_id}')
    def change_role(user_id: int, body: RoleIn, session=Depends(ADMIN)):
        with store.connect() as db:
            target = db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',
                                (session['workspace_id'], user_id)).fetchone()
            if not target:
                raise HTTPException(404, '팀원을 찾을 수 없습니다.')
            mine = store.ROLES[session['role']]
            if store.ROLES[target[0]] >= mine and session['role'] != 'owner':
                raise HTTPException(403, '같거나 높은 권한의 팀원은 바꿀 수 없습니다.')
            if store.ROLES[body.role] > mine:
                raise HTTPException(403, '자신보다 높은 권한을 줄 수 없습니다.')
            if target[0] == 'owner' and body.role != 'owner':
                owners = db.execute("SELECT COUNT(*) FROM members WHERE workspace_id=? AND role='owner'",
                                    (session['workspace_id'],)).fetchone()[0]
                if owners <= 1:
                    raise HTTPException(409, '소유자가 한 명 이상 있어야 합니다.')
            db.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?', (body.role, session['workspace_id'], user_id))
        return {'ok': True}

    @api.delete('/members/{user_id}')
    def remove_member(user_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            target = db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',
                                (session['workspace_id'], user_id)).fetchone()
            if not target:
                raise HTTPException(404, '팀원을 찾을 수 없습니다.')
            if target[0] == 'owner' or (store.ROLES[target[0]] >= store.ROLES[session['role']] and user_id != session['user_id']):
                raise HTTPException(403, '이 팀원은 내보낼 수 없습니다.')
            db.execute('DELETE FROM members WHERE workspace_id=? AND user_id=?', (session['workspace_id'], user_id))
            db.execute('DELETE FROM sessions WHERE user_id=? AND workspace_id=?', (user_id, session['workspace_id']))
        return {'ok': True}

    @api.get('/invites/preview/{token}')
    def preview_invite(token: str):
        with store.connect() as db:
            found = db.execute('''SELECT i.email, i.role, w.name AS workspace FROM invites i JOIN workspaces w ON w.id=i.workspace_id
                WHERE i.token_hash=? AND i.accepted_at IS NULL AND i.revoked=0 AND i.expires_at>?''',
                               (hash_token(token), store.now())).fetchone()
            if not found:
                raise HTTPException(404, '만료되었거나 취소된 초대입니다.')
            exists = bool(db.execute('SELECT 1 FROM users WHERE email=?', (found['email'],)).fetchone())
        return {**store.row(found), 'role_label': store.ROLE_LABELS[found['role']], 'has_account': exists}

    @api.post('/invites/accept')
    def accept_invite(body: AcceptIn, request: Request, response: Response):
        csrf(request)
        from backend.console_api import COOKIE
        with store.connect() as db:
            invite = db.execute('''SELECT * FROM invites WHERE token_hash=? AND accepted_at IS NULL AND revoked=0 AND expires_at>?''',
                                (hash_token(body.token), store.now())).fetchone()
            if not invite:
                raise HTTPException(404, '만료되었거나 취소된 초대입니다.')
            session = store.session_for(db, request.cookies.get(COOKIE))
            user = db.execute('SELECT * FROM users WHERE email=?', (invite['email'],)).fetchone()
            if user:
                if not session or session['user_id'] != user['id']:
                    raise HTTPException(401, f"{invite['email']} 계정으로 로그인한 뒤 초대를 수락해 주세요.")
                user_id = user['id']
            else:
                if not body.name or not body.password:
                    raise HTTPException(422, '이름과 8자 이상 비밀번호를 입력해 주세요.')
                user_id = store.create_user(db, invite['email'], body.name, body.password)
            store.add_member(db, invite['workspace_id'], user_id, invite['role'], body.title.strip())
            db.execute('UPDATE invites SET accepted_at=? WHERE id=?', (store.now(), invite['id']))
            token = store.create_session(db, user_id, invite['workspace_id'])
        set_cookie(response, request, token)
        return {'ok': True}

    # ---------- SSH keys ----------
    @api.get('/ssh-keys')
    def ssh_keys(session=Depends(ADMIN)):
        with store.connect() as db:
            return [store.row(r) for r in db.execute('''SELECT k.id, k.name, k.public_key, k.fingerprint, k.created_at,
                (SELECT COUNT(*) FROM servers s JOIN clusters c ON c.id=s.cluster_id WHERE s.ssh_key_id=k.id) AS servers
                FROM ssh_keys k WHERE k.workspace_id=? ORDER BY k.id DESC''', (session['workspace_id'],))]

    @api.post('/ssh-keys')
    def add_ssh_key(body: KeyIn, session=Depends(ADMIN)):
        comment = f"qless-{session['workspace_id']}-{body.name.strip().replace(' ', '-')}"
        try:
            pem, public = (secrets_store.load_ssh_key(body.private_key.strip(), comment) if body.private_key
                           else secrets_store.generate_ssh_key(comment))
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        with store.connect() as db:
            key_id = db.execute('''INSERT INTO ssh_keys (workspace_id,name,public_key,fingerprint,private_key_enc,created_by,created_at)
                VALUES (?,?,?,?,?,?,?)''', (session['workspace_id'], body.name.strip(), public, secrets_store.fingerprint(public),
                                            secrets_store.encrypt(pem), session['user_id'], store.now())).lastrowid
        return {'id': key_id, 'public_key': public, 'fingerprint': secrets_store.fingerprint(public),
                'install': f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo '{public}' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"}

    @api.delete('/ssh-keys/{key_id}')
    def delete_ssh_key(key_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            db.execute('''UPDATE servers SET ssh_key_id=NULL WHERE ssh_key_id=? AND cluster_id IN
                (SELECT id FROM clusters WHERE workspace_id=?)''', (key_id, session['workspace_id']))
            db.execute('DELETE FROM ssh_keys WHERE id=? AND workspace_id=?', (key_id, session['workspace_id']))
        return {'ok': True}

    # ---------- job logs & cancel ----------
    @api.get('/jobs/{job_id}/logs')
    def job_logs(job_id: int, after: int = 0, session=Depends(VIEW)):
        with store.connect() as db:
            if not db.execute('SELECT 1 FROM jobs WHERE id=? AND workspace_id=?', (job_id, session['workspace_id'])).fetchone():
                raise HTTPException(404, '작업을 찾을 수 없습니다.')
            rows = [store.row(r) for r in db.execute('''SELECT id, at, server, stream, line FROM job_logs
                WHERE job_id=? AND id>? ORDER BY id LIMIT 800''', (job_id, after))]
        return {'lines': rows, 'last': rows[-1]['id'] if rows else after}

    @api.post('/jobs/{job_id}/cancel')
    def cancel_job(job_id: int, session=Depends(OPERATE)):
        from backend.console_api import job_tasks
        with store.connect() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND workspace_id=? AND status IN ('queued','running')",
                              (job_id, session['workspace_id'])).fetchone():
                raise HTTPException(409, '진행 중인 작업이 아닙니다.')
        task = job_tasks.get(job_id)
        if task and not task.done():
            task.cancel()
        return {'ok': True}

    # ---------- notification channels ----------
    @api.post('/ops-reports')
    def start_ops_report(body: OpsReportIn, session=Depends(VIEW)):
        """Starts an operating-DB PDF in the background (it can take minutes on a busy server); poll, then download.
        Real QLess records only for accounts allowed to load that cluster."""
        from backend.console_api import qless_preset_allowed
        if body.source == 'local' and not qless_preset_allowed(session['email']):
            raise HTTPException(403, '실제 운영 기록 보고서는 QLess 운영 클러스터 권한이 있는 계정만 만들 수 있습니다. 예시 데이터로 만들어 보세요.')
        try:
            from backend import monitoring_local
            import backend.monitoring_pdf  # noqa: F401  (fail early when reportlab is missing)
        except ImportError:
            raise HTTPException(503, 'PDF 구성 요소(reportlab)가 서버에 설치되지 않았습니다.') from None
        try:
            request = monitoring_local.ReportRequest(source=body.source, period=body.period, header=body.header)
        except ValueError:
            raise HTTPException(422, '보고서 머리글 값이 너무 깁니다.') from None
        with ops_lock:
            expire_ops_reports()
            if any(j['workspace_id'] == session['workspace_id'] and j['status'] == 'running' for j in ops_reports.values()):
                raise HTTPException(429, '이미 만들고 있는 보고서가 있습니다. 끝난 뒤 다시 시도해 주세요.')
            if sum(j['status'] == 'running' for j in ops_reports.values()) >= OPS_REPORT_PARALLEL:
                raise HTTPException(429, '다른 보고서를 만드는 중입니다. 잠시 후 다시 시도해 주세요.')
            window = rate_windows[('ops-pdf', session['workspace_id'])]
            while window and window[0] < time.time() - 600:
                window.popleft()
            if len(window) >= 10:
                raise HTTPException(429, '보고서는 10분에 10번까지 만들 수 있습니다. 잠시 후 다시 시도해 주세요.')
            window.append(time.time())
            report_id = secrets.token_urlsafe(16)
            ops_reports[report_id] = {'workspace_id': session['workspace_id'], 'status': 'running', 'started': time.time(),
                                      'source': body.source, 'period': body.period, 'pdf': None, 'error': None}
        threading.Thread(target=run_ops_report, args=(report_id, request), daemon=True).start()
        return {'id': report_id, 'status': 'running'}

    def own_report(report_id, session):
        with ops_lock:
            expire_ops_reports()
            job = ops_reports.get(report_id)
        if not job or job['workspace_id'] != session['workspace_id']:
            raise HTTPException(404, '보고서를 찾을 수 없습니다. 다시 만들어 주세요.')
        return job

    @api.get('/ops-reports/{report_id}')
    def ops_report_status(report_id: str, session=Depends(VIEW)):
        job = own_report(report_id, session)
        return {'id': report_id, 'status': job['status'], 'error': job['error'], 'elapsed': round(time.time() - job['started'])}

    @api.get('/ops-reports/{report_id}/pdf')
    def ops_report_pdf(report_id: str, session=Depends(VIEW)):
        job = own_report(report_id, session)
        if job['status'] != 'done':
            raise HTTPException(409, '보고서가 아직 준비되지 않았습니다.')
        name = f"qless-ops-{job['period']}-{job['source']}.pdf"
        return Response(job['pdf'], media_type='application/pdf', headers={
            'Cache-Control': 'no-store', 'Content-Disposition': f'attachment; filename="{name}"'})

    @api.get('/mail')
    def mail_status(session=Depends(OWNER)):
        return mail.status()

    @api.post('/mail/test')
    async def mail_test(body: MailTestIn, session=Depends(OWNER)):
        if not mail.available():
            raise HTTPException(409, '메일 발송 서버(SMTP)가 설정되지 않았습니다. 서버의 console.env에 AICAP_SMTP_* 값을 넣고 재시작해 주세요.')
        to = (body.to or session['email']).strip()
        if not mail.EMAIL.match(to):
            raise HTTPException(422, '받는 메일 주소가 올바르지 않습니다.')
        window = rate_windows[('mail-test', session['workspace_id'])]
        while window and window[0] < time.time() - 600:
            window.popleft()
        if len(window) >= 5:
            raise HTTPException(429, '테스트 메일은 10분에 5통까지 보낼 수 있습니다.')
        window.append(time.time())
        subject, text, rich = mail.test_message(session['workspace'], session.get('name') or session['email'])
        try:
            await mail.send_async(to, subject, text, rich)
        except mail.MailError as error:
            raise HTTPException(502, str(error)) from None
        return {'status': 'sent', 'to': to}

    @api.get('/channels')
    def channels(session=Depends(VIEW)):
        with store.connect() as db:
            rows = [store.row(r) for r in db.execute('''SELECT id, kind, name, target_hint, min_severity, enabled, created_at
                FROM channels WHERE workspace_id=? ORDER BY id''', (session['workspace_id'],))]
            for row in rows:
                last = db.execute('SELECT at, status, detail FROM deliveries WHERE channel_id=? ORDER BY id DESC LIMIT 1',
                                  (row['id'],)).fetchone()
                row['last_delivery'] = store.row(last)
        return {'channels': rows, 'kinds': notify.KINDS, 'email_available': bool(notify.smtp_config())}

    @api.post('/channels')
    def add_channel(body: ChannelIn, session=Depends(ADMIN)):
        try:
            target, hint = notify.validate(body.kind, {'url': body.url, 'to': body.to})
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        with store.connect() as db:
            if db.execute('SELECT COUNT(*) FROM channels WHERE workspace_id=?', (session['workspace_id'],)).fetchone()[0] >= 20:
                raise HTTPException(422, '알림 채널은 20개까지 만들 수 있습니다.')
            channel_id = db.execute('''INSERT INTO channels (workspace_id,kind,name,target_enc,target_hint,min_severity,created_at)
                VALUES (?,?,?,?,?,?,?)''', (session['workspace_id'], body.kind, body.name.strip(),
                                            secrets_store.encrypt(json.dumps(target)), hint, body.min_severity,
                                            store.now())).lastrowid
        return {'id': channel_id, 'target_hint': hint}

    @api.patch('/channels/{channel_id}')
    def patch_channel(channel_id: int, body: ChannelPatch, session=Depends(ADMIN)):
        with store.connect() as db:
            for key, value in body.model_dump(exclude_unset=True).items():
                db.execute(f'UPDATE channels SET {key}=? WHERE id=? AND workspace_id=?',
                           (int(value) if isinstance(value, bool) else value, channel_id, session['workspace_id']))
        return {'ok': True}

    @api.delete('/channels/{channel_id}')
    def delete_channel(channel_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            db.execute('DELETE FROM channels WHERE id=? AND workspace_id=?', (channel_id, session['workspace_id']))
        return {'ok': True}

    @api.post('/channels/{channel_id}/test')
    async def test_channel(channel_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            channel = store.row(db.execute('SELECT * FROM channels WHERE id=? AND workspace_id=?',
                                           (channel_id, session['workspace_id'])).fetchone())
        if not channel:
            raise HTTPException(404, '채널을 찾을 수 없습니다.')
        alert = {'id': None, 'severity': 'info', 'title': '알림 채널 테스트',
                 'message': f"{session['workspace']}의 QLess 알림이 이 채널로 전달됩니다.",
                 'cluster_name': None, 'server_name': None, 'created_at': store.now()}
        status, detail = await notify.send_to_channel(channel, alert, engine.client())
        if status != 'sent':
            raise HTTPException(502, f'발송 실패: {detail}')
        return {'status': status, 'detail': detail}

    @api.get('/channels/{channel_id}/deliveries')
    def deliveries(channel_id: int, session=Depends(VIEW)):
        with store.connect() as db:
            if not db.execute('SELECT 1 FROM channels WHERE id=? AND workspace_id=?', (channel_id, session['workspace_id'])).fetchone():
                raise HTTPException(404, '채널을 찾을 수 없습니다.')
            return [store.row(r) for r in db.execute('''SELECT d.at, d.status, d.detail, a.title FROM deliveries d
                LEFT JOIN alerts a ON a.id=d.alert_id WHERE d.channel_id=? ORDER BY d.id DESC LIMIT 20''', (channel_id,))]

    # ---------- API keys ----------
    @api.get('/api-keys')
    def api_keys(session=Depends(ADMIN)):
        month = month_prefix()
        with store.connect() as db:
            rows = [store.row(r) for r in db.execute('''SELECT k.id, k.name, k.prefix, k.cluster_id, c.name AS cluster_name,
                k.rpm_limit, k.monthly_limit, k.created_at, k.last_used_at, k.revoked_at,
                COALESCE((SELECT SUM(requests) FROM api_usage u WHERE u.key_id=k.id AND u.day LIKE ?), 0) AS month_requests,
                COALESCE((SELECT SUM(output_tokens) FROM api_usage u WHERE u.key_id=k.id AND u.day LIKE ?), 0) AS month_tokens
                FROM api_keys k LEFT JOIN clusters c ON c.id=k.cluster_id WHERE k.workspace_id=? ORDER BY k.id DESC''',
                                                  (f'{month}%', f'{month}%', session['workspace_id']))]
            for row in rows:
                row['daily'] = [store.row(r) for r in db.execute('''SELECT day, requests, failed, output_tokens FROM api_usage
                    WHERE key_id=? ORDER BY day DESC LIMIT 14''', (row['id'],))][::-1]
        return rows

    @api.post('/api-keys')
    def create_api_key(body: ApiKeyIn, session=Depends(ADMIN)):
        with store.connect() as db:
            if not store.cluster(db, session['workspace_id'], body.cluster_id):
                raise HTTPException(404, '클러스터를 찾을 수 없습니다.')
            token = 'qls_' + secrets.token_urlsafe(30)
            key_id = db.execute('''INSERT INTO api_keys (workspace_id,cluster_id,name,prefix,key_hash,rpm_limit,monthly_limit,created_by,created_at)
                VALUES (?,?,?,?,?,?,?,?,?)''', (session['workspace_id'], body.cluster_id, body.name.strip(), token[:10],
                                                hash_token(token), body.rpm_limit, body.monthly_limit, session['user_id'],
                                                store.now())).lastrowid
        return {'id': key_id, 'key': token, 'prefix': token[:10]}

    @api.delete('/api-keys/{key_id}')
    def revoke_api_key(key_id: int, session=Depends(ADMIN)):
        with store.connect() as db:
            db.execute('UPDATE api_keys SET revoked_at=? WHERE id=? AND workspace_id=? AND revoked_at IS NULL',
                       (store.now(), key_id, session['workspace_id']))
        return {'ok': True}

    return api


def gateway_router():
    """OpenAI-compatible endpoint for customer services: Authorization: Bearer qls_..."""
    api = APIRouter(prefix='/api/gateway/v1', include_in_schema=False)

    def key_for(request):
        header = request.headers.get('authorization', '')
        if not header.startswith('Bearer qls_'):
            raise HTTPException(401, {'error': {'message': 'API 키가 필요합니다 (Authorization: Bearer qls_...)', 'type': 'auth'}})
        with store.connect() as db:
            key = store.row(db.execute('SELECT * FROM api_keys WHERE key_hash=? AND revoked_at IS NULL',
                                       (hash_token(header[7:].strip()),)).fetchone())
        if not key:
            raise HTTPException(401, {'error': {'message': '유효하지 않거나 폐기된 API 키입니다.', 'type': 'auth'}})
        return key

    def check_limits(key):
        window = rate_windows[key['id']]
        now = time.monotonic()
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= key['rpm_limit']:
            raise HTTPException(429, {'error': {'message': f"분당 요청 한도({key['rpm_limit']}건)를 넘었습니다.", 'type': 'rate_limit'}},
                                headers={'Retry-After': str(max(1, int(60 - (now - window[0]))))})
        with store.connect() as db:
            used = db.execute('SELECT COALESCE(SUM(requests),0) FROM api_usage WHERE key_id=? AND day LIKE ?',
                              (key['id'], f'{month_prefix()}%')).fetchone()[0]
        if used >= key['monthly_limit']:
            raise HTTPException(429, {'error': {'message': f"이번 달 요청 한도({key['monthly_limit']:,}건)를 모두 썼습니다.", 'type': 'quota'}})
        window.append(now)

    def record(key, ok, tokens):
        day = time.strftime('%Y-%m-%d')
        with store.connect() as db:
            db.execute('''INSERT INTO api_usage (key_id,day,requests,failed,output_tokens) VALUES (?,?,1,?,?)
                ON CONFLICT(key_id,day) DO UPDATE SET requests=requests+1, failed=failed+excluded.failed,
                output_tokens=output_tokens+excluded.output_tokens''', (key['id'], day, int(not ok), tokens or 0))
            db.execute('UPDATE api_keys SET last_used_at=? WHERE id=?', (store.now(), key['id']))

    @api.get('/models')
    def models(request: Request):
        key = key_for(request)
        with store.connect() as db:
            cluster = store.row(db.execute('SELECT * FROM clusters WHERE id=?', (key['cluster_id'],)).fetchone())
        return {'object': 'list', 'data': [{'id': cluster['model'], 'object': 'model', 'owned_by': 'qless'}] if cluster else []}

    @api.post('/chat/completions')
    async def completions(request: Request):
        key = key_for(request)
        try:
            body = await request.json()
            messages = body['messages']
            if not isinstance(messages, list):
                raise TypeError
            prompt = '\n'.join(str(m.get('content', '')) for m in messages if isinstance(m, dict))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, {'error': {'message': 'messages 배열이 필요합니다.', 'type': 'invalid_request'}}) from None
        if not prompt.strip() or len(prompt) > 8000:
            raise HTTPException(400, {'error': {'message': '질문은 1~8000자여야 합니다.', 'type': 'invalid_request'}})
        check_limits(key)  # malformed requests are rejected before they use the quota
        max_tokens = max(1, min(int(body.get('max_tokens') or 256), 2048))
        with store.connect() as db:
            cluster = store.row(db.execute('SELECT * FROM clusters WHERE id=?', (key['cluster_id'],)).fetchone())
        if not cluster or cluster['status'] not in ('active', 'degraded'):
            raise HTTPException(503, {'error': {'message': '연결된 클러스터가 운영 중이 아닙니다.', 'type': 'unavailable'}})
        try:
            result = await engine.dispatch(cluster['workspace_id'], cluster['id'], prompt, source='api', max_tokens=max_tokens)
        except RuntimeError as error:
            record(key, False, 0)
            raise HTTPException(503, {'error': {'message': str(error), 'type': 'unavailable'}}) from None
        ok = result['status'] == 'completed'
        record(key, ok, result.get('output_tokens'))
        if not ok:
            raise HTTPException(502, {'error': {'message': result.get('answer') or '모델 서버 오류', 'type': 'upstream'}})
        headers = {'X-QLess-Server': str(result.get('server') or ''), 'X-QLess-Policy': str(result.get('policy') or '')}
        return Response(json.dumps({
            'id': 'qls-' + secrets.token_hex(8), 'object': 'chat.completion', 'created': int(time.time()),
            'model': cluster['model'],
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': result['answer']}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': None, 'completion_tokens': result.get('output_tokens'), 'total_tokens': None},
            'qless': {'server': result.get('server'), 'reason': result.get('reason'), 'latency_ms': result.get('latency_ms'),
                      'simulated': result.get('simulated')}}, ensure_ascii=False), media_type='application/json', headers=headers)

    return api
