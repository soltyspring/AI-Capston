# QLess 솔루션 콘솔 공개 배포 점검표

대상: `https://qless.bluecl.cloud` (BlueCL 호스트 `aicap.service`, 127.0.0.1:18822).
콘솔은 가입·세션·SSH 키를 다루므로, 아래 항목을 모두 확인한 뒤에만 공개합니다.

## 1. 백엔드 (사용자 권한, sudo 불필요)

1. `~/.config/aicap/console.env`를 `console.env.example`로 만들고 `chmod 600`.
   - 처음에는 `AICAP_CONSOLE_SIGNUP=invite`로 시작합니다. 첫 계정은 운영자가 로컬에서 만들고, 나머지는 초대로 받습니다.
   - `AICAP_CONSOLE_QLESS_PRESET`에는 운영팀 이메일만 넣습니다. 비워 두거나 `1`로 두면 아무 가입자나 운영 라우터를 쓸 수 있습니다.
   - `AICAP_CONSOLE_SSH=0` 유지. 웹 서버에서 고객 서버로 SSH를 열 이유가 생길 때만 켭니다.
2. `aicap.service`의 `[Service]`에 `EnvironmentFile=%h/.config/aicap/console.env` 한 줄을 추가합니다.
3. 새 릴리스에 `backend/`, `gateway/`, `tools/`를 복사하고 `pip install -r backend/requirements.txt -c deploy/bluecl/constraints.txt`로 `cryptography`를 설치합니다.
4. `systemctl --user daemon-reload && systemctl --user restart aicap.service` 후 확인:
   - `curl -s http://127.0.0.1:18822/api/console/auth/config` → `{"signup":"invite",...}`
   - `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18822/api/console/me` → `401`
5. 비밀키 백업: `~/.config/aicap/console.key`를 서버 밖(비밀번호 관리자 등)에 보관합니다. 이 파일이 없으면 저장된 SSH 키와 웹훅 주소를 복호화할 수 없습니다.
6. DB 백업 타이머:
   ```sh
   cp deploy/bluecl/console/aicap-console-backup.{service,timer} ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now aicap-console-backup.timer
   systemctl --user start aicap-console-backup.service && ls -l ~/.local/share/aicap/backups
   ```

## 2. nginx (sudo, 운영자가 한 번 실행)

현재 `qless-https`는 `/aicap/api/` 아래 GET 1개·POST 2개만 허용하고 본문을 16KB로 제한합니다.

1. `qless-console-locations.conf`를 `/etc/nginx/snippets/`에 두고, `qless-https`의 `server` 블록에서 기존 `location ^~ /aicap/api/` **앞에** `include` 합니다.
2. 파일 머리 주석의 `limit_req_zone` 두 줄을 http 수준에 추가합니다.
3. `sudo nginx -t && sudo systemctl reload nginx`.
4. 기존 `$qless_api_method_ok` 맵과 시뮬레이터 경로는 바꾸지 않습니다. `bluecl-security` 생성기가 맵을 다시 만들 때 이 include가 남는지 확인합니다.

## 3. Cloudflare (사용자 확인 후)

규칙 `BlueCL - restrict methods and private paths`의 예외 집합에 다음 경로만 추가합니다. 차단 동작과 다른 규칙은 그대로 둡니다.

- `POST/PUT/PATCH/DELETE` `/aicap/api/console/*`
- `POST` `/aicap/api/gateway/v1/chat/completions`

선택: 가입 화면에 Turnstile 위젯을 쓰려면 사이트 키·비밀키를 만들어 `console.env`에 넣습니다.

## 4. 프런트엔드

`npm run build -- --base=/aicap/ --outDir=dist/aicap` 후 `bluecl-deploy` 스킬의 정적 배포로 `aicap/index.html`과 해시된 `aicap/assets/`만 올립니다. 백엔드 코드·DB·키는 공개 폴더에 올리지 않습니다.

## 5. 공개 후 확인

- `https://qless.bluecl.cloud/#console/overview`에서 로그인 → 시작하기 화면.
- 응답 헤더 `Set-Cookie: qless_console=…; HttpOnly; Secure; SameSite=Strict`.
- 같은 IP에서 가입 4회 → 4번째 429 (`AICAP_CONSOLE_SIGNUPS_PER_IP=3`).
- 헤더 없이 `POST /aicap/api/console/clusters` → 403, 로그인 없이 → 401.
- `POST /aicap/api/gateway/v1/chat/completions` 키 없이 → 401.
- 백업 파일 생성과 `PRAGMA integrity_check` 통과.

## 되돌리기

`aicap.service`에서 `EnvironmentFile` 줄을 지우거나 `AICAP_CONSOLE=0`으로 두고 재시작하면 콘솔 API가 사라지고 기존 대시보드는 그대로 동작합니다. nginx include 한 줄을 지우고 reload 하면 경로도 닫힙니다.
