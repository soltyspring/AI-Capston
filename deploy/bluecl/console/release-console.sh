#!/bin/sh
# User-level release (no sudo): add the solution console to the running AICAP API.
#   sh release-console.sh <staged dir> <release id> <preset email>
# The staged dir holds backend/*.py, tools/console_backup.py and the two backup units.
# It copies the current release, adds the staged files, installs `cryptography`, writes
# ~/.config/aicap/console.env once (0600), adds a systemd drop-in that loads it, restarts and checks
# health. On failure it switches back to the previous release and removes the drop-in.
set -eu
umask 077

base=$HOME/.local/share/aicap
stage=${1:?staged directory is required}
release_id=${2:?release id is required}
preset=${3:?preset email is required}
case "$release_id" in *[!A-Za-z0-9._-]*|'') echo 'invalid release id' >&2; exit 2 ;; esac
case "$preset" in *[!A-Za-z0-9.@_+,-]*|'') echo 'invalid preset email' >&2; exit 2 ;; esac

previous=$(readlink -f "$base/current")
release="$base/releases/$release_id"
env_file=$HOME/.config/aicap/console.env
units=$HOME/.config/systemd/user
dropin=$units/aicap.service.d/console.conf
test -d "$previous"
test ! -e "$release"
test ! -e "$base/current.next"

"$base/venv/bin/python" -m pip install --quiet --disable-pip-version-check 'cryptography>=42'
"$base/venv/bin/python" -c 'import cryptography'

mkdir -p "$release"
cp -a "$previous/." "$release/"
mkdir -p "$release/tools"
install -m 644 "$stage"/backend/*.py "$release/backend/"
install -m 644 "$stage/tools/console_backup.py" "$release/tools/"
"$base/venv/bin/python" -m py_compile "$release"/backend/*.py "$release/tools/console_backup.py"

mkdir -p "$HOME/.config/aicap" "$base/data"
if [ ! -e "$env_file" ]; then
    cat > "$env_file" <<EOF
AICAP_CONSOLE=1
AICAP_CONSOLE_DB=$base/data/console.sqlite3
AICAP_CONSOLE_SECRET_FILE=$HOME/.config/aicap/console.key
AICAP_CONSOLE_PUBLIC_URL=https://qless.bluecl.cloud
AICAP_CONSOLE_SIGNUP=invite
AICAP_CONSOLE_SIGNUPS_PER_IP=3
AICAP_TRUSTED_PROXIES=127.0.0.1,::1
AICAP_CONSOLE_SECURE_COOKIE=1
AICAP_CONSOLE_QLESS_PRESET=$preset
AICAP_CONSOLE_SIGNUP_ALLOW=$preset
AICAP_QLESS_URL=http://127.0.0.1:18822
AICAP_CONSOLE_SSH=0
EOF
fi
chmod 600 "$env_file"

switched=0
on_exit() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ] && [ "$switched" -eq 1 ]; then
        rm -f "$dropin"
        systemctl --user daemon-reload || true
        rollback_link="$base/current.rollback.$release_id"
        ln -s "$previous" "$rollback_link"
        mv -Tf "$rollback_link" "$base/current"
        systemctl --user restart aicap.service || true
        echo "rolled back to $previous" >&2
    fi
    exit "$result"
}
trap on_exit EXIT

mkdir -p "$units/aicap.service.d"
printf '[Service]\nEnvironmentFile=-%%h/.config/aicap/console.env\n' > "$dropin"
install -m 600 "$stage/aicap-console-backup.service" "$stage/aicap-console-backup.timer" "$units/"
systemctl --user daemon-reload

ln -s "$release" "$base/current.next"
mv -Tf "$base/current.next" "$base/current"
switched=1
systemctl --user restart aicap.service
healthy=0
for attempt in $(seq 1 60); do
    if curl -fsS --max-time 2 http://127.0.0.1:18822/api/state -o /dev/null 2>/dev/null; then healthy=1; break; fi
    sleep 1
done
test "$healthy" -eq 1
curl -fsS --max-time 5 http://127.0.0.1:18822/api/console/auth/config | grep -q '"signup":"invite"'
test "$(systemctl --user is-active aicap.service)" = active
switched=0

systemctl --user enable --now aicap-console-backup.timer
systemctl --user start aicap-console-backup.service
ls -1 "$base/backups" | tail -1
echo "deployed $release_id (console on, sign-up invite only)"
