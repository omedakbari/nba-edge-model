"""ntfy alerts for the research card (2026-12-07, Proposal 4). Reuses the worker's ntfy helper
(prop_worker.runner.send_ntfy: NTFY_TOPIC / NTFY_SERVER from the environment or .env; never raises, never logs the
topic). No new alert channel.

  card_failed(day, rc)           scripts/run_daily.py: the Prop card step exited non-zero (real runs, not --dry-run).
  check_card_by_first_tip(...)   scripts/capture_closing_odds.py (the com.omedakbari.nba-closing LaunchAgent, every
                                 minute): from LEAD_MIN before the slate's first tip, if data/cards/<day>.txt doesn't
                                 exist, alert ONCE per slate (marker data/runs/card_alert_<day>.sent).
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEAD_MIN = 30


def notify(title: str, body: str) -> str:
    sys.path.insert(0, str(ROOT / 'worker'))
    from prop_worker.runner import send_ntfy
    return send_ntfy(title, body)


def card_failed(day: str, rc, notifier=None) -> str:
    notifier = notifier or notify
    return notifier('NBA card FAILED',
                    f'Prop card step exited {rc} for slate {day}: no card file was written. '
                    f'Open the Today page Run log (or rerun scripts/run_daily.py) before the first tip.')


def _instant(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        t = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def check_card_by_first_tip(day: str, tips, now: datetime, notifier=None, cards_dir: Path | None = None,
                            state_dir: Path | None = None, lead_min: int = LEAD_MIN) -> str | None:
    """Alert once if the slate's first tip is <= lead_min away (or past) and there is no card file. Returns what
    happened (None = nothing to do)."""
    starts = [t for t in (_instant(x) for x in tips or []) if t is not None]
    if not starts:
        return None
    first = min(starts)
    if now < first - timedelta(minutes=lead_min):
        return None
    cards_dir = cards_dir or ROOT / 'data' / 'cards'
    state_dir = state_dir or ROOT / 'data' / 'runs'
    if (cards_dir / f'{day}.txt').exists():
        return None
    marker = state_dir / f'card_alert_{day}.sent'
    if marker.exists():
        return None
    notifier = notifier or notify
    mins = round((first - now).total_seconds() / 60)
    when = f'in {mins} min' if mins > 0 else f'{-mins} min ago'
    result = notifier('NBA card MISSING',
                      f'No card file for slate {day} and the first tip is {when} '
                      f'({first.astimezone(timezone.utc):%H:%M} UTC). Press Refresh on the Today page '
                      f'(or run scripts/run_daily.py).')
    if not str(result).startswith('ntfy FAILED'):        # a failed send retries next minute; a sent one never repeats
        state_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text(f'{now.isoformat()} {result}\n')
    return f'card alert: {result}'
