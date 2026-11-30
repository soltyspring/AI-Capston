"""Read-only operating reports for the opt-in localhost dashboard."""
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))
DAY = 86400
PERIODS = {'day': ('일간', DAY, 6), 'week': ('주간', 7*DAY, 7), 'month': ('월간', 30*DAY, 10)}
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


def time_windows(period, end):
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
                            'WHERE sampled_at>=? AND sampled_at<?', (current_start, end)).fetchone()
        coverage = {'first': bounds[0], 'last': bounds[1], 'polls': bounds[2]}
        if server is None:
            state = db.execute('''SELECT sampled_at, GROUP_CONCAT(CASE WHEN healthy=0 THEN server_id END), COUNT(*)
                FROM resource_samples WHERE sampled_at>=? AND sampled_at<? GROUP BY sampled_at ORDER BY sampled_at''',
                               (current_start, end))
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


def metric_stats(rows, field):
    eligible = (row[field] for row in rows if field == 'queue_wait_seconds' or row['status'] == 'completed')
    values = sorted(value for value in eligible if value is not None and math.isfinite(value) and value >= 0)
    return {'ms': round(values[math.ceil(len(values)*.95)-1]*1000, 2) if values else None, 'n': len(values)}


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


def report(path, source, period, end=None, server=None):
    end = int(time.time()) if end is None else end
    start, end, previous, previous_end = time_windows(period, end)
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
                    first_slo=sum((r['first_response_seconds'] or 0) > 2 for r in group if r['status']=='completed'),
                    completion_slo=sum((r['completion_seconds'] or 0) > 30 for r in group if r['status']=='completed'),
                    error_rate=round(100*failed/(completed+failed), 2) if completed+failed else None,
                    failure_breakdown=[{'label': label, 'count': count} for label, count in failures.most_common()])
    servers = []
    for name in sorted((current.keys() | prior.keys()) - {None, ''}):
        g, b = current[name], prior[name]
        item = {'name': name, 'requests': len(g), 'metrics': {}}
        for key, (_, field) in METRICS.items():
            now, before = metric_stats(g, field), metric_stats(b, field)
            change = round(now['ms']-before['ms'], 2) if min(now['n'], before['n']) >= MIN_COMPARE else None
            item['metrics'][key] = {'current': now, 'previous': before, 'delta_ms': change}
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
    return {'source': source, 'period': period, 'as_of': end, 'range': range_label(start, end),
            'baseline': range_label(previous, previous_end), 'current': totals(current_rows), 'previous': totals(prior_rows),
            'snapshot_at': captured, 'scope_seconds': length, 'coverage': coverage,
            'failure_details': failure_details(current_rows), 'servers': servers, 'trend': trend, 'events': events,
            'min_compare': MIN_COMPARE}


def answer_question(path, source, question, end=None):
    text = question.strip().lower()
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
    if unsupported or re.search(r'재시작|재부팅|삭제|배포해|복구해|작업해|\b(?:delete|drop|restart)\b', text) or not (metric or incidents or wants_count):
        return {'answer': '대기 시간, 첫 응답, 완료 시간, 오류 또는 요청 수를 물어보세요. 기간은 오늘·어제·지난주·지난달 또는 최근 24시간·7일·30일을 지원합니다.', 'range': None, 'rows': []}
    refs = re.findall(r'(?<![\w])(?:ai[12]?|서버\s*[abc])(?![a-z0-9])', text)
    aliases = {'a': 'ai', 'b': 'ai1', 'c': 'ai2'}
    refs = {aliases[ref[-1]] if ref.startswith('서버') else ref for ref in refs}
    server = next(iter(refs)) if len(refs) == 1 else None
    if len(refs)>1:
        return {'answer':'서버 하나를 지정하거나, 서버 이름 없이 전체 비교를 요청해 주세요.', 'range':None,'rows':[]}
    data = report(path, source, period, end, server)
    totals = data['current']
    rows = []
    if not totals['requests'] and not data['events'] and not (incidents and data['coverage'].get('windows_count')):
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
    else:
        message = f"요청 {totals['requests']:,}건 중 성공 완료 {totals['completed']:,}건, 운영 오류 {totals['failed']:,}건을 기록했습니다."
    return {'answer': message, 'range': data['range'], 'baseline': data['baseline'], 'rows': rows, 'snapshot_at': data['snapshot_at'],
            'metric': METRICS[metric][0] if metric else None}


class Question(BaseModel):
    source: Literal['local', 'example'] = 'local'
    question: str = Field(min_length=1, max_length=250)


class ReportRequest(BaseModel):
    source: Literal['local', 'example'] = 'local'
    period: Literal['day', 'week', 'month']
    as_of: int | None = Field(default=None, ge=1_577_836_800, le=4_102_444_800)


def router_for(path: Path):
    router = APIRouter(prefix='/api/monitoring-local', dependencies=[Depends(local_request)], include_in_schema=False)
    no_cache = {'Cache-Control': 'no-store'}

    @router.post('/chat')
    def chat(body: Question, response: Response):
        response.headers.update(no_cache)
        try:
            return answer_question(path, body.source, body.question)
        except sqlite3.Error:
            raise HTTPException(503, '로컬 운영 기록을 읽지 못했습니다. DB 상태를 확인해 주세요.') from None

    def get_report(body):
        try:
            return report(path, body.source, body.period, body.as_of)
        except sqlite3.Error:
            raise HTTPException(503, '로컬 운영 기록을 읽지 못했습니다. DB 상태를 확인해 주세요.') from None

    @router.post('/report')
    def preview(body: ReportRequest, response: Response):
        response.headers.update(no_cache)
        return get_report(body)

    @router.post('/report.pdf')
    def pdf(body: ReportRequest):
        try:
            from backend.monitoring_pdf import render_pdf
        except ImportError:
            raise HTTPException(503, 'PDF 구성 요소가 설치되지 않았습니다.') from None
        return Response(render_pdf(get_report(body)), media_type='application/pdf', headers={**no_cache,
                        'Content-Disposition': f'attachment; filename="qless-{body.period}-{body.source}.pdf"'})

    return router
