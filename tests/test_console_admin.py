import asyncio
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import console_admin, console_api, console_engine as engine, console_notify as notify
from backend import console_secrets, console_store as store

H = {'X-QLess-Console': '1'}


class Base(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(store, 'DB_PATH', folder / 'console.db'))
        self.enterContext(patch.dict(os.environ, {'AICAP_CONSOLE_SECRET_FILE': str(folder / 'console.key')}))
        self.enterContext(patch.object(engine, 'SIM_SPEED', 0.001))
        console_secrets._fernet = None
        engine.states.clear()
        engine.failures.clear()
        engine.http_client = None
        engine.monitor_task = engine.notify_task = None
        console_api.failures.clear()
        console_admin.rate_windows.clear()
        console_admin.ops_reports.clear()
        self.app = FastAPI()
        self.app.include_router(console_api.router())
        self.app.include_router(console_api.gateway_router())
        self.client = self.enterContext(TestClient(self.app))

    def tearDown(self):
        engine.monitor_task = engine.notify_task = None
        engine.http_client = None
        console_secrets._fernet = None

    def signup(self, client=None, email='owner@example.com'):
        client = client or self.client
        r = client.post('/api/console/auth/signup', headers=H, json={'email': email, 'password': 'owner-pass-1',
                                                                     'name': '대표', 'company': '고객사', 'title': '팀장'})
        self.assertEqual(r.status_code, 200, r.text)

    def wait_job(self, job_id):
        for _ in range(400):
            job = self.client.get(f'/api/console/jobs/{job_id}').json()
            if job['status'] in ('succeeded', 'failed', 'cancelled'):
                return job
            time.sleep(.02)
        self.fail('job did not finish')


class TeamTests(Base):
    def test_invite_roles_and_permissions(self):
        self.signup()
        invite = self.client.post('/api/console/invites', headers=H, json={'email': 'viewer@example.com', 'role': 'viewer'}).json()
        guest = self.enterContext(TestClient(self.app))
        preview = guest.get(f"/api/console/invites/preview/{invite['token']}").json()
        self.assertEqual((preview['workspace'], preview['role'], preview['has_account']), ('고객사', 'viewer', False))
        self.assertEqual(guest.post('/api/console/invites/accept', headers=H, json={'token': invite['token'], 'name': '열람', 'password': 'short'}).status_code, 422)
        self.assertEqual(guest.post('/api/console/invites/accept', headers=H, json={'token': invite['token'], 'name': '열람', 'password': 'viewer-pass-1'}).status_code, 200)
        me = guest.get('/api/console/me').json()
        self.assertEqual((me['user']['role'], me['user']['workspace']), ('viewer', '고객사'))
        # viewers read, but cannot operate or administer
        self.assertEqual(guest.get('/api/console/clusters').status_code, 200)
        self.assertEqual(guest.post('/api/console/clusters/preset/demo', headers=H).status_code, 403)
        self.assertEqual(guest.post('/api/console/documents-samples', headers=H).status_code, 403)
        self.assertEqual(guest.get('/api/console/api-keys').status_code, 403)
        self.assertEqual(guest.post('/api/console/invites', headers=H, json={'email': 'x@example.com'}).status_code, 403)
        # the invite is single-use
        self.assertEqual(guest.post('/api/console/invites/accept', headers=H, json={'token': invite['token'], 'name': 'x', 'password': 'another-pass'}).status_code, 404)
        # promote to operator: now chat-level actions work but cluster admin does not
        viewer_id = next(m['id'] for m in self.client.get('/api/console/members').json()['members'] if m['role'] == 'viewer')
        self.assertEqual(self.client.patch(f'/api/console/members/{viewer_id}', headers=H, json={'role': 'operator'}).status_code, 200)
        self.assertEqual(guest.post('/api/console/documents-samples', headers=H).status_code, 200)
        self.assertEqual(guest.post('/api/console/clusters/preset/demo', headers=H).status_code, 403)
        # an operator cannot see pending invites or remove people
        self.assertEqual(guest.get('/api/console/members').json()['invites'], [])
        owner_id = next(m['id'] for m in self.client.get('/api/console/members').json()['members'] if m['role'] == 'owner')
        self.assertEqual(guest.delete(f'/api/console/members/{owner_id}', headers=H).status_code, 403)
        # removing a member ends their session immediately
        self.assertEqual(self.client.delete(f'/api/console/members/{viewer_id}', headers=H).status_code, 200)
        self.assertEqual(guest.get('/api/console/me').status_code, 401)

    def test_existing_user_joins_second_workspace_and_switches(self):
        self.signup()
        other = self.enterContext(TestClient(self.app))
        self.signup(other, 'second@example.com')
        token = self.client.post('/api/console/invites', headers=H, json={'email': 'second@example.com', 'role': 'admin'}).json()['token']
        anonymous = self.enterContext(TestClient(self.app))
        self.assertEqual(anonymous.post('/api/console/invites/accept', headers=H, json={'token': token}).status_code, 401)
        self.assertEqual(other.post('/api/console/invites/accept', headers=H, json={'token': token}).status_code, 200)
        spaces = other.get('/api/console/workspaces').json()
        self.assertEqual(len(spaces), 2)
        self.assertEqual(other.get('/api/console/me').json()['user']['role'], 'admin')
        mine = next(w for w in spaces if w['role'] == 'owner')
        other.post('/api/console/workspaces/switch', headers=H, json={'workspace_id': mine['id']})
        self.assertEqual(other.get('/api/console/me').json()['user']['role'], 'owner')
        self.assertEqual(other.post('/api/console/workspaces/switch', headers=H, json={'workspace_id': 999}).status_code, 404)

    def test_last_owner_cannot_be_demoted(self):
        self.signup()
        me = self.client.get('/api/console/me').json()['user']
        self.assertEqual(self.client.patch(f"/api/console/members/{me['user_id']}", headers=H, json={'role': 'admin'}).status_code, 409)


