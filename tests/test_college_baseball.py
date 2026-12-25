import json
import random
import sqlite3
from datetime import datetime, timezone

import pytest

from src import college_baseball as cb

NOW = datetime(2027, 2, 19, 15, 0, tzinfo=timezone.utc)
H, A = "LSU Tigers", "Oklahoma Sooners"


def game(books, home=H, away=A, start="2027-02-19T19:00:00Z", stamp="2027-02-19T14:58:00Z", gid="g"):
    """books: {book: {"h2h": (home, away), "spreads": (home_pt, home, away), "totals": (pt, over, under)}}"""
    bms = []
    for b, mk in books.items():
        ms = []
        if "h2h" in mk:
            ms.append(("h2h", [(home, None, mk["h2h"][0]), (away, None, mk["h2h"][1])]))
        if "spreads" in mk:
            pt, x, y = mk["spreads"]
            ms.append(("spreads", [(home, pt, x), (away, -pt, y)]))
        if "totals" in mk:
            pt, x, y = mk["totals"]
            ms.append(("totals", [("Over", pt, x), ("Under", pt, y)]))
        bms.append({"key": b, "markets": [{"key": k, "last_update": stamp, "outcomes": [
            {"name": n, "price": p, **({} if q is None else {"point": q})} for n, q, p in os]} for k, os in ms]})
    return {"id": gid, "home_team": home, "away_team": away, "commence_time": start, "bookmakers": bms}


def settle(bet, stake, dec, home_runs, away_runs):
    """Grade a bet from its printed text, independent of the scanner's own math."""
    if bet.startswith(("Over", "Under")):
        side, pt = bet.split()
        diff = (home_runs + away_runs - float(pt)) * (1 if side == "Over" else -1)
    else:
        team, last = bet.rsplit(" ", 1)
        diff = (home_runs - away_runs) * (1 if team == H else -1) + (0 if last == "ML" else float(last))
    return stake * (dec - 1) if diff > 0 else 0 if diff == 0 else -stake


def test_every_final_score_matches_the_claims():
    rng, seen = random.Random(1), {"ARB": 0, "SUSPECT": 0, "MIDDLE": 0}
    price = lambda: rng.choice([-1, 1]) * rng.randint(100, 170)
    for _ in range(1500):
        books = {b: {"h2h": (price(), price()), "spreads": (rng.choice([-2.5, -1.5, -1, 1, 1.5, 2.5]), price(), price()),
                     "totals": (rng.choice([10.5, 11, 11.5, 12, 12.5]), price(), price())} for b in ("dk", "fd", "mgm")}
        for o in cb.find_opportunities(game(books), NOW):
            seen[o["kind"]] += 1
            assert o["book_a"] != o["book_b"]
            for h in range(16):
                for a in range(16):
                    if h == a:
                        continue
                    pnl = settle(o["bet_a"], o["stake_a"], o["dec_a"], h, a) + settle(o["bet_b"], o["stake_b"], o["dec_b"], h, a)
                    n = h + a if o["number"] == "total" else h - a
                    if o["low"] == o["high"] == n:
                        assert pnl == 0 and any("whole-number" in f for f in o["flags"])
                        continue
                    assert pnl >= o["worst"] - 1e-9, (o, h, a)
                    if o["low"] < n < o["high"]:
                        assert pnl == pytest.approx(o["both_win"])
                    if o["kind"] == "ARB":
                        assert pnl > 0
    assert min(seen.values()) > 50, seen


def test_run_line_arb_and_sign():
    found = cb.find_opportunities(game({"dk": {"spreads": (-1.5, 130, -160)}, "fd": {"spreads": (-1.5, 100, -115)}}), NOW)
    assert [(o["kind"], o["bet_a"], o["bet_b"]) for o in found] == [("ARB", f"{H} -1.5", f"{A} +1.5")]


