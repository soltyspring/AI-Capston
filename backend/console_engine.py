"""Gateway dispatch, provisioning jobs, distribution tests and health monitoring for the console.

Workers with an OpenAI-compatible `endpoint` receive real requests. Workers without one are
simulated from their GPU profile so a cluster can be designed and tested before hardware exists.
A cluster whose gateway is the existing QLess router (`gateway_kind == 'qless'`) delegates the
server choice to that router and reports the server it picked.
"""
import asyncio
import json
import math
import os
import random
import re
import secrets
import time

import httpx

from backend import console_store as store

GPU_TPS = {'H100': 95, 'A100': 62, 'L40S': 48, 'RTX 4090': 45, 'A10G': 30, 'L4': 26, 'T4': 14}
# Requests one GPU runs at once for a ~7-8B (AWQ/FP16) model, from its memory and speed. Multiplied by the GPU count.
GPU_CONCURRENCY = {'H100': 16, 'A100': 12, 'L40S': 10, 'RTX 4090': 6, 'A10G': 6, 'L4': 4, 'T4': 2}
POLICIES = {
    'qless_predicted': 'QLess 예측 기반 (예상 완료 시간 최소)',
    'least_connections': '최소 연결',
    'round_robin': '라운드 로빈',
    'weighted': '가중치 (GPU 성능 비율)',
}
MODELS = ['Qwen/Qwen3-8B-AWQ', 'Qwen/Qwen2.5-7B-Instruct', 'Qwen/Qwen2.5-3B-Instruct', 'meta-llama/Llama-3.1-8B-Instruct']
SIM_SPEED = float(os.environ.get('AICAP_CONSOLE_SIM_SPEED', '0.12'))  # wall seconds per simulated second
SSH_ENABLED = os.environ.get('AICAP_CONSOLE_SSH') == '1'
SAMPLE_PROMPTS = [
    'GPU 서버의 역할을 한 문장으로 설명해줘.', '로드밸런서는 왜 필요한가요? 짧게 답해줘.',
    'vLLM의 PagedAttention 개념을 자세히 설명해줘.', '서버 대기열이 길어질 때 점검할 항목 5개를 알려줘.',
    '파이썬으로 간단한 헬스체크 스크립트를 작성해줘.', '지난주 운영 회의 내용을 세 줄로 요약해줘.',
    'KV 캐시가 부족하면 어떤 일이 생기는지 설명해줘.', '토큰이란 무엇인가요?',
    '대규모 언어 모델 서빙 아키텍처를 단계별로 자세히 설명해줘.', '장애 보고서 양식을 만들어줘.',
    '오늘 날씨 같은 실시간 정보는 왜 모르나요?', '쿠버네티스와 단일 서버 배포의 차이를 비교해줘.',
]
http_client = None


class _NoCookies(httpx.Cookies):
    def extract_cookies(self, response):  # never remember upstream session cookies
        return None


def client():
    global http_client
    if http_client is None:
        http_client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=4), trust_env=False)
        http_client._cookies = _NoCookies()  # the public setter re-wraps into a plain jar
    return http_client


def recommended_limit(server):
    gpu = (server.get('gpu') or '').upper()
    base = next((value for name, value in GPU_CONCURRENCY.items() if name.upper() in gpu), 4)
    return min(64, base * max(1, server.get('gpu_count') or 1))


def server_limit(cluster, server):
    """Concurrent requests for one GPU server: automatic from its GPU unless the cluster sets a fixed number."""
    return recommended_limit(server) if cluster.get('max_auto') else cluster['max_per_server']


def tps(server):
    gpu = (server.get('gpu') or '').upper()
    base = next((value for name, value in GPU_TPS.items() if name.upper() in gpu), 30)
    return base * max(1, server.get('gpu_count') or 1) ** .8


def predict_tokens(prompt):
    text = prompt.strip()
    if re.search(r'한\s*문장|짧게|한\s*줄|간단히', text):
        guess = 45
    elif re.search(r'자세히|단계별|상세|비교', text):
        guess = 520
    elif re.search(r'코드|스크립트|작성해', text):
        guess = 320
    elif re.search(r'요약|세\s*줄', text):
        guess = 110
    else:
        guess = 160
    count = re.search(r'(\d+)\s*개', text)
    if count:
        guess = max(guess, int(count.group(1)) * 45)
    return int(min(1024, guess + len(text) * .4))


# ---------- gateway ----------

class ClusterState:
    def __init__(self):
        self.inflight = {}
        self.ewma = {}
        self.cursor = 0
        self.weights = {}
        self.slot = asyncio.Condition()


states = {}


def state_for(cluster_id):
    if cluster_id not in states:
        states[cluster_id] = ClusterState()
    return states[cluster_id]


def candidates(cluster, workers, state, predicted):
    rows = []
    for worker in workers:
        inflight = state.inflight.get(worker['id'], 0)
        speed = tps(worker)
        service = predicted / speed * (1 + .12*inflight)
        limit = server_limit(cluster, worker)
        over = max(0, inflight - limit + 1)
        wait = over * (state.ewma.get(worker['id'], 4000) / 1000)
        rows.append({'server_id': worker['id'], 'server': worker['name'], 'inflight': inflight,
                     'tokens_per_second': round(speed, 1), 'expected_seconds': round(wait + service, 2),
                     'full': inflight >= limit, 'limit': limit, 'weight': worker['weight']})
    return rows


