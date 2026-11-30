"""Write an operator briefing (Markdown + JSON, optional PDF) and push new alerts to a webhook.

Meant for a timer: run it every few minutes with --notify-webhook to page on new alerts,
and once a day/week with --pdf to keep meeting-ready reports in a folder.

    python tools/ops_briefing.py --out-dir Z:/reports/qless --window 24h --pdf day
    python tools/ops_briefing.py --out-dir /var/lib/qless/briefings --notify-webhook "$HOOK_URL"
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.monitoring_local import KST  # noqa: E402
from backend.monitoring_ops import SEVERITY, WINDOWS, briefing_markdown, overview  # noqa: E402

DEFAULT_DB = Path.home() / '.local/share/aicap/data/monitor.sqlite3'


def alert_text(alert):
    lines = [f"[QLess {alert['severity_label']}] {alert['title']}", alert['summary']]
    if alert['when']:
        lines.append(f"시각: {alert['when']} KST")
    if alert['checks']:
        lines.append('먼저 확인: ' + alert['checks'][0])
    return '\n'.join(lines)


def new_alerts(alerts, state_path, minimum):
    """Alerts at or above `minimum` severity not sent before; ongoing alerts are re-sent once they end."""
    try:
        sent = json.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        sent = {}
    rank = SEVERITY[minimum][0]
    fresh = []
    for alert in alerts:
        if SEVERITY[alert['severity']][0] > rank:
            continue
        mark = 'ongoing' if alert['ongoing'] else 'closed'
        if sent.get(alert['id']) in (mark, 'closed'):
            continue
        fresh.append((alert, mark))
    return fresh, sent


def post_webhook(url, text, timeout=10):
    body = json.dumps({'text': text, 'content': text}, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, body, {'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--db', type=Path, default=Path(os.environ.get('AICAP_MONITOR_SNAPSHOT')
                                                       or os.environ.get('AICAP_MONITOR_DB') or DEFAULT_DB))
    parser.add_argument('--source', choices=('local', 'example'), default='local')
    parser.add_argument('--window', choices=tuple(WINDOWS), default='24h')
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--pdf', choices=('day', 'week', 'month'), help='also write the period PDF report')
    parser.add_argument('--notify-webhook', help='POST {"text","content"} JSON for each new alert')
    parser.add_argument('--min-severity', choices=tuple(SEVERITY), default='warning')
    parser.add_argument('--state', type=Path, help='sent-alert state file (default: <out-dir>/sent-alerts.json)')
    args = parser.parse_args(argv)

    data = overview(args.db, args.source, args.window)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(KST).strftime('%Y%m%d-%H%M')
    base = args.out_dir / f'qless-briefing-{args.window}-{stamp}'
    base.with_suffix('.md').write_text(briefing_markdown(data), encoding='utf-8')
    base.with_suffix('.json').write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    written = [base.with_suffix('.md'), base.with_suffix('.json')]
    if args.pdf:
        from backend.monitoring_local import report
        from backend.monitoring_pdf import render_pdf
        pdf = args.out_dir / f'qless-{args.pdf}-report-{stamp}.pdf'
        pdf.write_bytes(render_pdf(report(args.db, args.source, args.pdf, data.get('as_of'))))
        written.append(pdf)

    sent_count = failed = 0
    if args.notify_webhook:
        state = args.state or args.out_dir / 'sent-alerts.json'
        fresh, sent = new_alerts(data['alerts'], state, args.min_severity)
        for alert, mark in fresh:
            try:
                post_webhook(args.notify_webhook, alert_text(alert))
            except OSError as error:
                failed += 1
                print(f'webhook failed for {alert["id"]}: {error}', file=sys.stderr)
                continue
            sent[alert['id']] = mark
            sent_count += 1
        if len(sent) > 2000:
            sent = dict(list(sent.items())[-2000:])
        state.write_text(json.dumps(sent), encoding='utf-8')

    print(json.dumps({'freshness': data['freshness']['status'], 'counts': data['counts'],
                      'written': [str(path) for path in written], 'notified': sent_count,
                      'notify_failed': failed, 'at': int(time.time())}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