class SignupHardeningTests(Base):
    def test_honeypot_policy_and_ip_limit(self):
        body = {'email': 'a@example.com', 'password': 'password-1', 'name': 'a', 'company': 'c'}
        self.assertEqual(self.client.post('/api/console/auth/signup', headers=H, json={**body, 'website': 'http://spam'}).status_code, 422)
        with patch.object(console_api, 'SIGNUPS_PER_IP', 2):
            for i in range(2):
                fresh = self.enterContext(TestClient(self.app))
                self.assertEqual(fresh.post('/api/console/auth/signup', headers=H, json={**body, 'email': f'u{i}@example.com'}).status_code, 200)
            self.assertEqual(self.client.post('/api/console/auth/signup', headers=H, json={**body, 'email': 'u9@example.com'}).status_code, 429)
        with patch.object(console_api, 'SIGNUP_POLICY', 'invite'):
            r = self.client.post('/api/console/auth/signup', headers=H, json={**body, 'email': 'z@example.com'})
            self.assertEqual(r.status_code, 403)
            self.assertEqual(self.client.get('/api/console/auth/config').json()['signup'], 'invite')

    def test_allowlisted_email_can_sign_up_while_invite_only(self):
        body = {'password': 'password-1', 'name': 'o', 'company': 'c'}
        with patch.object(console_api, 'SIGNUP_POLICY', 'invite'),                 patch.dict(os.environ, {'AICAP_CONSOLE_SIGNUP_ALLOW': 'Owner@Example.com, second@example.com'}):
            self.assertTrue(self.client.get('/api/console/auth/config').json()['owner_setup'])
            self.assertEqual(self.client.post('/api/console/auth/signup', headers=H, json={**body, 'email': 'other@example.com'}).status_code, 403)
            self.assertEqual(self.client.post('/api/console/auth/signup', headers=H, json={**body, 'email': 'owner@example.com'}).status_code, 200)
            self.assertFalse(self.client.get('/api/console/auth/config').json()['owner_setup'])

    def test_secure_cookie_behind_trusted_proxy(self):
        # The TestClient peer is not a trusted proxy, so a forged X-Forwarded-Proto must not change anything…
        r = self.client.post('/api/console/auth/signup', headers={**H, 'X-Forwarded-Proto': 'https'},
                             json={'email': 'p@example.com', 'password': 'password-1', 'name': 'p', 'company': 'c'})
        self.assertNotIn('secure', r.headers['set-cookie'].lower())
        # …while the deployment setting turns Secure on.
        with patch.dict(os.environ, {'AICAP_CONSOLE_SECURE_COOKIE': '1'}):
            r = self.client.post('/api/console/auth/login', headers=H, json={'email': 'p@example.com', 'password': 'password-1'})
        self.assertIn('secure', r.headers['set-cookie'].lower())
        self.assertIn('samesite=strict', r.headers['set-cookie'].lower())

    def test_untrusted_forwarded_headers_are_ignored(self):
        class Req:
            client = type('C', (), {'host': '203.0.113.9'})()
            headers = {'x-forwarded-for': '1.2.3.4', 'x-forwarded-proto': 'https'}
            url = type('U', (), {'scheme': 'http'})()
        self.assertEqual(console_api.client_ip(Req), '203.0.113.9')
        self.assertFalse(console_api.is_https(Req))
        Req.client = type('C', (), {'host': '127.0.0.1'})()
        self.assertEqual(console_api.client_ip(Req), '1.2.3.4')
        self.assertTrue(console_api.is_https(Req))

    def test_qless_preset_allowlist(self):
        with patch.dict(os.environ, {'AICAP_CONSOLE_QLESS_PRESET': 'ops@example.com'}):
            self.signup()
            self.assertFalse(self.client.get('/api/console/me').json()['qless_preset'])
            self.assertEqual(self.client.post('/api/console/clusters/preset/qless', headers=H).status_code, 403)
        self.assertTrue(console_api.qless_preset_allowed('anyone@example.com'))


