"""Build install-console-nginx-once.sh with the nginx snippets embedded, so the person running sudo reviews one file.

    python deploy/bluecl/console/build_install_script.py > install-console-nginx-once.sh
"""
from pathlib import Path

here = Path(__file__).parent
ZONES = """limit_req_zone $binary_remote_addr zone=qless_console:10m rate=10r/s;
limit_req_zone $binary_remote_addr zone=qless_console_auth:1m rate=10r/m;
"""

TEMPLATE = r"""#!/bin/sh
# One-time root step: add the QLess console API locations to the qless.bluecl.cloud nginx site.
#   sudo sh install-console-nginx-once.sh
# What it does: backs up the site file, writes 3 small files, inserts one include line before the
# existing `location ^~ /aicap/api/` block, runs `nginx -t`, and reloads. If the test fails, it restores
# everything and exits non-zero. Running it again is safe (it does nothing when already installed).
set -eu
umask 022
[ "$(id -u)" -eq 0 ] || { echo 'run with sudo' >&2; exit 1; }

site=/etc/nginx/sites-available/qless-https
locations=/etc/nginx/snippets/qless-console-locations.conf
auth=/etc/nginx/snippets/qless-console-auth.conf
zones=/etc/nginx/conf.d/qless-console-zones.conf
marker='include snippets/qless-console-locations.conf;'
stamp=$(date +%Y%m%d-%H%M%S)
backup=/root/qless-console-nginx-backup-$stamp

test -f "$site"
grep -q '^    location \^~ /aicap/api/ {$' "$site" || { echo 'anchor location not found; nothing changed' >&2; exit 1; }

mkdir -p "$backup"
cp -a "$site" "$backup/"
for f in "$locations" "$auth" "$zones"; do if [ -e "$f" ]; then cp -a "$f" "$backup/"; fi; done

restore() {
    cp -a "$backup/qless-https" "$site"
    for f in "$locations" "$auth" "$zones"; do
        name=$(basename "$f")
        if [ -e "$backup/$name" ]; then cp -a "$backup/$name" "$f"; else rm -f "$f"; fi
    done
}

cat > "$zones" <<'QLESS_ZONES_EOF'
@ZONES@QLESS_ZONES_EOF
cat > "$auth" <<'QLESS_AUTH_EOF'
@AUTH@QLESS_AUTH_EOF
cat > "$locations" <<'QLESS_LOCATIONS_EOF'
@LOCATIONS@QLESS_LOCATIONS_EOF
chmod 644 "$zones" "$auth" "$locations"

if ! grep -qF "$marker" "$site"; then
    tmp=$(mktemp)
    awk -v line="    $marker" '$0 == "    location ^~ /aicap/api/ {" && !done { print line; print ""; done=1 } { print }' "$site" > "$tmp"
    cat "$tmp" > "$site"
    rm -f "$tmp"
fi

if ! nginx -t; then
    restore
    nginx -t || true
    echo "nginx -t failed; restored the previous files from $backup" >&2
    exit 1
fi
systemctl reload nginx
echo "installed QLess console locations (backup: $backup)"
echo "rollback: sudo cp -a $backup/qless-https $site && sudo rm -f $locations $auth $zones && sudo nginx -t && sudo systemctl reload nginx"
"""


def build():
    body = TEMPLATE.replace('@ZONES@', ZONES)
    body = body.replace('@AUTH@', (here / 'qless-console-auth.conf').read_text(encoding='utf-8'))
    body = body.replace('@LOCATIONS@', (here / 'qless-console-locations.conf').read_text(encoding='utf-8'))
    return body


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(newline='\n')
    sys.stdout.write(build())
