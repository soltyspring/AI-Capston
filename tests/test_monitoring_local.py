import json
import os
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.monitoring_local import DAY, KST, answer_question, report, router_for
from backend.monitoring_logs import import_logs
from backend.monitoring_rag import CHAT_SECTIONS, filter_model_output
from tools.snapshot_qless_monitor import sync_logs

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

    def test_custom_chat_retrieves_matching_event_and_log_from_server_and_date_scope(self):
        start = date(2026, 11, 20)
        end = date(2026, 11, 25)
        at = datetime(2026, 11, 21, 14, tzinfo=KST).timestamp()
        for offset, value in ((-6, .24), (0, .42)):
            for i in range(20):
                api.record_request(f'{offset}-{i}', at+offset*DAY+i, server_id='ai1', status='completed',
                                   queue_wait_seconds=value)
        api.record_request('failure', at+121, server_id='ai1', status='failed',
                           failure_reason='upstream_error', http_status=502)
        log_path = self.path.with_name('logs.db')
        logs = [dict(timestamp=at+offset*DAY, server=server, service='router', level='error',
                     message=f'Upstream 502 {marker}')
                for offset, server, marker in ((0, 'ai1', 'MATCH'), (5, 'ai1', 'OUTSIDE'), (0, 'ai2', 'OTHER'))]
        lines = [json.dumps(item) for item in logs]
        self.assertEqual(import_logs(log_path, lines), 3)
        self.assertEqual(import_logs(log_path, lines), 0)
        self.enterContext(patch.dict(os.environ, {'AICAP_RAG_MODEL': ''}))
        q = '11월 20일부터 25일까지 ai1에서 대기 시간이 늘었나요? 오류를 확인해 주세요.'
        answer = answer_question(self.path, 'local', q, at+10*DAY, log_path=log_path)
        self.assertIn('2026.11.26 00:00', answer['range'])
        self.assertIn('2026.11.14 00:00', answer['baseline'])
        self.assertEqual(answer['rows'][0]['delta_ms'], 180)
        [event] = [item for item in answer['evidence'] if item['kind'] == 'event']
        self.assertIn('HTTP 502', event['text'])
        self.assertIn('변화 +180ms', event['text'])
        [log] = [item for item in answer['evidence'] if item['kind'] == 'log']
        self.assertEqual(log['text'], 'Upstream 502 MATCH')
        self.assertEqual(report(self.path, 'local', 'custom', dates=(start, end), log_path=log_path)['scope_seconds'], 6*DAY)

    def test_report_pdf_reuses_generated_preview(self):
        app = FastAPI()
        app.include_router(router_for(self.path))
        client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 40001))
        body = {'source': 'example', 'start': '2026-11-20', 'end': '2026-11-25',
                'header': {'company': '가상테크', 'department': 'AI 인프라팀', 'role': '서버 운영 책임자',
                           'author': '김운영', 'recipient': '기술운영회의'}}
        prefix = '/api/monitoring-local/report'
        self.assertEqual(client.post(prefix, json={**body, 'end': '2026-11-19'}).status_code, 422)
        generation = self.enterContext(patch('backend.monitoring_local.generate', return_value=('generated', [
            {'key': 'summary', 'label': '운영 요약', 'text': '운영 기록을 집계했습니다.', 'refs': ['M1']},
        ])))
        render = self.enterContext(patch('backend.monitoring_pdf.render_pdf', return_value=b'%PDF-'))
        data = client.post(prefix, json=body).json()
        response = client.post(prefix+'.pdf', json={**body, 'report_id': data['report_id']})
        self.assertEqual(response.content, b'%PDF-')
        self.assertEqual(render.call_args.args[0]['narrative'], data['narrative'])
        self.assertEqual(render.call_args.args[0]['range'], data['range'])
        self.assertEqual(render.call_args.args[0]['document'], data['document'])
        self.assertEqual(data['document']['role'], '서버 운영 책임자')
        self.assertEqual(data['document']['company'], '가상테크')
        self.assertTrue(data['actions'])
        self.assertEqual(len(data['performance']), 3)
        generation.assert_called_once()
        self.assertEqual(client.post(prefix+'.pdf', json={**body, 'end': '2026-11-24',
                                                          'report_id': data['report_id']}).status_code, 409)

    def test_model_output_rejects_unknown_evidence_invented_counts_and_causes(self):
        evidence = [{'id': 'E1', 'label': 'ai1', 'text': '모델 오류 7건'}]

        def check(prose, evidence_id):
            content = {'answer': {'text': prose, 'refs': [evidence_id]}}
            return filter_model_output(content, CHAT_SECTIONS, evidence)

        self.assertEqual(check('ai1에서 모델 오류가 관측됐습니다.', 'E1')[0]['refs'], ['E1'])
        for prose, evidence_id in (('모델 오류가 관측됐습니다.', 'E2'),
                                   ('모델 오류 7건이 관측됐습니다.', 'E1'),
                                   ('모델 오류 27건이 관측됐습니다.', 'E1'),
                                   ('모델 오류 때문에 대기 시간이 늘었습니다.', 'E1')):
            with self.subTest(prose=prose, evidence_id=evidence_id), self.assertRaises(ValueError):
                check(prose, evidence_id)

    def test_log_snapshot_indexes_journal_and_remote_file_with_server_id(self):
        index = self.path.with_name('logs.db')
        at = int(self.end)
        journal = {'__CURSOR': 'journal-fixture', '__REALTIME_TIMESTAMP': str(at*1_000_000),
                   '_HOSTNAME': 'provider-host', '_SYSTEMD_UNIT': 'vllm.service',
                   'MESSAGE': 'KV cache preemption observed', 'PRIORITY': '4'}
        text_file = {'timestamp': at+1, 'level': 'error', 'service': 'router',
                     'message': 'upstream HTTP 502, authorization: Bearer demo-redaction-value'}

        def ssh_fixture(command, *, stdout, **kwargs):
            self.assertIn('StrictHostKeyChecking=yes', command)
            item = journal if command[-1].startswith('journalctl') else text_file
            stdout.write(json.dumps(item).encode() + b'\n')

        self.enterContext(patch('tools.snapshot_qless_monitor.subprocess.run', side_effect=ssh_fixture))
        self.enterContext(patch('tools.snapshot_qless_monitor.time.time', return_value=at+10))
        self.assertEqual(sync_logs([('ai1', 'reader@example')], ['vllm.service'], ['/logs/router.jsonl'],
                                   Path('fixture-key'), index, 3), 2)
        self.assertEqual(sync_logs([('ai1', 'reader@example')], ['vllm.service'], ['/logs/router.jsonl'],
                                   Path('fixture-key'), index, 3), 0)
        data = report(self.path, 'local', 'day', at+10, 'ai1', log_path=index)
        self.assertEqual(data['log_summary']['counts'], {'error': 1, 'warning': 1})
        self.assertTrue(all(item['label'].startswith('ai1') for item in data['evidence']))
        self.assertFalse(any('demo-redaction-value' in item['text'] for item in data['evidence']))
