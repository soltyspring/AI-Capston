"""External alert delivery: Slack, Discord, generic webhook, e-mail (SMTP) and SMS (provider webhook).

Alerts are written to an outbox in the same transaction that creates them; `drain()` sends them later
so a slow channel never blocks health checks. Targets are stored encrypted and shown masked.
"""
import asyncio
import ipaddress
import json
import os
import re
import smtplib
import socket
import time
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx

from backend import console_secrets as secrets_store
from backend import console_store as store

KINDS = {'slack': '슬랙', 'discord': '디스코드', 'webhook': '웹훅', 'email': '메일', 'sms': '문자'}
RANK = {'info': 0, 'warning': 1, 'critical': 2}
LABEL = {'critical': '긴급', 'warning': '주의', 'info': '알림'}
EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
PHONE = re.compile(r'^\+?[0-9\-]{8,16}$')


def smtp_config():
    host = os.environ.get('AICAP_SMTP_HOST')
    if not host:
        return None
    return {'host': host, 'port': int(os.environ.get('AICAP_SMTP_PORT', '587')),
            'user': os.environ.get('AICAP_SMTP_USER'), 'password': os.environ.get('AICAP_SMTP_PASSWORD'),
            'sender': os.environ.get('AICAP_SMTP_FROM') or os.environ.get('AICAP_SMTP_USER'),
            'starttls': os.environ.get('AICAP_SMTP_STARTTLS', '1') == '1'}


def allow_private():
    return os.environ.get('AICAP_CONSOLE_ALLOW_PRIVATE_WEBHOOKS') == '1'


def check_url(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' and not (allow_private() and parts.scheme == 'http'):
        raise ValueError('웹훅 주소는 https:// 로 시작해야 합니다.')
    if not parts.hostname or parts.username or parts.password:
        raise ValueError('웹훅 주소 형식이 올바르지 않습니다.')
    return url


def resolve_public(url):
    """Refuse to deliver to loopback, private or link-local addresses (SSRF guard)."""
    if allow_private():
        return
    host = urlsplit(url).hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise RuntimeError(f'주소를 찾을 수 없습니다: {host}') from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split('%')[0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast:
            raise RuntimeError('내부망 주소로는 알림을 보낼 수 없습니다.')


def validate(kind, target):
    """Normalize a channel target; returns (target dict, masked hint)."""
    if kind not in KINDS:
        raise ValueError('지원하지 않는 채널입니다.')
    if kind == 'email':
        address = (target.get('to') or '').strip()
        if not EMAIL.match(address):
            raise ValueError('받는 메일 주소가 올바르지 않습니다.')
        if not smtp_config():
            raise ValueError('메일 발송 서버(SMTP)가 설정되지 않았습니다. 관리자에게 AICAP_SMTP_HOST 설정을 요청해 주세요.')
        name, domain = address.split('@', 1)
        return {'to': address}, f'{name[:2]}***@{domain}'
    url = check_url((target.get('url') or '').strip())
    hint = f"{urlsplit(url).hostname}/…{url[-4:]}"
    if kind == 'slack' and not url.startswith('https://hooks.slack.com/'):
        raise ValueError('슬랙 웹훅 주소는 https://hooks.slack.com/ 으로 시작합니다.')
    if kind == 'discord' and not re.match(r'^https://(discord|discordapp)\.com/api/webhooks/', url):
        raise ValueError('디스코드 웹훅 주소는 https://discord.com/api/webhooks/ 로 시작합니다.')
    if kind == 'sms':
        phone = (target.get('to') or '').strip()
        if not PHONE.match(phone):
            raise ValueError('받는 전화번호가 올바르지 않습니다.')
        return {'url': url, 'to': phone}, f"{phone[:3]}-****-{phone[-4:]} · {hint}"
    return {'url': url}, hint


def text_for(alert):
    when = time.strftime('%m.%d %H:%M', time.localtime(alert['created_at']))
    where = ' · '.join(filter(None, [alert.get('cluster_name'), alert.get('server_name')]))
    lines = [f"[QLess {LABEL.get(alert['severity'], alert['severity'])}] {alert['title']}", alert['message'],
             f"{where} · {when}" if where else when]
    link = os.environ.get('AICAP_CONSOLE_PUBLIC_URL')
    if link:
        lines.append(f"{link.rstrip('/')}/#console/alerts")
    return '\n'.join(lines)


async def deliver(kind, target, alert, client):
    text = text_for(alert)
    if kind == 'email':
        config = smtp_config()
        if not config:
            raise RuntimeError('SMTP 설정이 없습니다.')
        message = EmailMessage()
        message['Subject'] = text.splitlines()[0]
        message['From'] = config['sender']
        message['To'] = target['to']
        message.set_content(text)

        def send():
            with smtplib.SMTP(config['host'], config['port'], timeout=15) as smtp:
                if config['starttls']:
                    smtp.starttls()
                if config['user']:
                    smtp.login(config['user'], config['password'] or '')
                smtp.send_message(message)
        await asyncio.to_thread(send)
        return 'sent'
    await asyncio.to_thread(resolve_public, target['url'])
    payload = ({'text': text} if kind == 'slack' else {'content': text[:1900]} if kind == 'discord' else
               {'to': target['to'], 'text': text[:300]} if kind == 'sms' else
               {'event': 'qless.alert', 'severity': alert['severity'], 'title': alert['title'], 'message': alert['message'],
                'cluster': alert.get('cluster_name'), 'server': alert.get('server_name'), 'created_at': alert['created_at'],
                'text': text})
    response = await client.post(target['url'], json=payload, timeout=10, follow_redirects=False)
    if response.status_code >= 400:
        raise RuntimeError(f'HTTP {response.status_code}')
    return f'HTTP {response.status_code}'


def _alert(db, alert_id):
    found = db.execute('''SELECT a.*, c.name AS cluster_name, s.name AS server_name FROM alerts a
        LEFT JOIN clusters c ON c.id=a.cluster_id LEFT JOIN servers s ON s.id=a.server_id WHERE a.id=?''', (alert_id,)).fetchone()
    return store.row(found)


async def send_to_channel(channel, alert, client):
    target = json.loads(secrets_store.decrypt(channel['target_enc']))
    try:
        detail = await deliver(channel['kind'], target, alert, client)
        status = 'sent'
    except (httpx.HTTPError, RuntimeError, OSError, smtplib.SMTPException) as error:
        status, detail = 'failed', str(error)[:200] or type(error).__name__
    with store.connect() as db:
        db.execute('INSERT INTO deliveries (channel_id,alert_id,at,status,detail) VALUES (?,?,?,?,?)',
                   (channel['id'], alert.get('id'), store.now(), status, detail))
    return status, detail


async def drain(client):
    with store.connect() as db:
        pending = [r[0] for r in db.execute('SELECT alert_id FROM outbox ORDER BY alert_id LIMIT 50')]
        db.executemany('DELETE FROM outbox WHERE alert_id=?', [(i,) for i in pending])
        work = []
        for alert_id in pending:
            alert = _alert(db, alert_id)
            if not alert:
                continue
            for channel in db.execute('SELECT * FROM channels WHERE workspace_id=? AND enabled=1', (alert['workspace_id'],)):
                if RANK.get(alert['severity'], 0) >= RANK.get(channel['min_severity'], 1):
                    work.append((store.row(channel), alert))
    for channel, alert in work:
        await send_to_channel(channel, alert, client)
    return len(work)
