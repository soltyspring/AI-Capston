import asyncio
import os
import smtplib
from unittest import TestCase
from unittest.mock import patch

from backend import console_mail as mail
from backend import console_notify as notify
from tests.test_console_admin import Base, H

GMAIL = {'AICAP_SMTP_HOST': 'smtp.gmail.com', 'AICAP_SMTP_PORT': '587', 'AICAP_SMTP_USER': 'qless.ops@gmail.com',
         'AICAP_SMTP_PASSWORD': 'abcd efgh ijkl mnop', 'AICAP_CONSOLE_PUBLIC_URL': 'https://qless.example.com/'}


class FakeSMTP:
    """Stands in for smtplib.SMTP / SMTP_SSL and records what the mailer did."""
    sent, calls = [], []
    fail_login = False

    def __init__(self, host, port, timeout=None, context=None):
        self.calls.append(('connect', type(self).__name__, host, port, timeout))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(('quit',))

    def starttls(self, context=None):
        self.calls.append(('starttls',))

    def login(self, user, password):
        self.calls.append(('login', user, password))
        if self.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b'5.7.8 Username and Password not accepted')

    def send_message(self, message):
        self.sent.append(message)


class FakeSSL(FakeSMTP):
    pass


def fake_smtp(test):
    FakeSMTP.sent, FakeSMTP.calls, FakeSMTP.fail_login = [], [], False
    FakeSSL.sent, FakeSSL.calls = FakeSMTP.sent, FakeSMTP.calls
    test.enterContext(patch.object(smtplib, 'SMTP', FakeSMTP))
    test.enterContext(patch.object(smtplib, 'SMTP_SSL', FakeSSL))
    return FakeSMTP


def env(**values):
    cleared = {k: '' for k in os.environ if k.startswith('AICAP_SMTP_')}
    return patch.dict(os.environ, {**cleared, **values})


class MailerTests(TestCase):
    def setUp(self):
        self.smtp = fake_smtp(self)

    def test_not_configured(self):
        with env():
            self.assertIsNone(mail.config())
            self.assertFalse(mail.available())
            self.assertEqual(mail.status(), {'configured': False})
            with self.assertRaises(mail.MailError):
                mail.send('a@example.com', 's', 't')
        self.assertEqual(self.smtp.calls, [])

    def test_gmail_starttls_login_and_multipart(self):
        with env(**GMAIL):
            cfg = mail.config()
            self.assertEqual((cfg['tls'], cfg['port'], cfg['sender'], cfg['password']),
                             ('starttls', 587, 'qless.ops@gmail.com', 'abcdefghijklmnop'))
            mail.send('member@example.com', '제목\n\rBcc: evil@example.com', '본문', '<p>본문</p>')
        self.assertEqual([c[0] for c in self.smtp.calls], ['connect', 'starttls', 'login', 'quit'])
        self.assertEqual(self.smtp.calls[0][1:4], ('FakeSMTP', 'smtp.gmail.com', 587))
        self.assertEqual(self.smtp.calls[2], ('login', 'qless.ops@gmail.com', 'abcdefghijklmnop'))
        message = self.smtp.sent[0]
        self.assertEqual(message['To'], 'member@example.com')
        self.assertIsNone(message['Bcc'])                          # no header injection through the subject
        self.assertIn('qless.ops@gmail.com', message['From'])
        self.assertEqual(message.get_content_type(), 'multipart/alternative')
        self.assertEqual([p.get_content_type() for p in message.iter_parts()], ['text/plain', 'text/html'])

    def test_ssl_mode_and_status_hides_secrets(self):
        with env(AICAP_SMTP_HOST='smtp.naver.com', AICAP_SMTP_PORT='465', AICAP_SMTP_USER='me',
                 AICAP_SMTP_PASSWORD='secret-pw', AICAP_SMTP_FROM='QLess 알림 <me@naver.com>'):
            self.assertEqual(mail.config()['tls'], 'ssl')
            shown = mail.status()
            self.assertNotIn('secret-pw', str(shown))
            self.assertNotIn('user', shown)
            self.assertEqual((shown['sender'], shown['from_name']), ('me@naver.com', 'QLess 알림'))
            mail.send('x@example.com', 's', 't')
        self.assertEqual(self.smtp.calls[0][1], 'FakeSSL')
        self.assertNotIn(('starttls',), self.smtp.calls)

    def test_explicit_tls_none_without_auth(self):
        with env(AICAP_SMTP_HOST='127.0.0.1', AICAP_SMTP_PORT='25', AICAP_SMTP_TLS='none', AICAP_SMTP_FROM='qless@bluecl.cloud'):
            mail.send('x@example.com', 's', 't')
        self.assertEqual([c[0] for c in self.smtp.calls], ['connect', 'quit'])

    def test_auth_failure_is_readable_and_has_no_password(self):
        self.smtp.fail_login = True
        with env(**GMAIL), self.assertRaises(mail.MailError) as caught:
            mail.send('x@example.com', 's', 't')
        self.assertIn('앱 비밀번호', str(caught.exception))
        self.assertNotIn('abcd', str(caught.exception))

    def test_connection_error_is_wrapped(self):
        def refuse(*a, **k):
            raise ConnectionRefusedError()
        with env(**GMAIL), patch.object(smtplib, 'SMTP', refuse), self.assertRaises(mail.MailError) as caught:
            mail.send('x@example.com', 's', 't')
        self.assertIn('smtp.gmail.com:587', str(caught.exception))

    def test_alert_channel_email_uses_mailer(self):
        alert = {'severity': 'critical', 'title': 'GPU 응답 없음', 'message': 'ai1이 30초째 응답하지 않습니다.',
                 'created_at': 1_700_000_000, 'cluster_name': '운영', 'server_name': 'ai1'}
        with env(**GMAIL):
            self.assertEqual(asyncio.run(notify.deliver('email', {'to': 'ops@example.com'}, alert, None)), 'sent')
        message = self.smtp.sent[0]
        self.assertTrue(message['Subject'].startswith('[QLess 긴급] GPU 응답 없음'))
        html = message.get_body(('html',)).get_content()
        self.assertIn('https://qless.example.com/#console/alerts', html)


