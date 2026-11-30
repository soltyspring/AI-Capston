"""Workspace knowledge base with BM25 retrieval and grounded answers.

Documents are the operator's own runbooks, incident reports and logs, plus live documents built
from the workspace's alerts and gateway request records. Answers cite the chunks they used.
When the workspace has a cluster with a real model endpoint, the answer is generated through
that cluster's gateway; otherwise the most relevant sentences are quoted directly.
"""
import math
import re
import time
from collections import Counter, defaultdict

from backend import console_store as store

WORD = re.compile(r'[0-9A-Za-z가-힣_.%-]+')
HANGUL = re.compile(r'[가-힣]+')
STOP = {'그리고', '하지만', '있습니다', '합니다', '했습니다', '입니다', '대한', '에서', '으로', '어떤', '무엇', '알려줘', '알려', '주세요'}


def tokens(text):
    found = []
    for word in WORD.findall(text.lower()):
        word = word.strip('.-%')
        if len(word) >= 2 and word not in STOP:
            found.append(word)
    for run in HANGUL.findall(text):
        found.extend(run[i:i+2] for i in range(len(run) - 1))
    return found


def chunks(document, size=420):
    parts, current = [], ''
    for block in re.split(r'\n\s*\n', document['body'].strip()):
        block = block.strip()
        if not block:
            continue
        if current and len(current) + len(block) > size:
            parts.append(current)
            current = ''
        current = f'{current}\n\n{block}' if current else block
        while len(current) > size*1.6:
            cut = current.rfind('\n', 0, size) if current.rfind('\n', 0, size) > size//2 else size
            parts.append(current[:cut])
            current = current[cut:].lstrip()
    if current:
        parts.append(current)
    return [{'doc_id': document['id'], 'title': document['title'], 'source': document['source'],
             'sample': document.get('sample', 0), 'index': i, 'text': text} for i, text in enumerate(parts)]


def bm25(query, items, k1=1.2, b=.75, limit=4):
    terms = tokens(query)
    if not terms or not items:
        return []
    docs = [Counter(tokens(item['title'] + '\n' + item['text'])) for item in items]
    lengths = [sum(d.values()) for d in docs]
    average = sum(lengths) / len(lengths) or 1
    df = defaultdict(int)
    for d in docs:
        for term in set(d):
            df[term] += 1
    scored = []
    for item, counts, length in zip(items, docs, lengths):
        score = 0.0
        for term in set(terms):
            if term not in counts:
                continue
            idf = math.log(1 + (len(docs) - df[term] + .5) / (df[term] + .5))
            tf = counts[term]
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / average))
        if score > 0:
            scored.append({**item, 'score': round(score, 3)})
    return sorted(scored, key=lambda x: -x['score'])[:limit]


def live_documents(db, workspace_id):
    """Turn the workspace's own operating records into searchable text."""
    docs = []
    alerts = db.execute('''SELECT a.*, s.name AS server_name, c.name AS cluster_name FROM alerts a
        LEFT JOIN servers s ON s.id=a.server_id LEFT JOIN clusters c ON c.id=a.cluster_id
        WHERE a.workspace_id=? ORDER BY a.id DESC LIMIT 60''', (workspace_id,)).fetchall()
    if alerts:
        lines = [f"- {time.strftime('%m.%d %H:%M', time.localtime(a['created_at']))} [{a['severity']}] "
                 f"{a['cluster_name'] or ''} {a['title']}: {a['message']} (상태: {a['status']})" for a in alerts]
        docs.append({'id': 'live-alerts', 'title': '운영 기록 · 최근 알림과 장애', 'source': '콘솔 알림 기록',
                     'body': '최근 서버 장애·복구·지연 알림 기록입니다.\n\n' + '\n'.join(lines), 'sample': 0})
    now = time.time()
    stats = db.execute('''SELECT c.name AS cluster, r.server_name,
            SUM(r.created_at >= ?) AS recent, SUM(r.created_at < ?) AS earlier,
            AVG(CASE WHEN r.created_at >= ? AND r.status='completed' THEN r.latency_ms END) AS recent_ms,
            AVG(CASE WHEN r.created_at < ? AND r.status='completed' THEN r.latency_ms END) AS earlier_ms,
            AVG(CASE WHEN r.created_at >= ? THEN r.queue_ms END) AS recent_queue,
            AVG(CASE WHEN r.created_at < ? THEN r.queue_ms END) AS earlier_queue,
            SUM(r.status!='completed') AS failed
        FROM requests r JOIN clusters c ON c.id=r.cluster_id
        WHERE c.workspace_id=? AND r.created_at >= ? AND r.server_name IS NOT NULL
        GROUP BY c.name, r.server_name''', (now-86400, now-86400, now-86400, now-86400, now-86400, now-86400,
                                            workspace_id, now-14*86400)).fetchall()
    if stats:
        lines = []
        for s in stats:
            change = ''
            if s['recent_ms'] and s['earlier_ms']:
                delta = s['recent_ms'] - s['earlier_ms']
                change = f" 이전 대비 응답 시간 {'증가' if delta > 0 else '감소'} {abs(delta):,.0f}ms."
            queue = ''
            if s['recent_queue'] is not None and s['earlier_queue'] is not None:
                q = s['recent_queue'] - s['earlier_queue']
                queue = f" 대기 시간 {'증가' if q > 0 else '감소'} {abs(q):,.0f}ms."
            lines.append(f"- {s['cluster']} {s['server_name']}: 최근 24시간 {s['recent'] or 0}건, 평균 응답 "
                         f"{(s['recent_ms'] or 0):,.0f}ms, 평균 대기 {(s['recent_queue'] or 0):,.0f}ms, 실패 {s['failed'] or 0}건."
                         + change + queue)
        docs.append({'id': 'live-requests', 'title': '운영 기록 · 서버별 요청 처리 통계', 'source': '게이트웨이 요청 기록',
                     'body': '서버별 최근 24시간과 그 이전 13일의 요청 처리 비교입니다. 대기 시간과 응답 시간 증가 여부를 판단할 때 씁니다.\n\n'
                             + '\n'.join(lines), 'sample': 0})
    return docs