def test_moneyline_and_run_line_middle_on_a_one_run_win():
    found = cb.find_opportunities(game({"dk": {"h2h": (-120, 100), "spreads": (-1.5, 160, -200)},
                                        "fd": {"h2h": (-125, 105), "spreads": (-1.5, 105, -130)}}), NOW)
    assert any(o["kind"] == "MIDDLE" and o["bet_a"] == f"{H} ML" and o["bet_b"] == f"{A} +1.5" for o in found)


def test_opposite_favorites_never_leave_a_losing_gap():
    # home -1.5 with away -1.5 loses both on a one-run game either way.
    found = cb.find_opportunities(game({"dk": {"spreads": (-1.5, 160, -200)}, "fd": {"spreads": (1.5, -200, 160)}}), NOW)
    assert not any("-1.5" in o["bet_a"] and "-1.5" in o["bet_b"] for o in found)


def test_filters():
    arb = {"dk": {"totals": (11.5, 110, -140)}, "fd": {"totals": (11.5, -140, 110)}}
    assert cb.find_opportunities(game(arb), NOW)[0]["kind"] == "ARB"
    assert cb.find_opportunities(game(arb, stamp="2027-02-19T14:30:00Z"), NOW) == []
    assert cb.find_opportunities(game(arb, start="2027-02-19T14:00:00Z"), NOW) == []
    assert cb.find_opportunities(game(arb, home="Rutgers Scarlet Knights"), NOW) == []
    assert cb.find_opportunities(game(arb, away="Seton Hall Pirates"), NOW) == []
    big = {"dk": {"totals": (11.5, 150, -180)}, "fd": {"totals": (11.5, -180, 150)}}
    assert cb.find_opportunities(game(big), NOW)[0]["kind"] == "SUSPECT"


def test_doubleheader_flag_replay_and_log(tmp_path, capsys):
    arb = {"dk": {"totals": (11.5, 110, -140)}, "novig": {"totals": (11.5, -140, 110)}}
    games = [game(arb, gid="1"), game(arb, gid="2", start="2027-02-19T23:00:00Z")]
    f, log = tmp_path / "s.json", str(tmp_path / "log.db")
    f.write_text(json.dumps({"timestamp": "2027-02-19T15:00:00Z", "data": games}))
    cb.main(["replay", str(f), str(f), "--log", log])
    out = capsys.readouterr().out
    assert "doubleheader" in out and "exchange fees" in out
    assert sqlite3.connect(log).execute("SELECT COUNT(*), MAX(scans) FROM opps").fetchone() == (2, 2)
    cb.main(["report", "--log", log])
    assert "ARB: 2 found" in capsys.readouterr().out


ARB = {"dk": {"totals": (11.5, 110, -140)}, "fd": {"totals": (11.5, -140, 110)}}
MID = {"dk": {"h2h": (100, -120), "spreads": (-1.5, 170, -210)}, "fd": {"h2h": (-110, -106), "spreads": (-1.5, 100, -118)}}


@pytest.fixture
def live(monkeypatch, tmp_path):
    """Real database and real alert code; only the odds feed and Discord are faked."""
    from types import SimpleNamespace
    from database.db_manager import get_connection, init_db
    import src.discord_delivery as dd
    import src.odds_api_client as oc
    from src import worker

    db = str(tmp_path / "t.db")
    init_db(db)
    state = SimpleNamespace(conn=get_connection(db), sent=[], fetches=0, events=[], ok=True)

    class Client:
        def __init__(self, **k): self.last_quota = {}
        def get_events(self, key): return state.events, False

    def fetch(key):
        assert key == "baseball_ncaa"
        state.fetches += 1
        return state.events, False, Client()

    def send(url, text, *a, **k):
        state.sent.append((url, text))
        return state.ok

    monkeypatch.setattr(oc, "OddsAPIClient", Client)
    monkeypatch.setattr(oc, "fetch_fallback_game_odds", fetch)
    monkeypatch.setattr(dd, "_send_webhook", send)
    monkeypatch.setenv("ARB_MIDDLE_ONLY", "true")
    monkeypatch.setenv("COLLEGE_BASEBALL_ENABLED", "true")
    cfg = SimpleNamespace(discord_webhook_urls="https://ev", discord_webhook_urls_arb_middle="https://arb",
                          discord_webhook_urls_middle="https://mid", database_path=db,
                          min_confidence_score=40, min_ev_pct=2)
    state.run = lambda: worker._execute_job("college-baseball-scan", state.conn, cfg)
    return state