def choose(cluster, policy, rows, state):
    open_rows = [row for row in rows if not row['full']]
    if not open_rows:
        return None, '모든 서버의 처리 슬롯이 가득 차 게이트웨이에서 대기'
    if policy == 'round_robin':
        ordered = sorted(open_rows, key=lambda row: row['server_id'])
        pick = ordered[state.cursor % len(ordered)]
        state.cursor += 1
        return pick, '순서대로 다음 서버'
    if policy == 'least_connections':
        pick = min(open_rows, key=lambda row: (row['inflight'] / max(.1, row['weight']), row['server_id']))
        return pick, f"처리 중 요청이 가장 적음 ({pick['inflight']}건)"
    if policy == 'weighted':
        for row in open_rows:
            state.weights[row['server_id']] = state.weights.get(row['server_id'], 0) + row['weight']
        pick = max(open_rows, key=lambda row: (state.weights[row['server_id']], -row['server_id']))
        state.weights[pick['server_id']] -= sum(row['weight'] for row in open_rows)
        return pick, f"가중치 {pick['weight']:g} 비율로 배분"
    pick = min(open_rows, key=lambda row: (row['expected_seconds'], row['inflight'], row['server_id']))
    return pick, f"예상 완료 {pick['expected_seconds']:.1f}초로 가장 빠름"


