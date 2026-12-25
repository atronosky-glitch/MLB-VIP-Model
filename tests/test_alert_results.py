import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from src import alert_results as ar
from tests.test_alert_bot import bot, soon  # noqa: F401
from tests.test_college_baseball import A, H

START = datetime(2027, 3, 1, 19, 0, tzinfo=timezone.utc)
MORNING = datetime(2027, 3, 2, 15, 0, tzinfo=timezone.utc)


def espn(h, a, periods=9, home=H, away=A, start=START, final=True):
    return {"start": start, "final": final, "periods": periods, "teams": {ar._key(home): h, ar._key(away): a}}


@pytest.fixture
def db(monkeypatch):
    import src.discord_delivery as dd
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ar._init(conn)
    st = type("S", (), {"conn": conn, "games": [], "sent": [], "ok": True})()
    monkeypatch.setattr(ar, "fetch_games", lambda league, day: st.games)
    monkeypatch.setattr(dd, "_send_webhook", lambda u, t, *a, **k: st.sent.append((u, t)) or st.ok)

    def add(kind, *legs, league="NCAA Baseball", start=START, gid="x"):
        conn.execute("INSERT INTO alert_log (id, league, kind, matchup, start, legs) VALUES (?,?,?,?,?,?)",
                     (gid, league, kind, f"{A} @ {H}", start.isoformat(),
                      json.dumps([dict(zip(("bet", "book", "dec", "units"), l)) for l in legs])))
    st.add = add
    st.row = lambda gid="x": dict(conn.execute("SELECT * FROM alert_log WHERE id=?", (gid,)).fetchone())
    return st


FAV, DOG = (f"{H} -5.5", "fanduel", 2.1, 1.0), (f"{A} +5.5", "betrivers", 2.0, 1.0)


@pytest.mark.parametrize("score,profit,outcome", [
    ((12, 1, 7), 1.1, "WIN"),       # home run rule: favorite paid, dog refunded
    ((1, 12, 7), -1.0, "LOSS"),     # dog wins by run rule: its winning bet is refunded
    ((12, 1, 9), 0.1, "WIN"),       # 9 full innings: normal grading
    ((4, 3, 9), 0.0, "PUSH"),       # +1.00 and -1.00
])
def test_run_line_refunds(db, score, profit, outcome):
    db.add("ARB", FAV, DOG)
    db.games = [espn(*score)]
    ar.grade_pending(db.conn, MORNING)
    assert db.row()["profit"] == pytest.approx(profit) and db.row()["outcome"] == outcome


@pytest.mark.parametrize("score,profit", [((11, 1, 7), 1.05), ((14, 2, 7), 0.1)])
def test_total_is_refunded_only_while_it_is_under(db, score, profit):
    db.add("ARB", ("Over 12.5", "draftkings", 2.1, 1.0), ("Under 12.5", "fanduel", 2.05, 1.0))
    db.games = [espn(*score)]
    ar.grade_pending(db.conn, MORNING)
    assert db.row()["profit"] == pytest.approx(profit)


def test_short_game_and_missing_score_are_left_for_a_manual_check(db):
    db.add("ARB", FAV, DOG, gid="rain")
    db.add("ARB", FAV, DOG, gid="gone", start=START - timedelta(days=5))
    db.add("ARB", FAV, DOG, gid="tonight", start=MORNING)
    db.games = [espn(4, 2, 6)]
    ar.grade_pending(db.conn, MORNING)
    assert [db.row(g)["outcome"] for g in ("rain", "gone", "tonight")] == ["CHECK", "CHECK", None]
    assert db.row("rain")["profit"] is None


def test_matching_uses_one_exact_name_and_the_closest_doubleheader_game():
    late = START + timedelta(hours=3)
    games = [espn(1, 2), espn(5, 4, start=late), espn(9, 9, home="Rice Owls", away="Tulane Green Wave")]
    assert ar.find_game(games, "Oklahoma (OU)", H, late) == (5, 4, 9)
    assert ar.find_game(games, A, "Louisiana State", START) == (1, 2, 9)
    assert ar.find_game(games, "Nobody", "No One", START) is None
    assert ar.find_game([espn(3, 2, final=False)], A, H, START) is None


MONDAY = datetime(2027, 3, 8, 14, 0, tzinfo=timezone.utc)   # 9 AM Eastern


