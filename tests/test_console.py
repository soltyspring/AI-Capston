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

from backend import console_api, console_engine as engine, console_rag as rag, console_store as store

H = {'X-QLess-Console': '1'}


class ConsoleTestCase(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(store, 'DB_PATH', folder / 'console.db'))
        self.enterContext(patch.object(engine, 'SIM_SPEED', 0.001))
        engine.states.clear()
        engine.failures.clear()
        engine.http_client = None
        engine.monitor_task = None
        console_api.failures.clear()
        app = FastAPI()
        app.include_router(console_api.router())
        self.client = self.enterContext(TestClient(app))

    def tearDown(self):
        engine.monitor_task = None
        engine.http_client = None

    def signup(self, client=None, email='kim@example.com', company='에이아이캡'):
        client = client or self.client
        response = client.post('/api/console/auth/signup', headers=H, json={
            'email': email, 'password': 'correct-horse', 'name': '김운영', 'company': company, 'title': '인프라팀 매니저'})
        self.assertEqual(response.status_code, 200, response.text)

    def wait_job(self, job_id, client=None):
        client = client or self.client
        for _ in range(400):
            job = client.get(f'/api/console/jobs/{job_id}').json()
            if job['status'] in ('succeeded', 'failed'):
                return job
            time.sleep(.02)
        self.fail('job did not finish')

    def deployed_demo(self):
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        job = self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()
        return cluster, self.wait_job(job['job_id'])

    def health_pass(self):
        # Two checks: a server is declared down only after consecutive failures.
        for _ in range(2):
            self.assertEqual(self.client.post(f"/api/console/servers/{self.any_server}/check", headers=H).status_code, 200)


class AuthTests(ConsoleTestCase):
    def test_signup_login_logout_and_guards(self):
        self.assertEqual(self.client.get('/api/console/me').status_code, 401)
        self.signup()
        me = self.client.get('/api/console/me').json()
        self.assertEqual(me['user']['workspace'], '에이아이캡')
        self.assertEqual(me['user']['title'], '인프라팀 매니저')
        self.assertTrue(me['onboarding'][0]['done'])  # company + title filled at signup
        self.assertEqual(self.client.post('/api/console/clusters/preset/demo').status_code, 403)
        dup = self.client.post('/api/console/auth/signup', headers=H, json={
            'email': 'KIM@example.com', 'password': 'another-pass', 'name': '이', 'company': 'x'})
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(self.client.post('/api/console/auth/logout', headers=H).status_code, 200)
        self.assertEqual(self.client.get('/api/console/me').status_code, 401)
        bad = self.client.post('/api/console/auth/login', headers=H, json={'email': 'kim@example.com', 'password': 'wrong-pass'})
        self.assertEqual(bad.status_code, 401)
        ok = self.client.post('/api/console/auth/login', headers=H, json={'email': 'Kim@Example.com', 'password': 'correct-horse'})
        self.assertEqual(ok.status_code, 200)
        self.assertIn('httponly', ok.headers['set-cookie'].lower())
        self.assertIn('samesite=strict', ok.headers['set-cookie'].lower())

    def test_login_lockout_after_repeated_failures(self):
        self.signup()
        self.client.post('/api/console/auth/logout', headers=H)
        for _ in range(5):
            self.client.post('/api/console/auth/login', headers=H, json={'email': 'kim@example.com', 'password': 'nope-nope'})
        locked = self.client.post('/api/console/auth/login', headers=H, json={'email': 'kim@example.com', 'password': 'correct-horse'})
        self.assertEqual(locked.status_code, 429)

    def test_signup_validation(self):
        response = self.client.post('/api/console/auth/signup', headers=H, json={
            'email': 'not-an-email', 'password': 'short', 'name': '', 'company': ''})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn('hash', json.dumps(response.json()))

    def test_workspaces_are_isolated(self):
        self.signup()
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        server_id = cluster['servers'][1]['id']
        other = self.enterContext(TestClient(self.client.app))
        self.signup(other, 'park@example.com', '다른회사')
        self.assertEqual(other.get('/api/console/clusters').json(), [])
        self.assertEqual(other.patch(f"/api/console/clusters/{cluster['id']}", headers=H, json={'name': 'x'}).status_code, 404)
        self.assertEqual(other.delete(f'/api/console/servers/{server_id}', headers=H).status_code, 404)
        self.assertEqual(other.post(f"/api/console/clusters/{cluster['id']}/chat", headers=H, json={'prompt': 'hi'}).status_code, 404)
        self.assertEqual(other.get('/api/console/alerts').json()['alerts'], [])


