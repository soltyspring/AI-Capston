"""Pull only operating telemetry over an existing SSH connection into a local SQLite snapshot."""
import argparse
import gzip
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.monitoring_logs import import_logs

TABLES = {
    'real_requests': ('received_at REAL, server_id TEXT, status TEXT, failure_reason TEXT, '
                      'queue_wait_seconds REAL, first_response_seconds REAL, completion_seconds REAL, http_status INTEGER'),
    'resource_samples': ('sampled_at REAL, server_id TEXT, healthy INTEGER, waiting_requests REAL, '
                         'running_requests REAL, router_waiting REAL, gpu_utilization_pct REAL, '
                         'gpu_memory_used_mib REAL, gpu_memory_total_mib REAL, cpu_pct REAL, memory_pct REAL'),
    'resource_incidents': 'server_id TEXT, started_at REAL, ended_at REAL',
}
LIMITS = {'real_requests': 300_000, 'resource_samples': 5_500_000, 'resource_incidents': 100_000}

REMOTE = '''
import gzip,json,pathlib,sqlite3,sys,time
from contextlib import closing
path=pathlib.Path.home()/'.local/share/aicap/data/monitor.sqlite3'
end=int(time.time())
start=end-60*86400
with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=4)) as db, gzip.GzipFile(fileobj=sys.stdout.buffer, mode='wb', compresslevel=3) as out:
    db.execute('pragma query_only=on')
    db.execute('begin')
    out.write((json.dumps([end,start])+'\\n').encode())
    for name,fields,condition,limit in __TABLES__:
        present={row[1] for row in db.execute(f'PRAGMA table_info({name})')}
        fields=[field for field in fields if field in present]
        cursor=db.execute(f'SELECT {",".join(fields)} FROM {name} WHERE {condition} LIMIT ?', (start,end,limit+1))
        out.write((json.dumps({'table':name,'columns':fields})+'\\n').encode())
        for i,row in enumerate(cursor):
            if i>=limit: raise SystemExit(f'{name} exceeded snapshot limit')
            out.write((json.dumps(row,separators=(',',':'))+'\\n').encode())
    out.write(b'null\\n')
'''


def column_names(ddl):
    return [column.split()[0] for column in ddl.split(',')]


def load_packet(records, db, totals):
    """Write the streamed tables; older remote scripts sent only a table name before rows."""
    table = columns = None
    batch = []

    def flush():
        if batch:
            marks = ','.join('?' for _ in batch[0])
            db.executemany(f'INSERT INTO {table} ({",".join(columns)}) VALUES ({marks})', batch)
            totals[table] += len(batch)
            batch.clear()

    for line in records:
        value = json.loads(line)
        if isinstance(value, list):
            if table is None or len(value) != len(columns):
                raise ValueError('Unexpected snapshot row')
            batch.append(value)
            if len(batch) >= 4096:
                flush()
            continue
        flush()
        if value is None:
            return
        name, given = (value.get('table'), value.get('columns')) if isinstance(value, dict) else (value, None)
        if name not in TABLES:
            raise ValueError('Unexpected source table')
        allowed = column_names(TABLES[name])
        columns = allowed[:len(allowed) if name != 'resource_samples' else 4] if given is None else given
        if not columns or any(column not in allowed for column in columns):
            raise ValueError('Unexpected source columns')
        table = name
    raise ValueError('Incomplete snapshot')