def soon(books, hours=2, **k):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    return game(books, start=(now + timedelta(hours=hours)).isoformat(), stamp=now.isoformat(), **k)


def test_alerts_reach_discord_once_with_both_bet_sizes(live):
    live.events = [soon(ARB, gid="1"), soon(MID, gid="2")]
    assert live.run()["status"] == "success"
    assert {u for u, _ in live.sent} == {"https://arb", "https://mid"}
    text = dict(live.sent)
    assert "[NCAA Baseball]" in text["https://arb"]
    assert "BET: 1.00u on Over 11.5 @ dk  +  1.00u on Under 11.5 @ fd" in text["https://arb"]
    assert "WORTH IT" in text["https://mid"] and f"u on {H} ML @ dk" in text["https://mid"]
    assert f"u on {A} +1.5 @ fd" in text["https://mid"] and "run-rule" in text["https://mid"]
    live.run()
    assert len(live.sent) == 2


def test_failed_send_is_retried(live):
    live.events, live.ok = [soon(ARB)], False
    live.run()
    live.ok = True
    live.run()
    assert len(live.sent) == 2


def test_no_credits_spent_when_nothing_is_starting(live):
    live.events = [soon(ARB, hours=9)]
    live.run()
    assert live.fetches == 0 and live.sent == []


def test_suspect_lines_are_not_sent(live):
    live.events = [soon({"dk": {"totals": (11.5, 150, -180)}, "fd": {"totals": (11.5, -180, 150)}})]
    live.run()
    assert live.fetches == 1 and live.sent == []


def test_other_leagues_show_both_bet_sizes():
    from src.message_formatter import format_arbitrage_alert, format_middle_alert
    arb = format_arbitrage_alert([{"league": "NFL", "side_a": "OVER", "side_a_book": "dk", "side_a_price": 110,
        "side_a_stake_pct": .49, "side_b": "UNDER", "side_b_book": "fd", "side_b_price": 105, "side_b_stake_pct": .51}])
    assert "BET: 0.98u on OVER @ dk  +  1.02u on UNDER @ fd" in arb
    mid = format_middle_alert([{"league": "NFL", "verdict": "WORTH_IT", "recommended_stake_units": 1.5,
        "over_line": 44.5, "over_sportsbook": "dk", "over_stake_pct": .4, "under_line": 47.5,
        "under_sportsbook": "fd", "under_stake_pct": .6}])
    assert "BET: 0.60u on Over 44.5 @ dk  +  0.90u on Under 47.5 @ fd" in mid


# ── Run rule (10-run mercy) ───────────────────────────────────────

def rl(price_home, price_away, pt=-5.5, ml=(-350, 280)):
    return {"spreads": (pt, price_home, price_away), "h2h": ml}


def one(books, a, b):
    return next(o for o in cb.find_opportunities(game(books), NOW)
                if (o["book_a"], o["book_b"]) == (a, b) and o["low"] == o["high"] == 5.5)


def test_favorite_at_refunding_book_is_a_trap():
    # Home -5.5 refunded at BetRivers while FanDuel grades +5.5 a loss.
    o = one({"betrivers": rl(110, -140), "fanduel": rl(-140, 105)}, "betrivers", "fanduel")
    assert o["kind"] == "TRAP" and o["worst"] > 0 and o["run_rule_ev"] < 0
    assert o["run_rule_worst"] == pytest.approx(-o["stake_b"])
    assert cb.to_shared_schema([o]) == ([], [])