class ClusterTests(ConsoleTestCase):
    def setUp(self):
        super().setUp()
        self.signup()

    def test_server_crud_and_load_balancer_rules(self):
        cluster = self.client.post('/api/console/clusters', headers=H, json={'name': '프로덕션'}).json()
        url = f"/api/console/clusters/{cluster['id']}/servers"
        lb = self.client.post(url, headers=H, json={'name': 'lb-1', 'host': '10.0.0.1', 'role': 'lb'}).json()
        self.assertEqual(self.client.post(url, headers=H, json={'name': 'lb-2', 'host': '10.0.0.2', 'role': 'lb'}).status_code, 409)
        worker = self.client.post(url, headers=H, json={'name': 'gpu-1', 'host': 'gpu1.internal', 'gpu': 'L4'}).json()
        self.assertEqual(self.client.post(url, headers=H, json={'name': 'gpu-1', 'host': '10.0.0.3'}).status_code, 409)
        for bad in ({'name': 'bad;rm', 'host': '10.0.0.4'}, {'name': 'ok', 'host': 'a b'},
                    {'name': 'ok', 'host': '10.0.0.4', 'endpoint': 'file:///etc/passwd'},
                    {'name': 'ok', 'host': '10.0.0.4', 'ssh_user': 'root;id'}):
            self.assertEqual(self.client.post(url, headers=H, json=bad).status_code, 422, bad)
        patched = self.client.patch(f"/api/console/servers/{worker['id']}", headers=H,
                                    json={'weight': 2.5, 'endpoint': 'http://10.0.0.9:8000/', 'gpu': 'A100'}).json()
        self.assertEqual((patched['weight'], patched['endpoint'], patched['gpu']), (2.5, 'http://10.0.0.9:8000', 'A100'))
        view = self.client.patch(f"/api/console/clusters/{cluster['id']}", headers=H, json={'lb_server_id': worker['id']}).json()
        self.assertEqual(view['lb'], 'gpu-1')
        roles = {s['name']: s['role'] for s in view['servers']}
        self.assertEqual(roles, {'lb-1': 'worker', 'gpu-1': 'lb'})
        self.client.delete(f"/api/console/servers/{worker['id']}", headers=H)
        view = self.client.get('/api/console/clusters').json()[0]
        self.assertIsNone(view['lb'])
        self.assertEqual([s['name'] for s in view['servers']], ['lb-1'])
        self.assertEqual(self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={}).status_code, 422)
        self.assertEqual(lb['role'], 'lb')

    def test_deploy_skips_preinstalled_steps_and_runs_distribution_test(self):
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        first_worker = next(s for s in cluster['servers'] if s['role'] == 'worker')
        self.client.patch(f"/api/console/servers/{first_worker['id']}", headers=H, json={'preinstalled': True})
        job = self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()
        done = self.wait_job(job['job_id'])
        self.assertEqual(done['status'], 'succeeded')
        skipped = [s for s in done['steps'] if s['status'] == 'skipped']
        self.assertEqual({s['key'] for s in skipped}, {'runtime', 'model', 'service'})
        self.assertTrue(all(s['server'] == first_worker['name'] for s in skipped))
        test_step = done['steps'][-1]
        self.assertEqual((test_step['key'], test_step['status']), ('loadtest', 'done'))
        self.assertEqual(sum(s['count'] for s in done['result']['loadtest']['policies'][0]['servers']), 12)
        view = self.client.get('/api/console/clusters').json()[0]
        self.assertEqual(view['status'], 'active')
        self.assertTrue(all(s['install_state'] == 'ready' for s in view['servers']))
        titles = [a['title'] for a in self.client.get('/api/console/alerts').json()['alerts']]
        self.assertIn('배포 완료', titles)

    def test_failed_health_check_stops_deploy_and_alerts(self):
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        worker = next(s for s in cluster['servers'] if s['role'] == 'worker')
        self.client.patch(f"/api/console/servers/{worker['id']}", headers=H, json={'endpoint': 'http://127.0.0.1:9'})
        job = self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()
        done = self.wait_job(job['job_id'])
        self.assertEqual(done['status'], 'failed')
        failed = next(s for s in done['steps'] if s['status'] == 'failed')
        self.assertEqual((failed['server'], failed['key']), (worker['name'], 'health'))
        self.assertEqual(done['steps'][-1]['status'], 'cancelled')
        alert = self.client.get('/api/console/alerts').json()['alerts'][0]
        self.assertEqual((alert['severity'], alert['title']), ('critical', '배포 실패'))

    def test_loadtest_compares_policies_and_blocks_before_deploy(self):
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        url = f"/api/console/clusters/{cluster['id']}/loadtest"
        self.assertEqual(self.client.post(url, headers=H, json={}).status_code, 422)
        self.wait_job(self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()['job_id'])
        job = self.wait_job(self.client.post(url, headers=H, json={
            'requests': 20, 'concurrency': 6, 'policies': ['round_robin', 'least_connections', 'round_robin']}).json()['job_id'])
        self.assertEqual(job['status'], 'succeeded')
        policies = job['result']['policies']
        self.assertEqual([p['policy'] for p in policies], ['round_robin', 'least_connections'])
        for result in policies:
            self.assertEqual(result['completed'], 20)
            self.assertEqual(sum(s['count'] for s in result['servers']), 20)
            self.assertLessEqual(result['p50_ms'], result['p95_ms'])
        self.assertEqual(len(policies[0]['servers']), 3)


