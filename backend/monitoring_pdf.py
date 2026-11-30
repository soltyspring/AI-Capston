"""Print-ready Korean operations brief and conditional incident detail page."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock

from fontTools.ttLib import TTFont as VariableFont
from fontTools.varLib.instancer import instantiateVariableFont
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from backend.monitoring_local import PERIODS, date_label, range_label

INK, MUTED, BLUE, LINE, TINT = map(HexColor, ('#17293e', '#466077', '#1658a5', '#dbe5ef', '#f1f6fc'))
WHITE, LIGHT, AMBER, WARM = map(HexColor, ('#ffffff', '#d9e7f7', '#874700', '#fff3e3'))
FONT_LOCK = Lock()


@lru_cache(maxsize=1)
def register_fonts():
    font_path = Path(__file__).resolve().parents[1]/'public/fonts/PretendardVariable.woff2'
    with VariableFont(font_path) as original:
        for weight, name in ((400, 'QLessBody'), (690, 'QLessBold')):
            with instantiateVariableFont(original, {'wght': weight}) as font:
                font.flavor = None
                output = BytesIO()
                font.save(output)
                output.seek(0)
                pdfmetrics.registerFont(TTFont(name, output))


def render_pdf(data):
    with FONT_LOCK:
        register_fonts()
        return _render(data)


def _render(data):
    output = BytesIO()
    canvas = Canvas(output, pagesize=A4, pageCompression=1)
    width, height = A4
    left, right = 42, width-42
    canvas.setTitle(f"QLess {PERIODS[data['period']][0]} 운영 리포트")
    canvas.setAuthor('QLess')

    def write(x, y, value, size=11, *, bold=False, color=INK, align='left', clip=None):
        font = 'QLessBold' if bold else 'QLessBody'
        value = str(value)
        if clip and pdfmetrics.stringWidth(value, font, size) > clip:
            while value and pdfmetrics.stringWidth(value+'…', font, size) > clip:
                value = value[:-1]
            value += '…'
        canvas.setFillColor(color)
        canvas.setFont(font, size)
        if align == 'right':
            canvas.drawRightString(x, height-y, value)
        elif align == 'center':
            canvas.drawCentredString(x, height-y, value)
        else:
            canvas.drawString(x, height-y, value)

    def rule(x0, y, x1, color=LINE):
        canvas.setStrokeColor(color)
        canvas.setLineWidth(.7)
        canvas.line(x0, height-y, x1, height-y)

    def fmt(value, suffix=''):
        if value is None:
            return '-'
        return f'{value:,.2f}'.rstrip('0').rstrip('.') + suffix if isinstance(value, float) else f'{value:,}{suffix}'

    def delta(value):
        if value is None:
            return '표본 부족'
        return ('+' if value>0 else '') + fmt(value, 'ms')

    def section(n, title, y):
        write(left, y, n, 10, bold=True, color=BLUE)
        write(left+24, y, title, 15, bold=True)

    example = data['source'] == 'example'
    current, previous = data['current'], data['previous']
    coverage = data.get('coverage', {})
    details = data.get('failure_details', [])
    captured = data.get('snapshot_at')
    appendix = bool(details or coverage.get('windows') or data['events'])
    pages = 2 if appendix else 1

    def box(x, y, w, h, color):
        canvas.setFillColor(color)
        canvas.roundRect(x, height-y-h, w, h, 8, fill=1, stroke=0)

    def footer(page, line1, line2):
        rule(left, 754, right)
        write(left, 773, line1, 8.5, color=MUTED, clip=right-left)
        write(left, 790, line2, 8.5, color=MUTED, clip=right-left-45)
        write(right, 790, f'{page:02d} / {pages:02d}', 9.5, bold=True, color=BLUE, align='right')

    write(left, 51, 'QLESS  /  OPERATIONS', 11, bold=True, color=BLUE)
    write(right, 51, '예시 데이터' if example else '내부 운영용', 10, bold=True, color=MUTED, align='right')
    rule(left, 64, right)
    write(left, 108, f"{PERIODS[data['period']][0]} 서버 운영 리포트", 31, bold=True)
    write(left, 133, f"대상  {data['range']}", 11, color=MUTED)
    write(left, 151, f"비교  {data['baseline']}", 10, color=MUTED)
    box(left, 173, right-left, 68, INK)
    for i, (label, val) in enumerate((('기록 요청', fmt(current['requests'], '건')),
                                       ('성공 완료', fmt(current['completed'] if current['requests'] else None, '건')),
                                       ('운영 오류', fmt(current['failed'] if current['requests'] else None, '건')),
                                       ('운영 오류율', fmt(current['error_rate'], '%')))):
        x = left+15+i*(right-left)/4
        write(x, 196, label, 10, color=LIGHT)
        write(x, 225, val, 22, bold=True, color=WHITE)

    rows = data['servers']
    eligible = [row for row in rows if row['metrics']['queue']['delta_ms'] is not None]
    top = max(eligible, key=lambda row: row['metrics']['queue']['delta_ms'], default=None)
    section('01', '운영 판단', 276)
    if not current['requests']:
        summary = '이 기간에 기록된 요청이 없습니다. 운영 상태를 판단할 수 없습니다.'
    elif top and top['metrics']['queue']['delta_ms'] > 0:
        q = top['metrics']['queue']
        summary = f"{top['name']}의 배정 대기 P95가 가장 많이 증가: {q['previous']['ms']:,}ms → {q['current']['ms']:,}ms ({delta(q['delta_ms'])})"
    elif top:
        summary = '비교 가능한 서버에서 배정 대기 P95 증가가 관측되지 않았습니다.'
    else:
        summary = '배정 대기 증가 여부 판단 불가: 두 기간의 비교 표본이 부족합니다.'
    write(left, 301, summary, 12, bold=True, clip=right-left)
    write(left, 321, f"요청 기록 직전 {previous['requests']:,}건 / 이번 {current['requests']:,}건  ·  첫 응답 2초 초과 {current['first_slo']:,}건  ·  완료 30초 초과 {current['completion_slo']:,}건", 10, color=MUTED)
    if coverage.get('first') is not None:
        write(left, 339, f"자원 관측: {range_label(coverage['first'], coverage['last'])} · 상태 조회 {coverage['polls']:,}회", 10, color=MUTED)

    section('02', '관측된 배정 대기 추이', 370)
    chart = data['trend']
    peak = max((row['ms'] or 0) for row in chart)
    unit = 1 if peak<=10 else 10 if peak<=100 else 100
    cap = max(unit, (int(peak)//unit+1)*unit)
    x0, x1, y0, chart_height = left+49, right-25, 476, 72
    write(left, 389, f"P95 (ms) · 가로축은 구간 시작일 · {data['min_compare']}건 미만은 점만 표시", 9, color=MUTED)
    for i in range(3):
        y = y0-chart_height*i/2
        rule(x0, y, x1)
        write(x0-8, y+3, fmt(cap*i/2), 9, color=MUTED, align='right')
    last = None
    sparse_labels = sum(point['ms'] is not None for point in chart) <= 3
    for i, point in enumerate(chart):
        x = x0+(x1-x0)*i/(len(chart)-1)
        if len(chart) < 9 or i % 2 == 0 or i == len(chart)-1:
            label = point['label'].split()[1 if data['period']=='day' else 0]
            write(x, y0+16, label, 8.5, align='center', color=MUTED)
        if point['ms'] is None:
            last = None
            continue
        y = height-(y0-chart_height*point['ms']/cap)
        canvas.setStrokeColor(BLUE)
        canvas.setLineWidth(1.8)
        comparison_sample = point['n'] >= data['min_compare']
        if last and comparison_sample:
            canvas.line(*last, x, y)
        canvas.setFillColor(BLUE)
        canvas.circle(x, y, 2.7, fill=1, stroke=0)
        if sparse_labels:
            write(x, height-y-8, f"{fmt(point['ms'])} · {point['n']:,}건", 8.5, align='center', color=BLUE)
        last = (x, y) if comparison_sample else None
    if not any(row['ms'] is not None for row in chart):
        write((left+right)/2, 416, '유효한 배정 대기 표본이 없습니다.', 11, align='center', color=MUTED)

    section('03', '서버별 배정 대기 P95', 522)
    columns = (left+7, left+192, left+272, left+362, right-7)
    canvas.setFillColor(TINT)
    canvas.rect(left, height-552, right-left, 22, fill=1, stroke=0)
    for i, (x, label) in enumerate(zip(columns, ('서버', '직전 P95', '이번 P95', '변화량', '표본 · 직전 / 이번'))):
        write(x, 545, label, 9.5, bold=True, color=MUTED, align='right' if i else 'left')
    for i, row in enumerate(rows[:4]):
        y = 567+i*18
        q = row['metrics']['queue']
        for j, (x, value) in enumerate(zip(columns, (row['name'], fmt(q['previous']['ms'],'ms'),
                    fmt(q['current']['ms'],'ms'), delta(q['delta_ms']), f"{q['previous']['n']:,} / {q['current']['n']:,}건"))):
            write(x, y, value, 10, bold=j in (0, 3), align='right' if j else 'left', clip=115 if not j else None)
        rule(left, y+6, right)
    if not rows:
        write(left+7, 571, '기록된 서버가 없습니다.', 11, color=MUTED)
    elif len(rows) > 4:
        write(right, 636, f'총 {len(rows)}대 중 4대 표시', 8.5, align='right', color=MUTED)

    box(left, 650, right-left, 83, TINT)
    write(left+14, 672, '다음 근무조에 전달', 11.5, bold=True, color=BLUE)
    observed = f"상태 확인 불가 {coverage['windows_count']:,}구간" if 'windows_count' in coverage else '상태 확인 불가 미집계'
    write(left+14, 693, f"운영 오류 {current['failed']:,}건 · {observed}" + (' · 상세는 2쪽' if appendix else ''), 11)
    action = ('오류 시간대의 라우터·모델 서버 로그를 확인하고 재발 여부를 기록하세요.' if details else
              '상태 확인 불가 시각의 수집기·라우터 연결을 대조하고, 변경 전 비교 표본을 확보하세요.'
              if coverage.get('windows') else '비교 표본을 확보한 뒤 같은 구간과 지표로 다시 확인하세요.')
    write(left+14, 713, action, 10, color=MUTED, clip=right-left-27)
    source_note = f"출처: BlueCL QLess 운영 DB 스냅샷 · {date_label(captured)} KST · 사용자 입력·응답 본문 제외" if captured else '출처: 가상 예시 데이터' if example else '출처: 로컬 QLess 요청 및 자원 상태 기록'
    footer(1, source_note, f"P95는 95번째 백분위수 · 양쪽 {data['min_compare']}건 미만은 참고값만 표시 · 운영 오류율은 유효 종료 요청 기준")
    canvas.showPage()
    if appendix:
        write(left, 51, 'QLESS  /  INCIDENT REVIEW', 11, bold=True, color=BLUE)
        write(right, 51, '내부 운영용' if not example else '예시 데이터', 10, bold=True, color=MUTED, align='right')
        rule(left, 64, right)
        write(left, 108, '오류·관측 이상 상세', 29, bold=True)
        write(left, 134, data['range'], 11, color=MUTED)

        section('01', '실패 요청과 영향 범위', 175)
        if details:
            for i, item in enumerate(details[:3]):
                y = 199 + i*52
                http = ', '.join(f'{code} {n:,}건' for code, n in item['http'].items()) or 'HTTP 상태 미기록'
                write(left, y, f"{item['label']}  /  {item['server']}  /  {item['count']:,}건", 11, bold=True, clip=right-left)
                write(left, y+15, f"{date_label(item['first'], True)} ~ {date_label(item['last'], True)} KST  ·  {http}", 9.5, color=MUTED, clip=right-left)
                write(left, y+30, f"확인: {item['check']}", 9.5, color=MUTED, clip=right-left)
                rule(left, y+39, right)
            if len(details)>3:
                write(right, 345, f'전체 {len(details):,}개 분류 중 영향 건수 상위 3개', 9, align='right', color=MUTED)
        else:
            box(left, 188, right-left, 61, TINT)
            write(left+13, 211, '기록에 남은 운영 요청 오류 없음', 12, bold=True)
            write(left+13, 231, f"조회된 요청 {current['requests']:,}건 기준입니다. 미계측 요청과 클러스터 전체 영향은 확인할 수 없습니다.", 9.5, color=MUTED, clip=right-left-25)

        section('02', '서버 상태 확인 불가 구간', 371 if details else 286)
        base = 371 if details else 286
        windows = coverage.get('windows', [])
        if windows:
            detail_hint = ' · 조회 횟수 상위 4구간 표시' if coverage['windows_count']>4 else ''
            write(left, base+22, f"{coverage['windows_count']:,}개 구간 / 상태 조회 {coverage['unavailable_polls']:,}회에서 확인 불가{detail_hint}", 11, bold=True)
            write(left, base+39, '연속 조회를 하나로 묶었습니다. 수집기·터널 문제와 서버 장애는 이 기록만으로 구분할 수 없습니다.', 9.5, color=MUTED)
            box(left, base+49, right-left, 24, TINT)
            for x, label in ((left+8, '최초~마지막 관측 (KST)'), (left+205, '대상 서버'), (left+350, '조회'), (left+416, '전 서버 동시')):
                write(x, base+65, label, 9, bold=True, color=MUTED)
            for i, event in enumerate(windows):
                y = base+89+i*19
                write(left+8, y, f"{date_label(event['start'], True)} ~ {date_label(event['last'], True)}", 9.5)
                write(left+205, y, ', '.join(event['servers']), 9.5, clip=133)
                write(left+350, y, fmt(event['polls'], '회'), 9.5)
                write(left+416, y, fmt(event['all_unreachable'], '회'), 9.5)
                rule(left, y+5, right)
        else:
            write(left, base+23, '상태 확인 불가 구간을 집계할 수집 기록이 없거나 해당 상태가 기록되지 않았습니다.', 10, color=MUTED)
        if data['events']:
            event = data['events'][0]
            write(left, 544 if details else 459, f"최근 GPU 메모리 압박: {event['server']} · {event['start']} ~ {event['end'] or '종료 미기록'} KST", 10, clip=right-left)

        section('03', '권장 점검 순서', 575 if details else 493)
        checklist_y = 593 if details else 511
        for i, (title, desc) in enumerate((
                ('운영 담당 · 우선 확인', '위 시각의 수집기, SSH 터널, 라우터 및 모델 서버 상태를 서로 대조합니다.'),
                ('서비스 담당 · 사용자 영향 확인', '같은 시간대의 요청 실패와 운영 알림을 대조하고, 원인이 검증되면 장애 기록을 남깁니다.'),
                ('다음 보고 전 · 수집 범위 보완', '전 주 데이터와 서버별 유효 표본을 확보한 뒤 대기 시간 변화와 오류율을 다시 비교합니다.'))):
            y = checklist_y+i*44
            box(left, y, right-left, 38, WARM if i==0 else TINT)
            write(left+11, y+15, title, 10.5, bold=True, color=AMBER if i==0 else BLUE)
            write(left+11, y+30, desc, 9.3, color=MUTED, clip=right-left-22)
        footer(2, source_note, '운영 오류 건수는 서버 장애 건수와 다릅니다. 사용자 취소·입력 오류·요청 한도는 제외합니다.')
        canvas.showPage()
    canvas.save()
    return output.getvalue()
