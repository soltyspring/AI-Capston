import gzip
import io
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend import monitoring_ops as ops
from tools import ops_briefing, snapshot_qless_monitor as snapshot

END = 1_800_000_000


def sample(at, server, healthy=1, waiting=0.0, used=None, total=None):
    return {'sampled_at': at, 'server_id': server, 'healthy': healthy, 'waiting_requests': waiting,
            'running_requests': None, 'router_waiting': None, 'gpu_utilization_pct': None,
            'gpu_memory_used_mib': used, 'gpu_memory_total_mib': total, 'cpu_pct': None, 'memory_pct': None}


def series(server, start, end, step=3, **overrides):
    rows = []
    for at in range(start, end + 1, step):
        values = {k: (v(at) if callable(v) else v) for k, v in overrides.items()}
        rows.append(sample(at, server, **values))
    return rows


class OpsAlertTests(TestCase):
    rules = dict(ops.DEFAULT_RULES)

    def by(self, rows):
        grouped = {}
        for row in rows:
            grouped.setdefault(row['server_id'], []).append(row)
        return grouped

    def test_short_blip_is_ignored_and_long_outage_is_critical(self):
        start = END - 3600
        blip = series('ai', start, END, healthy=lambda t: 0 if END-1800 <= t < END-1790 else 1)
        outage = series('ai1', start, END, healthy=lambda t: 0 if END-1800 <= t < END-1200 else 1)
        alerts = ops.state_alerts(self.by(blip + outage), END, self.rules)
        self.assertEqual([(a['rule'], a['servers'], a['severity']) for a in alerts], [('unreachable', ['ai1'], 'critical')])

    def test_simultaneous_outage_is_reported_once_as_all_unreachable(self):
        start = END - 3600
        rows = [r for name in ('ai', 'ai1', 'ai2') for r in series(name, start, END, healthy=lambda t: 0 if END-900 <= t < END-600 else 1)]
        alerts = ops.state_alerts(self.by(rows), END, self.rules)
        every = [a for a in alerts if a['rule'] == 'all_unreachable']
        self.assertEqual(len(every), 1)
        self.assertEqual((every[0]['severity'], every[0]['ongoing']), ('critical', False))
        self.assertEqual(sorted(a['servers'][0] for a in alerts if a['rule'] == 'unreachable'), ['ai', 'ai1', 'ai2'])

    def test_one_long_outage_does_not_make_others_look_down_now(self):
        # ai1 down for the whole window, ai/ai2 down only early: only the shared early part is "all down",
        # and only ai1 is still ongoing.
        start = END - 7200
        rows = series('ai1', start, END, healthy=0)
        for name in ('ai', 'ai2'):
            rows += series(name, start, END, healthy=lambda t: 0 if t < start + 1800 else 1)
        alerts = ops.state_alerts(self.by(rows), END, self.rules)
        every = [a for a in alerts if a['rule'] == 'all_unreachable']
        self.assertEqual(len(every), 1)
        self.assertFalse(every[0]['ongoing'])
        self.assertLessEqual(every[0]['end'], start + 1800)
        ongoing = sorted(a['servers'][0] for a in alerts if a['ongoing'])
        self.assertEqual(ongoing, ['ai1'])

    def test_ongoing_outage_flagged(self):
        rows = series('ai', END - 600, END, healthy=lambda t: 0 if t >= END - 120 else 1)
        rows += series('ai1', END - 600, END)
        [alert] = ops.state_alerts(self.by(rows), END, self.rules)
        self.assertTrue(alert['ongoing'])
        self.assertIn('지금도', alert['summary'])

    def test_backlog_flapping_merges_into_one_episode(self):
        # 40s waiting, 20s clear, repeated for 10 minutes: one episode of ~6.7 minutes
        rows = series('ai2', END - 3600, END, waiting=lambda t: 3 if (t % 60) < 40 and t > END - 600 else 0)
        rows += series('ai', END - 3600, END)
        alerts = ops.state_alerts(self.by(rows), END, self.rules)
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]['rule'], alerts[0]['servers']), ('backlog', ['ai2']))

    def test_gpu_memory_pressure_needs_waiting_requests(self):
        rows = series('ai', END - 600, END, used=23500.0, total=24000.0, waiting=lambda t: 1 if t > END - 300 else 0)
        rows += series('ai1', END - 600, END, used=23500.0, total=24000.0)
        alerts = ops.state_alerts(self.by(rows), END, self.rules)
        self.assertEqual([(a['rule'], a['servers']) for a in alerts], [('gpu_memory', ['ai'])])

    def test_request_rules_need_samples_and_thresholds(self):
        start = END - 86400
        def req(at, server, queue, status='completed', reason=None, first=.5):
            return {'received_at': at, 'server_id': server, 'status': status, 'failure_reason': reason, 'http_status': None,
                    'queue_wait_seconds': queue, 'first_response_seconds': first, 'completion_seconds': 2}
        rows = [req(start - 100 - i, 'ai', .1) for i in range(30)] + [req(start + 100 + i, 'ai', .9) for i in range(30)]
        rows += [req(start + 500 + i, 'ai1', .1, 'failed', 'upstream_error') for i in range(6)]
        alerts = {a['rule']: a for a in ops.request_alerts(rows, start, END, self.rules)}
        self.assertIn('latency_regression', alerts)
        self.assertEqual(alerts['latency_regression']['servers'], ['ai'])
        self.assertEqual(alerts['error_rate']['severity'], 'warning')  # 6/36 = 16.7%
        few = rows[:10] + rows[30:40]
        self.assertNotIn('latency_regression', {a['rule'] for a in ops.request_alerts(few, start, END, self.rules)})

    def test_example_overview_and_briefing(self):
        data = ops.overview(None, 'example', '24h', now=END)
        rules = {a['rule'] for a in data['alerts']}
        self.assertTrue({'unreachable', 'backlog', 'error_rate', 'collector_gap'} <= rules)
        self.assertEqual(data['freshness']['status'], 'live')
        self.assertEqual(data['alerts'][0]['severity'], 'critical')
        markdown = ops.briefing_markdown(data)
        self.assertIn('## 서버 현황', markdown)
        self.assertIn('점검 순서', markdown)

    def test_stale_database_is_labelled_and_anchored_at_last_record(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'monitor.db'
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE resource_samples (sampled_at REAL, server_id TEXT, healthy INTEGER, waiting_requests REAL)')
                db.executemany('INSERT INTO resource_samples VALUES (?,?,?,?)',
                               [(t, s, 1, 0) for s in ('ai', 'ai1') for t in range(END - 7200, END, 3)])
            data = ops.overview(path, 'local', '6h', now=END + 3*86400)
            self.assertEqual(data['freshness']['status'], 'stale')
            self.assertEqual(data['alerts'][0]['rule'], 'stale_data')
            self.assertLess(data['as_of'], END)
            self.assertEqual([c['name'] for c in data['servers']], ['ai', 'ai1'])
            self.assertIsNone(data['servers'][0]['gpu_utilization'])
        self.assertEqual(ops.overview(Path('missing.db'), 'local')['freshness']['status'], 'empty')

    def test_rules_file_overrides_only_known_positive_numbers(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'rules.json'
            path.write_text(json.dumps({'backlog_seconds': 30, 'unknown': 1, 'gpu_memory_pct': -1, 'min_samples': True}))
            with patch.dict(os.environ, {'AICAP_ALERT_RULES': str(path)}):
                rules = ops.load_rules()
        self.assertEqual(rules['backlog_seconds'], 30)
        self.assertEqual(rules['gpu_memory_pct'], 95)
        self.assertEqual(rules['min_samples'], 20)
        self.assertNotIn('unknown', rules)


class SnapshotTests(TestCase):
    def load(self, lines):
        db = sqlite3.connect(':memory:')
        for table, ddl in snapshot.TABLES.items():
            db.execute(f'CREATE TABLE {table} ({ddl})')
        totals = dict.fromkeys(snapshot.TABLES, 0)
        snapshot.load_packet(io.StringIO('\n'.join(json.dumps(x) for x in lines) + '\n'), db, totals)
        return db, totals

    def test_reads_column_headers_and_legacy_headers(self):
        db, totals = self.load([{'table': 'resource_samples', 'columns': ['sampled_at', 'server_id', 'healthy', 'waiting_requests', 'gpu_utilization_pct']},
                                [1, 'ai', 1, 0, 55.0], 'real_requests',
                                [1, 'ai', 'completed', None, .1, .5, 2, None], None])
        self.assertEqual(totals['resource_samples'], 1)
        self.assertEqual(db.execute('SELECT gpu_utilization_pct FROM resource_samples').fetchone()[0], 55.0)
        self.assertEqual(totals['real_requests'], 1)

    def test_rejects_unknown_columns_and_truncation(self):
        with self.assertRaises(ValueError):
            self.load([{'table': 'resource_samples', 'columns': ['sampled_at', 'evil']}, None])
        with self.assertRaises(ValueError):
            self.load([{'table': 'resource_samples', 'columns': ['sampled_at']}, [1]])


class BriefingCliTests(TestCase):
    def test_writes_files_and_notifies_once(self):
        sent = []
        with TemporaryDirectory() as folder, patch.object(ops_briefing, 'post_webhook', lambda url, text: sent.append(text)):
            args = ['--source', 'example', '--out-dir', folder, '--notify-webhook', 'https://hooks.invalid/x']
            self.assertEqual(ops_briefing.main(args), 0)
            first = len(sent)
            self.assertGreaterEqual(first, 2)
            self.assertTrue(all(text.startswith('[QLess ') for text in sent))
            self.assertEqual(ops_briefing.main(args), 0)
            self.assertEqual(len(sent), first)  # already-sent alerts are not repeated
            files = sorted(p.suffix for p in Path(folder).iterdir())
        self.assertIn('.md', files)
        self.assertIn('.json', files)