class GatewayTests(ConsoleTestCase):
    def setUp(self):
        super().setUp()
        self.signup()
        self.cluster, _ = self.deployed_demo()
        self.workers = [s for s in self.cluster['servers'] if s['role'] == 'worker']
        self.any_server = self.workers[0]['id']

    def chat(self, prompt='로드밸런서는 왜 필요한가요? 짧게', policy=None):
        return self.client.post(f"/api/console/clusters/{self.cluster['id']}/chat", headers=H,
                                json={'prompt': prompt, **({'policy': policy} if policy else {})})

    def test_predicted_policy_prefers_fastest_gpu_and_explains(self):
        result = self.chat().json()
        self.assertEqual(result['server'], 'gpu-a100-01')
        self.assertTrue(result['simulated'])
        self.assertEqual(len(result['candidates']), 3)
        self.assertIn('예상 완료', result['reason'])
        names = {self.chat(policy='round_robin').json()['server'] for _ in range(3)}
        self.assertEqual(len(names), 3)

    def test_real_endpoint_is_called_when_registered(self):
        target = self.workers[1]
        self.client.patch(f"/api/console/servers/{target['id']}", headers=H, json={'endpoint': 'http://10.9.9.9:8000'})
        for other in self.workers:
            if other['id'] != target['id']:
                self.client.post(f"/api/console/servers/{other['id']}/fault", headers=H, json={'on': True})
        self.health_pass_without_endpoint_probe()

        async def fake(worker, model, prompt, max_tokens):
            self.assertEqual(worker['endpoint'], 'http://10.9.9.9:8000')
            return '실제 모델 답변', 7
        with patch.object(engine, 'call_endpoint', fake):
            result = self.chat().json()
        self.assertEqual((result['server'], result['simulated'], result['answer'], result['output_tokens']),
                         (target['name'], False, '실제 모델 답변', 7))

    def health_pass_without_endpoint_probe(self):
        async def healthy(url):
            return True, 'HTTP 200'
        with patch.object(engine, 'check_endpoint', healthy):
            self.health_pass()

    def test_fault_raises_alert_excludes_server_and_recovery_resolves(self):
        victim = self.workers[0]
        self.client.post(f"/api/console/servers/{victim['id']}/fault", headers=H, json={'on': True})
        self.health_pass()
        alerts = self.client.get('/api/console/alerts?status=open').json()['alerts']
        down = next(a for a in alerts if a['kind'] == 'server_down')
        self.assertEqual((down['severity'], down['server_name']), ('critical', victim['name']))
        self.assertEqual(self.client.get('/api/console/clusters').json()[0]['status'], 'degraded')
        for _ in range(4):
            self.assertNotEqual(self.chat(policy='round_robin').json()['server'], victim['name'])
        self.health_pass()  # still down: no duplicate alert
        self.assertEqual(sum(a['kind'] == 'server_down' for a in self.client.get('/api/console/alerts').json()['alerts']), 1)
        self.client.post(f"/api/console/servers/{victim['id']}/fault", headers=H, json={'on': False})
        self.health_pass()
        everything = self.client.get('/api/console/alerts').json()['alerts']
        self.assertEqual(next(a for a in everything if a['id'] == down['id'])['status'], 'resolved')
        self.assertEqual(everything[0]['kind'], 'server_recovered')
        self.assertEqual(self.client.get('/api/console/clusters').json()[0]['status'], 'active')
        notes = self.client.get(f"/api/console/notifications?after={down['id']}").json()
        self.assertEqual([a['kind'] for a in notes['alerts']], ['server_recovered'])
        self.assertEqual(self.client.post(f"/api/console/alerts/{everything[0]['id']}/ack", headers=H).status_code, 200)
        self.client.post('/api/console/alerts-read-all', headers=H)
        self.assertEqual(self.client.get('/api/console/alerts').json()['unread'], 0)

    def test_all_workers_down_returns_clear_error(self):
        for worker in self.workers:
            self.client.post(f"/api/console/servers/{worker['id']}/fault", headers=H, json={'on': True})
        self.health_pass()
        response = self.chat()
        self.assertEqual(response.status_code, 503)
        self.assertIn('정상 서버가 없습니다', response.json()['detail'])

    def test_disabled_rule_suppresses_alert(self):
        rules = self.client.get('/api/console/alert-rules').json()
        self.client.put('/api/console/alert-rules', headers=H, json={**rules, 'server_down': False})
        self.client.post(f"/api/console/servers/{self.workers[0]['id']}/fault", headers=H, json={'on': True})
        self.health_pass()
        self.assertFalse(any(a['kind'] == 'server_down' for a in self.client.get('/api/console/alerts').json()['alerts']))


