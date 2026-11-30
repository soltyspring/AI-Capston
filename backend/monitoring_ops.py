"""Operator overview: data freshness, live server state and rule-based alerts.

Read-only over the monitor database (or its snapshot). Alerts are raised only for
conditions that persisted for a configured duration so a single bad poll does not
page anyone. Every alert carries the numbers it was based on and a check list.
"""
import hashlib
import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from backend.monitoring_local import (CHECKS, EXCLUDED, FAILURES, date_label, example_records,
                                      local_request, metric_stats, range_label)

WINDOWS = {'6h': ('최근 6시간', 6*3600), '24h': ('최근 24시간', 86400), '7d': ('최근 7일', 7*86400)}
SEVERITY = {'critical': (0, '긴급'), 'warning': (1, '주의'), 'info': (2, '참고')}
OPTIONAL = ('running_requests', 'router_waiting', 'gpu_utilization_pct', 'gpu_memory_used_mib',
            'gpu_memory_total_mib', 'cpu_pct', 'memory_pct')
MAX_SAMPLES = 2_500_000
DEFAULT_RULES = {
    'delayed_seconds': 60,             # newest sample older than this: data is delayed
    'stale_seconds': 900,              # older than this: do not treat the screen as current
    'poll_gap_seconds': 12,            # minimum; widened to 2.5x each server's own poll interval
    'merge_seconds': 300,              # repeats closer than this are one episode
    'collector_gap_seconds': 60,       # no samples at all for this long: collector outage
    'unreachable_seconds': 30,         # health check failing this long raises a warning
    'unreachable_critical_seconds': 300,
    'backlog_waiting': 2,              # requests queued inside vLLM
    'backlog_seconds': 180,            # affected time inside one episode, not wall-clock
    'gpu_memory_pct': 95,
    'gpu_memory_seconds': 60,
    'min_samples': 20,                 # request samples per window before comparing latency
    'latency_regression_pct': 50,
    'latency_regression_ms': 200,
    'error_rate_warning': 5,
    'error_rate_critical': 20,
    'error_min_failures': 5,
    'first_response_slo_seconds': 2,
    'slo_breach_pct': 10,
}
RUNBOOK = {
    'all_unreachable': ['모든 서버가 동시에 실패하면 중앙 쪽 원인을 먼저 봅니다: 라우터·수집기 프로세스 상태',
                        '서버 연결 SSH 터널(aicap-router-tunnel) 상태',
                        '보안 그룹·네트워크 변경 이력'],
    'unreachable': ['라우터 /status에서 해당 서버의 상태와 마지막 응답 시각 확인',
                    '서버 연결 SSH 터널 상태 확인',
                    'GPU 서버에서 vLLM 프로세스와 포트 확인 (systemctl status, ss -ltnp)',
                    'nvidia-smi와 커널 로그에서 GPU 오류(Xid) 확인'],
    'backlog': ['vLLM /metrics의 대기(num_requests_waiting)·실행(num_requests_running) 값 확인',
                '라우터의 서버당 전달 한도와 vLLM 동시 처리 수(max_num_seqs) 비교',
                '같은 시각에 긴 요청이 몰렸는지 요청 기록 확인'],
    'gpu_memory': ['vLLM KV 캐시 사용률(gpu_cache_usage_perc) 확인',
                   'gpu_memory_utilization, max_model_len 설정 확인',
                   'vLLM 로그에서 선점(preemption) 발생 여부 확인'],
    'collector_gap': ['수집기(quiet_metrics_agent) 프로세스와 중앙 서버 디스크 상태 확인',
                      '이 구간은 상태를 알 수 없으므로 다른 경보 판단에서 빠집니다'],
    'latency_regression': ['같은 서버의 요청 수가 늘었는지 확인',
                           '해당 시간대 대기열 길이와 GPU 사용률 비교',
                           '배포·정책·모델 변경 이력 확인'],
    'slo_breach': ['첫 응답 지연 중 배정 대기가 차지하는 비중 확인',
                   '서버별 실행 슬롯이 가득 찼던 시간대 확인'],
}


