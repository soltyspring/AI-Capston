"""Back up the console database with SQLite's online backup API and keep the newest N copies.

    python tools/console_backup.py --db ~/.local/share/aicap/data/console.sqlite3 --out ~/.local/share/aicap/backups --keep 14

The secret key file (console.key) is NOT copied here on purpose: stored SSH keys and webhook URLs are
encrypted with it, so keep it in a different place (password manager or offline storage).
Restore: stop the service, copy a backup over the database file, start the service.
"""
import argparse
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def backup(db_path, out_dir, keep):
    db_path, out_dir = Path(db_path).expanduser(), Path(out_dir).expanduser()
    if not db_path.is_file():
        raise SystemExit(f'database not found: {db_path}')
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    target = out_dir / f'console-{time.strftime("%Y%m%d-%H%M%S")}.sqlite3'
    partial = target.with_suffix('.partial')
    with closing(sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True)) as source, \
            closing(sqlite3.connect(partial)) as copy:
        source.backup(copy)
        result = copy.execute('PRAGMA integrity_check').fetchone()[0]
        if result != 'ok':
            raise SystemExit(f'integrity check failed: {result}')
    os.chmod(partial, 0o600)
    partial.replace(target)
    copies = sorted(out_dir.glob('console-*.sqlite3'))
    for old in copies[:-keep]:
        old.unlink()
    return target, len(copies[-keep:])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--db', default=os.environ.get('AICAP_CONSOLE_DB', '~/.local/share/aicap/data/console.sqlite3'))
    parser.add_argument('--out', default='~/.local/share/aicap/backups')
    parser.add_argument('--keep', type=int, default=14)
    args = parser.parse_args()
    if args.keep < 1:
        sys.exit('--keep must be at least 1')
    path, kept = backup(args.db, args.out, args.keep)
    print(f'backup {path} (keeping {kept})')