class QlessAdapterTests(ConsoleTestCase):
    def test_qless_cluster_streams_through_router_and_maps_status(self):
        self.signup()
        lines = [{'event': 'queued', 'predicted_output_tokens': 40},
                 {'event': 'routed', 'server_id': 'ai2', 'queue_seconds': .002, 'predicted_output_tokens': 40},
                 {'event': 'chunk', 'vllm': {'choices': [{'delta': {'content': '안'}}]}},
                 {'event': 'chunk', 'vllm': {'choices': [{'delta': {'content': '녕'}}]}},
                 {'event': 'complete', 'server_id': 'ai2', 'actual_output_tokens': 2, 'queue_seconds': .002}]
        seen = []

        def handler(request):
            body = json.loads(request.content)
            seen.append(body['action'])
            if body['action'] == 'real_status':
                return httpx.Response(200, json={'servers': {'ai': {'available': True}, 'ai1': {'available': False},
                                                             'ai2': {'available': True}}})
            return httpx.Response(200, text='\n'.join(json.dumps(line, ensure_ascii=False) for line in lines) + '\n')
        engine.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cluster = self.client.post('/api/console/clusters/preset/qless', headers=H).json()
        self.assertEqual(cluster['gateway_kind'], 'qless')
        job = self.wait_job(self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H,
                                             json={'demonstrate': False}).json()['job_id'])
        self.assertEqual(job['status'], 'succeeded')
        self.assertEqual(sum(1 for s in job['steps'] if s['status'] == 'skipped'), 3*3 + 1)
        self.assertEqual(job['result']['loadtest']['requests'], 3)
        result = self.client.post(f"/api/console/clusters/{cluster['id']}/chat", headers=H, json={'prompt': '안녕'}).json()
        self.assertEqual((result['server'], result['answer'], result['output_tokens'], result['simulated']), ('ai2', '안녕', 2, False))
        self.any_server = cluster['servers'][0]['id']
        self.health_pass()
        health = {s['name']: s['health'] for s in self.client.get('/api/console/clusters').json()[0]['servers']}
        self.assertEqual(health, {'qless-lb': 'healthy', 'ai': 'healthy', 'ai1': 'down', 'ai2': 'healthy'})
        self.assertIn('real_status', seen)
        lt = self.client.post(f"/api/console/clusters/{cluster['id']}/loadtest", headers=H,
                              json={'requests': 50, 'concurrency': 10, 'policies': ['round_robin']}).json()
        self.assertTrue(lt['limited'])
        self.assertEqual(self.wait_job(lt['job_id'])['options'], {'requests': 6, 'concurrency': 2, 'policies': ['qless_predicted']})


