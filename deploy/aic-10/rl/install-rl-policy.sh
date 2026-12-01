#!/bin/bash
# Install the friend's attention RL as experiment-only router policies (rl_eval, rl_smart) on aic-10.
#   bash install-rl-policy.sh <bundle dir> <training scripts dir>
# The bundle holds vllm_rl.py, vllm_monitor.py, workload.py, patch_*.py and test_rl_policy.py.
# Production routing (LinUCB) and its learned values are untouched; the RL keeps its weights in
# ~/.local/share/qless-training/rl-attn.sqlite3. Any failure restores the previous files and restarts.
set -euo pipefail
umask 077
bundle=$(cd "${1:?bundle dir}" && pwd)
scripts=$(cd "${2:?training scripts dir}" && pwd)
router="$HOME/round"
training="$HOME/.local/share/qless-training"
python="$HOME/qwen3_8b_100k_questions_bundle/.token_predict_venv/bin/python"
router_files=(dispatcher.py vllm_balancer.py vllm_monitor.py workload.py)
training_files=(evaluation_cycles.py continuous_worker.py)

if grep -q 'RL_MODELS' "$router/vllm_balancer.py"; then
    echo 'RL policies are already installed' >&2
    exit 1
fi
backup=$(mktemp -d "$training/rl-backup.XXXXXX")
stage=$(mktemp -d "$training/rl-stage.XXXXXX")
for f in "${router_files[@]}"; do cp -p "$router/$f" "$backup/"; done
for f in "${training_files[@]}"; do cp -p "$training/$f" "$backup/"; done

# Build and check the new router files away from the running service.
cp -p "$router/dispatcher.py" "$router/vllm_balancer.py" "$stage/"
"$python" "$bundle/patch_dispatcher.py" "$stage/dispatcher.py"
"$python" "$bundle/patch_balancer.py" "$stage/vllm_balancer.py"
cp "$bundle/vllm_rl.py" "$bundle/vllm_monitor.py" "$bundle/workload.py" "$stage/"
(cd "$stage" && "$python" -m py_compile dispatcher.py vllm_balancer.py vllm_rl.py vllm_monitor.py workload.py)
for f in "${training_files[@]}"; do "$python" -m py_compile "$scripts/$f"; done
# Router modules (bandit, vllm_bandit) come from ~/round; the patched files win via RL_ROUTER_DIR.
(cd "$router" && RL_ROUTER_DIR="$stage" RL_BASELINE_DIR="$backup" PYTHONPATH="$stage:$router" \
    OMP_NUM_THREADS=1 "$python" "$bundle/test_rl_policy.py" -v)

restore() {
    code=$?
    if ((code)); then
        for f in "${router_files[@]}"; do cp -p "$backup/$f" "$router/"; done
        rm -f "$router/vllm_rl.py"
        for f in "${training_files[@]}"; do cp -p "$backup/$f" "$training/"; done
        sudo -n systemctl restart round-balancer.service || true
        echo "restored the previous router from $backup" >&2
    fi
    exit "$code"
}
trap restore EXIT

# Restart only while no production request is in flight (waits up to 2 minutes).
for attempt in $(seq 1 60); do
    busy=$(curl -fsS --max-time 3 http://127.0.0.1:8008/status | "$python" -c \
        'import json,sys; s=json.load(sys.stdin); print(sum(s["inflight"].values()) + s["queue"]["waiting"])')
    [ "$busy" = 0 ] && break
    sleep 2
done
[ "$busy" = 0 ] || { echo 'router stayed busy; not restarting' >&2; exit 1; }

for f in dispatcher.py vllm_balancer.py vllm_rl.py vllm_monitor.py workload.py; do
    cp "$stage/$f" "$router/$f"   # keeps the existing file's owner and mode
done
for f in "${training_files[@]}"; do cp "$scripts/$f" "$training/$f"; done
sudo -n systemctl restart round-balancer.service

ok=0
for attempt in $(seq 1 60); do
    if curl -fsS --max-time 3 http://127.0.0.1:8008/status | "$python" -c \
        'import json,sys; s=json.load(sys.stdin); assert s["policy"]=="linucb" and s["rl_policies"]["models"]==["rl_eval","rl_smart"]' 2>/dev/null; then
        ok=1
        break
    fi
    sleep 1
done
[ "$ok" = 1 ]
trap - EXIT
rm -rf "$stage"
echo "installed RL experiment policies (backup: $backup)"
