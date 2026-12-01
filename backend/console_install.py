"""Real install scripts for worker (vLLM) and load balancer (QLess gateway) servers.

Each script is idempotent: re-running a job skips what is already installed. Everything installs
under the SSH user's home (~/qless) without sudo; services use systemd --user when available and fall
back to a pid-file background process otherwise (for example WSL without systemd).
"""
import json
import shlex
from pathlib import Path
from urllib.parse import urlsplit

GATEWAY_SOURCE = Path(__file__).resolve().parents[1] / 'gateway' / 'qless_gateway.py'
GATEWAY_PORT = 18823
VLLM_SPEC = 'vllm'


def worker_port(server):
    if server.get('endpoint'):
        port = urlsplit(server['endpoint']).port
        if port:
            return port
    return 8000


def worker_url(server):
    return server.get('endpoint') or f"http://{server['host']}:{worker_port(server)}"


VENV_HELPER = r'''
qless_venv() {  # create a venv even where python3-venv (ensurepip) is missing
  dir="$1"
  if [ -x "$dir/bin/pip" ]; then return 0; fi
  if python3 -m venv "$dir" 2>/dev/null && [ -x "$dir/bin/pip" ]; then return 0; fi
  echo "python3-venv가 없어 pip 없이 가상환경을 만들고 공식 get-pip.py로 pip를 설치합니다."
  rm -rf "$dir"
  python3 -m venv --without-pip "$dir" || { echo "가상환경을 만들 수 없습니다."; exit 5; }
  curl -fsSL https://bootstrap.pypa.io/get-pip.py -o "$dir/get-pip.py" || { echo "get-pip.py를 내려받지 못했습니다."; exit 5; }
  "$dir/bin/python" "$dir/get-pip.py" --quiet || { echo "pip 설치에 실패했습니다."; exit 5; }
}
'''

SERVICE_HELPER = r'''
qless_service() {  # name, command, log file
  name="$1"; cmd="$2"; log="$3"
  mkdir -p ~/qless
  printf '#!/bin/bash\n%s\n' "$cmd" > ~/qless/run-$name.sh
  chmod 700 ~/qless/run-$name.sh
  if systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p ~/.config/systemd/user
    printf '[Unit]\nDescription=%s\n[Service]\nExecStart=/bin/bash %%h/qless/run-%s.sh\nRestart=on-failure\nRestartSec=5\n[Install]\nWantedBy=default.target\n' "$name" "$name" > ~/.config/systemd/user/$name.service
    systemctl --user daemon-reload
    systemctl --user enable "$name.service" >/dev/null 2>&1 || true
    systemctl --user restart "$name.service"
    echo "systemd 사용자 서비스로 등록: $name"
    if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
      echo "주의: 로그아웃 후에도 유지하려면 관리자가 'loginctl enable-linger $USER'를 한 번 실행해야 합니다."
    fi
  else
    mkdir -p ~/qless
    if [ -f ~/qless/$name.pid ] && kill -0 "$(cat ~/qless/$name.pid)" 2>/dev/null; then
      kill "$(cat ~/qless/$name.pid)"; sleep 2
    fi
    nohup /bin/bash ~/qless/run-$name.sh > "$log" 2>&1 &
    echo $! > ~/qless/$name.pid
    echo "systemd 사용자 세션이 없어 백그라운드 프로세스로 실행: pid $(cat ~/qless/$name.pid)"
  fi
}
'''