class KnowledgeAndReportTests(ConsoleTestCase):
    def setUp(self):
        super().setUp()
        self.signup()

    def ask(self, question, **extra):
        return self.client.post('/api/console/rag/ask', headers=H, json={'question': question, **extra}).json()

    def test_rag_empty_samples_live_records_and_citations(self):
        self.assertEqual(self.ask('대기 시간')['mode'], 'empty')
        self.assertEqual(self.client.post('/api/console/documents-samples', headers=H).json(), {'loaded': 8})
        self.assertEqual(self.client.post('/api/console/documents-samples', headers=H).json(), {'loaded': 8})
        self.assertEqual(len(self.client.get('/api/console/documents').json()['documents']), 8)
        answer = self.ask('GPU 메모리가 부족하면 어떻게 조치하나요?')
        self.assertEqual(answer['mode'], 'extractive')
        self.assertEqual(answer['hits'][0]['title'], '런북 · GPU 메모리 부족과 KV 캐시 압박')
        self.assertRegex(answer['answer'], r'\[1\]')
        self.assertEqual(self.ask('zzqx 없는단어조합')['mode'], 'no_match')
        doc = self.client.post('/api/console/documents', headers=H, json={'title': '사내 규정', 'body': '야간 배포는 금요일에 하지 않는다. 승인자는 인프라팀장이다.'}).json()
        self.assertEqual(self.ask('야간 배포 승인자는 누구?')['hits'][0]['doc_id'], doc['id'])
        self.client.delete(f"/api/console/documents/{doc['id']}", headers=H)
        cluster, _ = self.deployed_demo()
        live = self.client.get('/api/console/documents').json()['live']
        self.assertIn('운영 기록 · 서버별 요청 처리 통계', [d['title'] for d in live])
        self.assertTrue(any('운영 기록' in h['title'] for h in self.ask('gpu-a100-01 서버 요청 처리 통계 응답')['hits']))

    def test_rag_generates_through_cluster_with_real_endpoint(self):
        self.client.post('/api/console/documents-samples', headers=H)
        cluster, _ = self.deployed_demo()
        # simulated-only cluster: falls back to extractive
        self.assertEqual(self.ask('서버 무응답 대응 절차', cluster_id=cluster['id'])['mode'], 'extractive')
        worker = next(s for s in cluster['servers'] if s['role'] == 'worker')
        self.client.patch(f"/api/console/servers/{worker['id']}", headers=H, json={'endpoint': 'http://10.1.1.1:8000'})
        for other in cluster['servers']:
            if other['role'] == 'worker' and other['id'] != worker['id']:
                self.client.post(f"/api/console/servers/{other['id']}/fault", headers=H, json={'on': True})
        self.any_server = worker['id']

        async def healthy(url):
            return True, 'ok'

        async def fake(worker_row, model, prompt, max_tokens):
            self.assertIn('[1]', prompt)
            self.assertIn('질문: 서버 무응답 대응 절차', prompt)
            return '범위를 먼저 확인합니다 [1]', 9
        with patch.object(engine, 'check_endpoint', healthy):
            self.health_pass()
        with patch.object(engine, 'call_endpoint', fake):
            answer = self.ask('서버 무응답 대응 절차', cluster_id=cluster['id'])
        self.assertEqual((answer['mode'], answer['answer'], answer['served_by']['server']), ('llm', '범위를 먼저 확인합니다 [1]', worker['name']))

    def test_profile_drives_report_header(self):
        profile = self.client.get('/api/console/profile').json()
        self.assertEqual((profile['company_name'], profile['author_title']), ('에이아이캡', '인프라팀 매니저'))
        update = {**profile, 'department': '인프라운영팀', 'document_prefix': 'INFRA', 'classification': '대외비',
                  'report_recipient': '인프라본부장', 'approval_line': [{'role': '담당', 'name': '김운영', 'title': '매니저'},
                                                                   {'role': '승인', 'name': '박본부', 'title': '본부장'}]}
        self.assertEqual(self.client.put('/api/console/profile', headers=H, json=update).status_code, 200)
        bad_logo = self.client.put('/api/console/profile', headers=H, json={**update, 'logo_data_url': 'javascript:alert(1)'})
        self.assertEqual(bad_logo.status_code, 422)
        self.assertEqual(self.client.put('/api/console/profile', headers=H, json={**update, 'classification': '아무거나'}).status_code, 422)
        self.deployed_demo()
        report = self.client.get('/api/console/report?days=7').json()
        self.assertTrue(report['document_number'].startswith('INFRA-'))
        self.assertEqual(report['profile']['approval_line'][1]['name'], '박본부')
        self.assertEqual(report['profile']['classification'], '대외비')
        servers = report['clusters'][0]['servers']
        self.assertEqual(sum(s['current']['requests'] for s in servers), 12)
        self.assertEqual(self.client.get('/api/console/report?days=3').status_code, 422)
        self.assertEqual(self.client.get('/api/console/me').json()['user']['title'], '인프라팀 매니저')