def test_report_posts_once_a_week_and_retries_a_failed_send(db):
    db.add("MIDDLE", (f"{H} ML", "fanduel", 2.0, 1.0), (f"{A} +1.5", "draftkings", 1.9, 1.0), league="NFL")
    db.add("ARB", FAV, DOG, gid="today", start=MONDAY + timedelta(hours=6))
    db.games = [espn(21, 20, 4)]
    db.conn.execute("INSERT INTO alert_results_posts VALUES ('2027-03-01')")
    assert not ar.post_weekly(db.conn, "https://res", START + timedelta(days=4)) and db.sent == []   # mid-week
    assert not ar.post_weekly(db.conn, "https://res", MONDAY - timedelta(minutes=1)) and db.sent == []
    db.ok = False
    assert not ar.post_weekly(db.conn, "https://res", MONDAY)
    db.ok = True
    assert ar.post_weekly(db.conn, "https://res", MONDAY)
    assert not ar.post_weekly(db.conn, "https://res", MONDAY + timedelta(hours=1))
    assert len(db.sent) == 2
    text = db.sent[-1][1]
    assert "Weekly Report: Mar 1 to Mar 7" in text and "NFL Middles: **+1.90u** | 1 alerts, 1 up" in text
    assert "NCAA" not in text and db.row("today")["outcome"] is None
    # Down on Monday: the report still goes out later that week.
    db.games = [espn(12, 1, 7, start=MONDAY + timedelta(hours=6))]
    assert ar.post_weekly(db.conn, "https://res", MONDAY + timedelta(days=9))
    assert "Weekly Report: Mar 8 to Mar 14" in db.sent[-1][1] and "NCAA Baseball Arbs: **+1.10u**" in db.sent[-1][1]


def test_espn_outage_never_writes_off_an_old_alert(db, monkeypatch):
    def down(*a):
        raise OSError
    monkeypatch.setattr(ar, "fetch_games", down)
    db.add("ARB", FAV, DOG)
    assert not ar.post_weekly(db.conn, "https://res", MONDAY)
    assert db.row()["outcome"] is None and db.sent == []


def test_real_alert_is_logged_then_graded(bot, monkeypatch):  # noqa: F811
    bot.events = {"baseball_ncaa": [soon()]}
    bot.run()
    conn = sqlite3.connect(os.environ["ALERT_DB_PATH"])
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM alert_log").fetchone())
    legs = json.loads(row["legs"])
    assert [l["bet"] for l in legs] == ["Over 11.5", "Under 11.5"] and sum(l["units"] for l in legs) == pytest.approx(2)
    later = ar._ts(row["start"]) + timedelta(days=1)
    monkeypatch.setattr(ar, "fetch_games", lambda l, d: [espn(8, 6, start=ar._ts(row["start"]))])
    ar.grade_pending(conn, later)
    assert conn.execute("SELECT outcome, profit FROM alert_log").fetchone()["profit"] == pytest.approx(0.1)


def test_failed_alert_is_not_logged(bot, monkeypatch):  # noqa: F811
    import src.discord_delivery as dd
    monkeypatch.setattr(dd, "_send_webhook", lambda *a, **k: False)
    bot.events = {"baseball_ncaa": [soon()]}
    bot.run()
    assert sqlite3.connect(os.environ["ALERT_DB_PATH"]).execute("SELECT COUNT(*) FROM alert_log").fetchone()[0] == 0


def test_reads_the_real_espn_format(monkeypatch):
    team = lambda side, score, name: {"homeAway": side, "score": score, "team": {"displayName": name}}
    event = {"date": "2026-03-01T17:00Z", "competitions": [{
        "status": {"period": 7, "type": {"name": "STATUS_FINAL", "completed": True, "shortDetail": "Final/7"}},
        "competitors": [team("home", "11", "Arkansas Razorbacks"), team("away", "1", "UT Arlington Mavericks")]}]}
    fake = type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: {"events": [event]}})()
    monkeypatch.setattr(ar.requests, "get", lambda *a, **k: fake)
    games = ar.fetch_games("NCAA Baseball", "20260301")
    assert ar.find_game(games, "UT Arlington Mavericks", "Arkansas Razorbacks",
                        datetime(2026, 3, 1, 17, tzinfo=timezone.utc)) == (11, 1, 7)
