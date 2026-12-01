"""Expose the friend's RL as experiment-only probe models rl_eval (FIFO) and rl_smart (smart queue)."""
import sys

p = sys.argv[1]
s = open(p, encoding='utf-8').read()


def rep(a, b):
    global s
    assert s.count(a) == 1, a[:70]
    s = s.replace(a, b)


rep("from vllm_monitor import collect_all\n",
    "from vllm_monitor import ThroughputTracker, collect_all\nfrom vllm_rl import FactoredAttentionRL\n")

rep("pattern='^(production_eval|shadow_train|shadow_eval|work_eval|shortest_eval|v4_eval|v4_sched)$'",
    "pattern='^(production_eval|shadow_train|shadow_eval|work_eval|shortest_eval|v4_eval|v4_sched|rl_eval|rl_smart)$'")

rep("""    state.activity = GpuActivity('/home/ubuntu/.local/share/qless-training/gpu-activity.sqlite3')
""", """    state.activity = GpuActivity('/home/ubuntu/.local/share/qless-training/gpu-activity.sqlite3')
    # Experiment-only RL (rl_eval / rl_smart). Its weights live in their own DB, apart from production LinUCB.
    state.rl = FactoredAttentionRL(RL_DB, kv_capacity_tokens=state.config.get('kv_capacity_tokens', 11000.0),
                                   max_num_seqs=state.config.get('max_num_seqs', 4))
    state.rl_contexts = {}
    state.throughput_tracker = ThroughputTracker()
""")

rep("""            rows = await collect_all(state.monitor_client, state.config)
""", """            rows = await collect_all(state.monitor_client, state.config, state.throughput_tracker)
""")

rep("""        state.activity.db.close()
""", """        state.activity.db.close()
        state.rl.close()
""")

rep("""V4_ROOT = '/home/ubuntu/.local/share/qless-training/models-v4'
""", """V4_ROOT = '/home/ubuntu/.local/share/qless-training/models-v4'
RL_DB = '/home/ubuntu/.local/share/qless-training/rl-attn.sqlite3'
RL_MODELS = ('rl_eval', 'rl_smart')


def rl_forget(state, work_id, sid):
    # Drop a reservation's RL transition without learning from it (cancelled or abandoned request).
    context = state.rl_contexts.pop(work_id, None)
    if context is not None:
        state.rl.active_trs.get(sid, {}).pop(id(context['tr']), None)
""")

rep("""                'v4_policies': True,
""", """                'v4_policies': True,
                'rl_policies': {'models': list(RL_MODELS), **state.rl.stats(training_enabled=True)},
""")

rep("""        'v4_eval': 'v4_route', 'v4_sched': 'v4_sched',
    }.get(model, probe_policy or state.config.get('policy', 'linucb'))""",
    """        'v4_eval': 'v4_route', 'v4_sched': 'v4_sched',
        'rl_eval': 'rl_attn', 'rl_smart': 'rl_smart',
    }.get(model, probe_policy or state.config.get('policy', 'linucb'))""")

rep("""        predicted = max(1, round(float(guess[0])))
""", """        predicted = max(1, round(float(guess[0])))
    if model in RL_MODELS:
        if not request.training_probe or not request.benchmark:
            raise HTTPException(422, 'RL policies are experiment-only')
        # The RL corrects the predictor's bias per category from its own completed requests.
        predicted = max(1, round(float(state.rl.calibrate_prediction(raw_predicted, category=category))))
""")

rep("""route_model=route_model, schedule=model == 'v4_sched'))""",
    """route_model=route_model, schedule=model == 'v4_sched', rl=state.rl if model in RL_MODELS else None, smart=model == 'rl_smart'))""")

rep("""                    async with state.dispatcher.condition:
                        state.active[abandoned_server['id']] -= 1
                        state.active_work[abandoned_server['id']].pop(abandoned_work, None)
""", """                    async with state.dispatcher.condition:
                        state.active[abandoned_server['id']] -= 1
                        state.active_work[abandoned_server['id']].pop(abandoned_work, None)
                        rl_forget(state, abandoned_work, abandoned_server['id'])
""")

rep("""                try:
                    if not cancelled and request.training_probe and request.probe_model == 'shadow_train':""",
    """                try:
                    if model in RL_MODELS:
                        if cancelled:
                            rl_forget(state, work_id, sid)
                        else:
                            context = state.rl_contexts.pop(work_id, None)
                            if context is not None:
                                state.rl.observe_complete(sid, context, time.monotonic() - started, success,
                                    actual_input_tokens=prompt, actual_output_tokens=actual,
                                    predicted_output_tokens=raw_predicted if finish_reason == 'stop' else None,
                                    category=category, learn=True)
                    if not cancelled and request.training_probe and request.probe_model == 'shadow_train':""")

open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('patched', p)
