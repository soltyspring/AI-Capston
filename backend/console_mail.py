"""Outgoing e-mail for the console: team invites, alert channels and the owner's test mail.

Configured only through environment variables (kept in `~/.config/aicap/console.env`, mode 0600):

    AICAP_SMTP_HOST       smtp.gmail.com                 (unset = mail disabled, UI falls back to copyable links)
    AICAP_SMTP_PORT       587                            (default 465 when TLS=ssl, else 587)
    AICAP_SMTP_TLS        starttls | ssl | none          (default: ssl on port 465, otherwise starttls)
    AICAP_SMTP_USER       account login
    AICAP_SMTP_PASSWORD   password or app password (spaces are ignored, Gmail shows them in groups of four)
    AICAP_SMTP_FROM       sender address, defaults to AICAP_SMTP_USER; "Name <addr>" is accepted
    AICAP_SMTP_FROM_NAME  display name, default "QLess"
    AICAP_SMTP_TIMEOUT    seconds, default 15

Uses only the standard library (smtplib + email.message). The password never leaves this module.
"""
import asyncio
import html
import os
import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
TLS_MODES = ('starttls', 'ssl', 'none')


class MailError(RuntimeError):
    """A send failed; the message is safe to show to the console owner (no secrets)."""


def config():
    host = (os.environ.get('AICAP_SMTP_HOST') or '').strip()
    if not host:
        return None
    tls = (os.environ.get('AICAP_SMTP_TLS') or '').strip().lower()
    if tls not in TLS_MODES:
        port_hint = (os.environ.get('AICAP_SMTP_PORT') or '').strip()
        if os.environ.get('AICAP_SMTP_STARTTLS') == '0':        # older setting name
            tls = 'none'
        else:
            tls = 'ssl' if port_hint == '465' else 'starttls'
    port = int(os.environ.get('AICAP_SMTP_PORT') or (465 if tls == 'ssl' else 587))
    user = (os.environ.get('AICAP_SMTP_USER') or '').strip() or None
    password = re.sub(r'\s+', '', os.environ.get('AICAP_SMTP_PASSWORD') or '') or None
    name, address = parseaddr(os.environ.get('AICAP_SMTP_FROM') or user or '')
    return {'host': host, 'port': port, 'tls': tls, 'user': user, 'password': password,
            'sender': address or None, 'from_name': os.environ.get('AICAP_SMTP_FROM_NAME') or name or 'QLess',
            'timeout': float(os.environ.get('AICAP_SMTP_TIMEOUT') or 15)}


def available():
    found = config()
    return bool(found and found['sender'])


def status():
    """What the owner may see about the mail setup: never the login or password."""
    found = config()
    if not found:
        return {'configured': False}
    return {'configured': bool(found['sender']), 'host': found['host'], 'port': found['port'], 'tls': found['tls'],
            'sender': found['sender'], 'from_name': found['from_name'], 'auth': bool(found['user'])}


def _header(value):
    return ' '.join(str(value).split())[:200]


def build(to, subject, text, html_body=None, cfg=None):
    cfg = cfg or config()
    if not cfg or not cfg['sender']:
        raise MailError('메일 발송 서버(SMTP)가 설정되지 않았습니다.')
    to = (to or '').strip()
    if not EMAIL.match(to):
        raise MailError('받는 메일 주소가 올바르지 않습니다.')
    message = EmailMessage()
    message['Subject'] = _header(subject)
    message['From'] = formataddr((_header(cfg['from_name']), cfg['sender']), charset='utf-8')
    message['To'] = to
    message['Message-ID'] = make_msgid(domain=cfg['sender'].rsplit('@', 1)[-1])
    message.set_content(text)
    if html_body:
        message.add_alternative(html_body, subtype='html')
    return message


def _describe(error, cfg):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        hint = ' Gmail은 계정 비밀번호가 아니라 2단계 인증 후 만든 앱 비밀번호가 필요합니다.' if 'gmail' in cfg['host'] else ''
        return f'SMTP 로그인에 실패했습니다 ({error.smtp_code}).{hint}'
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return '메일 서버가 받는 주소를 거절했습니다.'
    if isinstance(error, smtplib.SMTPSenderRefused):
        return f'메일 서버가 보내는 주소({cfg["sender"]})를 거절했습니다.'
    if isinstance(error, (socket.timeout, TimeoutError)):
        return f'메일 서버({cfg["host"]}:{cfg["port"]}) 응답 시간이 초과됐습니다.'
    if isinstance(error, ssl.SSLError):
        return f'메일 서버와 TLS 연결에 실패했습니다. AICAP_SMTP_TLS/PORT 조합을 확인해 주세요 ({cfg["tls"]}:{cfg["port"]}).'
    if isinstance(error, smtplib.SMTPException):
        code = getattr(error, 'smtp_code', None)
        return f'메일 서버 오류{f" ({code})" if code else ""}: {type(error).__name__}'
    return f'메일 서버({cfg["host"]}:{cfg["port"]})에 연결할 수 없습니다: {type(error).__name__}'