def load_rules():
    """Defaults, optionally overridden by a JSON file named in AICAP_ALERT_RULES."""
    rules = dict(DEFAULT_RULES)
    path = os.environ.get('AICAP_ALERT_RULES')
    if path:
        try:
            custom = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise RuntimeError(f'경보 기준 파일을 읽지 못했습니다: {path}') from error
        for key, value in custom.items():
            if key in rules and isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                rules[key] = value
    return rules


def _columns(db, table):
    return {row[1] for row in db.execute(f'PRAGMA table_info({table})')}


def db_data(path, start, end):
    """Samples and requests between start and end; end is the newest data time when None."""
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'resource_samples' not in tables:
            return None
        newest_sample = db.execute('SELECT MAX(sampled_at) FROM resource_samples').fetchone()[0]
        newest_request = (db.execute('SELECT MAX(received_at) FROM real_requests').fetchone()[0]
                          if 'real_requests' in tables else None)
        captured = (db.execute('SELECT captured_at FROM snapshot_meta').fetchone()[0]
                    if 'snapshot_meta' in tables else None)
        present = _columns(db, 'resource_samples')
        extra = ', '.join(name if name in present else f'NULL AS {name}' for name in OPTIONAL)
        anchor = end if end is not None else max(filter(None, (newest_sample, newest_request)), default=None)
        if anchor is None:
            return {'samples': [], 'requests': [], 'newest': None, 'captured': captured, 'anchor': None,
                    'columns': sorted(present & set(OPTIONAL))}
        span = start(anchor)
        db.row_factory = sqlite3.Row
        samples = db.execute(f'''SELECT sampled_at, server_id, healthy, waiting_requests, {extra}
            FROM resource_samples WHERE sampled_at >= ? AND sampled_at <= ?
            ORDER BY server_id, sampled_at LIMIT ?''', (span, anchor, MAX_SAMPLES+1)).fetchall()
        if len(samples) > MAX_SAMPLES:
            raise HTTPException(422, '상태 샘플이 너무 많습니다. 더 짧은 기간을 선택해 주세요.')
        requests = []
        if 'real_requests' in tables:
            requests = db.execute('''SELECT received_at, server_id, status, failure_reason, http_status,
                    queue_wait_seconds, first_response_seconds, completion_seconds
                FROM real_requests WHERE received_at >= ? AND received_at <= ?''', (span, anchor)).fetchall()
    return {'samples': [dict(row) for row in samples], 'requests': [dict(row) for row in requests],
            'newest': max(filter(None, (newest_sample, newest_request)), default=None),
            'captured': captured, 'anchor': anchor, 'columns': sorted(present & set(OPTIONAL))}