def sync(host, identity, destination):
    clauses = {'real_requests': 'received_at>=? AND received_at<=?',
               'resource_samples': 'sampled_at>=? AND sampled_at<=?',
               'resource_incidents': '(ended_at IS NULL OR ended_at>?) AND started_at<=?'}
    fields = [(table, column_names(ddl), clauses[table], LIMITS[table])
              for table, ddl in TABLES.items()]
    script = REMOTE.replace('__TABLES__', repr(fields))
    path = destination.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        packet, partial = Path(temp)/'snapshot.jsonl.gz', Path(temp)/'snapshot.sqlite3'
        with packet.open('wb') as out:
            subprocess.run(['ssh', '-T', '-i', str(identity.expanduser()), '-o', 'BatchMode=yes',
                            '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8', '--', host, 'python3', '-'],
                           input=script.encode('ascii'), stdout=out, check=True, timeout=180)
        totals = dict.fromkeys(TABLES, 0)
        db = sqlite3.connect(partial)
        try:
            with gzip.open(packet, 'rt', encoding='utf-8') as records, db:
                captured, since = json.loads(next(records))
                for table, ddl in TABLES.items():
                    db.execute(f'CREATE TABLE {table} ({ddl})')
                db.execute('CREATE TABLE snapshot_meta (captured_at INTEGER, retained_since INTEGER)')
                db.execute('INSERT INTO snapshot_meta VALUES (?,?)', (captured, since))
                load_packet(records, db, totals)
                db.execute('CREATE INDEX requests_time ON real_requests(received_at)')
                db.execute('CREATE INDEX resources_time ON resource_samples(sampled_at)')
        finally:
            db.close()
        os.replace(partial, path)
    return totals


def ssh_log_target(value):
    server, separator, host = value.partition('=')
    if not separator or not re.fullmatch(r'[\w.-]{1,80}', server) or not re.fullmatch(r'[\w@.:-]{1,160}', host) or host.startswith('-'):
        raise argparse.ArgumentTypeError('expected monitoring-server=ssh-user@ssh-host')
    return server, host


def sync_logs(targets, units, files, identity, index, days):
    count = 0
    since = int(time.time())-days*86400
    index.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=index.parent) as temp:
        output = Path(temp)/'server-logs.jsonl'
        for server, host in targets:
            commands = []
            if units:
                journal = ['journalctl', '--no-pager', '-o', 'json', '--since', f'@{since}', '-n', '25000']
                for unit in units:
                    journal.extend(['-u', unit])
                commands.append(journal)
            commands.extend(['tail', '-n', '25000', '--', filename] for filename in files)
            for command in commands:
                with output.open('wb') as stream:
                    subprocess.run(['ssh', '-T', '-i', str(identity.expanduser()), '-o', 'BatchMode=yes',
                                    '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8', '--', host,
                                    shlex.join(command)], stdout=stream, check=True, timeout=180)
                with output.open(encoding='utf-8-sig') as stream:
                    count += import_logs(index, stream, server, since=since)
    return count


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True)
    parser.add_argument('--identity', type=Path, required=True)
    parser.add_argument('--destination', type=Path,
                        default=Path.home()/'.local/share/aicap/data/qless-ops-snapshot.sqlite3')
    parser.add_argument('--log-target', action='append', type=ssh_log_target, default=[], metavar='SERVER=SSH_HOST')
    parser.add_argument('--log-unit', action='append', default=[], help='systemd unit read on each log target')
    parser.add_argument('--log-file', action='append', default=[], help='remote timestamped JSONL file on each log target')
    parser.add_argument('--log-days', type=int, default=30)
    parser.add_argument('--log-index', type=Path, default=None)
    args = parser.parse_args()
    if (args.log_unit or args.log_file) and not args.log_target:
        parser.error('--log-unit and --log-file require --log-target')
    if not 1 <= args.log_days <= 90:
        parser.error('--log-days must be between 1 and 90')
    totals = sync(args.host, args.identity, args.destination)
    if args.log_target:
        units = args.log_unit or ([] if args.log_file else ['round-balancer.service', 'vllm.service'])
        index = args.log_index or Path(os.environ.get('AICAP_LOG_INDEX', str(args.destination.parent/'server-logs.sqlite3')))
        totals['logs_imported'] = sync_logs(args.log_target, units, args.log_file, args.identity, index.expanduser(), args.log_days)
    print(json.dumps(totals))
