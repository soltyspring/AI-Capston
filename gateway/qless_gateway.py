"""QLess gateway: an OpenAI-compatible load balancer installed on the cluster's LB server.

Run:  QLESS_GATEWAY_CONFIG=~/qless/gateway.json uvicorn qless_gateway:app --host 0.0.0.0 --port 18823
Config (written by the console):
  {"token": "...", "policy": "qless_predicted", "max_per_server": 4,
   "workers": [{"name": "gpu-1", "url": "http://10.0.1.11:8000", "weight": 1, "tps": 62}]}
Every request needs `Authorization: Bearer <token>`. Responses carry X-QLess-Server and X-QLess-Reason.
"""
import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

CONFIG = Path(os.path.expanduser(os.environ.get('QLESS_GATEWAY_CONFIG', '~/qless/gateway.json')))
config = json.loads(CONFIG.read_text(encoding='utf-8'))
workers = {w['name']: {**w, 'inflight': 0, 'healthy': None, 'ewma_ms': None, 'checked_at': None} for w in config['workers']}
slot = asyncio.Condition()
cursor = {'rr': 0, 'weights': {}}
client = None


def predict_tokens(prompt):
    text = prompt.strip()
    guess = (45 if re.search(r'한\s*문장|짧게|한\s*줄|간단히|briefly|one sentence', text, re.I) else
             520 if re.search(r'자세히|단계별|상세|비교|in detail|step by step', text, re.I) else
             320 if re.search(r'코드|스크립트|code|script', text, re.I) else 160)
    return int(min(1024, guess + len(text) * .4))


def choose(predicted):
    limit = config.get('max_per_server', 4)
    ready = [w for w in workers.values() if w['healthy'] is not False and w['inflight'] < w.get('limit', limit)]
    if not ready:
        return None, 'all workers busy'
    policy = config.get('policy', 'qless_predicted')
    if policy == 'round_robin':
        ordered = sorted(ready, key=lambda w: w['name'])
        pick = ordered[cursor['rr'] % len(ordered)]
        cursor['rr'] += 1
        return pick, 'round robin'
    if policy == 'least_connections':
        pick = min(ready, key=lambda w: (w['inflight'] / max(.1, w.get('weight', 1)), w['name']))
        return pick, f"least connections ({pick['inflight']})"
    if policy == 'weighted':
        weights = cursor['weights']
        for w in ready:
            weights[w['name']] = weights.get(w['name'], 0) + w.get('weight', 1)
        pick = max(ready, key=lambda w: (weights[w['name']], w['name']))
        weights[pick['name']] -= sum(w.get('weight', 1) for w in ready)
        return pick, 'weighted'

    def expected(w):
        return predicted / max(1, w.get('tps', 30)) * (1 + .12 * w['inflight'])
    pick = min(ready, key=lambda w: (expected(w), w['inflight'], w['name']))
    return pick, f'expected {expected(pick):.1f}s'


async def health_loop():
    while True:
        for w in workers.values():
            try:
                response = await client.get(w['url'].rstrip('/') + '/v1/models', timeout=4)
                w['healthy'] = response.status_code == 200
            except httpx.HTTPError:
                w['healthy'] = False
            w['checked_at'] = time.time()
        await asyncio.sleep(config.get('health_interval', 5))


@asynccontextmanager
async def lifespan(_app):
    global client
    client = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5), trust_env=False)
    task = asyncio.create_task(health_loop())
    try:
        yield
    finally:
        task.cancel()
        await client.aclose()


app = FastAPI(title='QLess gateway', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def authorize(request):
    expected = config.get('token')
    supplied = request.headers.get('authorization', '')
    if not expected or supplied != f'Bearer {expected}':
        raise HTTPException(401, 'invalid gateway token')


@app.get('/status')
async def status(request: Request):
    authorize(request)
    return {'policy': config.get('policy'), 'max_per_server': config.get('max_per_server'),
            'workers': [{k: w[k] for k in ('name', 'healthy', 'inflight', 'ewma_ms', 'checked_at')} for w in workers.values()]}


@app.get('/v1/models')
async def models(request: Request):
    authorize(request)
    for w in workers.values():
        if w['healthy']:
            response = await client.get(w['url'].rstrip('/') + '/v1/models', timeout=5)
            return JSONResponse(response.json(), status_code=response.status_code)
    raise HTTPException(503, 'no healthy worker')


@app.post('/v1/chat/completions')
async def chat(request: Request):
    authorize(request)
    body = await request.json()
    prompt = ' '.join(str(m.get('content', '')) for m in body.get('messages', []) if isinstance(m, dict))
    predicted = predict_tokens(prompt)
    started = time.monotonic()
    async with slot:
        while True:
            pick, reason = choose(predicted)
            if pick:
                break
            if not any(w['healthy'] is not False for w in workers.values()):
                raise HTTPException(503, 'no healthy worker')
            await asyncio.wait_for(slot.wait(), timeout=120)
        pick['inflight'] += 1
    headers = {'X-QLess-Server': pick['name'], 'X-QLess-Reason': reason,
               'X-QLess-Queue-Ms': f'{(time.monotonic() - started) * 1000:.1f}'}

    async def release(elapsed_ms, ok):
        async with slot:
            pick['inflight'] -= 1
            slot.notify_all()
        if ok:
            pick['ewma_ms'] = elapsed_ms if pick['ewma_ms'] is None else pick['ewma_ms'] * .7 + elapsed_ms * .3

    url = pick['url'].rstrip('/') + '/v1/chat/completions'
    run_started = time.monotonic()
    if body.get('stream'):
        upstream = await client.send(client.build_request('POST', url, json=body), stream=True)

        async def relay():
            ok = upstream.status_code < 400
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                await release((time.monotonic() - run_started) * 1000, ok)
        return StreamingResponse(relay(), status_code=upstream.status_code, headers=headers,
                                 media_type=upstream.headers.get('content-type', 'text/event-stream'))
    try:
        upstream = await client.post(url, json=body)
    except httpx.HTTPError as error:
        await release(0, False)
        pick['healthy'] = False
        raise HTTPException(502, f'worker {pick["name"]} failed: {type(error).__name__}') from None
    await release((time.monotonic() - run_started) * 1000, upstream.status_code < 400)
    return Response(upstream.content, status_code=upstream.status_code, headers=headers,
                    media_type=upstream.headers.get('content-type', 'application/json'))
