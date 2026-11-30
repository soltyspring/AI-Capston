"""Import timestamped JSONL or journalctl JSON into the local QLess log index."""
import argparse
import os
from pathlib import Path

from backend.monitoring_logs import import_logs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path, help='UTF-8 JSONL export')
    parser.add_argument('--server', help='Override the hostname with the monitoring DB server ID')
    parser.add_argument('--index', type=Path, default=Path(os.environ.get(
        'AICAP_LOG_INDEX', str(Path.home()/'.local/share/aicap/data/server-logs.sqlite3'))))
    args = parser.parse_args()
    with args.file.open(encoding='utf-8-sig') as stream:
        count = import_logs(args.index.expanduser(), stream, args.server)
    print(f'Imported {count} logs')


if __name__ == '__main__':
    main()