class SshKeyAndInstallTests(Base):
    def setUp(self):
        super().setUp()
        self.signup()

    def test_generated_key_is_encrypted_and_never_returned(self):
        created = self.client.post('/api/console/ssh-keys', headers=H, json={'name': '배포 키'}).json()
        self.assertTrue(created['public_key'].startswith('ssh-ed25519 '))
        self.assertIn(created['public_key'], created['install'])
        listed = self.client.get('/api/console/ssh-keys').json()
        self.assertNotIn('PRIVATE', json.dumps(listed))
        with store.connect() as db:
            stored = db.execute('SELECT private_key_enc FROM ssh_keys').fetchone()[0]
        self.assertNotIn('PRIVATE', stored)
        self.assertIn('OPENSSH PRIVATE KEY', console_secrets.decrypt(stored))
        bad = self.client.post('/api/console/ssh-keys', headers=H, json={'name': 'x', 'private_key': 'not a key'})
        self.assertEqual(bad.status_code, 422)
        pem, _ = console_secrets.generate_ssh_key('t')
        uploaded = self.client.post('/api/console/ssh-keys', headers=H, json={'name': 'upload', 'private_key': pem}).json()
        self.assertTrue(uploaded['fingerprint'].startswith('SHA256:'))

    def cluster_with_keys(self):
        key = self.client.post('/api/console/ssh-keys', headers=H, json={'name': 'k'}).json()
        cluster = self.client.post('/api/console/clusters', headers=H, json={'name': '실서버', 'model': 'm', 'policy': 'round_robin'}).json()
        url = f"/api/console/clusters/{cluster['id']}/servers"
        self.client.post(url, headers=H, json={'name': 'lb', 'host': '10.0.0.1', 'role': 'lb', 'ssh_key_id': key['id'], 'endpoint': 'http://10.0.0.1:18823'})
        self.client.post(url, headers=H, json={'name': 'gpu', 'host': '10.0.0.2', 'gpu': 'L4', 'ssh_key_id': key['id']})
        return cluster

    def test_real_install_requires_ssh_switch_and_keys(self):
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        url = f"/api/console/clusters/{cluster['id']}/deploy"
        with patch.object(engine, 'SSH_ENABLED', False):
            self.assertEqual(self.client.post(url, headers=H, json={'real': True}).status_code, 422)
        with patch.object(engine, 'SSH_ENABLED', True):
            r = self.client.post(url, headers=H, json={'real': True})
            self.assertEqual(r.status_code, 422)
            self.assertIn('SSH 키가 지정되지 않은 서버', r.json()['detail'])

    def test_real_install_streams_logs_and_switches_to_installed_gateway(self):
        cluster = self.cluster_with_keys()
        ran = []

        async def fake_run(workspace_id, server, pem, script, on_line, timeout=0):
            ran.append((server['name'], script.splitlines()[0][:40]))
            self.assertIn('PRIVATE KEY', pem)
            on_line('stdout', f"{server['name']} 실행")
            if 'gateway.json' in script and 'QLESS_CONFIG_EOF' in script:
                self.assertIn('"token":', script)
            return 0

        def gateway(request):
            self.assertTrue(request.headers['authorization'].startswith('Bearer '))
            if request.url.path == '/v1/chat/completions':
                return httpx.Response(200, headers={'X-QLess-Server': 'gpu', 'X-QLess-Reason': 'round robin'},
                                      json={'choices': [{'message': {'content': '설치된 게이트웨이 응답'}}], 'usage': {'completion_tokens': 5}})
            return httpx.Response(200, json={'workers': [{'name': 'gpu', 'healthy': True, 'inflight': 0}]})
        engine.http_client = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        with patch.object(engine, 'SSH_ENABLED', True), patch('backend.console_ssh.run_script', fake_run), \
                patch('backend.console_ssh.host_fingerprint', lambda *a: 'SHA256:test'):
            job_id = self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'real': True}).json()['job_id']
            job = self.wait_job(job_id)
        self.assertEqual(job['status'], 'succeeded', job['steps'])
        self.assertTrue(all(s.get('real') for s in job['steps'][:-1]))
        self.assertNotIn('"token":', json.dumps(job, ensure_ascii=False))
        self.assertEqual(len(ran), 10)
        logs = self.client.get(f'/api/console/jobs/{job_id}/logs').json()['lines']
        self.assertTrue(any(l['line'] == 'gpu 실행' for l in logs))
        self.assertTrue(any('호스트 키 지문 SHA256:test' in l['line'] for l in logs))
        later = self.client.get(f"/api/console/jobs/{job_id}/logs?after={logs[-1]['id']}").json()
        self.assertEqual(later['lines'], [])
        view = next(c for c in self.client.get('/api/console/clusters').json() if c['id'] == cluster['id'])
        self.assertEqual((view['gateway_kind'], view['gateway_url']), ('remote', 'http://10.0.0.1:18823'))
        self.assertNotIn('gateway_token_enc', view)
        worker = next(s for s in view['servers'] if s['name'] == 'gpu')
        self.assertEqual((worker['endpoint'], worker['host_fingerprint']), ('http://10.0.0.2:8000', 'SHA256:test'))
        answer = self.client.post(f"/api/console/clusters/{cluster['id']}/chat", headers=H, json={'prompt': '안녕'}).json()
        self.assertEqual((answer['server'], answer['answer']), ('gpu', '설치된 게이트웨이 응답'))

    def test_failed_step_stops_and_cancel_marks_job(self):
        cluster = self.cluster_with_keys()

        async def failing(workspace_id, server, pem, script, on_line, timeout=0):
            on_line('stderr', 'nvidia-smi가 없습니다.')
            return 4 if 'nvidia-smi' in script else 0

        with patch.object(engine, 'SSH_ENABLED', True), patch('backend.console_ssh.run_script', failing), \
                patch('backend.console_ssh.host_fingerprint', lambda *a: None):
            job = self.wait_job(self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'real': True}).json()['job_id'])
        self.assertEqual(job['status'], 'failed')
        failed = next(s for s in job['steps'] if s['status'] == 'failed')
        self.assertEqual((failed['key'], failed['detail']), ('gpu', 'nvidia-smi가 없습니다.'))

        async def slow(workspace_id, server, pem, script, on_line, timeout=0):
            await asyncio.sleep(30)
            return 0

        with patch.object(engine, 'SSH_ENABLED', True), patch('backend.console_ssh.run_script', slow):
            job_id = self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'real': True}).json()['job_id']
            time.sleep(.3)
            self.assertEqual(self.client.post(f'/api/console/jobs/{job_id}/cancel', headers=H).status_code, 200)
            job = self.wait_job(job_id)
        self.assertEqual(job['status'], 'cancelled')
        self.assertTrue(all(s['status'] == 'cancelled' for s in job['steps']))
        self.assertEqual(self.client.post(f'/api/console/jobs/{job_id}/cancel', headers=H).status_code, 409)