def corpus(db, workspace_id):
    stored = [store.row(d) for d in db.execute('SELECT * FROM documents WHERE workspace_id=?', (workspace_id,))]
    return [chunk for document in stored + live_documents(db, workspace_id) for chunk in chunks(document)]


def extractive(question, hits, strict=True):
    answer = _extract(question, hits, 2 if strict else 1)
    return answer or (_extract(question, hits, 1) if strict else answer)


def _extract(question, hits, floor):
    terms = set(tokens(question))
    words = {t for t in terms if not HANGUL.fullmatch(t) or len(t) > 2}
    top = hits[0]['score'] if hits else 0
    picked = []
    for n, hit in enumerate(hits, 1):
        if hit['score'] < top * .35:
            continue
        for sentence in re.split(r'(?<=[.!?다])\s+|\n+', hit['text']):
            sentence = sentence.strip(' -•')
            if len(sentence) < 8:
                continue
            found = set(tokens(sentence))
            overlap = len(terms & found) + 2*len(words & found)
            if overlap >= max(floor, len(terms) * .25 if floor > 1 else 1):
                picked.append((overlap + hit['score']/max(top, 1), -n, sentence, n))
    picked.sort(reverse=True)
    lines, seen = [], set()
    for _, _, sentence, n in picked:
        if sentence in seen:
            continue
        seen.add(sentence)
        lines.append(f'{sentence} [{n}]')
        if len(lines) == 4:
            break
    return '\n'.join(lines)


INSTRUCTION = ('당신은 AI 서버 운영 보조입니다. 아래 근거만 사용해 한국어로 3~5문장 답하세요. '
               '문장 끝에 사용한 근거 번호를 [1]처럼 붙이고, 근거에 없는 내용은 "근거 없음"이라고 말하세요.\n\n')


def prompt_for(question, hits, limit=1800, total=None):
    """Grounded prompt; `total` caps the whole prompt for gateways with an input limit."""
    tail = f'\n\n질문: {question}\n답변:'
    budget = limit
    if total:
        budget = min(limit, total - len(INSTRUCTION) - len(tail))
    context, used = [], 0
    for n, hit in enumerate(hits, 1):
        header = f'[{n}] {hit["title"]}\n'
        room = budget - used - len(header) - 2
        if room < 60:
            break
        text = hit['text'][:room]
        used += len(header) + len(text) + 2
        context.append(header + text)
    return INSTRUCTION + '\n\n'.join(context) + tail


