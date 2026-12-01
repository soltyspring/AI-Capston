"""Checks for the RL experiment port with fake server state (no network, no GPU).

    RL_ROUTER_DIR=<patched router> RL_BASELINE_DIR=<unpatched copy> python test_rl_policy.py
"""
import asyncio
import os
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path

if not os.environ.get("RL_ROUTER_DIR"):
    # Needs the live router files (~/round); install-rl-policy.sh runs it on aic-10.
    raise unittest.SkipTest("RL_ROUTER_DIR is not set")
HERE = Path(os.environ["RL_ROUTER_DIR"])
sys.path.insert(0, str(HERE))
sys.modules.setdefault('bandit', types.SimpleNamespace(features=lambda *a, **k: [0.0]))
sys.modules.setdefault('vllm_bandit', types.SimpleNamespace(features=lambda *a, **k: [1.0]))

from vllm_rl import FactoredAttentionRL  # noqa: E402
import dispatcher as ported  # noqa: E402


def load_live():
    spec = importlib.util.spec_from_file_location('live_dispatcher', Path(os.environ['RL_BASELINE_DIR']) / 'dispatcher.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Bandit:
    def recent_performance(self, sid):
        return {}

    def score(self, sid, x):
        return {'ai': .3, 'ai1': .9, 'ai2': .6}[sid]


def server_status(sid, kv=.1, running=0):
    return {'server_id': sid, 'healthy': True, 'checked_at': time.time(),
            'metrics': {'cpu_pct': 10, 'memory_pct': 20, 'gpus': [{'utilization_pct': 30, 'memory_used_mib': 18000, 'memory_total_mib': 23000}]},
            'vllm': {'num_requests_running': running, 'num_requests_waiting': 0, 'kv_cache_usage_perc': kv},
            'vllm_performance': {'uncached_input_tokens_per_second': 2000.0, 'input_tokens_per_second': 2000.0,
                                 'output_tokens_per_second': 80.0}}


def make_state(max_inflight=6):
    state = types.SimpleNamespace()
    state.lock = asyncio.Lock()
    state.config = {'backend': 'vllm', 'policy': 'linucb', 'balance_inflight': True, 'max_metric_age_seconds': 12,
                    'queue_max_size': 100, 'queue_wait_seconds': 5,
                    'servers': [{'id': s, 'max_inflight': max_inflight} for s in ('ai', 'ai1', 'ai2')]}
    state.status = {s: server_status(s) for s in ('ai', 'ai1', 'ai2')}
    state.active = {s: 0 for s in ('ai', 'ai1', 'ai2')}
    state.active_work = {s: {} for s in ('ai', 'ai1', 'ai2')}
    state.bandit = state.shadow_bandit = Bandit()
    state.rl_contexts = {}
    return state


def release(state, server, work_id):
    state.active[server['id']] -= 1
    state.active_work[server['id']].pop(work_id, None)


class PortTests(unittest.TestCase):
    def test_production_paths_choose_like_live(self):
        live = load_live()
        sys.modules['vllm_bandit'] = types.SimpleNamespace(features=lambda *a: [1.0])

        async def run(module, **kwargs):
            state = make_state()
            d = module.Dispatcher(state)
            state.dispatcher = d
            picks = []
            for i in range(7):
                server, _, _, work, rows = await d.reserve(300 + i, 120, include_details=True, **kwargs)
                picks.append(server['id'])
            return picks, rows

        for kwargs in ({}, {'policy_override': 'round_robin', 'benchmark': True, 'training_probe': True},
                       {'policy_override': 'shortest_predicted', 'benchmark': True, 'training_probe': True},
                       {'schedule': True, 'training_probe': True, 'benchmark': True}):
            a, rows_a = asyncio.run(run(live, **kwargs))
            b, rows_b = asyncio.run(run(ported, **kwargs))
            self.assertEqual(a, b, kwargs)
            # Estimates include elapsed time, so compare to the millisecond.
            strip = lambda rows: [{k: round(v, 3) if isinstance(v, float) else v for k, v in r.items() if k != 'decision_at'}
                                  for r in rows]
            self.assertEqual(strip(rows_a), strip(rows_b))

    def test_rl_attn_config_without_rl_falls_back_to_linucb(self):
        # With "policy": "rl_attn", requests that do not carry the RL (benchmarks, probes) must route like LinUCB.
        if "policy == 'rl_attn' and rl is None" not in Path(ported.__file__).read_text(encoding='utf-8'):
            self.skipTest('production switch patch not applied')
        live = load_live()

        async def run(module, policy):
            state = make_state()
            state.config['policy'] = policy
            d = module.Dispatcher(state)
            picks = []
            for i in range(7):
                server, _, _, _, rows = await d.reserve(300 + i, 120, include_details=True)
                picks.append((server['id'], [r.get('selection_method') for r in rows if r.get('selected')]))
            return picks

        self.assertEqual(asyncio.run(run(live, 'linucb')), asyncio.run(run(ported, 'rl_attn')))

    def test_production_requests_use_rl_with_smart_queue(self):
        async def run():
            state = make_state()
            state.config['policy'] = 'rl_attn'
            d = ported.Dispatcher(state)
            rl = FactoredAttentionRL(None)
            served = []

            async def one(i):
                server, _, _, work = await d.reserve(250 + 40 * (i % 6), 80 + 70 * (i % 5), rl=rl, smart=True)
                await asyncio.sleep(.01 * (i % 4))
                async with d.condition:
                    context = state.rl_contexts.pop(work)
                    rl.observe_complete(server['id'], context, .4, True, actual_input_tokens=250,
                                        actual_output_tokens=90, predicted_output_tokens=100)
                    release(state, server, work)
                    d.condition.notify_all()
                served.append(server['id'])

            await asyncio.wait_for(asyncio.gather(*(one(i) for i in range(30))), 20)
            self.assertEqual(len(served), 30)
            self.assertFalse(d.waiters)
            self.assertFalse(d.smart)
            self.assertEqual(rl.completions, 30)
        asyncio.run(run())

    def test_rl_eval_routes_with_context_and_caps_batch(self):
        async def run():
            state = make_state()
            d = ported.Dispatcher(state)
            rl = FactoredAttentionRL(None)
            held = []
            for i in range(12):
                server, _, _, work, rows = await d.reserve(400, 150, include_details=True, training_probe=True,
                                                           benchmark=True, rl=rl)
                self.assertIn(work, state.rl_contexts)
                self.assertTrue(any('rl_score' in r for r in rows))
                held.append((server, work))
            self.assertTrue(all(v <= rl.max_num_seqs for v in state.active.values()), state.active)
            # 13th waits: every server is at the RL batch limit (4 x 3).
            with self.assertRaises(Exception):
                await asyncio.wait_for(d.reserve(400, 150, training_probe=True, benchmark=True, rl=rl), .3)
            for server, work in held:
                context = state.rl_contexts.pop(work)
                rl.observe_complete(server['id'], context, 3.0, True, actual_input_tokens=400,
                                    actual_output_tokens=140, predicted_output_tokens=150)
                release(state, server, work)
            self.assertEqual(rl.completions, 12)
            self.assertFalse(d.training_waiters)
        asyncio.run(run())

    def test_rl_smart_serves_every_request_and_cleans_up(self):
        async def run():
            state = make_state()
            d = ported.Dispatcher(state)
            rl = FactoredAttentionRL(None)
            done = []

            async def one(i):
                async with d.condition:
                    pass
                server, _, _, work = await d.reserve(200 + 50 * (i % 5), 60 + 90 * (i % 7), training_probe=True,
                                                    benchmark=True, rl=rl, smart=True)
                await asyncio.sleep(.02 + .01 * (i % 3))
                async with d.condition:
                    context = state.rl_contexts.pop(work)
                    rl.observe_complete(server['id'], context, .5, True, actual_input_tokens=200, actual_output_tokens=80,
                                        predicted_output_tokens=100)
                    release(state, server, work)
                    d.condition.notify_all()
                done.append(server['id'])

            await asyncio.wait_for(asyncio.gather(*(one(i) for i in range(40))), 20)
            self.assertEqual(len(done), 40)
            self.assertEqual(set(done), {'ai', 'ai1', 'ai2'})
            self.assertFalse(d.smart)
            self.assertFalse(d.training_waiters)
            self.assertFalse(state.rl_contexts)
            self.assertEqual(sum(state.active.values()), 0)
        asyncio.run(run())

    def test_kv_guard_holds_requests_on_full_servers(self):
        async def run():
            state = make_state()
            d = ported.Dispatcher(state)
            rl = FactoredAttentionRL(None)
            # Two big requests already running on each server leave no KV room for a large new one.
            for sid in state.active:
                for n in range(2):
                    state.active[sid] += 1
                    state.active_work[sid][f'{sid}{n}'] = {'start': time.monotonic(), 'input_tokens': 3500,
                        'predicted_output_tokens': 1500, 'estimated_service_seconds': 30, 'training_probe': True}
                state.status[sid] = server_status(sid, kv=.9, running=2)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(d.reserve(3500, 1500, training_probe=True, benchmark=True, rl=rl, smart=True), .5)
            self.assertFalse(d.smart)
            self.assertFalse(d.training_waiters)
        asyncio.run(run())

    def test_cancelled_waiter_is_removed(self):
        async def run():
            state = make_state(max_inflight=0)
            d = ported.Dispatcher(state)
            rl = FactoredAttentionRL(None)
            task = asyncio.create_task(d.reserve(100, 50, training_probe=True, benchmark=True, rl=rl, smart=True))
            await asyncio.sleep(.1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(d.smart)
            self.assertFalse(d.training_waiters)
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