class InstallScriptTests(TestCase):
    def test_scripts_are_valid_bash_and_hide_secrets_in_display(self):
        import shutil
        import subprocess
        from backend import console_install as install
        cluster = {'model': "Qwen/Qwen2.5-0.5B-Instruct", 'max_per_server': 4, 'policy': 'round_robin', 'lb_server_id': 1, 'gateway_kind': 'builtin'}
        worker = {'id': 2, 'name': 'gpu', 'host': '10.0.0.2', 'endpoint': None, 'weight': 1, 'gpu': 'L4', 'gpu_count': 1,
                  'role': 'worker', 'preinstalled': 0, 'ssh_user': 'u', 'ssh_port': 22}
        lb = {'id': 1, 'name': 'lb', 'host': '10.0.0.1', 'role': 'lb', 'preinstalled': 0, 'ssh_user': 'u', 'ssh_port': 22, 'endpoint': None}
        scripts = engine.real_scripts(cluster, [lb, worker], 'secret-token-value')
        self.assertIn('secret-token-value', scripts[(1, 'config')])
        bash = shutil.which('bash')
        if bash:
            for (server_id, key), script in scripts.items():
                result = subprocess.run([bash, '-n'], input=script.encode(), capture_output=True)
                self.assertEqual(result.returncode, 0, f'{key}: {result.stderr.decode()[:300]}')
        steps = engine.plan_steps(cluster, [lb, worker], real=True)
        shown = json.dumps(steps, ensure_ascii=False)
        self.assertNotIn('secret-token-value', shown)
        self.assertNotIn('import httpx', shown)            # gateway source hidden
        self.assertIn('내용 생략', shown)
        self.assertIn('exec $HOME/qless/venv/bin/vllm serve', scripts[(2, 'service')])


