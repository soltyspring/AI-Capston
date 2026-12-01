"""Read-only operating reports for the opt-in localhost dashboard."""
import math
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator

from backend.monitoring_logs import retrieve_logs, search_terms
from backend.monitoring_rag import CHAT_SECTIONS, REPORT_SECTIONS, evidence_for, event_windows, generate, rank_events

KST = timezone(timedelta(hours=9))
DAY = 86400
PERIODS = {'day': ('일간', DAY, 6), 'week': ('주간', 7*DAY, 7), 'month': ('월간', 30*DAY, 10)}
REPORT_TITLES = {key: value[0] for key, value in PERIODS.items()} | {'custom': '지정 기간'}
MAX_REPORT_DAYS = 90
DATE_RANGE = re.compile(
    r'(?<!\d)(?:(?P<year>\d{4})\s*년\s*)?(?P<month>\d{1,2})\s*월\s*(?P<day>\d{1,2})\s*일'
    r'\s*(?:부터\s*)?(?:[~～–-]\s*)?(?:(?P<end_year>\d{4})\s*년\s*)?'
    r'(?:(?P<end_month>\d{1,2})\s*월\s*)?(?P<end_day>\d{1,2})\s*일\s*(?:까지)?'
)
ISO_RANGE = re.compile(r'(\d{4}-\d{2}-\d{2})\s*(?:부터|[~～–]|to)\s*(\d{4}-\d{2}-\d{2})', re.I)
METRICS = {'queue': ('배정 대기 P95', 'queue_wait_seconds'),
           'first': ('첫 응답 P95', 'first_response_seconds'),
           'completion': ('완료 P95', 'completion_seconds')}
FAILURES = {'queue_overflow': '대기열 초과', 'queue_timeout': '배정 대기 초과',
            'upstream_error': '모델 서버 오류', 'no_healthy_server': '가용 서버 없음',
            'request_timeout': '처리 시간 초과', 'request_failed': '기타 요청 실패',
            'stream_ended_without_completion': '완료 신호 없음'}
EXCLUDED = {'client_disconnected', 'request_limit', 'hourly_request_limit',
            'empty_prompt', 'invalid_or_over_limit_input'}
MIN_COMPARE = 20
MAX_ROWS = 150_000
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}
CHECKS = {
    'queue_overflow': '라우터의 대기열 한도와 동시 유입량 확인',
    'queue_timeout': '라우터 배정 대기와 서버별 실행 슬롯 확인',
    'upstream_error': '해당 시각의 모델 서버 로그와 게이트웨이 응답 확인',
    'no_healthy_server': '헬스 체크, 수집기 연결, 모델 프로세스 순서로 확인',
    'request_timeout': '라우터와 모델 서버의 타임아웃 및 지연 구간 확인',
    'stream_ended_without_completion': '스트림 종료, 프록시 타임아웃과 연결 상태 확인',
}


def local_request(request: Request):
    try:
        host = urlsplit('//' + request.headers.get('host', '')).hostname
        origin = request.headers.get('origin')
        local_origin = not origin or (urlsplit(origin).scheme in ('http', 'https') and
                                      urlsplit(origin).hostname in LOCAL_HOSTS)
    except ValueError:
        host, local_origin = None, False
    if (request.client is None or request.client.host not in ('127.0.0.1', '::1') or
            host not in LOCAL_HOSTS or not local_origin or
            request.headers.get('sec-fetch-site') in ('cross-site', 'same-site')):
        raise HTTPException(404)


def date_label(ts, seconds=False):
    return datetime.fromtimestamp(ts, KST).strftime('%m.%d %H:%M:%S' if seconds else '%m.%d %H:%M')


def range_label(start, end):
    a, b = (datetime.fromtimestamp(ts, KST).strftime('%Y.%m.%d %H:%M') for ts in (start, end))
    return f'{a} ~ {b} KST'


def custom_window(start_date, end_date):
    days = (end_date-start_date).days+1
    if not 1 <= days <= MAX_REPORT_DAYS or start_date.year < 2000 or end_date.year > 2099:
        raise ValueError(f'시작일과 종료일을 확인해 주세요. 최대 {MAX_REPORT_DAYS}일을 조회할 수 있습니다.')
    start, end = (int(datetime.combine(day, clock_time.min, KST).timestamp())
                  for day in (start_date, end_date+timedelta(days=1)))
    return start, end, start-days*DAY, start


def question_dates(text, now):
    iso = ISO_RANGE.search(text)
    if iso:
        return date.fromisoformat(iso[1]), date.fromisoformat(iso[2])
    match = DATE_RANGE.search(text)
    if not match:
        return None
    current_year = datetime.fromtimestamp(now, KST).year
    year = int(match['year'] or current_year)
    month = int(match['month'])
    end_month = int(match['end_month'] or month)
    end_year = int(match['end_year'] or (year + (end_month < month)))
    return date(year, month, int(match['day'])), date(end_year, end_month, int(match['end_day']))