class RagUnitTests(TestCase):
    def test_korean_tokens_and_chunking(self):
        self.assertIn('대기', rag.tokens('대기시간이 증가'))
        self.assertIn('vllm', rag.tokens('vLLM 서버'))
        document = {'id': 1, 'title': 't', 'source': 's', 'body': '\n\n'.join(['가' * 300] * 4)}
        parts = rag.chunks(document)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p['text']) <= 420*1.6 + 5 for p in parts))

    def test_prompt_limits_context(self):
        hits = [{'title': f'doc{i}', 'text': 'x' * 1500} for i in range(4)]
        prompt = rag.prompt_for('질문?', hits)
        self.assertLess(len(prompt), 3200)
        self.assertIn('[1] doc0', prompt)


class EngineUnitTests(TestCase):
    def test_shared_client_never_replays_upstream_cookies(self):
        seen = []

        def handler(request):
            seen.append(request.headers.get('cookie'))
            return httpx.Response(200, headers={'set-cookie': 'sid=visitor; Path=/'}, json={})

        async def run():
            engine.http_client = None
            client = engine.client()
            client._transport = httpx.MockTransport(handler)
            await client.get('http://qless.test/a')
            await client.get('http://qless.test/b')
            await engine.shutdown()
        asyncio.run(run())
        self.assertEqual(seen, [None, None])
        self.assertIsNone(engine.http_client)

    def test_token_prediction_reacts_to_length_cues(self):
        self.assertLess(engine.predict_tokens('한 문장으로 답해줘'), engine.predict_tokens('단계별로 자세히 설명해줘'))
        self.assertGreaterEqual(engine.predict_tokens('항목 20개를 알려줘'), 900)

    def test_weighted_policy_follows_weights(self):
        state = engine.ClusterState()
        cluster = {'max_per_server': 100}
        workers = [{'id': 1, 'name': 'a', 'gpu': 'L4', 'gpu_count': 1, 'weight': 3.0},
                   {'id': 2, 'name': 'b', 'gpu': 'L4', 'gpu_count': 1, 'weight': 1.0}]
        picks = []
        for _ in range(8):
            rows = engine.candidates(cluster, workers, state, 100)
            picks.append(engine.choose(cluster, 'weighted', rows, state)[0]['server'])
        self.assertEqual((picks.count('a'), picks.count('b')), (6, 2))

    def test_full_servers_wait_in_gateway(self):
        state = engine.ClusterState()
        state.inflight = {1: 2}
        rows = engine.candidates({'max_per_server': 2}, [{'id': 1, 'name': 'a', 'gpu': 'L4', 'gpu_count': 1, 'weight': 1}], state, 50)
        pick, reason = engine.choose({'max_per_server': 2}, 'qless_predicted', rows, state)
        self.assertIsNone(pick)
        self.assertIn('대기', reason)


