#!/bin/bash
# Switch real user routing on aic-10 between the friend's attention RL and LinUCB.
#   bash switch-production-policy.sh <bundle dir> rl       # rl_attn + rl_smart queue
#   bash switch-production-policy.sh <bundle dir> linucb   # back to LinUCB (keeps learning in both modes)
# Needs the experiment install (install-rl-policy.sh) first. The first `rl` run also applies
# patch_production.py. Every run backs up the router files and config; failures restore them.
set -euo pipefail
umask 077
bundle=$(cd "${1:?bundle dir}" && pwd)
mode=${2:?rl or linucb}
router="$HOME/round"
training="$HOME/.local/share/qless-training"
python="$HOME/qwen3_8b_100k_questions_bundle/.token_predict_venv/bin/python"
files=(config.vllm.json dispatcher.py vllm_balancer.py monitor.py)
case "$mode" in rl|linucb) ;; *) echo 'mode must be rl or linucb' >&2; exit 2 ;; esac
grep -q 'RL_MODELS' "$router/vllm_balancer.py" || { echo 'run install-rl-policy.sh first' >&2; exit 1; }

backup=$(mktemp -d "$training/policy-switch.XXXXXX")
for f in "${files[@]}"; do cp -p "$router/$f" "$backup/"; done
restore() {
    code=$?
    if ((code)); then
        for f in "${files[@]}"; do cp -p "$backup/$f" "$router/"; done
        sudo -n systemctl restart round-balancer.service || true
        echo "restored the previous router from $backup" >&2
    fi
    exit "$code"
}
trap restore EXIT

if [ "$mode" = rl ] && ! grep -q 'def production_rl' "$router/vllm_balancer.py"; then
    stage=$(mktemp -d "$training/policy-stage.XXXXXX")
    base=$(mktemp -d "$training/policy-base.XXXXXX")
    cp -p "$router/dispatcher.py" "$router/vllm_balancer.py" "$router/monitor.py" "$stage/"
    cp -p "$router/vllm_rl.py" "$router/workload.py" "$router/vllm_monitor.py" "$stage/"
    # Baseline for "LinUCB paths pick like before": the dispatcher saved before the RL install.
    cp -p "$(ls -d "$training"/rl-backup.* | tail -1)/dispatcher.py" "$base/"
    "$python" "$bundle/patch_production.py" "$stage"
    (cd "$stage" && "$python" -m py_compile dispatcher.py vllm_balancer.py monitor.py)
    (cd "$router" && RL_ROUTER_DIR="$stage" RL_BASELINE_DIR="$base" PYTHONPATH="$stage:$router" OMP_NUM_THREADS=1 \
        "$python" "$bundle/test_rl_policy.py")
    for f in dispatcher.py vllm_balancer.py monitor.py; do cp "$stage/$f" "$router/$f"; done
    rm -rf "$stage" "$base"
fi

"$python" - "$router/config.vllm.json" "$mode" <<'PY'
import json, os, sys
path, mode = sys.argv[1], sys.argv[2]
config = json.load(open(path))
if mode == 'rl':
    config['policy'] = 'rl_attn'
    config['queue_strategy'] = 'rl_smart'
else:
    config['policy'] = 'linucb'
    config.pop('queue_strategy', None)
staged = path + '.next'
with open(staged, 'w') as out:
    json.dump(config, out, indent=2, ensure_ascii=False)
os.chmod(staged, os.stat(path).st_mode & 0o777)
os.replace(staged, path)
PY
expected=$([ "$mode" = rl ] && echo rl_attn || echo linucb)
"$python" -c "import sys; sys.path.insert(0, '$router'); from monitor import read_config; c = read_config('$router/config.vllm.json'); assert c['policy'] == '$expected'"

# Restart only while no request is in flight (waits up to 2 minutes).
for attempt in $(seq 1 60); do
    busy=$(curl -fsS --max-time 3 http://127.0.0.1:8008/status | "$python" -c \
        'import json,sys; s=json.load(sys.stdin); print(sum(s["inflight"].values()) + s["queue"]["waiting"])')
    [ "$busy" = 0 ] && break
    sleep 2
done
[ "$busy" = 0 ] || { echo 'router stayed busy; not restarting' >&2; exit 1; }
sudo -n systemctl restart round-balancer.service
ok=0
for attempt in $(seq 1 60); do
    if curl -fsS --max-time 3 http://127.0.0.1:8008/status | "$python" -c \
        "import json,sys; s=json.load(sys.stdin); assert s['policy']=='$expected'" 2>/dev/null; then ok=1; break; fi
    sleep 1
done
[ "$ok" = 1 ]
trap - EXIT
echo "production routing is now $expected (previous files: $backup)"