def example_data(start, end):
    """Deterministic synthetic incidents for demos and training; never written to a database."""
    samples = []
    for s, server in enumerate(('ai', 'ai1', 'ai2')):
        for t in range(int(start), int(end)+1, 15):
            ago = end - t
            if 9*3600-180 <= ago < 9*3600:          # collector outage for every server
                continue
            healthy = not (s == 1 and 5*3600-420 <= ago < 5*3600)
            waiting = 3 if s == 2 and 2*3600-240 <= ago < 2*3600 else (t//15 + s) % 7 == 0
            memory = 97.5 if s == 0 and 3600-180 <= ago < 3600 else 61 + (t//60 + s*7) % 19
            samples.append({'sampled_at': t, 'server_id': server, 'healthy': int(healthy),
                            'waiting_requests': float(waiting) if healthy else None,
                            'running_requests': float(2 + (t//45 + s) % 3) if healthy else None,
                            'router_waiting': 0.0, 'gpu_utilization_pct': 35 + (t//30 + s*11) % 60 if healthy else None,
                            'gpu_memory_used_mib': 24576*memory/100 if healthy else None,
                            'gpu_memory_total_mib': 24576.0 if healthy else None,
                            'cpu_pct': 18 + (t//90 + s) % 25, 'memory_pct': 41 + s*3})
    requests, _ = example_records(start, end)
    return {'samples': samples, 'requests': requests, 'newest': end, 'captured': None, 'anchor': end,
            'columns': list(OPTIONAL)}


def _gpu_memory_pct(row):
    used, total = row.get('gpu_memory_used_mib'), row.get('gpu_memory_total_mib')
    return 100*used/total if used is not None and total else None


def spans(rows, predicate, gap, value=lambda row: None):
    """Runs of consecutive polls (no gap above `gap` seconds) for which predicate holds."""
    found, current, previous = [], None, None
    for row in rows:
        at = row['sampled_at']
        broken = previous is not None and at - previous > gap
        if current and (broken or not predicate(row)):
            found.append(current)
            current = None
        if predicate(row):
            peak = value(row)
            if current is None:
                current = {'start': at, 'last': at, 'polls': 0, 'peak': peak}
            current['last'] = at
            current['polls'] += 1
            if peak is not None and (current['peak'] is None or peak > current['peak']):
                current['peak'] = peak
        previous = at
    if current:
        found.append(current)
    return found


def collector_gaps(times, start, gap):
    gaps, previous = [], start
    for at in times:
        if at - previous > gap:
            gaps.append({'start': previous, 'last': at, 'seconds': at - previous})
        previous = at
    return gaps


def _alert(rule, severity, title, summary, servers=(), start=None, end=None, ongoing=False,
           evidence=(), checks=(), question=None):
    servers = [] if servers is None else [servers] if isinstance(servers, str) else list(servers)
    key = f'{rule}|{",".join(servers)}|{int(start) if start is not None else ""}'
    return {'id': hashlib.sha1(key.encode()).hexdigest()[:12], 'rule': rule, 'severity': severity,
            'severity_label': SEVERITY[severity][1], 'title': title, 'summary': summary, 'servers': servers,
            'start': start, 'end': end, 'ongoing': ongoing,
            'when': (f'{date_label(start)} ~ {"진행 중" if ongoing else date_label(end)}' if start is not None else None),
            'evidence': [{'label': label, 'value': value} for label, value in evidence],
            'checks': list(checks), 'question': question}


def _duration(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f'{seconds}초'
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f'{minutes}분' + (f' {rest}초' if rest else '')
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f'{hours}시간' + (f' {minutes}분' if minutes else '')
    days, hours = divmod(hours, 24)
    return f'{days}일' + (f' {hours}시간' if hours else '')


def poll_interval(rows):
    diffs = sorted(b['sampled_at'] - a['sampled_at'] for a, b in zip(rows, rows[1:]) if b['sampled_at'] > a['sampled_at'])
    return diffs[len(diffs)//2] if diffs else 3


def episodes(runs, interval, merge):
    """Merge runs separated by less than `merge` seconds; `seconds` counts only affected time."""
    merged = []
    for run in runs:
        seconds = run['last'] - run['start'] + interval
        if merged and run['start'] - merged[-1]['last'] <= merge:
            last = merged[-1]
            last['last'] = run['last']
            last['polls'] += run['polls']
            last['seconds'] += seconds
            if run['peak'] is not None and (last['peak'] is None or run['peak'] > last['peak']):
                last['peak'] = run['peak']
        else:
            merged.append({**run, 'seconds': seconds})
    return merged


def concurrent(found):
    """Group (server, episode) pairs whose time ranges overlap into one incident."""
    groups = []
    for server, item in sorted(found, key=lambda pair: pair[1]['start']):
        if groups and item['start'] <= groups[-1]['last']:
            group = groups[-1]
            group['last'] = max(group['last'], item['last'])
        else:
            group = {'start': item['start'], 'last': item['last'], 'items': {}}
            groups.append(group)
        previous = group['items'].get(server)
        if previous:
            peaks = [v for v in (previous['peak'], item['peak']) if v is not None]
            previous = {**previous, 'seconds': previous['seconds'] + item['seconds'],
                        'polls': previous['polls'] + item['polls'], 'peak': max(peaks) if peaks else None,
                        'ongoing': previous.get('ongoing') or item.get('ongoing')}
        group['items'][server] = previous or item
    return groups


def all_down_alerts(by_server, anchor, rules):
    """Intervals where every server failed its health check at the same poll."""
    if len(by_server) < 2:
        return []
    interval = min(poll_interval(rows) for rows in by_server.values())
    width = max(1.0, interval)
    down = defaultdict(set)
    seen = defaultdict(set)
    for name, rows in by_server.items():
        for row in rows:
            bucket = int(row['sampled_at'] // width)
            seen[bucket].add(name)
            if not row['healthy']:
                down[bucket].add(name)
    total = len(by_server)
    times = sorted(b for b, names in down.items() if len(names) == total and len(seen[b]) == total)
    runs, current = [], None
    for bucket in times:
        at = bucket * width
        if current and at - current['last'] <= max(rules['poll_gap_seconds'], 2.5 * interval):
            current['last'] = at
            current['polls'] += 1
        else:
            current = {'start': at, 'last': at, 'polls': 1}
            runs.append(current)
    newest = max(rows[-1]['sampled_at'] for rows in by_server.values())
    alerts = []
    for run in runs:
        seconds = run['last'] - run['start'] + interval
        if seconds < rules['unreachable_seconds']:
            continue
        ongoing = newest - run['last'] <= 2 * width and anchor - newest <= max(rules['collector_gap_seconds'], 3 * interval)
        alerts.append(_alert('all_unreachable', 'critical', '모든 서버 상태 확인 실패',
                             f'모든 서버({total}대)가 {_duration(seconds)} 동안 동시에 응답하지 않았습니다. '
                             '서버 개별 문제보다 라우터·수집기·네트워크 쪽 원인일 가능성이 큽니다.'
                             + (' 지금도 응답이 없습니다.' if ongoing else ''),
                             sorted(by_server), run['start'], run['last'], ongoing,
                             [('동시 응답 없음', _duration(seconds)), ('해당 상태 확인', f"{run['polls']:,}회")],
                             RUNBOOK['all_unreachable'], '최근 장애 현황 알려줘'))
    return alerts


def state_alerts(by_server, anchor, rules):
    alerts = all_down_alerts(by_server, anchor, rules)
    total = len(by_server)
    found = {'unreachable': [], 'backlog': [], 'gpu_memory': []}
    for server, rows in by_server.items():
        interval = poll_interval(rows)
        gap = max(rules['poll_gap_seconds'], 2.5*interval)
        last_at = rows[-1]['sampled_at']

        def backlog(row):
            return row['healthy'] and (row['waiting_requests'] or 0) >= rules['backlog_waiting']

        def pressure(row):
            pct = _gpu_memory_pct(row)
            return pct is not None and pct >= rules['gpu_memory_pct'] and (row['waiting_requests'] or 0) > 0

        checks = {'unreachable': (lambda row: not row['healthy'], lambda row: None, rules['unreachable_seconds']),
                  'backlog': (backlog, lambda row: row['waiting_requests'], rules['backlog_seconds']),
                  'gpu_memory': (pressure, _gpu_memory_pct, rules['gpu_memory_seconds'])}
        for rule, (predicate, value, minimum) in checks.items():
            for item in episodes(spans(rows, predicate, gap, value), interval, rules['merge_seconds']):
                if item['seconds'] < minimum:
                    continue
                item['ongoing'] = (item['last'] == last_at and
                                   anchor - last_at <= max(rules['collector_gap_seconds'], 3*interval))
                found[rule].append((server, item))
    for rule, items in found.items():
        for group in concurrent(items):
            servers = sorted(group['items'])
            names = ', '.join(servers)
            every = total >= 2 and len(servers) == total
            single = servers[0] if len(servers) == 1 else None
            longest = max(item['seconds'] for item in group['items'].values())
            ongoing = any(item.get('ongoing') for item in group['items'].values())
            peaks = [item['peak'] for item in group['items'].values() if item['peak'] is not None]
            per_server = [(f'{name} 누적', _duration(group['items'][name]['seconds'])) for name in servers]
            if rule == 'unreachable':
                if len(servers) > 1:
                    # Overlapping outages are reported per server; simultaneous ones are found from the
                    # samples themselves (see all_down_alerts), not from merged episodes.
                    for name in servers:
                        item = group['items'][name]
                        alerts.append(_alert('unreachable', 'critical' if item.get('ongoing') or item['seconds'] >= rules['unreachable_critical_seconds'] else 'warning',
                                             f'{name} 상태 확인 실패',
                                             f"{name}가 {_duration(item['seconds'])} 동안 상태 확인에 응답하지 않았습니다."
                                             + (' 지금도 응답이 없습니다.' if item.get('ongoing') else ''),
                                             [name], item['start'], item['last'], bool(item.get('ongoing')),
                                             [('응답 없음 누적', _duration(item['seconds'])), ('실패한 상태 확인', f"{item['polls']:,}회")],
                                             RUNBOOK['unreachable'], f'{name} 서버 장애 현황 알려줘'))
                    continue
                severity = 'critical' if ongoing or longest >= rules['unreachable_critical_seconds'] else 'warning'
                evidence = ([('응답 없음 누적', per_server[0][1]), ('실패한 상태 확인', f"{group['items'][single]['polls']:,}회")]
                            if single else per_server)
                alerts.append(_alert('unreachable', severity, f'{names} 상태 확인 실패',
                                     f'{names}가 최대 {_duration(longest)} 동안 상태 확인에 응답하지 않았습니다.'
                                     + (' 지금도 응답이 없습니다.' if ongoing else ''),
                                     servers, group['start'], group['last'], ongoing, evidence,
                                     RUNBOOK['unreachable'], f'{single or "전체"} 서버 장애 현황 알려줘'))
            elif rule == 'backlog':
                peak = max(peaks) if peaks else 0
                if every:
                    title = '전체 서버 대기 누적 · 처리 용량 포화'
                    summary = (f'모든 서버에서 같은 시간대에 요청이 대기했습니다(최대 {peak:g}건). '
                               '어느 서버로 보내도 기다려야 하는 용량 부족 신호입니다.')
                    checks = (['같은 시간대 전체 유입량과 서버당 동시 처리 수 확인',
                               '부하 실험·배치 작업이 돌고 있었는지 확인'] + RUNBOOK['backlog'][1:])
                else:
                    title = f'{names} 대기 요청 누적'
                    summary = (f'{names}의 vLLM 안에서 요청이 최대 {peak:g}건 대기했고, '
                               f'대기가 이어진 시간은 최대 {_duration(longest)}입니다.')
                    checks = RUNBOOK['backlog']
                alerts.append(_alert('backlog', 'warning', title, summary, servers, group['start'], group['last'],
                                     ongoing, [('최대 대기', f'{peak:g}건')] + per_server, checks,
                                     f'최근 {single or "어느"} 서버에서 대기 시간이 증가했나요?'))
            else:
                peak = max(peaks) if peaks else 0
                alerts.append(_alert('gpu_memory', 'warning', f'{names} GPU 메모리 압박',
                                     f'{names}의 GPU 메모리가 최대 {peak:.1f}%까지 찼고 대기 요청이 있었습니다.',
                                     servers, group['start'], group['last'], ongoing,
                                     [('최대 GPU 메모리', f'{peak:.1f}%')] + per_server,
                                     RUNBOOK['gpu_memory'], f'{single or "전체"} 서버 장애 현황 알려줘'))
    return alerts


def request_alerts(requests, start, anchor, rules):
    alerts = []
    length = anchor - start
    current = defaultdict(list)
    prior = defaultdict(list)
    for row in requests:
        target = current if row['received_at'] >= start else prior if row['received_at'] >= start - length else None
        if target is not None and row.get('server_id'):
            target[row['server_id']].append(row)
    labels = {'queue_wait_seconds': '배정 대기 P95', 'first_response_seconds': '첫 응답 P95'}
    for server in sorted(current):
        for field, label in labels.items():
            now, before = metric_stats(current[server], field), metric_stats(prior[server], field)
            if min(now['n'], before['n']) < rules['min_samples'] or not before['ms']:
                continue
            change = now['ms'] - before['ms']
            pct = 100*change/before['ms']
            if change >= rules['latency_regression_ms'] and pct >= rules['latency_regression_pct']:
                alerts.append(_alert('latency_regression', 'warning', f'{server} {label} 증가',
                                     f"{server}의 {label}가 직전 같은 길이 기간보다 {change:,.0f}ms(+{pct:.0f}%) 늘었습니다.",
                                     server, start, anchor, False,
                                     [('직전', f"{before['ms']:,.0f}ms · {before['n']:,}건"),
                                      ('이번', f"{now['ms']:,.0f}ms · {now['n']:,}건")],
                                     RUNBOOK['latency_regression'], f'최근 {server} 대기 시간이 증가했나요?'))
    window = [row for rows in current.values() for row in rows]
    window += [row for row in requests if row['received_at'] >= start and not row.get('server_id')]
    failed = [row for row in window if row['status'] == 'failed' and row['failure_reason'] not in EXCLUDED]
    completed = sum(row['status'] == 'completed' for row in window)
    if len(failed) >= rules['error_min_failures'] and completed + len(failed):
        rate = 100*len(failed)/(completed+len(failed))
        if rate >= rules['error_rate_warning']:
            reasons = defaultdict(int)
            for row in failed:
                reasons[row['failure_reason'] if row['failure_reason'] in FAILURES else 'request_failed'] += 1
            top = max(reasons, key=reasons.get)
            servers = sorted({row.get('server_id') or '배정 전' for row in failed})
            alerts.append(_alert('error_rate', 'critical' if rate >= rules['error_rate_critical'] else 'warning',
                                 f'요청 오류율 {rate:.1f}%',
                                 f'{len(failed):,}건이 실패했습니다. 가장 많은 유형은 {FAILURES[top]}({reasons[top]:,}건)입니다.',
                                 None, min(r['received_at'] for r in failed), max(r['received_at'] for r in failed), False,
                                 [('실패', f'{len(failed):,}건'), ('성공', f'{completed:,}건'),
                                  ('관련 서버', ', '.join(servers))],
                                 [CHECKS.get(top, '해당 시간대의 라우터와 요청 처리 로그 확인')]
                                 + [f'{FAILURES[k]} {v:,}건' for k, v in sorted(reasons.items(), key=lambda i: -i[1]) if k != top][:2],
                                 '최근 오류 현황은?'))
    firsts = [row['first_response_seconds'] for row in window
              if row['status'] == 'completed' and row['first_response_seconds'] is not None]
    if len(firsts) >= rules['min_samples']:
        slow = sum(value > rules['first_response_slo_seconds'] for value in firsts)
        share = 100*slow/len(firsts)
        if share >= rules['slo_breach_pct']:
            alerts.append(_alert('slo_breach', 'warning', f"첫 응답 {rules['first_response_slo_seconds']:g}초 초과 {share:.0f}%",
                                 f"완료 요청 {len(firsts):,}건 중 {slow:,}건의 첫 응답이 {rules['first_response_slo_seconds']:g}초를 넘었습니다.",
                                 None, start, anchor, False,
                                 [('초과', f'{slow:,}건'), ('기준', f"{rules['slo_breach_pct']:g}% 미만")],
                                 RUNBOOK['slo_breach'], '최근 첫 응답 시간이 느려졌나요?'))
    return alerts


def _server_card(server, rows, rules):
    last = rows[-1]
    polls = len(rows)
    healthy = sum(1 for row in rows if row['healthy'])
    utilization = [row['gpu_utilization_pct'] for row in rows if row['gpu_utilization_pct'] is not None]
    waiting = [row['waiting_requests'] for row in rows if row['waiting_requests'] is not None]
    memory = _gpu_memory_pct(last)
    return {'name': server, 'healthy': bool(last['healthy']), 'last_seen': last['sampled_at'],
            'waiting': last['waiting_requests'], 'running': last['running_requests'],
            'router_waiting': last['router_waiting'], 'gpu_utilization': last['gpu_utilization_pct'],
            'gpu_memory_pct': round(memory, 1) if memory is not None else None,
            'cpu_pct': last['cpu_pct'], 'memory_pct': last['memory_pct'],
            'availability_pct': round(100*healthy/polls, 2) if polls else None,
            'avg_gpu_utilization': round(sum(utilization)/len(utilization), 1) if utilization else None,
            'peak_waiting': max(waiting) if waiting else None, 'polls': polls}


def overview(path, source='local', window='24h', now=None, rules=None):
    rules = rules or load_rules()
    now = time.time() if now is None else now
    label, length = WINDOWS[window]
    if source == 'example':
        anchor = int(now)
        data = example_data(anchor - 2*length, anchor)
    else:
        data = db_data(path, lambda anchor: anchor - 2*length, None)
    if not data or data['anchor'] is None:
        return {'source': source, 'window': window, 'window_label': label, 'freshness': {'status': 'empty',
                'label': '수집된 기록 없음', 'newest': None, 'age_seconds': None, 'captured_at': None},
                'servers': [], 'alerts': [], 'counts': {'critical': 0, 'warning': 0, 'info': 0},
                'range': None, 'rules': rules, 'columns': []}
    anchor = min(data['anchor'], now)
    start = anchor - length
    newest = data['newest']
    age = max(0.0, now - newest) if newest is not None else None
    status = ('live' if age is not None and age <= rules['delayed_seconds'] else
              'delayed' if age is not None and age <= rules['stale_seconds'] else 'stale')
    freshness = {'status': status, 'newest': newest, 'age_seconds': age, 'captured_at': data['captured'],
                 'label': {'live': '실시간', 'delayed': '수집 지연', 'stale': '오래된 데이터'}[status]}
    by_server = defaultdict(list)
    for row in data['samples']:
        if row['sampled_at'] >= start:
            by_server[row['server_id']].append(row)
    alerts = state_alerts(by_server, anchor, rules) + request_alerts(data['requests'], start, anchor, rules)
    times = sorted({row['sampled_at'] for rows in by_server.values() for row in rows})
    for gap in collector_gaps(times, start if times else anchor, rules['collector_gap_seconds']):
        if gap['start'] == start:
            continue  # the window simply starts before the first sample
        alerts.append(_alert('collector_gap', 'info', '상태 수집 중단',
                             f"{_duration(gap['seconds'])} 동안 어떤 서버의 상태도 수집되지 않았습니다.",
                             None, gap['start'], gap['last'], False, [('중단 시간', _duration(gap['seconds']))],
                             RUNBOOK['collector_gap'], None))
    if status == 'stale' and source != 'example':
        alerts.append(_alert('stale_data', 'warning', '데이터가 최신이 아닙니다',
                             f'마지막 기록이 {_duration(age)} 전입니다. 아래 상태와 경보는 그 시점 기준이며 현재 서버 상태가 아닙니다.',
                             None, newest, newest, False, [('마지막 기록', date_label(newest))],
                             ['스냅샷이면 tools/snapshot_qless_monitor.py로 다시 받기',
                              '운영 DB면 수집기와 라우터의 기록 저장 상태 확인'], None))
    alerts.sort(key=lambda a: (SEVERITY[a['severity']][0], not a['ongoing'], -(a['end'] or 0)))
    counts = {key: sum(a['severity'] == key for a in alerts) for key in SEVERITY}
    servers = [_server_card(name, rows, rules) for name, rows in sorted(by_server.items())]
    for card in servers:
        card['open_alerts'] = sum(1 for a in alerts if card['name'] in a['servers'] and a['severity'] != 'info')
    return {'source': source, 'window': window, 'window_label': label, 'as_of': anchor,
            'range': range_label(start, anchor), 'freshness': freshness, 'servers': servers,
            'alerts': alerts, 'counts': counts, 'rules': rules, 'columns': data['columns'],
            'requests': sum(1 for row in data['requests'] if row['received_at'] >= start)}


def _fmt(value, suffix=''):
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return '—'
    return f'{value:,.1f}{suffix}' if isinstance(value, float) and not value.is_integer() else f'{value:,.0f}{suffix}'


def briefing_markdown(data):
    """Plain Korean markdown suitable for a chat channel, wiki page or meeting note."""
    lines = [f"# QLess 운영 브리핑 · {data['window_label']}", '']
    if data['range'] is None:
        return '\n'.join(lines + ['수집된 기록이 없어 브리핑을 만들 수 없습니다.', ''])
    fresh = data['freshness']
    counts = data['counts']
    lines += [f"- 집계 구간: {data['range']}",
              f"- 데이터 상태: {fresh['label']} (마지막 기록 {date_label(fresh['newest'])} KST)"
              + (' · 예시 데이터' if data['source'] == 'example' else ''),
              f"- 경보: 긴급 {counts['critical']}건 · 주의 {counts['warning']}건 · 참고 {counts['info']}건",
              f"- 요청 기록: {data['requests']:,}건", '', '## 서버 현황', '',
              '| 서버 | 마지막 상태 | 가용률 | 평균 GPU 사용률 | 최대 대기 | 열린 경보 |', '|---|---|---:|---:|---:|---:|']
    for card in data['servers']:
        lines.append(f"| {card['name']} | {'정상' if card['healthy'] else '응답 없음'} | {_fmt(card['availability_pct'], '%')} | "
                     f"{_fmt(card['avg_gpu_utilization'], '%')} | {_fmt(card['peak_waiting'], '건')} | {card['open_alerts']} |")
    lines += ['', '## 경보', '']
    if not data['alerts']:
        lines.append('기준을 넘은 이상 징후가 없습니다.')
    for alert in data['alerts']:
        lines.append(f"### [{alert['severity_label']}] {alert['title']}")
        if alert['when']:
            lines.append(f"- 시각: {alert['when']}")
        lines.append(f"- 내용: {alert['summary']}")
        if alert['evidence']:
            lines.append('- 근거: ' + ' · '.join(f"{e['label']} {e['value']}" for e in alert['evidence']))
        if alert['checks']:
            lines.append('- 점검 순서:')
            lines += [f'  {i}. {step}' for i, step in enumerate(alert['checks'], 1)]
        lines.append('')
    lines += ['', '> 경보는 상태 확인·대기열·요청 기록의 규칙 기반 판정입니다. 원인 확정에는 서버 로그 확인이 필요합니다.', '']
    return '\n'.join(lines)


class OverviewRequest(BaseModel):
    source: Literal['local', 'example'] = 'local'
    window: Literal['6h', '24h', '7d'] = '24h'


def router_for(path: Path):
    router = APIRouter(prefix='/api/monitoring-local/ops', dependencies=[Depends(local_request)],
                       include_in_schema=False)
    no_cache = {'Cache-Control': 'no-store'}

    def build(body):
        try:
            return overview(path, body.source, body.window)
        except sqlite3.Error:
            raise HTTPException(503, '로컬 운영 기록을 읽지 못했습니다. DB 상태를 확인해 주세요.') from None
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from None

    @router.post('/overview')
    def overview_endpoint(body: OverviewRequest, response: Response):
        response.headers.update(no_cache)
        return build(body)

    @router.post('/briefing.md')
    def briefing(body: OverviewRequest):
        return Response(briefing_markdown(build(body)), media_type='text/markdown; charset=utf-8',
                        headers={**no_cache, 'Content-Disposition':
                                 f'attachment; filename="qless-briefing-{body.window}-{body.source}.md"'})

    return router
