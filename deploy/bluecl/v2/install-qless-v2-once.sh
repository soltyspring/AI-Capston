#!/bin/sh
# Adds qless.bluecl.cloud/v2/ (static files only). Restores the old vhost if nginx -t fails.
set -eu
site=/etc/nginx/sites-available/qless-https
here=$(dirname "$0")
grep -q 'qless-v2-locations.conf' "$site" && { echo 'already installed'; exit 0; }
backup="$site.bak-v2-$(date +%Y%m%d%H%M%S)"
cp -p "$site" "$backup"
install -o root -g root -m 0644 "$here/qless-v2-locations.conf" /etc/nginx/snippets/qless-v2-locations.conf
python3 - "$site" <<'PY'
import sys
p = sys.argv[1]; s = open(p).read()
anchor = '    location / { return 404; }'
assert s.count(anchor) == 1, 'anchor not found'
open(p, 'w').write(s.replace(anchor, '    include snippets/qless-v2-locations.conf;\n' + anchor))
PY
if nginx -t; then systemctl reload nginx; echo "installed (backup: $backup)"
else cp -p "$backup" "$site"; rm -f /etc/nginx/snippets/qless-v2-locations.conf; echo 'nginx -t failed; restored' >&2; exit 1; fi