def time_windows(period, end, dates=None):
    if dates:
        return custom_window(*dates)
    if period in PERIODS:
        length = PERIODS[period][1]
        return end-length, end, end-2*length, end-length
    local = datetime.fromtimestamp(end, KST)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'today':
        start = int(midnight.timestamp())
        return start, end, start-DAY, end-DAY
    if period == 'yesterday':
        finish = int(midnight.timestamp())
        return finish-DAY, finish, finish-2*DAY, finish-DAY
    if period == 'last_week':
        finish = int((midnight-timedelta(days=midnight.weekday())).timestamp())
        return finish-7*DAY, finish, finish-14*DAY, finish-7*DAY
    finish = midnight.replace(day=1)
    start = (finish-timedelta(days=1)).replace(day=1)
    prior = (start-timedelta(days=1)).replace(day=1)
    start_at = int(start.timestamp())
    return start_at, int(finish.timestamp()), int(prior.timestamp()), start_at


def db_records(path, start, end, server, current_start):
    if not path.is_file():
        return [], [], {}, None
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        db.row_factory = sqlite3.Row
        records = db.execute('''SELECT received_at, server_id, status, failure_reason,
                queue_wait_seconds, first_response_seconds, completion_seconds, http_status
            FROM real_requests WHERE received_at >= ? AND received_at < ? AND (? IS NULL OR server_id = ?) LIMIT ?''',
                             (start, end, server, server, MAX_ROWS+1)).fetchall()
        if len(records) > MAX_ROWS:
            raise HTTPException(422, '조회 기록이 너무 많습니다. 더 짧은 기간을 선택해 주세요.')
        pressure = db.execute('''SELECT server_id, started_at, ended_at FROM resource_incidents
            WHERE started_at < ? AND (ended_at IS NULL OR ended_at > ?) AND (? IS NULL OR server_id = ?)
            ORDER BY started_at DESC LIMIT 4''', (end, start, server, server)).fetchall()
        snapshot = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshot_meta'").fetchone()
        captured = db.execute('SELECT captured_at FROM snapshot_meta').fetchone()[0] if snapshot else None
        bounds = db.execute('SELECT MIN(sampled_at),MAX(sampled_at),COUNT(DISTINCT sampled_at) FROM resource_samples '
                            'WHERE sampled_at>=? AND sampled_at<? AND (? IS NULL OR server_id = ?)',
                            (current_start, end, server, server)).fetchone()
        coverage = {'first': bounds[0], 'last': bounds[1], 'polls': bounds[2]}
        state = db.execute('''SELECT sampled_at, GROUP_CONCAT(CASE WHEN healthy=0 THEN server_id END), COUNT(*)
            FROM resource_samples WHERE sampled_at>=? AND sampled_at<? AND (? IS NULL OR server_id = ?)
            GROUP BY sampled_at ORDER BY sampled_at''', (current_start, end, server, server))
        coverage.update(observation_windows(state))
    return records, pressure, coverage, captured


def observation_windows(rows):
    windows = []
    first = last = None
    previous = None
    servers = set()
    count = all_unreachable = unavailable = 0

    def close():
        if first is not None:
            windows.append({'start': first, 'last': last, 'servers': sorted(servers), 'polls': count,
                            'all_unreachable': all_unreachable})

    for at, flags, total in rows:
        if not flags or (previous is not None and at - previous > 12):
            close()
            first = None
            servers.clear()
            count = all_unreachable = 0
        if flags:
            flagged = flags.split(',')
            first = at if first is None else first
            last = at
            servers.update(flagged)
            count += 1
            unavailable += 1
            all_unreachable += int(total >= 2 and len(flagged) == total)
        previous = at
    close()
    return {'unavailable_polls': unavailable, 'windows_count': len(windows),
            'windows': sorted(windows, key=lambda w: (w['polls'], w['last']), reverse=True)[:4]}