async def call_endpoint(worker, model, prompt, max_tokens):
    url = worker['endpoint'].rstrip('/')
    response = await client().post(f'{url}/v1/chat/completions', json={
        'model': model, 'messages': [{'role': 'user', 'content': prompt}], 'max_tokens': max_tokens,
        'temperature': .3}, timeout=120)
    response.raise_for_status()
    data = response.json()
    text = data['choices'][0]['message'].get('content') or ''
    usage = data.get('usage') or {}
    return text, usage.get('completion_tokens') or max(1, len(text)//2)


def simulated_answer(prompt, server_name, tokens):
    return (f'[시뮬레이션 응답 · {server_name}] 이 서버에는 모델 엔드포인트가 등록되지 않아 실제 추론 대신 '
            f'GPU 성능으로 계산한 처리 시간만 재현했습니다. 예상 출력 {tokens}토큰 분량입니다. '
            '서버 설정에서 엔드포인트(OpenAI 호환 URL)를 입력하면 실제 모델 답변이 표시됩니다.')


async def dispatch(workspace_id, cluster_id, prompt, policy=None, source='playground', max_tokens=256):
    """Route one prompt through the cluster gateway and record it."""
    with store.connect() as db:
        cluster = store.cluster(db, workspace_id, cluster_id)
        if not cluster:
            raise LookupError('cluster')
        workers = [s for s in store.servers(db, cluster_id)
                   if s['role'] == 'worker' and s['install_state'] == 'ready' and s['health'] != 'down']
    policy = policy or cluster['policy']
    if cluster['gateway_kind'] == 'qless':
        return await dispatch_qless(workspace_id, cluster, prompt, source)
    if cluster['gateway_kind'] == 'remote':
        return await dispatch_remote(cluster, prompt, source, max_tokens)
    if not workers:
        raise RuntimeError('요청을 처리할 수 있는 정상 서버가 없습니다. 서버 상태와 설치 단계를 확인해 주세요.')
    state = state_for(cluster_id)
    predicted = predict_tokens(prompt)
    started = time.monotonic()
    async with state.slot:
        while True:
            rows = candidates(cluster, workers, state, predicted)
            pick, reason = choose(cluster, policy, rows, state)
            if pick:
                break
            await state.slot.wait()
        state.inflight[pick['server_id']] = state.inflight.get(pick['server_id'], 0) + 1
    queue_ms = (time.monotonic() - started) * 1000
    worker = next(w for w in workers if w['id'] == pick['server_id'])
    simulated = not worker.get('endpoint')
    status, answer, output = 'completed', '', predicted
    run_started = time.monotonic()
    try:
        if simulated:
            jitter = random.Random(f'{cluster_id}-{prompt}-{pick["server_id"]}').uniform(.85, 1.2)
            simulated_seconds = (predicted / tps(worker)) * (1 + .12*pick['inflight']) * jitter
            await asyncio.sleep(simulated_seconds * SIM_SPEED)
            answer = simulated_answer(prompt, worker['name'], predicted)
            latency_ms = simulated_seconds * 1000
        else:
            answer, output = await call_endpoint(worker, cluster['model'], prompt, max_tokens)
            latency_ms = (time.monotonic() - run_started) * 1000
    except (httpx.HTTPError, KeyError, ValueError) as error:
        status, answer = 'failed', f'모델 서버 호출 실패: {type(error).__name__}'
        latency_ms = (time.monotonic() - run_started) * 1000
    finally:
        async with state.slot:
            state.inflight[pick['server_id']] -= 1
            state.slot.notify_all()
    if status == 'completed':
        previous = state.ewma.get(worker['id'])
        state.ewma[worker['id']] = latency_ms if previous is None else previous*.7 + latency_ms*.3
    with store.connect() as db:
        db.execute('''INSERT INTO requests (cluster_id,server_id,server_name,source,policy,prompt_chars,predicted_tokens,
            output_tokens,queue_ms,latency_ms,status,simulated,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cluster_id, worker['id'], worker['name'], source, policy, len(prompt), predicted, output,
                    queue_ms, latency_ms, status, int(simulated), store.now()))
    return {'server': worker['name'], 'server_id': worker['id'], 'policy': policy, 'policy_label': POLICIES.get(policy, policy),
            'reason': reason, 'candidates': rows, 'predicted_tokens': predicted, 'output_tokens': output,
            'queue_ms': round(queue_ms, 1), 'latency_ms': round(latency_ms, 1), 'status': status,
            'simulated': simulated, 'answer': answer}


def gateway_token(cluster):
    from backend import console_secrets as secrets_store
    return secrets_store.decrypt(cluster['gateway_token_enc']) if cluster.get('gateway_token_enc') else None


def record_request(cluster_id, server_name, source, policy, prompt, predicted, output, queue_ms, latency_ms, status, simulated=0):
    with store.connect() as db:
        match = db.execute('SELECT id FROM servers WHERE cluster_id=? AND name=?', (cluster_id, server_name)).fetchone()
        db.execute('''INSERT INTO requests (cluster_id,server_id,server_name,source,policy,prompt_chars,predicted_tokens,
            output_tokens,queue_ms,latency_ms,status,simulated,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cluster_id, match[0] if match else None, server_name, source, policy, len(prompt), predicted, output,
                    queue_ms, latency_ms, status, simulated, store.now()))
        return match[0] if match else None


async def dispatch_remote(cluster, prompt, source, max_tokens=256):
    """Send through the QLess gateway installed on the cluster's LB server."""
    started = time.monotonic()
    server, reason, queue_ms, answer, output, status, detail = None, '', 0.0, '', None, 'completed', None
    try:
        response = await client().post(cluster['gateway_url'].rstrip('/') + '/v1/chat/completions',
                                       headers={'Authorization': f'Bearer {gateway_token(cluster)}'},
                                       json={'model': cluster['model'], 'max_tokens': max_tokens, 'temperature': .3,
                                             'messages': [{'role': 'user', 'content': prompt}]}, timeout=300)
        server = response.headers.get('x-qless-server')
        reason = response.headers.get('x-qless-reason', '')
        queue_ms = float(response.headers.get('x-qless-queue-ms') or 0)
        if response.status_code >= 400:
            status, detail = 'failed', f'게이트웨이 HTTP {response.status_code}: {response.text[:200]}'
        else:
            data = response.json()
            answer = data['choices'][0]['message'].get('content') or ''
            output = (data.get('usage') or {}).get('completion_tokens')
    except (httpx.HTTPError, KeyError, ValueError) as error:
        status, detail = 'failed', f'게이트웨이 연결 실패 ({type(error).__name__})'
    latency_ms = (time.monotonic() - started) * 1000
    predicted = predict_tokens(prompt)
    server_id = record_request(cluster['id'], server, source, cluster['policy'], prompt, predicted, output,
                               queue_ms, latency_ms, status)
    return {'server': server, 'server_id': server_id, 'policy': cluster['policy'],
            'policy_label': f"설치된 QLess 게이트웨이 · {POLICIES.get(cluster['policy'], cluster['policy'])}",
            'reason': f'로드밸런서가 선택: {reason}' if reason else '로드밸런서가 선택', 'candidates': [],
            'predicted_tokens': predicted, 'output_tokens': output, 'queue_ms': round(queue_ms, 1),
            'latency_ms': round(latency_ms, 1), 'status': status, 'simulated': False,
            'answer': answer or detail or '', 'detail': detail}


async def dispatch_qless(workspace_id, cluster, prompt, source):
    """Send through the existing QLess router; it chooses the GPU server itself."""
    url = (cluster['gateway_url'] or '').rstrip('/')
    started = time.monotonic()
    routed, text, output, status, detail = {}, [], None, 'completed', None
    try:
        # A fresh cookie jar per request: the QLess API keys visitor sessions by cookie, and the
        # console must not chain unrelated prompts into one visitor conversation.
        async with client().stream('POST', f'{url}/api/control', json={'action': 'real_stream', 'prompt': prompt},
                                   timeout=180) as response:
            if response.status_code >= 400:
                body = await response.aread()
                try:
                    detail = json.loads(body).get('detail')
                except ValueError:
                    detail = None
                raise httpx.HTTPStatusError(detail or str(response.status_code), request=response.request, response=response)
            async for line in response.aiter_lines():
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get('event')
                if kind == 'routed':
                    routed = event
                elif kind == 'complete':
                    output = event.get('actual_output_tokens')
                    routed = {**routed, **{k: v for k, v in event.items() if k in ('server_id', 'queue_seconds')}}
                elif kind == 'error':
                    status, detail = 'failed', event.get('detail')
                if kind == 'chunk':
                    for choice in (event.get('vllm') or {}).get('choices') or []:
                        piece = (choice.get('delta') or {}).get('content')
                        if isinstance(piece, str):
                            text.append(piece)
    except httpx.HTTPError as error:
        status, detail = 'failed', detail or f'QLess 로드밸런서 연결 실패 ({type(error).__name__})'
    latency_ms = (time.monotonic() - started) * 1000
    server_name = routed.get('server_id')
    with store.connect() as db:
        match = db.execute('SELECT id FROM servers WHERE cluster_id=? AND name=?', (cluster['id'], server_name)).fetchone()
        db.execute('''INSERT INTO requests (cluster_id,server_id,server_name,source,policy,prompt_chars,predicted_tokens,
            output_tokens,queue_ms,latency_ms,status,simulated,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cluster['id'], match[0] if match else None, server_name, source, routed.get('policy') or 'qless',
                    len(prompt), routed.get('predicted_output_tokens'), output,
                    (routed.get('queue_seconds') or 0)*1000, latency_ms, status, 0, store.now()))
    return {'server': server_name, 'server_id': match[0] if match else None, 'policy': routed.get('policy') or 'qless',
            'policy_label': f"QLess 운영 라우터 · {routed.get('policy') or '정책 미표시'}",
            'reason': 'QLess 운영 로드밸런서가 실제 GPU 서버 상태로 선택', 'candidates': [],
            'predicted_tokens': routed.get('predicted_output_tokens'), 'output_tokens': output,
            'queue_ms': round((routed.get('queue_seconds') or 0)*1000, 1), 'latency_ms': round(latency_ms, 1),
            'status': status, 'simulated': False, 'answer': ''.join(text) or detail or '', 'detail': detail}


# ---------- provisioning ----------

def _display(script, limit=700):
    """What the console shows for a script: heredoc bodies (gateway source, config with token) and the
    service helper function are hidden."""
    shown, skipping, in_helper = [], None, False
    for line in script.splitlines():
        if skipping:
            if line.strip() == skipping:
                shown.append('  … (내용 생략) …')
                shown.append(line)
                skipping = None
            continue
        if re.match(r'^qless_\w+\(\) \{', line):
            in_helper = True
            continue
        if in_helper:
            in_helper = line != '}'
            continue
        shown.append(line)
        match = re.search(r"<<'([A-Z_]+)'", line)
        if match:
            skipping = match.group(1)
    text = '\n'.join(l for l in shown if l.strip())
    return text[:limit] + ('…' if len(text) > limit else '')


def _demo_steps(cluster, server_rows):
    model = cluster['model']
    steps = []
    lb = next((s for s in server_rows if s['id'] == cluster['lb_server_id']), None)
    target = lambda s: f"{s['ssh_user']}@{s['host']}"
    for worker in [s for s in server_rows if s['role'] == 'worker']:
        base = {'server_id': worker['id'], 'server': worker['name']}
        install = [
            ('connect', 'SSH 연결 확인', f"ssh -p {worker['ssh_port']} {target(worker)} true"),
            ('gpu', 'GPU·드라이버 확인', 'nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv'),
            ('runtime', 'Python 가상환경과 vLLM 설치', 'python3 -m venv ~/qless/venv && ~/qless/venv/bin/pip install vllm'),
            ('model', f'모델 내려받기 · {model}', f'~/qless/venv/bin/python -c "snapshot_download({model!r})"'),
            ('service', 'vLLM 서비스 등록·기동',
             f'systemctl --user enable --now qless-vllm  # vllm serve {model} --port 8000 --max-num-seqs {server_limit(cluster, worker)}'),
            ('health', '모델 엔드포인트 응답 확인', f"curl -sf {worker.get('endpoint') or 'http://127.0.0.1:8000'}/v1/models"),
        ]
        for key, title, command in install:
            steps.append({**base, 'key': key, 'title': title, 'command': command, 'status': 'pending',
                          'detail': None, 'preinstalled': bool(worker['preinstalled']) and key in ('runtime', 'model', 'service')})
    if lb:
        base = {'server_id': lb['id'], 'server': lb['name']}
        for key, title, command in [
            ('connect', 'SSH 연결 확인', f"ssh -p {lb['ssh_port']} {target(lb)} true"),
            ('gateway', 'QLess 게이트웨이 설치', 'python3 -m venv ~/qless/gateway-venv && pip install fastapi uvicorn httpx'),
            ('config', f"분배 정책·서버 목록 반영 · {POLICIES.get(cluster['policy'], cluster['policy'])}",
             'cat > ~/qless/gateway.json  # 정책·GPU 서버 목록·접근 토큰'),
            ('start', '게이트웨이 기동·헬스체크', 'systemctl --user restart qless-gateway && curl -sf http://127.0.0.1:18823/status'),
        ]:
            steps.append({**base, 'key': key, 'title': title, 'command': command, 'status': 'pending', 'detail': None,
                          'preinstalled': bool(lb['preinstalled']) and key in ('gateway',)})
    return steps


def real_scripts(cluster, server_rows, token):
    """{(server_id, key): script} for a real install; never stored, rebuilt for each run."""
    from backend import console_install as install
    scripts = {}
    workers = [s for s in server_rows if s['role'] == 'worker']
    for worker in workers:
        for key, _title, script in install.worker_steps(cluster, worker):
            scripts[(worker['id'], key)] = script
    lb = next((s for s in server_rows if s['id'] == cluster['lb_server_id']), None)
    if lb:
        for key, _title, script in install.lb_steps(cluster, lb, workers, token):
            scripts[(lb['id'], key)] = script
    return scripts


def plan_steps(cluster, server_rows, real=False):
    if not real:
        steps = _demo_steps(cluster, server_rows)
    else:
        from backend import console_install as install
        steps = []
        workers = [s for s in server_rows if s['role'] == 'worker']
        for worker in workers:
            for key, title, script in install.worker_steps(cluster, worker):
                steps.append({'server_id': worker['id'], 'server': worker['name'], 'key': key, 'title': title,
                              'command': _display(script), 'status': 'pending', 'detail': None, 'real': True,
                              'preinstalled': bool(worker['preinstalled']) and key in ('runtime', 'model', 'service')})
        lb = next((s for s in server_rows if s['id'] == cluster['lb_server_id']), None)
        if lb:
            for key, title, script in install.lb_steps(cluster, lb, workers, 'TOKEN'):
                steps.append({'server_id': lb['id'], 'server': lb['name'], 'key': key, 'title': title,
                              'command': _display(script), 'status': 'pending', 'detail': None, 'real': True,
                              'preinstalled': bool(lb['preinstalled']) and key == 'gateway'})
    count, concurrency = (3, 1) if cluster['gateway_kind'] == 'qless' else (12, 4)
    steps.append({'server_id': None, 'server': '클러스터', 'key': 'loadtest', 'title': f'분배 테스트 (요청 {count}건)',
                  'command': f'qless loadtest --requests {count} --concurrency {concurrency}', 'status': 'pending',
                  'detail': None, 'preinstalled': False})
    return steps


async def check_endpoint(url, token=None):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        response = await client().get(url.rstrip('/') + '/v1/models', timeout=4, headers=headers)
        if response.status_code == 404:
            response = await client().get(url.rstrip('/') + '/health', timeout=4, headers=headers)
        response.raise_for_status()
        return True, f'HTTP {response.status_code}'
    except httpx.HTTPError as error:
        return False, f'응답 없음 ({type(error).__name__})'


def save_job(job_id, steps=None, status=None, result=None):
    with store.connect() as db:
        if steps is not None:
            db.execute('UPDATE jobs SET steps_json=? WHERE id=?', (json.dumps(steps, ensure_ascii=False), job_id))
        if status:
            db.execute("UPDATE jobs SET status=?, finished_at=CASE WHEN ? IN ('succeeded','failed','cancelled') THEN ? ELSE finished_at END "
                       'WHERE id=?', (status, status, store.now(), job_id))
        if result is not None:
            db.execute('UPDATE jobs SET result_json=? WHERE id=?', (json.dumps(result, ensure_ascii=False), job_id))


def job_log(job_id, server, stream, line):
    with store.connect() as db:
        db.execute('INSERT INTO job_logs (job_id,at,server,stream,line) VALUES (?,?,?,?,?)',
                   (job_id, store.now(), server, stream, line))


async def run_step(job_id, workspace_id, step, server, demonstrate, script=None, pem=None):
    """Return (status, detail). Real steps run over SSH and stream every output line to job_logs."""
    name = step['server']
    if step['preinstalled'] and not (demonstrate and not step.get('real')):
        job_log(job_id, name, 'info', f"[{step['title']}] 이미 설치되어 있어 건너뜀")
        return 'skipped', '이미 설치되어 있어 건너뜀'
    if step.get('real'):
        if script is None or pem is None:
            return 'failed', 'SSH 키나 실행 스크립트가 없습니다.'
        job_log(job_id, name, 'info', f"[{step['title']}] {server['ssh_user']}@{server['host']}:{server['ssh_port']} 에서 실행")
        last = []

        def on_line(stream, text):
            last.append(text)
            del last[:-3]
            job_log(job_id, name, stream, text)
        from backend import console_ssh
        code = await console_ssh.run_script(workspace_id, server, pem, script, on_line,
                                            timeout=7200 if step['key'] in ('runtime', 'model') else 900)
        if step['key'] == 'connect':
            found = await asyncio.to_thread(console_ssh.host_fingerprint, workspace_id, server['host'], server['ssh_port'])
            if found:
                job_log(job_id, name, 'info', f'호스트 키 지문 {found} (처음 접속 시 기록, 이후 바뀌면 접속을 거부합니다)')
                with store.connect() as db:
                    db.execute('UPDATE servers SET host_fingerprint=? WHERE id=?', (found, server['id']))
        detail = last[-1] if last else ''
        if code == 255 and not last:
            detail = 'SSH 접속 실패: 주소·포트·사용자와 authorized_keys 등록을 확인해 주세요.'
        job_log(job_id, name, 'info' if code == 0 else 'stderr', f"[{step['title']}] 종료 코드 {code}")
        return ('done' if code == 0 else 'failed'), detail[:300]
    job_log(job_id, name, 'stdout', f"$ {step['command']}")
    if step['key'] == 'health' and server and server.get('endpoint'):
        ok, detail = await check_endpoint(server['endpoint'])
        job_log(job_id, name, 'stdout' if ok else 'stderr', detail)
        return ('done' if ok else 'failed'), detail
    await asyncio.sleep(random.uniform(.5, 1.3) if demonstrate else .15)
    if step['preinstalled']:
        job_log(job_id, name, 'info', '시연: 이미 설치된 서버라 실제 명령은 실행하지 않음')
        return 'skipped', '시연: 이미 설치된 서버라 실제 명령은 실행하지 않음'
    job_log(job_id, name, 'info', '시연 실행기: 명령을 보여주기만 하고 서버에는 보내지 않음')
    return 'done', '시연 실행기: 명령을 보여주기만 하고 서버에는 보내지 않음'


def _keys_for(db, workspace_id, rows):
    from backend import console_secrets as secrets_store
    keys = {}
    for row in rows:
        if row['ssh_key_id']:
            found = db.execute('SELECT private_key_enc FROM ssh_keys WHERE id=? AND workspace_id=?',
                               (row['ssh_key_id'], workspace_id)).fetchone()
            if found:
                keys[row['id']] = secrets_store.decrypt(found[0])
    return keys


async def run_deploy(workspace_id, cluster_id, job_id, demonstrate, real=False):
    from backend import console_secrets as secrets_store
    with store.connect() as db:
        cluster = store.cluster(db, workspace_id, cluster_id)
        rows = store.servers(db, cluster_id)
        steps = store.job(db, workspace_id, job_id)['steps']
        db.execute("UPDATE clusters SET status='deploying' WHERE id=?", (cluster_id,))
        keys = _keys_for(db, workspace_id, rows) if real else {}
    token = None
    scripts = {}
    if real:
        token = secrets.token_urlsafe(32)
        scripts = real_scripts(cluster, rows, token)
    by_id = {row['id']: row for row in rows}
    failed = cancelled = False
    save_job(job_id, status='running')
    job_log(job_id, '클러스터', 'info', f"{'실제 설치' if real else '시연'} 작업 시작 · {cluster['name']} · 단계 {len(steps)}개")
    try:
        for step in steps:
            if failed:
                step['status'] = 'cancelled'
                continue
            step['status'] = 'running'
            save_job(job_id, steps)
            started = time.monotonic()
            if step['key'] == 'loadtest':
                with store.connect() as db:
                    if real:
                        lb = by_id.get(cluster['lb_server_id'])
                        url = (lb.get('endpoint') if lb else None) or f"http://{lb['host']}:18823"
                        db.execute("UPDATE clusters SET status='active', gateway_kind='remote', gateway_url=?, gateway_token_enc=? WHERE id=?",
                                   (url, secrets_store.encrypt(token), cluster_id))
                    else:
                        db.execute("UPDATE clusters SET status='active' WHERE id=?", (cluster_id,))
                count, concurrency = (3, 1) if cluster['gateway_kind'] == 'qless' else (12, 4)
                job_log(job_id, '클러스터', 'stdout', f'$ {step["command"]}')
                result = await run_loadtest(workspace_id, cluster_id, count, concurrency, [cluster['policy']], source='deploy')
                policy_result = result['policies'][0]
                step['status'] = 'done' if policy_result['completed'] else 'failed'
                step['detail'] = ', '.join(f"{row['server']} {row['count']}건" for row in policy_result['servers']) or \
                    (policy_result['timeline'][0].get('reason') if policy_result['timeline'] else '응답 없음')
                job_log(job_id, '클러스터', 'info', f"분배 결과: {step['detail']}")
                save_job(job_id, result={'loadtest': result})
            else:
                server = by_id.get(step['server_id'])
                step['status'], step['detail'] = await run_step(
                    job_id, workspace_id, step, server, demonstrate,
                    scripts.get((step['server_id'], step['key'])), keys.get(step['server_id']))
            step['seconds'] = round(time.monotonic() - started, 2)
            if step['status'] == 'failed':
                failed = True
            elif step['key'] in ('health', 'start') and step['server_id']:
                with store.connect() as db:
                    server = by_id[step['server_id']]
                    endpoint = server.get('endpoint')
                    if real and server['role'] == 'worker' and not endpoint:
                        from backend import console_install as install
                        endpoint = install.worker_url(server)
                    db.execute("UPDATE servers SET install_state='ready', health='healthy', endpoint=?, last_checked=? WHERE id=?",
                               (endpoint, store.now(), step['server_id']))
                    by_id[step['server_id']] = {**server, 'endpoint': endpoint}
            save_job(job_id, steps)
    except asyncio.CancelledError:
        cancelled = True
        for step in steps:
            if step['status'] in ('pending', 'running'):
                step['status'] = 'cancelled'
        job_log(job_id, '클러스터', 'stderr', '사용자가 작업을 취소했습니다.')
    with store.connect() as db:
        if failed or cancelled:
            failing = next((s for s in steps if s['status'] == 'failed'), None)
            db.execute("UPDATE clusters SET status=CASE WHEN status='deploying' THEN 'degraded' ELSE status END WHERE id=?", (cluster_id,))
            if failing and failing['server_id']:
                db.execute("UPDATE servers SET install_state='failed' WHERE id=?", (failing['server_id'],))
        rules = store.workspace_json(db, workspace_id, 'alert_rules_json', store.DEFAULT_ALERT_RULES)
        if rules['jobs']:
            if cancelled:
                store.add_alert(db, workspace_id, 'job', 'warning', '배포 취소', f"{cluster['name']} 설치 작업을 취소했습니다.", cluster_id)
            elif failed:
                store.add_alert(db, workspace_id, 'job', 'critical', '배포 실패',
                                f"{failing['server']} · {failing['title']} 단계에서 실패했습니다: {failing['detail']}", cluster_id)
            else:
                store.add_alert(db, workspace_id, 'job', 'info', '배포 완료',
                                f"{cluster['name']}의 {'실제 설치' if real else '설치'}와 분배 테스트를 마쳤습니다.", cluster_id)
    job_log(job_id, '클러스터', 'info', '작업 취소됨' if cancelled else '작업 실패' if failed else '작업 완료')
    save_job(job_id, steps, 'cancelled' if cancelled else 'failed' if failed else 'succeeded')


# ---------- distribution test ----------

def percentile(values, q):
    values = sorted(values)
    return round(values[max(0, math.ceil(len(values)*q)-1)], 1) if values else None


async def run_loadtest(workspace_id, cluster_id, count, concurrency, policies, source='loadtest'):
    results = []
    prompts = [SAMPLE_PROMPTS[i % len(SAMPLE_PROMPTS)] for i in range(count)]
    for policy in policies:
        gate = asyncio.Semaphore(concurrency)
        started = time.monotonic()

        async def one(index, prompt):
            async with gate:
                try:
                    outcome = await dispatch(workspace_id, cluster_id, prompt, policy, source,
                                             max_tokens=96)
                except RuntimeError as error:
                    outcome = {'status': 'failed', 'server': None, 'answer': str(error), 'latency_ms': 0, 'queue_ms': 0}
                return {'index': index, 'at': round(time.monotonic() - started, 2), **{k: outcome.get(k) for k in (
                    'server', 'status', 'latency_ms', 'queue_ms', 'predicted_tokens', 'simulated', 'reason')}}

        rows = await asyncio.gather(*(one(i, p) for i, p in enumerate(prompts)))
        done = [row for row in rows if row['status'] == 'completed']
        servers = {}
        for row in done:
            servers.setdefault(row['server'], []).append(row['latency_ms'])
        results.append({'policy': policy, 'policy_label': POLICIES.get(policy, policy), 'requests': len(rows),
                        'completed': len(done), 'failed': len(rows) - len(done),
                        'p50_ms': percentile([r['latency_ms'] for r in done], .5),
                        'p95_ms': percentile([r['latency_ms'] for r in done], .95),
                        'queue_p95_ms': percentile([r['queue_ms'] for r in done], .95),
                        'servers': [{'server': name, 'count': len(values), 'p95_ms': percentile(values, .95)}
                                    for name, values in sorted(servers.items())],
                        'timeline': rows, 'wall_seconds': round(time.monotonic() - started, 2),
                        'simulated': any(r.get('simulated') for r in done)})
    await evaluate_latency(workspace_id, cluster_id)
    return {'policies': results, 'requests': count, 'concurrency': concurrency}


async def run_loadtest_job(workspace_id, cluster_id, job_id, count, concurrency, policies):
    save_job(job_id, status='running')
    try:
        result = await run_loadtest(workspace_id, cluster_id, count, concurrency, policies)
    except Exception as error:  # surfaced on the job card
        save_job(job_id, status='failed', result={'error': str(error)})
        return
    save_job(job_id, status='succeeded', result=result)
    with store.connect() as db:
        rules = store.workspace_json(db, workspace_id, 'alert_rules_json', store.DEFAULT_ALERT_RULES)
        if rules['jobs']:
            best = min(result['policies'], key=lambda r: r['p95_ms'] or float('inf'))
            store.add_alert(db, workspace_id, 'job', 'info', '분배 테스트 완료',
                            f"{count}건 · 가장 낮은 P95: {best['policy_label']} {best['p95_ms'] or 0:,.0f}ms", cluster_id)


# ---------- health monitoring ----------

async def evaluate_latency(workspace_id, cluster_id):
    with store.connect() as db:
        rules = store.workspace_json(db, workspace_id, 'alert_rules_json', store.DEFAULT_ALERT_RULES)
        recent = db.execute('SELECT latency_ms, status FROM requests WHERE cluster_id=? ORDER BY id DESC LIMIT 50',
                            (cluster_id,)).fetchall()
        if len(recent) < 10:
            return
        done = [r['latency_ms'] for r in recent if r['status'] == 'completed']
        p95 = percentile(done, .95) or 0
        failed = 100 * sum(r['status'] != 'completed' for r in recent) / len(recent)
        def open_alert(kind):
            return db.execute("SELECT id FROM alerts WHERE cluster_id=? AND kind=? AND status!='resolved'",
                              (cluster_id, kind)).fetchone()
        for kind, enabled, bad, title, message in (
                ('latency', rules['latency'], p95 > rules['latency_p95_ms'], '응답 지연 증가',
                 f"최근 {len(recent)}건의 P95가 {p95:,.0f}ms로 기준 {rules['latency_p95_ms']:,}ms를 넘었습니다."),
                ('error_rate', rules['error_rate'], failed >= rules['error_rate_pct'], '오류율 상승',
                 f"최근 {len(recent)}건 중 {failed:.0f}%가 실패했습니다.")):
            existing = open_alert(kind)
            if enabled and bad and not existing:
                store.add_alert(db, workspace_id, kind, 'warning', title, message, cluster_id)
            elif existing and not bad:
                db.execute("UPDATE alerts SET status='resolved', resolved_at=? WHERE id=?", (store.now(), existing[0]))


async def probe(server_row, cluster):
    if server_row['fault']:
        return 'down', '장애 주입(테스트) 상태'
    if cluster['gateway_kind'] in ('qless', 'remote'):
        return None, None  # filled from the router or gateway status in bulk
    if server_row['endpoint']:
        ok, detail = await check_endpoint(server_row['endpoint'])
        return ('healthy' if ok else 'down'), detail
    return 'healthy', '시뮬레이션 서버'


def _pct(used, total):
    return round(100 * used / total, 1) if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total else None


async def qless_status(cluster):
    """{server name: {available, gpu_util, gpu_mem_pct, waiting, running}} from the operating QLess router."""
    try:
        response = await client().post(cluster['gateway_url'].rstrip('/') + '/api/control',
                                       json={'action': 'real_status'}, timeout=6)
        response.raise_for_status()
        servers = response.json().get('servers') or {}
    except (httpx.HTTPError, ValueError) as error:
        return None, f'QLess 상태 API 응답 없음 ({type(error).__name__})'
    return {name: {'available': bool(info.get('available')), 'gpu_util': info.get('gpu_utilization_pct'),
                   'gpu_mem_pct': _pct(info.get('gpu_memory_used_mib'), info.get('gpu_memory_total_mib')),
                   'waiting': info.get('waiting_requests'), 'running': info.get('running_requests')}
            for name, info in servers.items() if isinstance(info, dict)}, None


async def gateway_status(cluster):
    """Same shape, from the QLess gateway installed on the cluster's LB server."""
    try:
        response = await client().get(cluster['gateway_url'].rstrip('/') + '/status', timeout=6,
                                      headers={'Authorization': f'Bearer {gateway_token(cluster)}'})
        response.raise_for_status()
        workers = response.json().get('workers') or []
    except (httpx.HTTPError, ValueError, RuntimeError) as error:
        return None, f'게이트웨이 상태 응답 없음 ({type(error).__name__})'
    return {w['name']: {'available': bool(w.get('healthy')), 'gpu_util': None, 'gpu_mem_pct': None,
                        'waiting': None, 'running': w.get('inflight')} for w in workers}, None


async def health_pass():
    with store.connect() as db:
        clusters = [store.row(c) for c in db.execute("SELECT * FROM clusters WHERE status IN ('active','degraded')")]
    for cluster in clusters:
        with store.connect() as db:
            rows = [s for s in store.servers(db, cluster['id']) if s['install_state'] == 'ready']
            rules = store.workspace_json(db, cluster['workspace_id'], 'alert_rules_json', store.DEFAULT_ALERT_RULES)
        kind = cluster['gateway_kind']
        remote, remote_error = ((await qless_status(cluster)) if kind == 'qless' else
                                (await gateway_status(cluster)) if kind == 'remote' else (None, None))
        for row in rows:
            health, detail = await probe(row, cluster)
            if kind in ('qless', 'remote') and health is None:
                if row['role'] == 'lb':
                    health, detail = (('down', remote_error) if remote is None else
                                      ('healthy', 'QLess 상태 API 정상' if kind == 'qless' else '게이트웨이 정상'))
                else:
                    info = (remote or {}).get(row['name'])
                    health = 'healthy' if info and info.get('available') else 'down' if remote is not None else 'unknown'
                    detail = ('정상 응답' if health == 'healthy' else
                              ('라우터가 사용 불가로 표시' if kind == 'qless' else '게이트웨이가 응답 없음으로 표시')
                              if remote is not None else remote_error)
                    if info:
                        with store.connect() as db:
                            db.execute('UPDATE servers SET gpu_util=?, gpu_mem_pct=?, waiting=?, running=?, metrics_at=? WHERE id=?',
                                       (info['gpu_util'], info['gpu_mem_pct'], info['waiting'], info['running'],
                                        store.now(), row['id']))
            if health == 'down' and row['health'] != 'down':
                failures[row['id']] = failures.get(row['id'], 0) + 1
                if failures[row['id']] < rules['down_after_checks']:
                    # One failed check is often a blip; wait for the next one before alerting.
                    with store.connect() as db:
                        db.execute('UPDATE servers SET health_detail=?, last_checked=? WHERE id=?',
                                   (f"확인 실패 {failures[row['id']]}회 · {detail}", store.now(), row['id']))
                    continue
            elif health != 'unknown':
                failures.pop(row['id'], None)
            with store.connect() as db:
                if health == 'unknown':
                    # The check itself failed (status API unreachable): keep the last known state.
                    db.execute('UPDATE servers SET health_detail=?, last_checked=? WHERE id=?',
                               (f'상태 확인 불가 · {detail}', store.now(), row['id']))
                    continue
                db.execute('UPDATE servers SET health=?, health_detail=?, last_checked=? WHERE id=?',
                           (health, detail, store.now(), row['id']))
                if health == row['health']:
                    continue
                if health == 'down':
                    lb = row['role'] == 'lb'
                    already = db.execute("SELECT 1 FROM alerts WHERE server_id=? AND kind='server_down' AND status!='resolved'",
                                         (row['id'],)).fetchone()
                    if rules['server_down'] and not already:
                        store.add_alert(db, cluster['workspace_id'], 'server_down', 'critical',
                                        f"{'로드밸런서' if lb else '서버'} {row['name']} 응답 없음",
                                        (f"{cluster['name']}의 로드밸런서가 응답하지 않아 모든 요청이 중단될 수 있습니다. "
                                         if lb else f"{cluster['name']}의 {row['name']}이(가) 상태 확인에 실패해 분배 대상에서 빠졌습니다. ")
                                        + f'원인 단서: {detail}', cluster['id'], row['id'])
                elif row['health'] == 'down':
                    db.execute("UPDATE alerts SET status='resolved', resolved_at=? WHERE server_id=? AND kind='server_down' "
                               "AND status!='resolved'", (store.now(), row['id']))
                    if rules['server_recovered']:
                        store.add_alert(db, cluster['workspace_id'], 'server_recovered', 'info',
                                        f"{row['name']} 복구", f"{row['name']}이(가) 다시 정상 응답해 분배 대상에 포함됐습니다.",
                                        cluster['id'], row['id'])
        with store.connect() as db:
            states_now = [r['health'] for r in store.servers(db, cluster['id']) if r['install_state'] == 'ready']
            status = 'degraded' if 'down' in states_now else 'active'
            db.execute('UPDATE clusters SET status=? WHERE id=?', (status, cluster['id']))


monitor_task = None
failures = {}


async def monitor_loop():
    while True:
        started = time.monotonic()
        try:
            await health_pass()
        except Exception as error:  # keep the loop alive; the next pass retries
            print(f'console health pass failed: {error!r}')
        with store.connect() as db:
            interval = min((store.workspace_json(db, w[0], 'alert_rules_json', store.DEFAULT_ALERT_RULES)['health_interval_seconds']
                            for w in db.execute('SELECT id FROM workspaces')), default=10)
        await asyncio.sleep(max(3, interval - (time.monotonic() - started)))


notify_task = None


async def notify_loop():
    from backend import console_notify
    while True:
        try:
            await console_notify.drain(client())
        except Exception as error:  # keep delivering later alerts
            print(f'console notify failed: {error!r}')
        await asyncio.sleep(2)


def ensure_monitor():
    global monitor_task, notify_task
    loop = asyncio.get_running_loop()
    if monitor_task is None or monitor_task.done():
        monitor_task = loop.create_task(monitor_loop())
    if notify_task is None or notify_task.done():
        notify_task = loop.create_task(notify_loop())


async def shutdown(extra_tasks=()):
    """Stop the health loop and running jobs so the server can exit or reload promptly."""
    global monitor_task, notify_task, http_client
    pending = [task for task in [monitor_task, notify_task, *extra_tasks] if task and not task.done()]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    monitor_task = notify_task = None
    if http_client is not None:
        await http_client.aclose()
        http_client = None


def recover_interrupted_jobs():
    """Jobs cut off by a restart are marked failed instead of spinning forever."""
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='failed', finished_at=?, result_json=COALESCE(result_json, ?) "
                   "WHERE status IN ('queued','running')",
                   (store.now(), json.dumps({'error': '서버 재시작으로 작업이 중단되었습니다. 다시 실행해 주세요.'}, ensure_ascii=False)))
        db.execute("UPDATE clusters SET status='degraded' WHERE status='deploying'")