class ChannelTests(Base):
    def setUp(self):
        super().setUp()
        self.signup()

    def test_validation_masking_and_ssrf_guard(self):
        bad = [({'kind': 'slack', 'name': 's', 'url': 'https://example.com/x'}, '슬랙'),
               ({'kind': 'webhook', 'name': 'w', 'url': 'http://example.com/x'}, 'https'),
               ({'kind': 'email', 'name': 'e', 'to': 'ops@example.com'}, 'SMTP'),
               ({'kind': 'sms', 'name': 'm', 'url': 'https://sms.example.com/send', 'to': 'abc'}, '전화번호')]
        for body, word in bad:
            r = self.client.post('/api/console/channels', headers=H, json=body)
            self.assertEqual(r.status_code, 422, body)
            self.assertIn(word, r.json()['detail'])
        ok = self.client.post('/api/console/channels', headers=H, json={'kind': 'slack', 'name': '인프라',
                                                                         'url': 'https://hooks.slack.com/services/T/B/secretpart'}).json()
        listed = self.client.get('/api/console/channels').json()['channels'][0]
        self.assertNotIn('secretpart', json.dumps(listed))
        self.assertEqual(listed['target_hint'], ok['target_hint'])
        with self.assertRaises(RuntimeError):
            notify.resolve_public('https://127.0.0.1/hook')
        with self.assertRaises(RuntimeError):
            notify.resolve_public('https://localhost/hook')

    def test_alerts_are_delivered_by_severity(self):
        sent = []

        def hook(request):
            sent.append((str(request.url), json.loads(request.content)))
            return httpx.Response(200)
        client = httpx.AsyncClient(transport=httpx.MockTransport(hook))
        with patch.object(notify, 'resolve_public', lambda url: None):
            self.client.post('/api/console/channels', headers=H, json={'kind': 'slack', 'name': '긴급만', 'min_severity': 'critical',
                                                                        'url': 'https://hooks.slack.com/services/A/B/C'})
            self.client.post('/api/console/channels', headers=H, json={'kind': 'webhook', 'name': '전체', 'min_severity': 'info',
                                                                        'url': 'https://hooks.example.com/qless'})
            ws = self.client.get('/api/console/me').json()['user']['workspace_id']
            with store.connect() as db:
                store.add_alert(db, ws, 'job', 'info', '배포 완료', '끝났습니다')
                store.add_alert(db, ws, 'server_down', 'critical', '서버 gpu 응답 없음', '확인 필요')
            delivered = asyncio.run(notify.drain(client))
            asyncio.run(client.aclose())
        self.assertEqual(delivered, 3)
        slack = [body for url, body in sent if 'slack' in url]
        self.assertEqual(len(slack), 1)
        self.assertTrue(slack[0]['text'].startswith('[QLess 긴급] 서버 gpu 응답 없음'))
        generic = [body for url, body in sent if 'hooks.example.com' in url]
        self.assertEqual(sorted(b['severity'] for b in generic), ['critical', 'info'])
        self.assertEqual(asyncio.run(notify.drain(httpx.AsyncClient(transport=httpx.MockTransport(hook)))), 0)


