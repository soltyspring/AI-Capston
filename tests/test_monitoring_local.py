import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.monitoring_local import DAY, KST, answer_question, report, router_for

with patch.dict(os.environ, {'AICAP_TRACE': 'data/demo.jsonl', 'AICAP_TRAIN': '0'}):
    from backend import api


class LocalMonitoringTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'monitor.db'
        self.enterContext(patch.object(api, 'MONITOR_DB', self.path))
        api.init_monitor_db()
        self.end = int(datetime(2026, 11, 17, 9, tzinfo=KST).timestamp())

    def test_period_comparison_uses_server_observations_and_keeps_unassigned_failures(self):
        for i in range(20):
            api.record_request(f'prior-{i}', self.end-2*DAY+i, server_id='ai',
                               queue_wait_seconds=.1, status='completed')
            api.record_request(f'now-{i}', self.end-DAY+i, server_id='ai',
                               queue_wait_seconds=.4, status='completed')
        api.record_request('at-end', self.end, server_id='ai', queue_wait_seconds=9, status='completed')
        api.record_request('missing-server', self.end-60, status='failed', failure_reason='queue_overflow')
        api.record_request('cancelled', self.end-60, status='failed', failure_reason='client_disconnected')
        data = report(self.path, 'local', 'day', self.end)
        [server] = data['servers']
        self.assertEqual(server['metrics']['queue'], {'current': {'ms': 400, 'n': 20},
                                                        'previous': {'ms': 100, 'n': 20}, 'delta_ms': 300})
        self.assertEqual(data['current']['requests'], 22)
        self.assertEqual(data['current']['error_rate'], 4.76)
        self.assertEqual(data['current']['failure_breakdown'], [{'label': '대기열 초과', 'count': 1}])

    def test_example_stays_separate_and_unsupported_period_does_not_guess(self):
        example = answer_question(self.path, 'example', '최근 어느 서버에서 대기 시간이 증가했나요?', self.end)
        self.assertGreater(example['rows'][0]['delta_ms'], 0)
        self.assertIn('ai1', example['answer'])
        self.assertEqual(report(self.path, 'local', 'day', self.end)['current']['requests'], 0)
        self.assertIsNone(answer_question(self.path, 'example', '최근 17일간 대기 시간은?', self.end)['range'])

    def test_request_failures_are_distinct_from_observability_windows(self):
        first = self.end-65
        api.record_request('model-error', first, server_id='ai', status='failed',
                           failure_reason='upstream_error', http_status=502)
        api.record_request('client-cancel', first+1, status='failed', failure_reason='client_disconnected')
        with api.monitor_db() as db:
            db.execute('CREATE TABLE snapshot_meta (captured_at INTEGER, retained_since INTEGER)')
            db.execute('INSERT INTO snapshot_meta VALUES (?,?)', (self.end-3, self.end-60*DAY))
            db.executemany('INSERT INTO resource_samples(sampled_at,server_id,healthy) VALUES (?,?,?)',
                           [(first+delta,name,healthy) for delta,healthy in ((0,0),(3,0),(6,1),(30,0))
                            for name in ('ai','ai1','ai2')])
        data = report(self.path, 'local', 'week', self.end)
        self.assertEqual(data['snapshot_at'], self.end-3)
        self.assertEqual(data['current']['failed'], 1)
        self.assertEqual(data['coverage']['windows_count'], 2)
        self.assertEqual(data['coverage']['windows'][0]['all_unreachable'], 2)
        [error] = data['failure_details']
        self.assertEqual((error['server'], error['http'], error['first']), ('ai', {502: 1}, first))

    def test_weekly_chat_refuses_to_infer_a_trend_from_sub_ms_sparse_samples(self):
        api.record_request('only-request', self.end-60, server_id='ai', queue_wait_seconds=.00074,
                           status='completed')
        answer = answer_question(self.path, 'local', '최근 7일 어느 서버에서 대기 시간이 증가했나요?', self.end)
        self.assertIn('판단할 수 없습니다', answer['answer'])
        [row] = answer['rows']
        self.assertEqual(row['current'], {'ms': .74, 'n': 1})
        self.assertIsNone(row['delta_ms'])

    def test_private_route_rejects_other_hosts_and_browser_origins(self):
        app = FastAPI()
        app.include_router(router_for(self.path))
        client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 40001))
        url = '/api/monitoring-local/report'
        body = {'source': 'example', 'period': 'week', 'as_of': self.end}
        self.assertEqual(client.post(url, json=body, headers={'Origin': 'http://127.0.0.1:5173'}).status_code, 200)
        self.assertEqual(client.post(url, json=body, headers={'Host': 'external.example'}).status_code, 404)
        self.assertEqual(client.post(url, json=body, headers={'Origin': 'https://external.example'}).status_code, 404)
        remote = TestClient(app, base_url='http://127.0.0.1', client=('192.0.2.2', 40001))
        self.assertEqual(remote.post(url, json=body).status_code, 404)