SAMPLE_DOCUMENTS = [
    ('런북 · vLLM 서버 무응답 대응', '런북', '''서버 무응답(헬스체크 실패) 대응 절차입니다. 목표 복구 시간은 15분입니다.

1단계 범위 확인: 한 대만 실패하면 해당 GPU 서버 문제, 모든 서버가 동시에 실패하면 로드밸런서·네트워크·수집기 문제일 가능성이 큽니다.

2단계 프로세스 확인: systemctl status qless-vllm, ss -ltnp 로 8000번 포트가 열려 있는지 확인합니다. 프로세스가 죽었으면 journalctl -u qless-vllm -n 200 에서 마지막 오류를 확인합니다.

3단계 GPU 확인: nvidia-smi 에서 Xid 오류, ECC 오류, GPU 사라짐 여부를 확인합니다. Xid 79는 GPU가 버스에서 빠진 상태로 재부팅이 필요합니다.

4단계 복구: 서비스 재시작 후 /v1/models 응답을 확인하고 콘솔에서 복구 알림이 왔는지 봅니다. 30분 안에 복구하지 못하면 담당 팀장에게 보고합니다.'''),
    ('런북 · GPU 메모리 부족과 KV 캐시 압박', '런북', '''GPU 메모리 사용률이 95% 이상이고 대기 요청이 쌓이면 KV 캐시 압박입니다.

증상: 첫 토큰 응답 시간이 2초를 넘고, vLLM 로그에 preemption 또는 "Sequence group is preempted" 메시지가 반복됩니다.

조치: gpu_memory_utilization 을 0.90 에서 0.92 로 올리거나 max_model_len 을 8192 에서 4096 으로 줄입니다. 동시 처리 수(max-num-seqs)를 4 이하로 낮추면 대기 시간은 늘지만 선점은 줄어듭니다.

재발 방지: 긴 문서 요약처럼 출력이 긴 요청은 예측 기반 분배 정책으로 여유 있는 서버에 보내도록 설정합니다.'''),
    ('런북 · 대기열 포화와 처리 용량 부족', '런북', '''모든 서버에서 동시에 대기 요청이 3분 이상 이어지면 처리 용량 포화입니다. 서버를 바꿔도 대기가 줄지 않습니다.

확인: 같은 시간대 유입량, 부하 시험이나 배치 작업 실행 여부, 서버당 동시 처리 한도를 봅니다.

단기 조치: 짧은 요청 우선 처리(예측 기반 정책)를 켜고, 긴 요청의 출력 상한을 낮춥니다.

장기 조치: 피크 시간대 요청이 서버 수 × 4건을 넘으면 GPU 서버 증설을 검토합니다. 증설은 콘솔의 서버 추가 → 설치 → 분배 테스트 순서로 진행합니다.'''),
    ('장애 보고서 · 2026-11-12 ai1 무응답', '장애 보고서', '''발생: 2026-11-12 14:05 KST, 복구: 14:31 KST, 영향 시간 26분.

현상: ai1 서버가 헬스체크에 응답하지 않아 분배 대상에서 제외되었고, 나머지 두 서버로 요청이 몰려 대기 시간 P95가 1.2초에서 4.8초로 증가했습니다.

원인: vLLM 프로세스가 CUDA out of memory 로 종료되었습니다. 긴 문서 요약 요청 3건이 동시에 배정된 직후였습니다.

조치: 서비스 재시작, max_model_len 을 4096 으로 낮춤. 재발 방지로 예측 기반 분배 정책을 운영에 적용했습니다.

교훈: 무응답 알림을 받은 뒤 확인까지 9분이 걸렸습니다. 알림 확인 담당자를 교대표에 명시합니다.'''),
    ('주간 운영 리포트 · 2026년 11월 3주차', '주간 리포트', '''요약: 총 요청 18,420건, 성공률 99.2%, 첫 응답 P95 1.6초.

서버별: ai 6,210건 P95 1.4초, ai1 5,980건 P95 2.1초(전주 대비 0.7초 증가), ai2 6,230건 P95 1.5초.

대기 시간 증가: ai1 의 배정 대기 P95 가 전주 120ms 에서 380ms 로 증가했습니다. 11-12 무응답 장애 이후 긴 요청이 ai1 에 몰린 영향입니다.

장애: 1건(ai1 무응답 26분). 데이터 수집 중단 2회(각 3분 미만).

다음 주 계획: ai1 메모리 설정 점검, 짧은 요청 우선 처리 반복 검증.'''),
    ('서버 자산 대장', '자산 정보', '''ai: AWS g5.2xlarge, NVIDIA A10G 24GB 1장, 서울 리전, 모델 Qwen3-8B-AWQ, 담당 인프라팀.

ai1: AWS g5.2xlarge, NVIDIA A10G 24GB 1장, 서울 리전, 모델 Qwen3-8B-AWQ.

ai2: AWS g5.2xlarge, NVIDIA A10G 24GB 1장, 서울 리전, 모델 Qwen3-8B-AWQ.

로드밸런서: AWS t3.medium, QLess 게이트웨이, 서버 연결은 SSH 터널. 공개 포트는 443만 엽니다.'''),
    ('서비스 수준 목표(SLO)', '정책', '''첫 응답 시간: 월간 요청의 95%가 2초 이내.

가용성: 월 99.5% 이상. 한 서버 장애는 나머지 서버가 처리하면 가용성 위반으로 보지 않습니다.

오류율: 운영 요청 실패율 1% 미만. 사용자 취소와 입력 한도 초과는 제외합니다.

보고: 매주 월요일 주간 운영 리포트를 팀장에게, 매월 첫 주 월간 리포트를 본부장에게 보고합니다.'''),
    ('운영 로그 발췌 · 2026-11-12', '로그', '''14:04:51 router WARN ai1 health check timeout (3s)
14:04:57 router WARN ai1 health check timeout (3s)
14:05:03 router ERROR ai1 marked unavailable after 3 failures
14:05:03 vllm[ai1] ERROR torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 1.2 GiB
14:12:40 router INFO queue depth 7 (ai: 4 running, ai2: 4 running)
14:30:58 vllm[ai1] INFO Started server process, model Qwen3-8B-AWQ
14:31:06 router INFO ai1 healthy, restored to pool'''),
]


def load_samples(db, workspace_id):
    db.execute('DELETE FROM documents WHERE workspace_id=? AND sample=1', (workspace_id,))
    for title, source, body in SAMPLE_DOCUMENTS:
        db.execute('INSERT INTO documents (workspace_id,title,source,body,sample,created_at) VALUES (?,?,?,?,1,?)',
                   (workspace_id, title, source, body, store.now()))
    return len(SAMPLE_DOCUMENTS)