class FlapTests(ConsoleTestCase):
    def test_single_failed_check_does_not_alert(self):
        self.signup()
        cluster, _ = self.deployed_demo()
        worker = next(s for s in cluster['servers'] if s['role'] == 'worker')
        self.client.post(f"/api/console/servers/{worker['id']}/fault", headers=H, json={'on': True})
        self.client.post(f"/api/console/servers/{worker['id']}/check", headers=H)
        server = next(s for s in self.client.get('/api/console/clusters').json()[0]['servers'] if s['id'] == worker['id'])
        self.assertEqual(server['health'], 'healthy')
        self.assertTrue(server['health_detail'].startswith('확인 실패 1회'))
        self.client.post(f"/api/console/servers/{worker['id']}/fault", headers=H, json={'on': False})
        self.client.post(f"/api/console/servers/{worker['id']}/check", headers=H)
        self.client.post(f"/api/console/servers/{worker['id']}/fault", headers=H, json={'on': True})
        self.client.post(f"/api/console/servers/{worker['id']}/check", headers=H)  # streak restarted at 1
        kinds = [a['kind'] for a in self.client.get('/api/console/alerts').json()['alerts']]
        self.assertNotIn('server_down', kinds)
        self.client.post(f"/api/console/servers/{worker['id']}/check", headers=H)
        kinds = [a['kind'] for a in self.client.get('/api/console/alerts').json()['alerts']]
        self.assertIn('server_down', kinds)


class PromptLimitTests(TestCase):
    def test_total_cap_keeps_question_and_citation_markers(self):
        hits = [{'title': f'문서{i}', 'text': '가나다 ' * 400} for i in range(4)]
        prompt = rag.prompt_for('서버 무응답 대응 절차는?', hits, total=990)
        self.assertLessEqual(len(prompt), 990)
        self.assertIn('[1] 문서0', prompt)
        self.assertTrue(prompt.endswith('질문: 서버 무응답 대응 절차는?\n답변:'))


class StatusOutageTests(ConsoleTestCase):
    def test_unreachable_status_api_keeps_last_state_without_duplicate_alerts(self):
        self.signup()
        state = {'up': True}

        def handler(request):
            body = json.loads(request.content)
            if body['action'] == 'real_status':
                if not state['up']:
                    return httpx.Response(502)
                return httpx.Response(200, json={'servers': {'ai': {'available': True}, 'ai1': {'available': False},
                                                             'ai2': {'available': True}}})
            return httpx.Response(200, text=json.dumps({'event': 'complete', 'server_id': 'ai'}) + '\n')
        engine.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cluster = self.client.post('/api/console/clusters/preset/qless', headers=H).json()
        self.wait_job(self.client.post(f"/api/console/clusters/{cluster['id']}/deploy", headers=H, json={'demonstrate': False}).json()['job_id'])
        self.any_server = cluster['servers'][0]['id']
        self.health_pass()
        state['up'] = False
        self.health_pass()
        servers = {s['name']: s for s in self.client.get('/api/console/clusters').json()[0]['servers']}
        self.assertEqual(servers['ai1']['health'], 'down')
        self.assertTrue(servers['ai1']['health_detail'].startswith('상태 확인 불가'))
        self.assertEqual(servers['qless-lb']['health'], 'down')  # the router itself is unreachable
        state['up'] = True
        self.health_pass()
        downs = [a for a in self.client.get('/api/console/alerts').json()['alerts'] if a['kind'] == 'server_down']
        self.assertEqual(sorted(a['server_name'] for a in downs), ['ai1', 'qless-lb'])