def test_dog_at_refunding_book_helps_but_is_not_called_guaranteed():
    from src.message_formatter import format_arbitrage_alert
    o = one({"fanduel": rl(110, -140), "betrivers": rl(-140, 105)}, "fanduel", "betrivers")
    assert o["kind"] == "ARB" and o["run_rule_ev"] > 0
    assert o["run_rule_worst"] == pytest.approx(-o["stake_a"])   # underdog wins by 10+
    text = format_arbitrage_alert(cb.to_shared_schema([o])[0])
    assert "NOT GUARANTEED" in text and "Guaranteed ROI" not in text and "confirm the rule at betrivers" in text


@pytest.mark.parametrize("fav,dog", [("betmgm", "fanduel"), ("fanduel", "draftkings")])
def test_run_lines_that_settle_everywhere_stay_guaranteed(fav, dog):
    o = one({fav: rl(110, -140), dog: rl(-140, 105)}, fav, dog)
    assert o["kind"] == "ARB" and o["run_rule_ev"] == 0 and o["flags"] == []


def test_totals_over_belongs_at_the_refunding_book():
    side = lambda over, under: {"totals": (12.5, over, under), "h2h": (-150, 130)}
    good = cb.find_opportunities(game({"betmgm": side(106, -140), "fanduel": side(-140, 106)}), NOW)[0]
    bad = cb.find_opportunities(game({"fanduel": side(101, -140), "betmgm": side(-140, 101)}), NOW)[0]
    assert good["kind"] == "ARB" and good["run_rule_worst"] > 0 and "HELPS" in good["flags"][0]
    assert not cb.to_shared_schema([good])[0][0]["not_guaranteed"]
    assert bad["kind"] == "TRAP" and "NOT GUARANTEED" in bad["flags"][0]


def test_run_rule_payouts_match_grading_the_tickets_by_hand():
    for ba in ("fanduel", "betrivers", "betmgm"):
        for bb in ("draftkings", "ballybet", "williamhill_us"):
            for total in (False, True):
                a = {"number": "total" if total else "margin", "line": 12.5 if total else 5.5, "book": ba, "dec": 2.1, "bet": "A x"}
                b = {**a, "book": bb, "dec": 2.05, "bet": "B y"}
                c = 1 / 2.1 + 1 / 2.05
                _, bad, _ = cb.run_rule_effect(a, b, c, (.2, .02))
                va, vb = (cb.RUN_RULE[x][total] == "void" for x in (ba, bb))
                if not va and not vb:
                    assert bad is None
                    continue
                pays = []
                for over_side_won in ((False,) if total else (True, False)):   # an over is final once it is over
                    pa = 0 if va else (1 / 2.1 / c) * (1.1 if over_side_won else -1)
                    pb = 0 if vb else (1 / 2.05 / c) * (-1 if over_side_won else 1.05)
                    pays.append(pa + pb)
                assert bad == pytest.approx(min(pays + ([1 / c - 1] if total else [])))


def test_blowout_chances_follow_the_favorite():
    even, big = cb.blowout_chances({("margin", 0): .5}), cb.blowout_chances({("margin", 5.5): .5})
    away = cb.blowout_chances({("margin", -5.5): .5})
    assert big[0] > even[0] > big[1] and away[1] == pytest.approx(big[0], abs=.02)
    assert cb.blowout_chances({}) is None


def test_run_rule_bonus_does_not_hide_a_clean_arb():
    # FanDuel/DraftKings is a clean arb; FanDuel/BetRivers only looks better because of the bonus.
    books = {"fanduel": rl(110, -140), "draftkings": rl(-140, 100), "betrivers": rl(-140, -103)}
    o = next(o for o in cb.find_opportunities(game(books), NOW) if o["low"] == o["high"] == 5.5)
    assert (o["kind"], o["book_b"], o["flags"]) == ("ARB", "draftkings", [])