def example_records(start, end):
    """Deterministic synthetic traffic; never seeded into the operating database."""
    rows, pressure = [], []
    for day in range(int((end-start)//DAY)+2):
        anchor = end - (day+1)*DAY
        for s, server in enumerate(('ai', 'ai1', 'ai2')):
            for i in range(28 + (day*7+s*5) % 22):
                at = anchor + (i*1973+s*139+850) % DAY
                if not start <= at < end:
                    continue
                queue = .055 + ((i*17+day*13+s*19) % 113)/1000 + s*.029
                if s == 1 and day < 8 and i % 4 != 0:
                    queue += .30 if day == 0 else .14 + day*.018
                failed = (i+day*8+s*21) % (13 if s == 1 and day < 6 else 60) == 0
                first = queue + .32 + ((i*57+day*19+s*12) % 510)/1000
                rows.append(dict(received_at=at, server_id=server, status='failed' if failed else 'completed',
                                 failure_reason='upstream_error' if failed else None, http_status=502 if failed else None, queue_wait_seconds=queue,
                                 first_response_seconds=None if failed else first,
                                 completion_seconds=None if failed else first + 1.1 + ((i*23+day) % 79)/16))
        if day in (0, 2, 5) and start <= anchor+55000 < end:
            pressure.append(dict(server_id='ai1', started_at=anchor+55000, ended_at=anchor+55000+840+day*180))
    return rows, pressure


def metric_values(rows, field):
    for row in rows:
        value = row[field]
        if ((field == 'queue_wait_seconds' or row['status'] == 'completed') and
                value is not None and math.isfinite(value) and value >= 0):
            yield value


def metric_stats(rows, field):
    values = sorted(metric_values(rows, field))
    return {'ms': round(values[math.ceil(len(values)*.95)-1]*1000, 2) if values else None, 'n': len(values)}


def compare_metric(current, previous, field):
    now, before = metric_stats(current, field), metric_stats(previous, field)
    change = round(now['ms']-before['ms'], 2) if min(now['n'], before['n']) >= MIN_COMPARE else None
    return {'current': now, 'previous': before, 'delta_ms': change}


def failure_details(rows):
    groups = defaultdict(list)
    for row in rows:
        if row['status'] == 'failed' and row['failure_reason'] not in EXCLUDED:
            reason = row['failure_reason']
            groups[(reason if reason in FAILURES else 'request_failed', row['server_id'])].append(row)
    details = []
    for (reason, server), group in groups.items():
        stamps = [row['received_at'] for row in group]
        counts = Counter(row['http_status'] for row in group if row['http_status'] is not None)
        details.append({'label': FAILURES[reason], 'server': server or '배정 전/미기록', 'count': len(group),
                        'first': min(stamps), 'last': max(stamps), 'http': dict(sorted(counts.items())),
                        'check': CHECKS.get(reason, '해당 시간대의 라우터와 요청 처리 로그 확인')})
    return sorted(details, key=lambda item: (-item['count'], -item['last'], item['server']))


def event_documents(current_rows, prior_rows, start, end, previous, previous_end, pressure, coverage, query=None):
    step = 3600
    current = event_windows(current_rows, start, end, step)
    prior = event_windows(prior_rows, previous, previous_end, step)
    events = []

    def add_event(name, first, last, description, terms, errors=0, change=0):
        events.append({'label': f'{name} · {range_label(first, last)}', 'text': description,
                       'at': first, 'errors': errors, 'change': change,
                       'terms': ' '.join(search_terms(f'{name} {description} {terms}'))})

    for (server, index), rows in current.items():
        at = start+index*step
        name = server or '배정 전/미기록'
        previous_rows = prior.get((server, index), [])
        parts = [f'요청 {len(rows):,}건']
        changes = []
        for label, field in METRICS.values():
            current_stats, before = metric_stats(rows, field), metric_stats(previous_rows, field)
            if not current_stats['n']:
                continue
            value = f"{label} {current_stats['ms']:g}ms (표본 {current_stats['n']}건"
            if min(current_stats['n'], before['n']) >= MIN_COMPARE:
                change = round(current_stats['ms']-before['ms'], 2)
                changes.append(abs(change))
                value += f", 직전 동시간 구간 {before['ms']:g}ms, 변화 {change:+g}ms"
            parts.append(value + ')')
        failures = failure_details(rows)
        for failure in failures:
            parts.append(f"{failure['label']} {failure['count']}건" +
                         (f" (HTTP {', '.join(f'{code} {n}건' for code, n in failure['http'].items())})" if failure['http'] else ''))
        reason_codes = {row['failure_reason'] for row in rows if row['failure_reason']}
        description = ' · '.join(parts)
        terms = ' '.join(sorted(reason_codes))
        if changes:
            terms += ' 증가 감소 변화 지연 latency'
        add_event(name, at, min(at+step, end), description, terms,
                  errors=sum(f['count'] for f in failures), change=max(changes, default=0))
    for row in pressure:
        if row['started_at'] < end and (row['ended_at'] is None or row['ended_at'] > start):
            description = 'GPU 메모리 압박 관측' + (' · 종료 시각 미기록' if row['ended_at'] is None else '')
            add_event(row['server_id'], max(row['started_at'], start), min(row['ended_at'] or end, end),
                      description, 'GPU memory pressure preemption oom', errors=1)
    for row in coverage.get('windows', []):
        add_event(', '.join(row['servers']), row['start'], row['last'],
                  f"상태 확인 불가 {row['polls']}회 관측 · 원인 미확인", 'unavailable health status', errors=1)
    return [dict(id=f'E{i}', kind='event', label=item['label'], text=item['text'])
            for i, item in enumerate(rank_events(events, query, limit=4), 1)]


def report(path, source, period, end=None, server=None, *, dates=None, log_path=None, query=None):
    end = int(time.time()) if end is None else end
    start, end, previous, previous_end = time_windows(period, end, dates)
    if source == 'example':
        rows, pressure = example_records(previous, end)
        coverage, captured = {}, None
    else:
        rows, pressure, coverage, captured = db_records(path, previous, end, server, start)
    current, prior = defaultdict(list), defaultdict(list)
    for row in rows:
        if server and row['server_id'] != server:
            continue
        if start <= row['received_at'] < end:
            current[row['server_id']].append(row)
        elif previous <= row['received_at'] < previous_end:
            prior[row['server_id']].append(row)
    current_rows = [row for group in current.values() for row in group]
    prior_rows = [row for group in prior.values() for row in group]
    def totals(group):
        completed = sum(r['status'] == 'completed' for r in group)
        failures = Counter(FAILURES.get(r['failure_reason'], '기타 요청 실패') for r in group
                           if r['status'] == 'failed' and r['failure_reason'] not in EXCLUDED)
        failed = failures.total()
        return dict(requests=len(group), completed=completed, failed=failed,
                    first_slo=sum(value > 2 for value in metric_values(group, 'first_response_seconds')),
                    completion_slo=sum(value > 30 for value in metric_values(group, 'completion_seconds')),
                    error_rate=round(100*failed/(completed+failed), 2) if completed+failed else None,
                    failure_breakdown=[{'label': label, 'count': count} for label, count in failures.most_common()])
    servers = []
    for name in sorted((current.keys() | prior.keys()) - {None, ''}):
        g, b = current[name], prior[name]
        item = {'name': name, 'requests': len(g), 'metrics': {}}
        for key, (_, field) in METRICS.items():
            item['metrics'][key] = compare_metric(g, b, field)
        servers.append(item)
    length, count = end-start, PERIODS.get(period, (None, None, 6))[2]
    buckets = [[] for _ in range(count)]
    if length:
        for row in current_rows:
            index = min(count-1, int((row['received_at']-start)*count/length))
            buckets[index].append(row)
    trend = [{'label': date_label(start+length*i/count), 'requests': len(bucket),
              **metric_stats(bucket, 'queue_wait_seconds')} for i, bucket in enumerate(buckets)]
    events = [{'server': event['server_id'], 'start': date_label(max(start, event['started_at'])),
               'end': date_label(min(end, event['ended_at'])) if event['ended_at'] is not None else None,
               'clipped': event['started_at'] < start or (event['ended_at'] or end) > end}
              for event in pressure if (not server or event['server_id'] == server)
              and event['started_at'] < end and (event['ended_at'] is None or event['ended_at'] > start)][:4]
    logs = retrieve_logs(log_path, source, start, end, server, query, limit=4)
    logs_evidence = [dict(id=f'L{i}', kind='log',
                          label=f"{log['server']} · {datetime.fromtimestamp(log['at'], KST):%Y.%m.%d %H:%M:%S} KST · {log['service']} · {log['level']}",
                          text=log['message']) for i, log in enumerate(logs['entries'], 1)]
    evidence = event_documents(current_rows, prior_rows, start, end, previous, previous_end,
                               [row for row in pressure if not server or row['server_id'] == server], coverage, query)
    evidence += logs_evidence
    return {'source': source, 'period': period, 'as_of': end, 'range': range_label(start, end),
            'start': dates[0].isoformat() if dates else None, 'end': dates[1].isoformat() if dates else None,
            'baseline': range_label(previous, previous_end), 'current': totals(current_rows), 'previous': totals(prior_rows),
            'snapshot_at': captured, 'scope_seconds': length, 'coverage': coverage,
            'failure_details': failure_details(current_rows), 'servers': servers, 'trend': trend, 'events': events,
            'min_compare': MIN_COMPARE, 'evidence': evidence,
            'performance': [{'label': label, **compare_metric(current_rows, prior_rows, field)}
                            for label, field in METRICS.values()],
            'log_summary': {'available': logs['available'], 'counts': logs['counts']}}


def monitoring_evidence(data, metric=None):
    now, before = data['current'], data['previous']
    facts = []
    if now['requests'] or before['requests']:
        facts.append(dict(id='M1', kind='metric', label=f"운영 DB 집계 · {data['range']}",
                          text=f"요청 이번 {now['requests']}건 / 직전 {before['requests']}건 · 이번 성공 {now['completed']}건, 운영 오류 {now['failed']}건 · 첫 응답 2초 초과 {now['first_slo']}건, 완료 30초 초과 {now['completion_slo']}건"))
    for index, (key, (label, _)) in enumerate(METRICS.items(), 2):
        if metric and metric != key:
            continue
        candidates = [(server['name'], server['metrics'][key]) for server in data['servers']
                      if server['metrics'][key]['current']['n']]
        candidates.sort(key=lambda pair: abs(pair[1]['delta_ms'] or 0), reverse=True)
        overview = data['performance'][index-2]
        groups = [('집계 범위 전체', overview)] + candidates[:4] if overview['current']['n'] else candidates[:4]
        lines = []
        for name, values in groups:
            previous, current, delta = values['previous'], values['current'], values['delta_ms']
            past = '표본 없음' if previous['ms'] is None else f"{previous['ms']:g}ms ({previous['n']}건)"
            change = '비교 표본 부족' if delta is None else f"변화 {delta:+g}ms"
            lines.append(f"{name} 직전 {past}, 이번 {current['ms']:g}ms ({current['n']}건), {change}")
        if lines:
            facts.append(dict(id=f'M{index}', kind='metric', label=f'{label} · 운영 DB', text=' · '.join(lines)))
    issues = [f"{row['server']} {row['label']} {row['count']}건" for row in data['failure_details'][:3]]
    if data['coverage'].get('windows_count'):
        issues.append(f"상태 확인 불가 {data['coverage']['windows_count']}구간")
    if data['events']:
        issues.append('GPU 메모리 압박 관측: ' + ', '.join(dict.fromkeys(row['server'] for row in data['events'])))
    counts = data['log_summary']['counts']
    if counts:
        issues.append('서버 로그 ' + ', '.join(f'{level} {counts[level]}건' for level in ('critical','error','warning') if counts.get(level))
                      if any(counts.get(level) for level in ('critical','error','warning')) else '서버 로그에 경고·오류 수준 기록 없음')
    if issues or now['requests']:
        facts.append(dict(id='M5', kind='incident', label=f"오류·관측 집계 · {data['range']}",
                          text=' · '.join(issues) if issues else '조회된 요청에 운영 오류나 별도 관측 이상이 기록되지 않았습니다.'))
    return facts + data['evidence']


def model_context(data, verified_answer=None):
    return {'period': data['range'], 'comparison': data['baseline'], 'source': data['source'],
            'log_index_available': data['log_summary']['available'], 'minimum_comparison_samples': MIN_COMPARE,
            'verified_answer': verified_answer}


def answer_question(path, source, question, end=None, *, log_path=None, dates=None):
    text = question.strip().lower()
    end = int(time.time()) if end is None else end
    try:
        dates = question_dates(text, end) or dates
        if dates:
            custom_window(*dates)
    except (ValueError, OverflowError):
        return {'answer': '날짜 범위를 확인해 주세요. 예: 11월 20일부터 25일까지', 'range': None, 'rows': []}
    period = ('month' if re.search(r'(?<!\d)30\s*일|한\s*달|월간', text) else
              'week' if re.search(r'(?<!\d)7\s*일|일\s*주일|주간', text) else 'day')
    for pattern, name in ((r'지난\s*달|지난\s*월', 'last_month'), (r'지난\s*주', 'last_week'), ('어제', 'yesterday'), ('오늘', 'today')):
        if re.search(pattern, text):
            period = name
            break
    unsupported = re.search(r'\d+\s*(?:시간|일|주|개월|월|년)',
                            re.sub(r'(?<!\d)(24\s*시간|7\s*일|30\s*일)', '', text))
    metric = ('first' if re.search(r'첫\s*(응답|토큰)|ttft', text) else 'completion' if '완료' in text else
              'queue' if re.search(r'대기|지연|느린|느려|빠른|빨라|latency', text) else None)
    incidents = bool(re.search(r'장애|실패|에러|오류|압박', text))
    decrease = bool(re.search(r'줄었|감소|낮아|개선', text))
    wants_count = bool(re.search(r'요청\s*(수|량|건수)|몇\s*건|트래픽|요약|현황', text))
    if unsupported and not dates:
        return {'answer': '오늘·어제·지난주·지난달, 최근 24시간·7일·30일 또는 날짜 범위(예: 11월 20일부터 25일까지)를 지정해 주세요.', 'range': None, 'rows': []}
    refs = set(re.findall(r'(?<![\w])ai\d*(?![a-z0-9_.-])', text))
    refs.update(re.findall(r'(?<![\w])(?:서버|server)\s+([a-z][a-z0-9_.-]{0,79})(?=\s|[가-힣]|[?!,]|$)', text))
    aliases = {'a': 'ai', 'b': 'ai1', 'c': 'ai2'}
    refs = {aliases.get(ref, ref) for ref in refs}
    server = next(iter(refs)) if len(refs) == 1 else None
    if len(refs)>1:
        return {'answer':'서버 하나를 지정하거나, 서버 이름 없이 전체 비교를 요청해 주세요.', 'range':None,'rows':[]}
    data = report(path, source, 'custom' if dates else period, end, server, dates=dates,
                  log_path=log_path, query=text)
    totals = data['current']
    rows = []
    if not totals['requests'] and not data['events'] and not data['coverage'].get('windows_count'):
        if metric and re.search(r'증가|변화|비교|늘어|늘었|감소', text):
            message = f"이번 기간에 기록된 요청이 없어 {METRICS[metric][0]} 변화를 판단할 수 없습니다. 직전 기간 요청: {data['previous']['requests']:,}건."
        else:
            message = '이 기간에 조회된 요청이나 압박 기록이 없습니다. 기록만으로 정상 가동 여부를 판단할 수 없습니다.'
    elif metric:
        label = METRICS[metric][0]
        observed = [s for s in data['servers'] if s['metrics'][metric]['current']['n']]
        valid = [s for s in observed if s['metrics'][metric]['delta_ms'] is not None]
        direction = -1 if decrease else 1
        ranked = sorted(valid, key=lambda s: direction*s['metrics'][metric]['delta_ms'], reverse=True)
        change = bool(re.search(r'늘었|늘어|증가|변화|비교|느려|빨라|줄었|감소|낮아|개선', text))
        if change and ranked:
            top = ranked[0]
            stats = top['metrics'][metric]
            word = '감소' if decrease else '증가'
            if direction*stats['delta_ms'] > 0:
                message = f"{top['name']}의 {label}가 가장 많이 {word}했습니다. {stats['previous']['ms']:,}ms에서 {stats['current']['ms']:,}ms로 {abs(stats['delta_ms']):,}ms {word}했습니다."
            else:
                message = f'비교 가능한 서버에서 {label} {word}가 관측되지 않았습니다.'
        elif change:
            message = (f"{label}의 증가·감소 여부를 판단할 수 없습니다. 이번 기간 요청은 {totals['requests']:,}건, "
                       f"직전 기간은 {data['previous']['requests']:,}건입니다. 서버마다 양쪽 기간에 유효 표본이 각각 {MIN_COMPARE}건 필요합니다.")
        elif observed:
            top = sorted(observed, key=lambda s: s['metrics'][metric]['current']['ms'], reverse='빠른' not in text)[0]
            stats = top['metrics'][metric]['current']
            message = f"{top['name']}의 {label}는 {stats['ms']:,}ms입니다. (표본 {stats['n']:,}건)"
        else:
            message = f'{label}를 계산할 유효 표본이 없습니다.'
        rows = [{'server': s['name'], **s['metrics'][metric]} for s in (ranked+[s for s in observed if s not in valid])[:6]]
        if incidents and data['failure_details']:
            failure = data['failure_details'][0]
            message += f" 별도로 {failure['server']}에서 {failure['label']} {failure['count']:,}건이 기록됐습니다."
    elif incidents:
        failure_types = ', '.join(f"{entry['label']} {entry['count']:,}건" for entry in totals['failure_breakdown'][:3])
        message = f"관측된 운영 오류는 {totals['failed']:,}건입니다." if totals['requests'] else '운영 요청 기록이 없어 오류 건수를 확인할 수 없습니다.'
        if failure_types:
            message += f' 주요 유형: {failure_types}.'
        coverage = data['coverage']
        if coverage.get('windows_count'):
            message += f" 별도로 상태 확인 불가 {coverage['windows_count']:,}구간이 기록됐습니다."
        if data['events']:
            message += f" GPU 메모리 압박 기록(최대 4개): {', '.join(dict.fromkeys(e['server'] for e in data['events']))}."
        message += ' 오류·압박 기록만으로 장애 원인이나 정상 가동 여부를 확정할 수 없습니다.'
    elif wants_count:
        message = f"요청 {totals['requests']:,}건 중 성공 완료 {totals['completed']:,}건, 운영 오류 {totals['failed']:,}건을 기록했습니다."
    else:
        message = '검색된 근거와 이 기간의 운영 기록을 확인해 주세요.'
    evidence = monitoring_evidence(data, metric)
    relevant_logs = [item for item in evidence if item['kind'] == 'log']
    if relevant_logs and (not totals['requests'] or not (metric or incidents or wants_count)):
        message = f'기간과 질문에 해당하는 서버 로그 {len(relevant_logs)}개를 근거에 표시했습니다.'
    state, generated = generate(question, CHAT_SECTIONS, evidence, model_context(data, message))
    return {'answer': generated[0]['text'] if generated else message, 'verified_answer': message if generated else None,
            'range': data['range'], 'baseline': data['baseline'], 'rows': rows, 'snapshot_at': data['snapshot_at'],
            'metric': METRICS[metric][0] if metric else None, 'generation': state,
            'refs': generated[0]['refs'] if generated else [], 'evidence': evidence, 'log_summary': data['log_summary']}


class DateSelection(BaseModel):
    start: date | None = None
    end: date | None = None

    @property
    def dates(self):
        return (self.start, self.end) if self.start and self.end else None

    @model_validator(mode='after')
    def validate_dates(self):
        if (self.start is None) != (self.end is None):
            raise ValueError('시작일과 종료일을 모두 지정해 주세요.')
        if self.dates:
            custom_window(*self.dates)
        return self


class Question(DateSelection):
    source: Literal['local', 'example'] = 'local'
    question: str = Field(min_length=1, max_length=250)


class ReportHeader(BaseModel):
    company: str = Field(default='', max_length=60)
    department: str = Field(default='', max_length=45)
    role: str = Field(default='', max_length=40)
    author: str = Field(default='', max_length=35)
    recipient: str = Field(default='', max_length=50)
    service: str = Field(default='QLess AI 추론 서비스', max_length=60)


class ReportRequest(DateSelection):
    source: Literal['local', 'example'] = 'local'
    period: Literal['day', 'week', 'month', 'custom'] = 'custom'
    as_of: int | None = Field(default=None, ge=1_577_836_800, le=4_102_444_800)
    report_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    header: ReportHeader = Field(default_factory=ReportHeader)

    @model_validator(mode='after')
    def validate_period(self):
        if (self.period == 'custom') != bool(self.dates):
            raise ValueError('지정 기간 리포트에는 시작일과 종료일이 필요합니다.')
        return self


def report_actions(data):
    actions = []
    if data['failure_details']:
        failure = data['failure_details'][0]
        actions.append({'priority': '우선', 'owner': '추론 서비스 운영', 'due': '다음 운영 점검 전',
                        'action': f"{failure['server']}의 {failure['label']} 발생 시각을 요청 기록과 대조하고 원인·재발 여부를 확인합니다."})
    elif any(data['log_summary']['counts'].get(level) for level in ('error', 'critical')):
        actions.append({'priority': '우선', 'owner': '추론 서비스 운영', 'due': '다음 운영 점검 전',
                        'action': '오류 수준 서버 로그의 발생 시각을 성공·실패 요청 기록과 대조해 서비스 영향을 확인합니다.'})
    if data['coverage'].get('windows_count') or not data['log_summary']['available']:
        actions.append({'priority': '확인', 'owner': '인프라·모니터링', 'due': '다음 근무조 인계 시',
                        'action': '상태 수집과 로그 연결 범위를 점검하고 기록이 비는 구간을 확인합니다.'})
    queue = data['performance'][0]
    if queue['delta_ms'] is None or queue['delta_ms'] > 0 or not actions:
        action = ('비교 구간의 지연 표본을 확보해 동일 기준으로 다시 집계합니다.' if queue['delta_ms'] is None else
                  '지연이 큰 시간대에 동시 요청 수와 서버별 처리 용량을 대조합니다.' if queue['delta_ms'] > 0 else
                  '동일 기준으로 지연과 오류 추이를 계속 확인합니다.')
        actions.append({'priority': '검토', 'owner': 'AI 인프라 운영', 'due': '다음 운영 리뷰', 'action': action})
    return actions


def report_findings(data):
    now, before = data['current'], data['previous']
    if not now['requests'] or not before['requests']:
        summary = '이번 또는 직전 기간의 요청 기록이 없어 요청량을 비교하기 어렵습니다.'
    else:
        direction = '늘었습니다' if now['requests'] > before['requests'] else '줄었습니다' if now['requests'] < before['requests'] else '같았습니다'
        summary = f'요청량이 직전 기간보다 {direction}.'
    if now['failed']:
        summary += ' 이번 기간에는 운영 오류가 기록됐습니다.'
    elif now['requests']:
        summary += ' 계측된 요청에서는 운영 오류가 기록되지 않았습니다.'

    issues = [item['label'] for item in data['failure_details'][:2]]
    if issues:
        incident = f"주요 요청 오류 유형은 {', '.join(dict.fromkeys(issues))}입니다. 장애 원인은 미확인입니다."
    elif data['log_summary']['counts'].get('error') or data['log_summary']['counts'].get('critical'):
        incident = '오류 수준 서버 로그가 관측됐습니다. 서비스 영향을 판단할 실패 요청 근거가 부족합니다.'
    else:
        incident = '현재 계측 범위에서 주요 요청 오류는 확인되지 않았습니다. 전체 서비스 상태는 단정할 수 없습니다.'

    queue = data['performance'][0]['delta_ms']
    if queue is None:
        trend = '직전과 이번 기간에 비교 가능한 배정 대기 표본이 부족합니다.'
    else:
        change = '늘었습니다' if queue > 0 else '줄었습니다' if queue < 0 else '유지됐습니다'
        trend = f'전체 배정 대기 시간이 직전 기간보다 {change}.'
    return {'summary': summary, 'incidents': incident, 'trend': trend}


def build_report(path, log_path, body):
    """Report data for one ReportRequest (used by the local router and the signed-in console)."""
    try:
        data = report(path, body.source, body.period, body.as_of, dates=body.dates, log_path=log_path)
    except sqlite3.Error:
        raise HTTPException(503, '로컬 운영 기록을 읽지 못했습니다. DB 상태를 확인해 주세요.') from None
    data['evidence'] = monitoring_evidence(data)
    findings = report_findings(data)
    data['generation'], generated = generate(
        '지정 기간의 운영 현황과 주요 장애 징후, 직전 대비 성능 추이를 보고하세요.',
        REPORT_SECTIONS, data['evidence'], {**model_context(data), 'section_findings': findings,
                                            'queue_change': data['performance'][0]['delta_ms']})
    model_notes = {item['key']: {**item, 'origin': 'model'} for item in generated}
    data['narrative'] = []
    if data['evidence']:
        for key, label in REPORT_SECTIONS.items():
            refs = [item['id'] for item in evidence_for(key, data['evidence'])[:1]]
            data['narrative'].append(model_notes.get(key, {'key': key, 'label': label, 'text': findings[key],
                                                           'refs': refs, 'origin': 'metrics'}))
    header = {key: ' '.join(value.split()) for key, value in body.header.model_dump().items()}
    generated_at = int(time.time())
    document_date = datetime.fromtimestamp(generated_at, KST).strftime('%Y%m%d')
    data['document'] = {**header, 'service': header['service'] or 'QLess AI 추론 서비스',
                        'generated_at': generated_at, 'number': f'OPS-{document_date}-{uuid4().hex[:6].upper()}'}
    data['actions'] = report_actions(data)
    return data


def default_paths():
    """Operating DB (snapshot first) and log index, the same defaults backend.api uses."""
    path = Path(os.environ.get('AICAP_MONITOR_SNAPSHOT') or os.environ.get('AICAP_MONITOR_DB') or
                str(Path.home()/'.local/share/aicap/data/monitor.sqlite3')).expanduser()
    return path, Path(os.environ.get('AICAP_LOG_INDEX', str(path.parent/'server-logs.sqlite3'))).expanduser()


def router_for(path: Path):
    router = APIRouter(prefix='/api/monitoring-local', dependencies=[Depends(local_request)], include_in_schema=False)
    no_cache = {'Cache-Control': 'no-store'}
    log_path = Path(os.environ.get('AICAP_LOG_INDEX', str(path.parent/'server-logs.sqlite3'))).expanduser()
    cache = {}
    cache_lock = Lock()

    @router.post('/chat')
    def chat(body: Question, response: Response):
        response.headers.update(no_cache)
        try:
            return answer_question(path, body.source, body.question, log_path=log_path, dates=body.dates)
        except sqlite3.Error:
            raise HTTPException(503, '로컬 운영 기록을 읽지 못했습니다. DB 상태를 확인해 주세요.') from None

    def get_report(body):
        return build_report(path, log_path, body)

    @router.post('/report')
    def preview(body: ReportRequest, response: Response):
        response.headers.update(no_cache)
        data = get_report(body)
        token, now = uuid4().hex, time.monotonic()
        data['report_id'] = token
        with cache_lock:
            while cache and (len(cache) >= 16 or now-cache[next(iter(cache))][0] > 1800):
                del cache[next(iter(cache))]
            cache[token] = (now, data)
        return data

    @router.post('/report.pdf')
    def pdf(body: ReportRequest):
        try:
            from backend.monitoring_pdf import render_pdf
        except ImportError:
            raise HTTPException(503, 'PDF 구성 요소가 설치되지 않았습니다.') from None
        if body.report_id:
            with cache_lock:
                snapshot = cache.get(body.report_id)
            if not snapshot or time.monotonic()-snapshot[0] > 1800:
                raise HTTPException(409, '미리보기가 만료되었습니다. 리포트를 다시 만들어 주세요.')
            data = snapshot[1]
            if (data['source'], data['period'], data['start'], data['end']) != (
                    body.source, body.period, body.start.isoformat() if body.start else None,
                    body.end.isoformat() if body.end else None):
                raise HTTPException(409, '리포트 조건이 바뀌었습니다. 미리보기를 다시 만들어 주세요.')
        else:
            data = get_report(body)
        return Response(render_pdf(data), media_type='application/pdf', headers={**no_cache,
                        'Content-Disposition': f'attachment; filename="qless-{body.period}-{body.source}.pdf"'})

    return router
