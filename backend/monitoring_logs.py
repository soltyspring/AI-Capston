"""Local, time-scoped full-text retrieval over imported server logs."""
import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime


LEVELS = ('debug', 'info', 'warning', 'error', 'critical')
PRIORITIES = ('critical', 'critical', 'critical', 'error', 'warning', 'info', 'info', 'debug')
SECRETS = re.compile(
    r'''(?i)\b(?:authorization|cookie|api[_-]?key|access[_-]?token|password|secret)["']?\s*[=:]\s*[^\r\n]+'''
    r'|\bBearer\s+[^\s,;]+'
    r'|\bhttps?://[^\s]+\?[^\s]+'
)
PAYLOADS = re.compile(r'''(?i)\b(?:prompt|request_body|response_body|messages)["']?\s*[=:]\s*[^\r\n]+''')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS server_logs (
    id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, at REAL NOT NULL,
    server TEXT NOT NULL, service TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS server_logs_time ON server_logs(at DESC);
CREATE INDEX IF NOT EXISTS server_logs_server_time ON server_logs(server, at DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS server_logs_fts USING fts5(terms);
'''


def search_terms(value):
    terms = []
    for word in re.findall(r'[a-z0-9_]+|[가-힣]+', value.lower()):
        if re.fullmatch(r'[가-힣]+', word):
            terms.extend(word[i:i+2] for i in range(len(word)-1))
        elif len(word) > 1:
            terms.append(word)
    return terms


QUERY_ALIASES = {
    '배정': 'queue scheduling', '대기': 'queue wait latency', '지연': 'latency timeout slow',
    '첫응답': 'ttft first token response', '완료': 'completion finish timeout',
    '오류': 'error failed exception upstream', '실패': 'error failure failed',
    '장애': 'critical unavailable unhealthy failed error', '압박': 'pressure preemption oom memory',
    '메모리': 'memory oom preemption vram', '가용': 'health healthy unavailable',
}


def query_terms(query):
    compact = re.sub(r'\s+', '', query)
    aliases = [terms for key, terms in QUERY_ALIASES.items() if key in compact]
    return list(dict.fromkeys(search_terms(' '.join(aliases) + ' ' + query)))[:45]


def normalize_log(item, default_server=None):
    """Accept timestamped JSONL records and unmodified journalctl -o json records."""
    if '__REALTIME_TIMESTAMP' in item:
        at = int(item['__REALTIME_TIMESTAMP']) / 1_000_000
        priority = int(item.get('PRIORITY', 6))
        if not 0 <= priority < len(PRIORITIES):
            raise ValueError('invalid journal priority')
        level = PRIORITIES[priority]
    else:
        timestamp = item['timestamp']
        if isinstance(timestamp, str):
            dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                raise ValueError('timestamp must include a timezone')
            at = dt.timestamp()
        else:
            at = float(timestamp)
        level = str(item.get('level', 'info')).lower()
        level = {'warn': 'warning', 'fatal': 'critical'}.get(level, level)
    if not math.isfinite(at) or not 946_684_800 <= at < 4_102_444_800 or level not in LEVELS:
        raise ValueError('invalid timestamp or level')
    server = default_server or item.get('server') or item.get('_HOSTNAME')
    service = item.get('service') or item.get('_SYSTEMD_UNIT') or item.get('SYSLOG_IDENTIFIER') or 'server'
    if not isinstance(server, str) or not re.fullmatch(r'[\w.-]{1,80}', server):
        raise ValueError('server is required (1–80 letters, digits, dots, hyphens or underscores)')
    if not isinstance(service, str) or not re.fullmatch(r'[\w.@-]{1,100}', service):
        raise ValueError('invalid service')
    message = item.get('message', item.get('MESSAGE'))
    if not isinstance(message, str) or not message.strip():
        raise ValueError('nonempty text message is required')
    message = ' '.join(message.split())
    message = PAYLOADS.sub('[본문 생략]', SECRETS.sub('[민감 정보 생략]', message))[:900]
    return at, server.lower(), service, level, message


def import_logs(path, stream, default_server=None, *, since=None):
    """Commit the import atomically and ignore repeat exports of the same log."""
    path.parent.mkdir(parents=True, exist_ok=True)
    imported = 0
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.executescript(SCHEMA)
        with db:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError('expected a JSON object')
                    # journalctl can encode binary values as byte arrays.
                    if '__REALTIME_TIMESTAMP' in item and not isinstance(item.get('MESSAGE'), str):
                        continue
                    row = normalize_log(item, default_server)
                except (ValueError, TypeError, KeyError, OverflowError) as error:
                    raise ValueError(f'Invalid log record at line {number}') from error
                if since is not None and row[0] < since:
                    continue
                if isinstance(item.get('__CURSOR'), str):
                    identity = (row[1], item['__CURSOR'])
                else:
                    # Preserve separate events with different timestamps or request IDs.
                    identity = (row[:4], item.get('message', item.get('MESSAGE')), item.get('id'))
                fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
                result = db.execute('''INSERT OR IGNORE INTO server_logs
                    (fingerprint,at,server,service,level,message) VALUES (?,?,?,?,?,?)''', (fingerprint, *row))
                if result.rowcount:
                    terms = ' '.join(search_terms(' '.join(row[1:])))
                    db.execute('INSERT INTO server_logs_fts(rowid,terms) VALUES (?,?)', (result.lastrowid, terms))
                    imported += 1
    return imported


def example_logs(start, end, server=None):
    day = 86400
    entries = []
    for offset in range(0, 31, 2):
        for seconds, service, level, message in (
            (38_995, 'round-balancer', 'warning', '배정 대기 지연 증가. Queue wait exceeded the configured threshold.'),
            (39_010, 'vllm', 'warning', 'GPU 메모리 압박. KV cache preemption was observed.'),
            (39_064, 'round-balancer', 'error', '모델 서버 응답 오류. Upstream returned HTTP 502.'),
        ):
            at = end - (offset+1)*day + seconds
            if start <= at < end and server in (None, 'ai1'):
                entries.append({'at': at, 'server': 'ai1', 'service': service, 'level': level, 'message': message})
    return entries


def retrieve_logs(path, source, start, end, server=None, query=None, limit=5):
    terms = query_terms(query) if query else []
    if source == 'example':
        entries = example_logs(start, end, server)
        counts = Counter(entry['level'] for entry in entries)
        if terms:
            wanted = set(terms)
            entries = [(len(wanted.intersection(search_terms(entry['message']))), entry) for entry in entries]
            entries = [entry for score, entry in sorted(entries, key=lambda pair: (pair[0], pair[1]['at']),
                                                         reverse=True) if score]
        else:
            entries.sort(key=lambda row: (LEVELS.index(row['level']), row['at']), reverse=True)
        return {'available': True, 'counts': dict(counts), 'entries': entries[:limit]}
    if path is None or not path.is_file():
        return {'available': False, 'counts': {}, 'entries': []}

    where = 'l.at >= ? AND l.at < ?'
    args = (start, end)
    if server:
        where += ' AND l.server = ?'
        args += (server,)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        counts = dict(db.execute(f'SELECT level, COUNT(*) FROM server_logs l WHERE {where} GROUP BY level', args))
        columns = 'l.at,l.server,l.service,l.level,l.message'
        if terms:
            match = ' OR '.join('"'+term+'"' for term in terms)
            rows = db.execute(f'''SELECT {columns} FROM server_logs_fts
                JOIN server_logs l ON l.id = server_logs_fts.rowid
                WHERE server_logs_fts MATCH ? AND {where} ORDER BY rank, l.at DESC LIMIT ?''', (match, *args, limit))
        else:
            rows = db.execute(f'''SELECT {columns} FROM server_logs l WHERE {where}
                AND l.level IN ('warning','error','critical')
                ORDER BY CASE l.level WHEN 'critical' THEN 0 WHEN 'error' THEN 1 ELSE 2 END, l.at DESC LIMIT ?''', (*args, limit))
        return {'available': True, 'counts': counts, 'entries': [dict(row) for row in rows]}