def send(to, subject, text, html_body=None):
    """Send one message synchronously. Raises MailError with an owner-readable reason."""
    cfg = config()
    message = build(to, subject, text, html_body, cfg)
    context = ssl.create_default_context()
    try:
        if cfg['tls'] == 'ssl':
            smtp = smtplib.SMTP_SSL(cfg['host'], cfg['port'], timeout=cfg['timeout'], context=context)
        else:
            smtp = smtplib.SMTP(cfg['host'], cfg['port'], timeout=cfg['timeout'])
        with smtp:
            if cfg['tls'] == 'starttls':
                smtp.starttls(context=context)
            if cfg['user']:
                smtp.login(cfg['user'], cfg['password'] or '')
            smtp.send_message(message)
    except MailError:
        raise
    except (smtplib.SMTPException, OSError) as error:
        raise MailError(_describe(error, cfg)) from None
    return 'sent'


async def send_async(to, subject, text, html_body=None):
    return await asyncio.to_thread(send, to, subject, text, html_body)


# ---------- templates ----------

def _layout(title, paragraphs, button=None, footer='QLess · AI 서버 부하 분산 콘솔'):
    body = ''.join(f'<p style="margin:0 0 14px;line-height:1.6">{html.escape(p)}</p>' for p in paragraphs)
    if button:
        label, url = button
        body += (f'<p style="margin:22px 0"><a href="{html.escape(url, quote=True)}" style="background:#2563eb;color:#fff;'
                 f'padding:11px 20px;border-radius:6px;text-decoration:none;font-weight:600">{html.escape(label)}</a></p>'
                 f'<p style="margin:0 0 14px;font-size:12px;color:#6b7280;word-break:break-all">버튼이 열리지 않으면 이 주소를 붙여 넣으세요: '
                 f'{html.escape(url)}</p>')
    return ('<!doctype html><html><body style="margin:0;background:#f3f4f6;font-family:-apple-system,\'Malgun Gothic\',sans-serif">'
            '<div style="max-width:560px;margin:24px auto;background:#fff;border-radius:10px;padding:28px;color:#111827">'
            f'<h2 style="margin:0 0 18px;font-size:19px">{html.escape(title)}</h2>{body}'
            f'<p style="margin:26px 0 0;font-size:12px;color:#9ca3af">{html.escape(footer)}</p></div></body></html>')


def invite_message(workspace, inviter, role_label, url, days):
    subject = f'[QLess] {workspace} 팀에 초대되었습니다'
    lines = [f'{inviter}님이 QLess 콘솔의 {workspace} 팀에 {role_label} 권한으로 초대했습니다.',
             f'아래 링크에서 가입하거나, 이미 계정이 있으면 로그인한 뒤 초대를 수락해 주세요. 링크는 {days}일 동안 한 번만 쓸 수 있습니다.']
    text = '\n\n'.join(lines + [url, '초대한 분을 모르시거나 잘못 받은 메일이라면 무시하셔도 됩니다.'])
    return subject, text, _layout(f'{workspace} 팀 초대', lines + ['초대한 분을 모르시거나 잘못 받은 메일이라면 무시하셔도 됩니다.'],
                                  ('초대 수락하기', url))


def test_message(workspace, requester):
    cfg = status()
    subject = '[QLess] 테스트 메일'
    lines = [f'{workspace}의 {requester}님이 보낸 QLess 콘솔 테스트 메일입니다.',
             f"발송 서버: {cfg.get('host')}:{cfg.get('port')} ({cfg.get('tls')}) · 보내는 주소: {cfg.get('sender')}",
             '이 메일이 보이면 팀 초대와 알림 메일이 정상적으로 발송됩니다.']
    return subject, '\n\n'.join(lines), _layout('메일 발송 설정 확인', lines)


def alert_message(text):
    lines = text.splitlines()
    link = lines[-1] if lines and lines[-1].startswith('http') else None
    paragraphs = lines[1:-1] if link else lines[1:]
    return lines[0], text, _layout(lines[0], paragraphs, ('콘솔에서 보기', link) if link else None)
