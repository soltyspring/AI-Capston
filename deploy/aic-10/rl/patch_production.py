"""Let production requests use the friend's attention RL when config.vllm.json says so.

    python patch_production.py <router dir>

After this patch, `"policy": "rl_attn"` routes real user requests with the RL and
`"queue_strategy": "rl_smart"` adds its smart queue (KV guard + aging). LinUCB keeps learning from
every production request, so `"policy": "linucb"` switches back instantly. Requests with a
policy_override (scheduled benchmarks) and training probes keep their own policies.
"""
import sys
from pathlib import Path

root = Path(sys.argv[1])


def edit(name, pairs):
    path = root / name
    s = path.read_text(encoding='utf-8')
    for a, b in pairs:
        assert s.count(a) == 1, (name, a[:70])
        s = s.replace(a, b)
    path.write_text(s, encoding='utf-8', newline='\n')


edit('monitor.py', [
    ("""    if config.get('policy', 'linucb') not in ('linucb', 'round_robin', 'shortest_predicted'):
        raise ValueError('policy must be linucb, round_robin or shortest_predicted')
""", """    if config.get('policy', 'linucb') not in ('linucb', 'round_robin', 'shortest_predicted', 'rl_attn'):
        raise ValueError('policy must be linucb, round_robin, shortest_predicted or rl_attn')
    if config.get('queue_strategy', 'fifo') not in ('fifo', 'rl_smart'):
        raise ValueError('queue_strategy must be fifo or rl_smart')
    threshold = config.get('kv_admission_threshold', 0.88)
    if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) or not .3 <= threshold <= 1.5:
        raise ValueError('kv_admission_threshold must be between 0.3 and 1.5')
"""),
])

edit('dispatcher.py', [
    ("""                        rl_context = None
""", """                        rl_context = None
                        if policy == 'rl_attn' and rl is None:
                            # Requests that do not carry the RL (benchmarks, probes) fall back to LinUCB.
                            policy = 'linucb'
"""),
])

edit('vllm_balancer.py', [
    ("""def rl_forget(state, work_id, sid):""", """def production_rl(state):
    # Real user requests use the RL only when config.vllm.json selects it.
    return state.rl if state.config.get('policy') == 'rl_attn' else None


def production_smart(state):
    return state.config.get('queue_strategy') == 'rl_smart'


def rl_forget(state, work_id, sid):"""),
    ("""                'policy': state.config.get('policy', 'linucb'),
                'training_enabled'""", """                'policy': state.config.get('policy', 'linucb'),
                'queue_strategy': state.config.get('queue_strategy', 'fifo'),
                'training_enabled'"""),
    # Non-streaming /chat
    ("""    count, category, classification, predicted, max_output = await prepare(request)
    server, x, queue_seconds, work_id, candidates = await state.dispatcher.reserve(count, predicted, include_details=True)
""", """    count, category, classification, predicted, max_output = await prepare(request)
    rl = production_rl(state)
    raw_predicted = predicted
    if rl is not None:
        predicted = max(1, round(float(rl.calibrate_prediction(raw_predicted, category=category))))
    server, x, queue_seconds, work_id, candidates = await state.dispatcher.reserve(
        count, predicted, include_details=True, rl=rl, smart=rl is not None and production_smart(state))
"""),
    ("""            state.active_work[sid].pop(work_id, None)
            try:
                state.bandit.update(sid, x, time.monotonic() - started + queue_seconds, success,
                                    count, category, predicted, actual, prompt_count=prompt,
                                    queue_seconds=queue_seconds, learn=state.config.get('training_enabled', True))""",
     """            state.active_work[sid].pop(work_id, None)
            try:
                context = state.rl_contexts.pop(work_id, None)
                if context is not None:
                    state.rl.observe_complete(sid, context, time.monotonic() - started, success,
                        actual_input_tokens=prompt, actual_output_tokens=actual,
                        predicted_output_tokens=raw_predicted if success else None, category=category,
                        learn=state.config.get('training_enabled', True))
                state.bandit.update(sid, x, time.monotonic() - started + queue_seconds, success,
                                    count, category, predicted, actual, prompt_count=prompt,
                                    queue_seconds=queue_seconds, learn=state.config.get('training_enabled', True))"""),
    # Streaming /chat/stream
    ("""    raw_predicted = predicted
    route_model = None
""", """    raw_predicted = predicted
    route_model = None
    production = not request.training_probe and request.policy_override is None
    use_rl = model in RL_MODELS or (production and production_rl(state) is not None)
    smart = model == 'rl_smart' or (production and use_rl and production_smart(state))
    if policy_label == 'rl_attn' and not use_rl:
        policy_label = 'linucb'   # the dispatcher falls back to LinUCB for these requests
"""),
    ("""        predicted = max(1, round(float(state.rl.calibrate_prediction(raw_predicted, category=category))))
""", """        predicted = max(1, round(float(state.rl.calibrate_prediction(raw_predicted, category=category))))
    elif use_rl:
        predicted = max(1, round(float(state.rl.calibrate_prediction(raw_predicted, category=category))))
"""),
    ("""rl=state.rl if model in RL_MODELS else None, smart=model == 'rl_smart'))""",
     """rl=state.rl if use_rl else None, smart=smart))"""),
    ("""                    if model in RL_MODELS:
                        if cancelled:""", """                    if use_rl:
                        if cancelled:"""),
])
print('patched production RL switch in', root)
