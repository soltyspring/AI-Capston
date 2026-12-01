"""SQLite store for the QLess solution console (accounts, clusters, servers, jobs, alerts, knowledge)."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(os.environ.get('AICAP_CONSOLE_DB') or Path.home() / '.local/share/aicap/data/console.sqlite3')
SESSION_DAYS = 14
_lock = threading.RLock()

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
    password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workspaces (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, owner_id INTEGER NOT NULL, plan TEXT NOT NULL DEFAULT 'trial',
    profile_json TEXT NOT NULL DEFAULT '{}', alert_rules_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS members (
    workspace_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'owner',
    title TEXT, PRIMARY KEY (workspace_id, user_id));
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, workspace_id INTEGER NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, name TEXT NOT NULL, model TEXT NOT NULL,
    policy TEXT NOT NULL, lb_server_id INTEGER, max_per_server INTEGER NOT NULL DEFAULT 4, max_auto INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft', gateway_kind TEXT NOT NULL DEFAULT 'builtin', gateway_url TEXT,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY, cluster_id INTEGER NOT NULL, name TEXT NOT NULL, host TEXT NOT NULL,
    ssh_port INTEGER NOT NULL DEFAULT 22, ssh_user TEXT NOT NULL DEFAULT 'ubuntu', role TEXT NOT NULL,
    gpu TEXT, gpu_count INTEGER NOT NULL DEFAULT 1, weight REAL NOT NULL DEFAULT 1,
    endpoint TEXT, preinstalled INTEGER NOT NULL DEFAULT 0, install_state TEXT NOT NULL DEFAULT 'registered',
    health TEXT NOT NULL DEFAULT 'unknown', health_detail TEXT, fault INTEGER NOT NULL DEFAULT 0,
    last_checked REAL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, cluster_id INTEGER NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL, steps_json TEXT NOT NULL DEFAULT '[]', result_json TEXT, options_json TEXT,
    created_at REAL NOT NULL, finished_at REAL);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, cluster_id INTEGER NOT NULL, server_id INTEGER, server_name TEXT, source TEXT NOT NULL,
    policy TEXT, prompt_chars INTEGER, predicted_tokens INTEGER, output_tokens INTEGER, queue_ms REAL,
    latency_ms REAL, status TEXT NOT NULL, simulated INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS requests_cluster_time ON requests(cluster_id, created_at DESC);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, cluster_id INTEGER, server_id INTEGER,
    kind TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', read INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    resolved_at REAL);
CREATE INDEX IF NOT EXISTS alerts_workspace_time ON alerts(workspace_id, created_at DESC);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
    body TEXT NOT NULL, sample INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, email TEXT NOT NULL, role TEXT NOT NULL,
    token_hash TEXT UNIQUE NOT NULL, created_by INTEGER NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    accepted_at REAL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ssh_keys (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, name TEXT NOT NULL, public_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL, private_key_enc TEXT NOT NULL, created_by INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, at REAL NOT NULL, server TEXT, stream TEXT NOT NULL, line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS job_logs_job ON job_logs(job_id, id);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
    target_enc TEXT NOT NULL, target_hint TEXT NOT NULL, min_severity TEXT NOT NULL DEFAULT 'warning',
    enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, alert_id INTEGER, at REAL NOT NULL,
    status TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS deliveries_channel ON deliveries(channel_id, id DESC);
CREATE TABLE IF NOT EXISTS outbox (alert_id INTEGER PRIMARY KEY, queued_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, cluster_id INTEGER NOT NULL, name TEXT NOT NULL,
    prefix TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL, rpm_limit INTEGER NOT NULL, monthly_limit INTEGER NOT NULL,
    created_by INTEGER NOT NULL, created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL);
CREATE TABLE IF NOT EXISTS api_usage (
    key_id INTEGER NOT NULL, day TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key_id, day));
CREATE TABLE IF NOT EXISTS signup_log (ip TEXT NOT NULL, at REAL NOT NULL);
'''
SERVER_COLUMNS = {'ssh_key_id': 'INTEGER', 'host_fingerprint': 'TEXT', 'gpu_util': 'REAL', 'gpu_mem_pct': 'REAL',
                  'waiting': 'REAL', 'running': 'REAL', 'metrics_at': 'REAL'}
ROLES = {'viewer': 0, 'operator': 1, 'admin': 2, 'owner': 3}
ROLE_LABELS = {'owner': '소유자', 'admin': '관리자', 'operator': '운영자', 'viewer': '열람자'}

DEFAULT_PROFILE = {
    'company_name': '', 'company_name_en': '', 'department': '', 'author_name': '', 'author_title': '',
    'author_email': '', 'author_phone': '', 'report_recipient': '', 'document_prefix': 'OPS',
    'classification': '사내 한정', 'approval_line': [], 'footer_note': '', 'logo_data_url': '',
}
DEFAULT_ALERT_RULES = {
    'server_down': True, 'server_recovered': True, 'latency': True, 'latency_p95_ms': 8000,
    'error_rate': True, 'error_rate_pct': 10, 'jobs': True, 'health_interval_seconds': 10,
    'down_after_checks': 2,
}


def now():
    return time.time()


@contextmanager
def connect(path=None):
    target = Path(path or DB_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        db = sqlite3.connect(target, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def init(path=None):
    with connect(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)
        for table, columns in (('servers', SERVER_COLUMNS), ('clusters', {'gateway_token_enc': 'TEXT', 'max_auto': 'INTEGER NOT NULL DEFAULT 1'})):
            present = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
            for column, kind in columns.items():
                if column not in present:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')


def row(value):
    return dict(value) if value is not None else None


# ---------- accounts ----------

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
    return digest.hex(), salt


def create_account(db, email, name, password, company, title):
    email = email.strip().lower()
    if db.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
        raise ValueError('이미 가입된 이메일입니다.')
    digest, salt = hash_password(password)
    at = now()
    user_id = db.execute('INSERT INTO users (email,name,password_hash,salt,created_at) VALUES (?,?,?,?,?)',
                         (email, name.strip(), digest, salt, at)).lastrowid
    profile = {**DEFAULT_PROFILE, 'company_name': company.strip(), 'author_name': name.strip(),
               'author_title': title.strip(), 'author_email': email}
    workspace_id = db.execute('INSERT INTO workspaces (name,owner_id,profile_json,alert_rules_json,created_at) '
                              'VALUES (?,?,?,?,?)', (company.strip(), user_id, json.dumps(profile, ensure_ascii=False),
                                                     json.dumps(DEFAULT_ALERT_RULES), at)).lastrowid
    db.execute('INSERT INTO members (workspace_id,user_id,role,title) VALUES (?,?,?,?)',
               (workspace_id, user_id, 'owner', title.strip()))
    return user_id, workspace_id


def verify_login(db, email, password):
    user = db.execute('SELECT * FROM users WHERE email=?', (email.strip().lower(),)).fetchone()
    if not user:
        hash_password(password)  # keep timing similar for unknown emails
        return None
    digest, _ = hash_password(password, user['salt'])
    return user if hmac.compare_digest(digest, user['password_hash']) else None


def create_session(db, user_id, workspace_id):
    token = secrets.token_urlsafe(32)
    db.execute('INSERT INTO sessions VALUES (?,?,?,?)',
               (hashlib.sha256(token.encode()).hexdigest(), user_id, workspace_id, now() + SESSION_DAYS*86400))
    db.execute('DELETE FROM sessions WHERE expires_at < ?', (now(),))
    return token


def session_for(db, token):
    if not token:
        return None
    found = db.execute('''SELECT s.user_id, s.workspace_id, u.email, u.name, w.name AS workspace, w.plan, m.role, m.title
        FROM sessions s JOIN users u ON u.id=s.user_id JOIN workspaces w ON w.id=s.workspace_id
        JOIN members m ON m.workspace_id=w.id AND m.user_id=u.id
        WHERE s.token_hash=? AND s.expires_at > ?''', (hashlib.sha256(token.encode()).hexdigest(), now())).fetchone()
    return row(found)


def drop_session(db, token):
    if token:
        db.execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(token.encode()).hexdigest(),))


def workspace_json(db, workspace_id, column, default):
    value = db.execute(f'SELECT {column} FROM workspaces WHERE id=?', (workspace_id,)).fetchone()[0]
    try:
        stored = json.loads(value or '{}')
    except ValueError:
        stored = {}
    return {**default, **{k: v for k, v in stored.items() if k in default}}


def set_workspace_json(db, workspace_id, column, value):
    db.execute(f'UPDATE workspaces SET {column}=? WHERE id=?', (json.dumps(value, ensure_ascii=False), workspace_id))


# ---------- clusters and servers ----------

def cluster(db, workspace_id, cluster_id):
    found = db.execute('SELECT * FROM clusters WHERE id=? AND workspace_id=?', (cluster_id, workspace_id)).fetchone()
    return row(found)


def servers(db, cluster_id):
    return [row(item) for item in db.execute("SELECT * FROM servers WHERE cluster_id=? ORDER BY role='lb' DESC, id",
                                             (cluster_id,))]


def server(db, workspace_id, server_id):
    found = db.execute('''SELECT s.* FROM servers s JOIN clusters c ON c.id=s.cluster_id
        WHERE s.id=? AND c.workspace_id=?''', (server_id, workspace_id)).fetchone()
    return row(found)


def add_alert(db, workspace_id, kind, severity, title, message, cluster_id=None, server_id=None):
    alert_id = db.execute('''INSERT INTO alerts (workspace_id,cluster_id,server_id,kind,severity,title,message,created_at)
        VALUES (?,?,?,?,?,?,?,?)''', (workspace_id, cluster_id, server_id, kind, severity, title, message, now())).lastrowid
    # External delivery happens outside this transaction (see console_notify.drain).
    db.execute('INSERT OR IGNORE INTO outbox VALUES (?,?)', (alert_id, now()))
    return alert_id


def add_member(db, workspace_id, user_id, role, title=''):
    db.execute('INSERT OR REPLACE INTO members (workspace_id,user_id,role,title) VALUES (?,?,?,?)',
               (workspace_id, user_id, role, title))


def create_user(db, email, name, password):
    email = email.strip().lower()
    if db.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
        raise ValueError('이미 가입된 이메일입니다.')
    digest, salt = hash_password(password)
    return db.execute('INSERT INTO users (email,name,password_hash,salt,created_at) VALUES (?,?,?,?,?)',
                      (email, name.strip(), digest, salt, now())).lastrowid


def job(db, workspace_id, job_id):
    found = db.execute('SELECT * FROM jobs WHERE id=? AND workspace_id=?', (job_id, workspace_id)).fetchone()
    if not found:
        return None
    item = row(found)
    item['steps'] = json.loads(item.pop('steps_json'))
    item['result'] = json.loads(item.pop('result_json') or 'null')
    item['options'] = json.loads(item.pop('options_json') or '{}')
    return item
