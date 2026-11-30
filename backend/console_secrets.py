"""Encryption for secrets the console must keep (SSH private keys, webhook URLs, SMTP passwords).

The Fernet key comes from AICAP_CONSOLE_SECRET, or a key file next to the console database that is
created once with owner-only permissions. Losing that file makes stored secrets unreadable; back it up
separately from the database.
"""
import base64
import hashlib
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from backend import console_store as store

_fernet = None
_source = None


def key_file():
    return Path(os.environ.get('AICAP_CONSOLE_SECRET_FILE') or Path(store.DB_PATH).with_suffix('.key'))


def fernet():
    global _fernet, _source
    source = os.environ.get('AICAP_CONSOLE_SECRET') or str(key_file())
    if _fernet is not None and _source == source:
        return _fernet
    if os.environ.get('AICAP_CONSOLE_SECRET'):
        raw = hashlib.sha256(os.environ['AICAP_CONSOLE_SECRET'].encode()).digest()
        key = base64.urlsafe_b64encode(raw)
    else:
        path = key_file()
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(Fernet.generate_key())
        key = path.read_bytes().strip()
    _fernet, _source = Fernet(key), source
    return _fernet


def encrypt(text):
    return fernet().encrypt(text.encode('utf-8')).decode('ascii')


def decrypt(token):
    try:
        return fernet().decrypt(token.encode('ascii')).decode('utf-8')
    except InvalidToken:
        raise RuntimeError('저장된 비밀값을 복호화하지 못했습니다. 콘솔 비밀키 파일이 바뀌었는지 확인해 주세요.') from None


def generate_ssh_key(comment):
    private = ed25519.Ed25519PrivateKey.generate()
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode('ascii')
    public = private.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                               serialization.PublicFormat.OpenSSH).decode('ascii')
    return pem, f'{public} {comment}'


def load_ssh_key(pem, comment):
    """Validate an uploaded private key; returns (normalized_pem, public_line)."""
    try:
        private = serialization.load_ssh_private_key(pem.encode('ascii'), password=None)
    except (ValueError, TypeError, UnicodeEncodeError):
        try:
            private = serialization.load_pem_private_key(pem.encode('ascii'), password=None)
        except (ValueError, TypeError, UnicodeEncodeError):
            raise ValueError('암호가 없는 OpenSSH 또는 PEM 형식 개인키만 등록할 수 있습니다.') from None
    normalized = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                       serialization.NoEncryption()).decode('ascii')
    public = private.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                               serialization.PublicFormat.OpenSSH).decode('ascii')
    return normalized, f'{public} {comment}'


def fingerprint(public_line):
    blob = base64.b64decode(public_line.split()[1])
    return 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')
