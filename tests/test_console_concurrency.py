from unittest import TestCase

from backend import console_engine as engine
from backend import console_install as install
from tests.test_console_admin import Base, H


class LimitTests(TestCase):
    def test_recommended_limit_follows_gpu(self):
        self.assertEqual(engine.recommended_limit({'gpu': 'T4', 'gpu_count': 1}), 2)
        self.assertEqual(engine.recommended_limit({'gpu': 'A10G', 'gpu_count': 1}), 6)
        self.assertEqual(engine.recommended_limit({'gpu': 'L40S', 'gpu_count': 1}), 10)   # not matched as L4
        self.assertEqual(engine.recommended_limit({'gpu': 'NVIDIA A100 80GB', 'gpu_count': 2}), 24)
        self.assertEqual(engine.recommended_limit({'gpu': 'H100', 'gpu_count': 8}), 64)   # capped
        self.assertEqual(engine.recommended_limit({'gpu': '', 'gpu_count': 1}), 4)        # unknown GPU

    def test_fixed_value_overrides_auto(self):
        server = {'gpu': 'H100', 'gpu_count': 1}
        self.assertEqual(engine.server_limit({'max_auto': 1, 'max_per_server': 3}, server), 16)
        self.assertEqual(engine.server_limit({'max_auto': 0, 'max_per_server': 3}, server), 3)

    def test_install_uses_per_server_limit(self):
        cluster = {'model': 'Qwen/Qwen3-8B-AWQ', 'policy': 'qless_predicted', 'max_per_server': 4, 'max_auto': 1}
        a10 = {'name': 'a', 'host': '10.0.0.2', 'gpu': 'A10G', 'gpu_count': 1, 'weight': 1, 'endpoint': ''}
        t4 = {'name': 'b', 'host': '10.0.0.3', 'gpu': 'T4', 'gpu_count': 1, 'weight': 1, 'endpoint': ''}
        serve = dict((k, c) for k, _, c in install.worker_steps(cluster, a10))['service']
        self.assertIn('--max-num-seqs 6', serve)
        config = install.gateway_config(cluster, [a10, t4], 'token')
        self.assertEqual([w['limit'] for w in config['workers']], [6, 2])


class ClusterApiTests(Base):
    def test_auto_is_default_and_can_be_fixed(self):
        self.signup()
        cluster = self.client.post('/api/console/clusters/preset/demo', headers=H).json()
        self.assertEqual(cluster['max_auto'], 1)
        workers = [s for s in cluster['servers'] if s['role'] == 'worker']
        self.assertTrue(workers)
        for s in workers:
            self.assertEqual(s['limit'], engine.recommended_limit(s))
        fixed = self.client.patch(f"/api/console/clusters/{cluster['id']}", headers=H,
                                  json={'max_auto': False, 'max_per_server': 3}).json()
        self.assertEqual(fixed['max_auto'], 0)
        self.assertEqual({s['limit'] for s in fixed['servers'] if s['role'] == 'worker'}, {3})
        back = self.client.patch(f"/api/console/clusters/{cluster['id']}", headers=H, json={'max_auto': True}).json()
        self.assertEqual([s['limit'] for s in back['servers'] if s['role'] == 'worker'],
                         [engine.recommended_limit(s) for s in back['servers'] if s['role'] == 'worker'])


class OpsReportTests(Base):
    def test_ops_pdf_job_requires_login_and_preset_for_real_records(self):
        import os
        import time as clock
        from unittest.mock import patch
        self.assertEqual(self.client.post('/api/console/ops-reports', headers=H, json={}).status_code, 401)
        self.signup()
        with patch.dict(os.environ, {'AICAP_CONSOLE_QLESS_PRESET': 'someone-else@example.com'}):
            denied = self.client.post('/api/console/ops-reports', headers=H, json={'source': 'local'})
            self.assertEqual(denied.status_code, 403)
            try:
                import reportlab  # noqa: F401
            except ImportError:
                self.skipTest('reportlab not installed')
            job = self.client.post('/api/console/ops-reports', headers=H,
                                   json={'source': 'example', 'period': 'week', 'header': {'company': '테스트사'}}).json()
        self.assertEqual(self.client.post('/api/console/ops-reports', headers=H, json={'source': 'example'}).status_code, 429)
        self.assertEqual(self.client.get(f"/api/console/ops-reports/{job['id']}/pdf").status_code, 409)
        for _ in range(600):
            status = self.client.get(f"/api/console/ops-reports/{job['id']}").json()
            if status['status'] != 'running':
                break
            clock.sleep(.1)
        self.assertEqual(status['status'], 'done', status)
        r = self.client.get(f"/api/console/ops-reports/{job['id']}/pdf")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b'%PDF'))
        self.assertIn('attachment', r.headers['content-disposition'])
        self.assertEqual(self.client.get('/api/console/ops-reports/unknown').status_code, 404)


class PdfFontCacheTests(TestCase):
    def test_static_fonts_are_cached_on_disk(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        try:
            from backend import monitoring_pdf
        except ImportError:
            self.skipTest('reportlab not installed')
        with TemporaryDirectory() as folder, patch.dict(os.environ, {'AICAP_PDF_FONT_CACHE': folder}):
            monitoring_pdf.register_fonts.cache_clear()
            monitoring_pdf.register_fonts()
            cached = sorted(p.name for p in Path(folder).glob('*.ttf'))
            self.assertEqual(len(cached), 2)
            monitoring_pdf.register_fonts.cache_clear()
            with patch.object(monitoring_pdf, 'instantiateVariableFont', side_effect=AssertionError('should use cache')):
                monitoring_pdf.register_fonts()
            monitoring_pdf.register_fonts.cache_clear()