class ConsoleMailApiTests(Base):
    def setUp(self):
        super().setUp()
        self.smtp = fake_smtp(self)
        self.signup()

    def test_invite_without_smtp_keeps_link(self):
        with env():
            result = self.client.post('/api/console/invites', headers=H, json={'email': 'new@example.com'}).json()
            self.assertEqual(result['email'], {'status': 'disabled'})
            self.assertTrue(result['token'])
            self.assertFalse(self.client.get('/api/console/me').json()['email_available'])
        self.assertEqual(self.smtp.sent, [])

    def test_invite_is_emailed_with_public_link(self):
        with env(**GMAIL):
            self.assertTrue(self.client.get('/api/console/me').json()['email_available'])
            result = self.client.post('/api/console/invites', headers=H, json={'email': 'New@Example.com', 'role': 'viewer'}).json()
        self.assertEqual(result['email'], {'status': 'sent'})
        message = self.smtp.sent[0]
        self.assertEqual(message['To'], 'new@example.com')
        self.assertIn('고객사', message['Subject'])
        link = f"https://qless.example.com/#console/invite/{result['token']}"
        self.assertIn(link, message.get_body(('plain',)).get_content())
        self.assertIn(link, message.get_body(('html',)).get_content())

    def test_invite_survives_mail_failure(self):
        self.smtp.fail_login = True
        with env(**GMAIL):
            result = self.client.post('/api/console/invites', headers=H, json={'email': 'new@example.com'}).json()
        self.assertEqual(result['email']['status'], 'failed')
        self.assertIn('SMTP 로그인', result['email']['detail'])
        invites = self.client.get('/api/console/members').json()['invites']
        self.assertEqual([i['email'] for i in invites], ['new@example.com'])

    def test_owner_status_and_test_send(self):
        with env():
            self.assertEqual(self.client.get('/api/console/mail').json(), {'configured': False})
            self.assertEqual(self.client.post('/api/console/mail/test', headers=H, json={}).status_code, 409)
        with env(**GMAIL):
            status = self.client.get('/api/console/mail').json()
            self.assertEqual((status['host'], status['tls'], status['sender']), ('smtp.gmail.com', 'starttls', 'qless.ops@gmail.com'))
            self.assertNotIn('abcd', str(status))
            r = self.client.post('/api/console/mail/test', headers=H, json={})
            self.assertEqual(r.json(), {'status': 'sent', 'to': 'owner@example.com'})
            self.assertEqual(self.client.post('/api/console/mail/test', headers=H, json={'to': 'bad'}).status_code, 422)
            self.assertEqual(self.client.post('/api/console/mail/test', json={}).status_code, 403)   # CSRF header required
            for _ in range(4):
                self.client.post('/api/console/mail/test', headers=H, json={'to': 'ops@example.com'})
            self.assertEqual(self.client.post('/api/console/mail/test', headers=H, json={}).status_code, 429)
            self.smtp.fail_login = True
            from backend import console_admin
            console_admin.rate_windows.clear()
            failed = self.client.post('/api/console/mail/test', headers=H, json={})
            self.assertEqual(failed.status_code, 502)
            self.assertIn('앱 비밀번호', failed.json()['detail'])
        self.assertEqual(len(self.smtp.sent), 5)

    def test_test_send_is_owner_only(self):
        with env(**GMAIL):
            token = self.client.post('/api/console/invites', headers=H, json={'email': 'admin2@example.com', 'role': 'admin'}).json()['token']
            from fastapi.testclient import TestClient
            other = self.enterContext(TestClient(self.app))
            other.post('/api/console/invites/accept', headers=H, json={'token': token, 'name': '관리', 'password': 'admin-pass-1'})
            self.assertEqual(other.get('/api/console/mail').status_code, 403)
            self.assertEqual(other.post('/api/console/mail/test', headers=H, json={}).status_code, 403)
