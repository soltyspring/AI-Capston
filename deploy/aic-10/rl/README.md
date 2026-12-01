# Attention RL experiment policies (aic-10)

Source: [sukjin1234/Reinforcement](https://github.com/sukjin1234/Reinforcement) commit `a73792d`
(Factored Cross-Server Attention RL and the RL-Smart queue). That commit was written on the 2026-11-09
router, so it is ported here onto the live router instead of replacing it.

| File | What it is |
|---|---|
| `vllm_rl.py` | Friend's RL, unchanged |
| `vllm_monitor.py` | Friend's version, unchanged (adds interval/EWMA throughput fields) |
| `workload.py` | Friend's version, except `estimate_seconds` keeps the production formula |
| `patch_dispatcher.py` | Adds `rl_attn` routing and the `rl_smart` queue as experiment-only paths |
| `patch_balancer.py` | Adds probe models `rl_eval` and `rl_smart` (training probe + benchmark only) |
| `test_rl_policy.py` | Production paths pick like the live router; RL routing, smart queue, KV guard, cleanup |
| `install-rl-policy.sh` | Backup → patch in a stage → tests → restart when idle → health check, else restore |

Production routing stays `linucb` with its learned values. The RL keeps its own weights in
`~/.local/share/qless-training/rl-attn.sqlite3` and learns online from its own evaluation requests.
The evaluation cycles (`../evaluation_cycles.py`) replay the same questions through `rl_eval` and
`rl_smart` next to the other policies; they run only while all three GPU servers are healthy.

Install (on aic-10, from the uploaded bundle with `scripts/` holding the two training scripts):

    bash install-rl-policy.sh . scripts

Rollback: copy the files from the printed `rl-backup.*` folder back to `~/round` and
`~/.local/share/qless-training`, delete `~/round/vllm_rl.py`, then `sudo systemctl restart round-balancer`.