def worker_steps(cluster, server):
    from backend.console_engine import server_limit
    model = cluster['model']
    port = worker_port(server)
    q_model = shlex.quote(model)
    check = shlex.quote(worker_url(server))
    serve = (f'exec $HOME/qless/venv/bin/vllm serve {q_model} --host 0.0.0.0 --port {port} '
             f'--max-num-seqs {int(server_limit(cluster, server))} --gpu-memory-utilization 0.85')
    return [
        ('connect', 'SSH 연결 확인', 'echo "연결됨: $(hostname) · $(uname -sr)"\n'
         'command -v python3 >/dev/null || { echo "python3가 없습니다. 먼저 설치해 주세요."; exit 3; }\n'
         'python3 --version'),
        ('gpu', 'GPU·드라이버 확인', 'if ! command -v nvidia-smi >/dev/null; then echo "nvidia-smi가 없습니다. NVIDIA 드라이버를 설치해 주세요."; exit 4; fi\n'
         'nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader'),
        ('runtime', 'Python 가상환경과 vLLM 설치', VENV_HELPER + 'mkdir -p ~/qless\n'
         'qless_venv ~/qless/venv\n'
         'if ~/qless/venv/bin/python -c "import vllm" 2>/dev/null; then\n'
         '  echo "이미 설치됨: vllm $(~/qless/venv/bin/python -c \'import vllm;print(vllm.__version__)\')"\n'
         'else\n'
         '  ~/qless/venv/bin/pip install --upgrade pip\n'
         f'  ~/qless/venv/bin/pip install --progress-bar off {shlex.quote(VLLM_SPEC)}\n'
         'fi\n'
         '~/qless/venv/bin/python -c "import vllm, torch; print(\'vllm\', vllm.__version__, \'· CUDA\', torch.cuda.is_available())"'),
        ('model', f'모델 내려받기 · {model}',
         f'~/qless/venv/bin/python -c "from huggingface_hub import snapshot_download as d; print(\'저장 위치:\', d({model!r}))"'),
        ('service', 'vLLM 서비스 등록·기동', SERVICE_HELPER + f'qless_service qless-vllm {shlex.quote(serve)} ~/qless/vllm.log'),
        ('health', '모델 엔드포인트 응답 확인',
         f'for i in $(seq 1 120); do\n'
         f'  if curl -sf {check}/v1/models >/dev/null || curl -sf http://127.0.0.1:{port}/v1/models >/dev/null; then echo "응답 확인: {check}/v1/models"; exit 0; fi\n'
         f'  [ $((i % 6)) -eq 0 ] && echo "모델 로딩 대기 중… $((i*5))초"\n'
         f'  sleep 5\n'
         f'done\n'
         f'echo "10분 안에 응답하지 않았습니다. 최근 로그:"; (journalctl --user -u qless-vllm -n 40 --no-pager 2>/dev/null || tail -n 40 ~/qless/vllm.log)\n'
         f'exit 6'),
    ]


def gateway_config(cluster, workers, token):
    from backend.console_engine import server_limit, tps
    return {'token': token, 'policy': cluster['policy'], 'max_per_server': cluster['max_per_server'],
            'workers': [{'name': w['name'], 'url': worker_url(w), 'weight': w['weight'], 'tps': round(tps(w), 1),
                         'limit': server_limit(cluster, w)}
                        for w in workers]}


def lb_steps(cluster, lb, workers, token):
    source = GATEWAY_SOURCE.read_text(encoding='utf-8')
    config = json.dumps(gateway_config(cluster, workers, token), ensure_ascii=False, indent=1)
    serve = f'cd $HOME/qless && exec env QLESS_GATEWAY_CONFIG=$HOME/qless/gateway.json $HOME/qless/gateway-venv/bin/uvicorn qless_gateway:app --host 0.0.0.0 --port {GATEWAY_PORT}'
    return [
        ('connect', 'SSH 연결 확인', 'echo "연결됨: $(hostname) · $(uname -sr)"\ncommand -v python3 >/dev/null || { echo "python3가 없습니다."; exit 3; }'),
        ('gateway', 'QLess 게이트웨이 설치', VENV_HELPER + 'mkdir -p ~/qless\n'
         'qless_venv ~/qless/gateway-venv\n'
         '~/qless/gateway-venv/bin/pip install --progress-bar off -q "fastapi>=0.110" "uvicorn>=0.29" "httpx>=0.27"\n'
         "cat > ~/qless/qless_gateway.py <<'QLESS_GATEWAY_EOF'\n" + source + "\nQLESS_GATEWAY_EOF\n"
         '~/qless/gateway-venv/bin/python -m py_compile ~/qless/qless_gateway.py && echo "게이트웨이 설치 완료"'),
        ('config', f"분배 정책·서버 목록 반영 · {cluster['policy']}",
         "umask 077\ncat > ~/qless/gateway.json <<'QLESS_CONFIG_EOF'\n" + config + "\nQLESS_CONFIG_EOF\n"
         f'echo "GPU 서버 {len(workers)}대를 등록했습니다: {", ".join(w["name"] for w in workers)}"'),
        ('start', '게이트웨이 기동·헬스체크', SERVICE_HELPER + f'qless_service qless-gateway {shlex.quote(serve)} ~/qless/gateway.log\n'
         f'for i in $(seq 1 30); do\n'
         f'  if curl -sf -H "Authorization: Bearer $(python3 -c \'import json,os;print(json.load(open(os.path.expanduser("~/qless/gateway.json")))["token"])\')" http://127.0.0.1:{GATEWAY_PORT}/status; then echo; echo "게이트웨이 응답 확인"; exit 0; fi\n'
         f'  sleep 2\n'
         f'done\n'
         f'tail -n 30 ~/qless/gateway.log 2>/dev/null; exit 7'),
    ]
