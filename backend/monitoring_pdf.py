"""Print-ready Korean operations brief and conditional incident detail page."""
import os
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

from backend.monitoring_local import REPORT_TITLES, date_label, range_label

INK, MUTED, BLUE, LINE, TINT = map(HexColor, ('#17293e', '#466077', '#1658a5', '#dbe5ef', '#f1f6fc'))
WHITE, LIGHT, WARM = map(HexColor, ('#ffffff', '#d9e7f7', '#fff3e3'))
FONT_LOCK = Lock()


WEIGHTS = ((400, 'QLessBody'), (690, 'QLessBold'))


def font_cache_dir():
    return Path(os.environ.get('AICAP_PDF_FONT_CACHE') or Path.home()/'.cache/qless-pdf-fonts').expanduser()


@lru_cache(maxsize=1)
def register_fonts():
    """Static Korean fonts cut from the variable font. Cutting takes a minute on a busy host, so the result is
    kept on disk (keyed by the source file) and later starts load it in well under a second."""
    font_path = Path(__file__).resolve().parents[1]/'public/fonts/PretendardVariable.woff2'
    stat = font_path.stat()
    cache = font_cache_dir()
    files = {name: cache/f'{name}-{weight}-{stat.st_size}-{int(stat.st_mtime)}.ttf' for weight, name in WEIGHTS}
    if not all(path.is_file() for path in files.values()):
        cache.mkdir(parents=True, exist_ok=True)
        with VariableFont(font_path) as original:
            for weight, name in WEIGHTS:
                with instantiateVariableFont(original, {'wght': weight}) as font:
                    font.flavor = None
                    partial = files[name].with_suffix('.tmp')
                    font.save(partial)
                    os.replace(partial, files[name])
    for _, name in WEIGHTS:
        pdfmetrics.registerFont(TTFont(name, str(files[name])))


def render_pdf(data):
    with FONT_LOCK:
        register_fonts()
        return _render(data)


