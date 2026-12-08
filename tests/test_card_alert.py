"""Card alerts (2026-12-07, Proposal 4): ntfy when the Prop card step fails, or no card file exists by the first tip."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

from src.utils import card_alert  # noqa: E402

TIP = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)          # 4:00 pm PT on 12-07


class Notifier:
    def __init__(self, result='ntfy sent'):
        self.sent, self.result = [], result

    def __call__(self, title, body):
        self.sent.append((title, body))
        return self.result


def check(tmp_path, now, notifier, tips=(TIP.isoformat(), (TIP + timedelta(hours=1)).isoformat())):
    return card_alert.check_card_by_first_tip('2026-12-07', list(tips), now, notifier,
                                              cards_dir=tmp_path / 'cards', state_dir=tmp_path / 'runs')


def test_no_alert_before_the_lead_window(tmp_path):
    n = Notifier()
    assert check(tmp_path, TIP - timedelta(minutes=31), n) is None and n.sent == []


def test_alert_once_when_no_card_by_first_tip(tmp_path):
    n = Notifier()
    msg = check(tmp_path, TIP - timedelta(minutes=29), n)
    assert msg == 'card alert: ntfy sent' and len(n.sent) == 1
    assert n.sent[0][0] == 'NBA card MISSING' and '2026-12-07' in n.sent[0][1] and 'in 29 min' in n.sent[0][1]
    assert check(tmp_path, TIP + timedelta(minutes=5), n) is None and len(n.sent) == 1     # never twice


def test_no_alert_when_the_card_exists(tmp_path):
    (tmp_path / 'cards').mkdir()
    (tmp_path / 'cards' / '2026-12-07.txt').write_text('CARD')
    n = Notifier()
    assert check(tmp_path, TIP + timedelta(minutes=5), n) is None and n.sent == []


def test_failed_send_is_retried(tmp_path):
    n = Notifier('ntfy FAILED: ConnectionError')
    check(tmp_path, TIP, n)
    check(tmp_path, TIP + timedelta(minutes=1), n)
    assert len(n.sent) == 2 and not (tmp_path / 'runs' / 'card_alert_2026-12-07.sent').exists()


def test_no_games_no_alert(tmp_path):
    n = Notifier()
    assert check(tmp_path, TIP, n, tips=[]) is None and check(tmp_path, TIP, n, tips=[None, 'garbage']) is None


def test_card_failed_message():
    n = Notifier()
    assert card_alert.card_failed('2026-12-07', 1, n) == 'ntfy sent'
    assert n.sent[0][0] == 'NBA card FAILED' and 'exited 1' in n.sent[0][1]


def test_run_daily_alerts_only_on_a_real_failed_card(monkeypatch, tmp_path):
    import run_daily
    calls = []
    monkeypatch.setattr(run_daily, 'alert_card_failed', lambda day, rc, notifier=None: calls.append((day, rc)))

    class R:
        def __init__(self, rc):
            self.returncode = rc
    for rc, dry, expect in ((1, False, [('2026-12-07', 1)]), (1, True, []), (0, False, [])):
        calls.clear()
        monkeypatch.setattr(run_daily.subprocess, 'run', lambda *a, _rc=rc, **k: R(_rc))
        assert run_daily.card('2026-12-07', str(tmp_path / 'w.jsonl'), dry_run=dry) == rc
        assert calls == expect


def test_capture_alert_check_never_raises(monkeypatch):
    import capture_closing_odds as cco
    n = Notifier()

    def boom(*a, **k):
        raise RuntimeError('x')
    monkeypatch.setattr(card_alert, 'check_card_by_first_tip', boom)
    cco.card_alert_check('2026-12-07', [{'start_time': TIP.isoformat()}], TIP, n)       # prints, doesn't raise
    assert n.sent == []
