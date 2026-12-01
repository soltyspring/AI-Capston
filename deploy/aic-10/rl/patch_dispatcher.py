"""Port the friend's RL routing (rl_attn) and smart queue (rl_smart) into the live dispatcher as experiment-only paths."""
import sys

p = sys.argv[1]
s = open(p, encoding='utf-8').read()


def rep(a, b):
    global s
    assert s.count(a) == 1, a[:70]
    s = s.replace(a, b)


rep('from workload import estimate_seconds, snapshot as work_snapshot\n',
    'from workload import estimate_seconds, estimate_server_workload, snapshot as work_snapshot\n')

rep("""        self.priority = {}
""", """        self.priority = {}
        # Experiment-only RL smart queue (friend's rl_smart): per-request info and a short pick cache.
        self.smart = {}
        self.smart_cache = None
""")

rep("""    async def reserve(self, input_tokens, predicted, include_details=False, on_waiting=None, policy_override=None, benchmark=False, training_probe=False, shadow=False, work_aware=False, frozen_bandit=None, route_model=None, schedule=False):""",
    '''    def rl_healthy(self):
        state = self.state
        rows = []
        for server in state.config['servers']:
            snap = state.status.get(server['id'], {})
            if snap.get('healthy') and time.time() - snap['checked_at'] <= state.config['max_metric_age_seconds']:
                rows.append((server, snap))
        return rows

    def rl_perf(self, sid, snap):
        return {**self.state.bandit.recent_performance(sid), **snap.get('vllm_performance', {})}

    def rl_items(self, rl, healthy, allowed):
        state = self.state
        return [{'server_id': server['id'], 'server': server, 'snapshot': snap,
                 'active_works': list(state.active_work[server['id']].values()),
                 'performance': self.rl_perf(server['id'], snap), 'max_inflight': rl.max_num_seqs,
                 'eligible': server['id'] in allowed} for server, snap in healthy]

    def rl_kv_safe(self, rl, healthy, base, input_tokens, predicted, now):
        """Servers whose estimated KV usage stays under the admission threshold after adding this request."""
        state = self.state
        threshold = float(state.config.get('kv_admission_threshold', 0.88))
        safe = set()
        for server, snap in healthy:
            sid = server['id']
            if sid not in base:
                continue
            works = list(state.active_work[sid].values())
            if not works:
                safe.add(sid)
                continue
            engine = snap.get('vllm') or {}
            work = estimate_server_workload(
                input_tokens, predicted, self.rl_perf(sid, snap), works, now=now, speed_ratio=rl.speed_ratio(sid),
                kv_polled=float(engine.get('kv_cache_usage_perc') or 0.0),
                engine_waiting=float(engine.get('num_requests_waiting') or 0.0),
                kv_capacity_tokens=rl.kv_capacity_tokens, max_num_seqs=rl.max_num_seqs)
            if work['est_kv_after'] <= threshold:
                safe.add(sid)
        return safe

    def rl_smart_pick(self, queue, rl):
        """Friend's rl_smart queue: pick the waiting request with the best aging + completion + RL score.
        Returns (marker, allowed server ids), or (None, None) when nothing can be sent now."""
        state = self.state
        now = time.monotonic()
        healthy = self.rl_healthy()
        base = {server['id'] for server, _ in healthy if state.active[server['id']] < rl.max_num_seqs}
        if not base:
            return None, None
        window = list(queue)[:int(state.config.get('smart_queue_window', 12))]
        key = (tuple((s['id'], state.active[s['id']], snap.get('checked_at', 0)) for s, snap in healthy),
               tuple(sorted(base)), tuple(id(m) for m in window))
        if self.smart_cache and self.smart_cache[0] == key and now - self.smart_cache[1] < .15:
            return self.smart_cache[2]
        guard = bool(state.config.get('kv_admission_guard', True))
        best, best_util = (None, None), -1e18
        if len(window) == 1:
            info = self.smart[window[0]]
            waited = now - info['arrived']
            allowed = base
            if guard and waited < 12.0:
                allowed = self.rl_kv_safe(rl, healthy, base, info['input_tokens'], info['predicted'], now)
            best = (window[0], allowed) if allowed else (None, None)
        else:
            for marker in window:
                info = self.smart[marker]
                waited = max(0.0, now - info['arrived'])
                allowed = base
                if guard and waited < 15.0:
                    allowed = self.rl_kv_safe(rl, healthy, base, info['input_tokens'], info['predicted'], now)
                    if not allowed:
                        continue
                q, _, _, mask, works, _ = rl.evaluate_cluster(
                    self.rl_items(rl, healthy, allowed), info['input_tokens'], info['predicted'], len(queue), now)
                index = max((i for i, ok in enumerate(mask) if ok), key=lambda i: float(q[i]))
                util = (-(works[index]['est_completion'] / 8.5) + 1.15 * float(q[index])
                        + .08 * waited + .008 * waited * waited)
                if util > best_util:
                    best, best_util = (marker, allowed), util
        self.smart_cache = (key, now, best)
        return best

    async def reserve(self, input_tokens, predicted, include_details=False, on_waiting=None, policy_override=None, benchmark=False, training_probe=False, shadow=False, work_aware=False, frozen_bandit=None, route_model=None, schedule=False, rl=None, smart=False):''')