def _render(data):
    output = BytesIO()
    # Start in Pretendard so the PDF never falls back to (or declares) the built-in Helvetica.
    canvas = Canvas(output, pagesize=A4, pageCompression=1, initialFontName='QLessBody', initialFontSize=10)
    width, height = A4
    left, right = 42, width-42
    document = data.get('document', {})
    service = document.get('service', 'QLess AI 추론 서비스')
    display_range = (f"{data['start']} ~ {data['end']} KST (종료일 포함)" if data.get('start') else data['range'])
    canvas.setTitle(f"QLess {REPORT_TITLES[data['period']]} 운영 리포트")
    canvas.setAuthor(document.get('author') or 'QLess')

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

    def wrap(text, size, available):
        line = ''
        for word in text.split():
            candidate = f'{line} {word}'.strip()
            if line and pdfmetrics.stringWidth(candidate, 'QLessBody', size) > available:
                yield line
                line = word
            else:
                line = candidate
            if pdfmetrics.stringWidth(line, 'QLessBody', size) > available:
                part = ''
                for character in line:
                    if part and pdfmetrics.stringWidth(part+character, 'QLessBody', size) > available:
                        yield part
                        part = ''
                    part += character
                line = part
        if line:
            yield line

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
    narrative, evidence = data.get('narrative', []), data.get('evidence', [])
    paragraphs = [(item, list(wrap(item['text'], 10.5, right-left))) for item in narrative]
    cited = list(dict.fromkeys(ref for item in narrative for ref in item['refs']))
    by_id = {item['id']: item for item in evidence}
    candidates = [by_id[ref] for ref in cited]
    candidates += [item for item in evidence if item['kind'] == 'log' and item['id'] not in cited]
    candidates += [item for item in evidence if item['kind'] != 'log' and item['id'] not in cited]
    candidates = candidates[:max(6, len(cited))]
    evidence_row_y = 172 + (sum(15*len(lines)+27 for _, lines in paragraphs) if paragraphs else 29) + 24
    first_page_capacity = max(0, 1 + (708-evidence_row_y)//44)
    evidence_pages = 1 + bool(len(candidates) > first_page_capacity) if evidence else 0
    pages = 2 + bool(appendix) + evidence_pages

    def box(x, y, w, h, color):
        canvas.setFillColor(color)
        canvas.roundRect(x, height-y-h, w, h, 8, fill=1, stroke=0)

    def footer(page, line1, line2):
        rule(left, 754, right)
        write(left, 773, line1, 8.5, color=MUTED, clip=right-left)
        write(left, 790, line2, 8.5, color=MUTED, clip=right-left-45)
        write(right, 790, f'{page:02d} / {pages:02d}', 9.5, bold=True, color=BLUE, align='right')

    write(left, 51, document.get('company') or 'QLESS  /  OPERATIONS', 13, bold=True, color=BLUE, clip=right-left-95)
    write(right, 51, '예시 데이터' if example else '내부 운영용', 10, bold=True, color=MUTED, align='right')
    rule(left, 64, right)
    write(left, 108, f"{REPORT_TITLES[data['period']]} 서버 운영 리포트", 31, bold=True)
    write(left, 130, service, 11, bold=True, clip=right-left-190)
    if document.get('number'):
        write(right, 130, document['number'], 9, color=MUTED, align='right')
    box(left, 143, right-left, 77, TINT)
    author = ' / '.join(document.get(key) or '미입력' for key in ('department', 'role', 'author'))
    authored_at = date_label(document['generated_at'])+' KST' if document.get('generated_at') else '—'
    write(left+10, 161, f'소속 / 직책 / 작성자   {author}', 9.5, clip=right-left-176)
    write(right-10, 161, f'작성 시각   {authored_at}', 9.5, align='right')
    write(left+10, 177, f"보고 대상   {document.get('recipient') or '미입력'}", 9.5, clip=right-left-20)
    write(left+10, 194, f'보고 기간   {display_range}', 9.5, color=MUTED)
    write(left+10, 210, f"비교 기간   {data['baseline']}", 9.5, color=MUTED)
    box(left, 234, right-left, 63, INK)
    for i, (label, key, suffix) in enumerate((('기록 요청', 'requests', '건'), ('성공 완료', 'completed', '건'),
                                               ('운영 오류 요청', 'failed', '건'), ('운영 오류율', 'error_rate', '%'))):
        x = left+15+i*(right-left)/4
        current_value = current[key] if current['requests'] or key == 'requests' else None
        previous_value = previous[key] if previous['requests'] or key == 'requests' else None
        write(x, 250, label, 9, color=LIGHT)
        write(x, 273, fmt(current_value, suffix), 18, bold=True, color=WHITE)
        write(x, 288, f"직전 {fmt(previous_value, suffix)}", 8.5, color=LIGHT)

    rows = data['servers']
    eligible = [row for row in rows if row['metrics']['queue']['delta_ms'] is not None]
    top = max(eligible, key=lambda row: row['metrics']['queue']['delta_ms'], default=None)
    section('01', '보고 요약 · 서비스 영향', 327)
    if not current['requests']:
        summary = '이 기간에 기록된 요청이 없습니다. 운영 상태를 판단할 수 없습니다.'
    elif top and top['metrics']['queue']['delta_ms'] > 0:
        q = top['metrics']['queue']
        summary = f"{top['name']}의 배정 대기 P95가 가장 많이 증가: {q['previous']['ms']:,}ms → {q['current']['ms']:,}ms ({delta(q['delta_ms'])})"
    elif top:
        summary = '비교 가능한 서버에서 배정 대기 P95 증가가 관측되지 않았습니다.'
    else:
        summary = '배정 대기 증가 여부 판단 불가: 두 기간의 비교 표본이 부족합니다.'
    performance = data.get('performance', [])
    write(left, 349, summary, 11, bold=True, clip=right-left)
    if performance:
        first_n, completion_n = (performance[i]['current']['n'] for i in (1, 2))
        first = f"{current['first_slo']:,}/{first_n:,}건" if first_n else '표본 없음'
        complete = f"{current['completion_slo']:,}/{completion_n:,}건" if completion_n else '표본 없음'
        write(left, 368, f'응답 기준 초과 · 첫 응답 2초 {first} · 완료 30초 {complete}', 10, color=MUTED)
    highlight = next((item for item in narrative if item['key'] == 'summary'), None)
    if highlight:
        heading = 'AI 해설' if highlight.get('origin') == 'model' else '계측 요약'
        write(left, 385, heading+' · '+highlight['text'], 9.5, color=MUTED, clip=right-left)

    def performance_table(table_rows, y, first_label, limit):
        columns = (left+7, left+192, left+272, left+362, right-7)
        canvas.setFillColor(TINT)
        canvas.rect(left, height-y-22, right-left, 22, fill=1, stroke=0)
        titles = (first_label, '직전 P95', '이번 P95', '변화량', '표본 · 직전 / 이번')
        for i, (x, label) in enumerate(zip(columns, titles)):
            write(x, y+15, label, 9.5, bold=True, color=MUTED, align='right' if i else 'left')
        for i, (name, metric) in enumerate(table_rows[:limit]):
            row_y = y+37+i*19
            values = (name, fmt(metric['previous']['ms'], 'ms'), fmt(metric['current']['ms'], 'ms'),
                      delta(metric['delta_ms']), f"{metric['previous']['n']:,} / {metric['current']['n']:,}건")
            for j, (x, value) in enumerate(zip(columns, values)):
                write(x, row_y, value, 10, bold=j in (0, 3), align='right' if j else 'left', clip=150 if not j else None)
            rule(left, row_y+6, right)
        if not table_rows:
            write(left+7, y+37, '계산에 사용 가능한 기록이 없습니다.', 10, color=MUTED)
        elif len(table_rows) > limit:
            write(right, y+39+limit*19, f'총 {len(table_rows)}대 중 {limit}대 표시', 8.5, align='right', color=MUTED)

    section('02', '서비스 성능 비교', 419)
    performance_table([(item['label'], item) for item in performance], 430, '지표', 3)
    section('03', '후속 조치 제안', 552)
    for i, item in enumerate(data.get('actions', [])):
        y = 565 + i*49
        box(left, y, right-left, 43, WARM if i == 0 else TINT)
        write(left+11, y+16, f"{item['priority']} · 담당 역할 {item['owner']} · {item['due']}", 10.3, bold=True, color=INK)
        write(left+11, y+33, item['action'], 9.5, color=MUTED, clip=right-left-22)
    source_note = f"출처: QLess 운영 DB 스냅샷 · {date_label(captured)} KST" if captured else '출처: 가상 예시 데이터' if example else '출처: 로컬 QLess 요청 및 자원 상태 기록'
    footer(1, source_note, '운영 오류율은 유효 종료 요청 기준 · 응답 기준 초과는 계측된 성공 요청 표본 기준')
    canvas.showPage()

    write(left, 51, 'QLESS  /  PERFORMANCE', 11, bold=True, color=BLUE)
    write(right, 51, '예시 데이터' if example else '내부 운영용', 10, bold=True, color=MUTED, align='right')
    rule(left, 64, right)
    write(left, 108, '성능 추이와 관측 범위', 29, bold=True)
    write(left, 134, display_range, 11, color=MUTED)
    section('01', '관측된 배정 대기 추이', 176)
    chart = data['trend']
    peak = max((row['ms'] or 0) for row in chart)
    unit = 1 if peak<=10 else 10 if peak<=100 else 100
    cap = max(unit, (int(peak)//unit+1)*unit)
    x0, x1, y0, chart_height = left+49, right-25, 354, 126
    write(left, 197, f"P95 (ms) · 가로축은 구간 시작 시각 · {data['min_compare']}건 미만은 점만 표시", 9, color=MUTED)
    for i in range(3):
        y = y0-chart_height*i/2
        rule(x0, y, x1)
        write(x0-8, y+3, fmt(cap*i/2), 9, color=MUTED, align='right')
    last = None
    sparse_labels = sum(point['ms'] is not None for point in chart) <= 3
    for i, point in enumerate(chart):
        x = x0+(x1-x0)*i/(len(chart)-1)
        if len(chart) < 9 or i % 2 == 0 or i == len(chart)-1:
            label = point['label'].split()[1 if data['scope_seconds'] <= 86400 else 0]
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
        write((left+right)/2, 280, '유효한 배정 대기 표본이 없습니다.', 11, align='center', color=MUTED)

    section('02', '서버별 배정 대기 P95', 403)
    ordered_rows = sorted(rows, key=lambda row: (row['metrics']['queue']['delta_ms'] is not None,
                          abs(row['metrics']['queue']['delta_ms'] or 0), row['requests']), reverse=True)
    performance_table([(row['name'], row['metrics']['queue']) for row in ordered_rows], 416, '서버', 7)
    box(left, 630, right-left, 82, TINT)
    write(left+13, 651, '관측 범위', 11, bold=True, color=BLUE)
    observed = (f"상태 조회 {coverage['polls']:,}회 · {range_label(coverage['first'], coverage['last'])}"
                if coverage.get('first') is not None else '지정 기간에 확인된 자원 상태 표본이 없습니다.')
    write(left+13, 671, observed, 10, clip=right-left-26)
    log_counts = sum(data.get('log_summary', {}).get('counts', {}).values())
    logs_caption = (f'지정 기간에 인덱싱된 서버 로그 {log_counts:,}건' if data.get('log_summary', {}).get('available')
                    else '서버 로그 인덱스 미연결')
    write(left+13, 692, logs_caption, 10, color=MUTED)
    footer(2, source_note, f"P95는 95번째 백분위수 · 양쪽 {data['min_compare']}건 미만은 참고값만 표시 · 배정 대기는 라우터 기준")
    canvas.showPage()
    if appendix:
        write(left, 51, 'QLESS  /  INCIDENT REVIEW', 11, bold=True, color=BLUE)
        write(right, 51, '내부 운영용' if not example else '예시 데이터', 10, bold=True, color=MUTED, align='right')
        rule(left, 64, right)
        write(left, 108, '오류·관측 이상 상세', 29, bold=True)
        write(left, 134, display_range, 11, color=MUTED)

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

        base = 233+52*min(len(details), 3) if details else 286
        section('02', '서버 상태 확인 불가 구간', base)
        windows = coverage.get('windows', [])
        last_status_y = base+23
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
                last_status_y = y
        else:
            write(left, base+23, '상태 확인 불가 구간을 집계할 수집 기록이 없거나 해당 상태가 기록되지 않았습니다.', 10, color=MUTED)
        if data['events']:
            event = data['events'][0]
            last_status_y += 25
            write(left, last_status_y, f"최근 GPU 메모리 압박: {event['server']} · {event['start']} ~ {event['end'] or '종료 미기록'} KST", 10, clip=right-left)

        log_y = last_status_y+38
        section('03', '동일 보고 기간의 서버 로그', log_y)
        logs = [item for item in evidence if item['kind'] == 'log'][:2]
        for i, item in enumerate(logs):
            y = log_y+22+i*43
            write(left, y, f"[{item['id']}] {item['label']}", 9.5, bold=True, color=BLUE, clip=right-left)
            write(left, y+16, item['text'], 9.5, color=MUTED, clip=right-left)
            rule(left, y+24, right)
        if not logs:
            write(left, log_y+23, '이 보고서에 인용할 경고·오류 수준의 서버 로그가 없습니다.', 10, color=MUTED)
        footer(3, source_note, '운영 오류 건수는 서버 장애 건수와 다릅니다. 사용자 취소·입력 오류·요청 한도는 제외합니다.')
        canvas.showPage()
    for index in range(evidence_pages):
        page = 3 + bool(appendix) + index
        write(left, 51, 'QLESS  /  EVIDENCE', 11, bold=True, color=BLUE)
        write(right, 51, '예시 데이터' if example else '내부 운영용', 10, bold=True, color=MUTED, align='right')
        rule(left, 64, right)
        title = '운영 해설과 근거' if narrative and index == 0 else '운영 분석 근거'
        write(left, 108, title, 29, bold=True)
        write(left, 134, display_range, 11, color=MUTED)
        y = 172
        if index == 0:
            for item, lines in paragraphs:
                refs = ' '.join(f'[{ref}]' for ref in item['refs'])
                origin = 'AI 해설' if item.get('origin') == 'model' else '계측 요약'
                write(left, y, f"{item['label']} · {origin}  {refs}", 12, bold=True, color=BLUE)
                for line in lines:
                    y += 15
                    write(left, y, line, 10.5)
                y += 27
            if not narrative:
                write(left, y, '모델 해설을 사용할 수 없어 기간별 집계와 검색 근거를 제공합니다.', 10.5, color=MUTED)
                y += 29
        write(left, y, '집계·운영 이벤트·서버 로그 발췌', 12, bold=True, color=BLUE)
        y += 24
        shown = candidates[:first_page_capacity] if index == 0 else candidates[first_page_capacity:]
        for item in shown:
            write(left, y, f"[{item['id']}] {item['label']}", 9.8, bold=True, clip=right-left)
            excerpt = list(wrap(item['text'], 9.3, right-left))
            for n, line in enumerate(excerpt[:2], 1):
                write(left, y+13*n, line, 9.3, color=MUTED)
            if len(excerpt) > 2:
                write(right, y+36, '발췌', 8.5, color=MUTED, align='right')
            y += 44
        footer(page, source_note, '대괄호 ID는 검색 근거입니다. 로그와 지연의 동시 발생만으로 원인을 확정할 수 없습니다.')
        canvas.showPage()
    canvas.save()
    return output.getvalue()