class ApiKeyTests(Base):
    def setUp(self):
        super().setUp()
        self.signup()
        self.cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        job = self.client.post(f"/api/console/clusters/{self.cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()
        self.wait_job(job['job_id'])

    def test_gateway_calls_limits_usage_and_revoke(self):
        created = self.client.post('/api/console/api-keys', headers=H, json={'name': '챗봇', 'cluster_id': self.cluster['id'],
                                                                             'rpm_limit': 3, 'monthly_limit': 4}).json()
        self.assertTrue(created['key'].startswith('qls_'))
        auth = {'Authorization': f"Bearer {created['key']}"}
        body = {'messages': [{'role': 'user', 'content': '로드밸런서는 왜 필요해? 짧게'}]}
        first = self.client.post('/api/gateway/v1/chat/completions', headers=auth, json=body)
        self.assertEqual(first.status_code, 200)
        data = first.json()
        self.assertEqual(data['object'], 'chat.completion')
        self.assertTrue(data['qless']['server'])
        self.assertEqual(first.headers['x-qless-server'], data['qless']['server'])
        self.assertEqual(self.client.get('/api/gateway/v1/models', headers=auth).json()['data'][0]['id'], self.cluster['model'])
        codes = [self.client.post('/api/gateway/v1/chat/completions', headers=auth, json=body).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])  # rpm 3
        console_admin.rate_windows.clear()
        self.assertEqual(self.client.post('/api/gateway/v1/chat/completions', headers=auth, json=body).status_code, 200)
        quota = self.client.post('/api/gateway/v1/chat/completions', headers=auth, json=body)
        self.assertEqual(quota.status_code, 429)  # monthly 4 used
        self.assertIn('이번 달', json.dumps(quota.json(), ensure_ascii=False))
        usage = self.client.get('/api/console/api-keys').json()[0]
        self.assertEqual(usage['month_requests'], 4)
        self.assertNotIn('key_hash', usage)
        self.assertEqual(self.client.post('/api/gateway/v1/chat/completions', headers=auth, json={'messages': 'x'}).status_code, 400)
        self.client.delete(f"/api/console/api-keys/{created['id']}", headers=H)
        self.assertEqual(self.client.post('/api/gateway/v1/chat/completions', headers=auth, json=body).status_code, 401)
        self.assertEqual(self.client.post('/api/gateway/v1/chat/completions', json=body).status_code, 401)

    def test_key_cannot_target_another_workspace_cluster(self):
        other = self.enterContext(TestClient(self.app))
        self.signup(other, 'rival@example.com')
        r = other.post('/api/console/api-keys', headers=H, json={'name': 'x', 'cluster_id': self.cluster['id']})
        self.assertEqual(r.status_code, 404)