rep("""            if schedule:
                self.priority[marker] = (time.monotonic(), predicted)
""", """            if schedule:
                self.priority[marker] = (time.monotonic(), predicted)
            if rl is not None and smart:
                self.smart[marker] = {'arrived': time.monotonic(), 'input_tokens': input_tokens, 'predicted': predicted}
                self.smart_cache = None
""")

rep("""                    if self.head(queue) is marker:
""", """                    allowed = None
                    if rl is not None and smart and all(m in self.smart for m in queue):
                        picked, allowed = self.rl_smart_pick(queue, rl)
                        mine = picked is marker
                    else:
                        mine = self.head(queue) is marker
                    if mine:
""")

rep("""                            if schedule:
                                # Queue in the router, where order can change, instead of inside vLLM.
                                can_send = can_send and state.active[sid] < server.get('engine_slots', 4)
""", """                            if schedule:
                                # Queue in the router, where order can change, instead of inside vLLM.
                                can_send = can_send and state.active[sid] < server.get('engine_slots', 4)
                            if rl is not None:
                                # The RL experiment sends at most vLLM's batch size per server, as designed.
                                can_send = can_send and state.active[sid] < rl.max_num_seqs
                                if allowed is not None:
                                    can_send = can_send and sid in allowed
""")

rep("""                        policy = 'v4_route' if route_model is not None else policy_override or state.config.get('policy', 'linucb')
""", """                        policy = ('v4_route' if route_model is not None else 'rl_attn' if rl is not None
                                  else policy_override or state.config.get('policy', 'linucb'))
                        rl_context = None
""")

rep("""                        elif policy == 'shortest_predicted':
                            _, server, x, _, own = min(eligible, key=lambda item: (item[3], item[1]['id']))
""", """                        elif policy == 'rl_attn':
                            ids = {item[1]['id'] for item in eligible}
                            sid, rl_context = rl.select_server(self.rl_items(rl, self.rl_healthy(), ids), input_tokens,
                                                               predicted, len(queue), now=time.monotonic(),
                                                               training_enabled=True)
                            _, server, x, _, own = next(item for item in eligible if item[1]['id'] == sid)
                            own = rl_context['work']['est_completion']
                            for row in details:
                                if row['server_id'] == sid:
                                    row['rl_score'] = round(rl_context['score'], 4)
                        elif policy == 'shortest_predicted':
                            _, server, x, _, own = min(eligible, key=lambda item: (item[3], item[1]['id']))
""")

rep("""                        queue.remove(marker)
                        self.condition.notify_all()
                        result = (server, x, time.monotonic() - started, work_id)
""", """                        if rl_context is not None:
                            state.rl_contexts[work_id] = rl_context
                        queue.remove(marker)
                        if self.smart.pop(marker, None) is not None:
                            self.smart_cache = None
                        self.condition.notify_all()
                        result = (server, x, time.monotonic() - started, work_id)
""")

rep("""                self.priority.pop(marker, None)
""", """                self.priority.pop(marker, None)
                if self.smart.pop(marker, None) is not None:
                    self.smart_cache = None
""")

open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('patched', p)
