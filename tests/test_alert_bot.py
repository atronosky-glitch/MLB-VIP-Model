from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import alert_bot
from tests.test_college_baseball import ARB, game


@pytest.fixture
def bot(monkeypatch, tmp_path):
    import src.discord_delivery as dd
    import src.odds_api_client as oc
    st = SimpleNamespace(events={}, calls=[], sent=[], broken=set(), left=None)

    class Client:
        def __init__(self, **k):
            self.last_quota = {} if st.left is None else {"x-requests-remaining": str(st.left), "x-requests-last": "0"}
        def get_events(self, key):
            if key in st.broken:
                raise RuntimeError("feed down")
            return st.events.get(key, []), False
        def get_odds(self, **k):
            st.calls.append(k)
            return st.events[k["sport_key"]], False

    monkeypatch.setattr(oc, "OddsAPIClient", Client)
    monkeypatch.setattr(dd, "_send_webhook", lambda url, text, *a, **k: st.sent.append((url, text)) or True)
    monkeypatch.setenv("DATABASE_URL", "postgresql://old")
    monkeypatch.setenv("ARB_MIDDLE_ONLY", "false")
    monkeypatch.setenv("ALERT_DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("MLB_DISCORD_WEBHOOKS", "https://ev")
    monkeypatch.setenv("MLB_DISCORD_WEBHOOKS_ARB_MIDDLE", "https://arb")
    monkeypatch.setenv("MLB_DISCORD_WEBHOOKS_MIDDLE", "https://mid")
    st.run = lambda: alert_bot.main(["--once"])
    return st


def soon(hours=2, **k):
    now = datetime.now(timezone.utc)
    return game(ARB, start=(now + timedelta(hours=hours)).isoformat(), stamp=now.isoformat(), **k)


def test_alerts_once_across_restarts_and_never_to_ev_channel(bot):
    bot.events = {"americanfootball_nfl": [soon()]}
    bot.run()
    bot.run()
    assert [u for u, _ in bot.sent] == ["https://arb"]
    assert "[NFL]" in bot.sent[0][1] and "BET: 1.00u on Over 11.5 @ dk" in bot.sent[0][1]
    assert "run-rule" not in bot.sent[0][1]


def test_only_pays_for_leagues_with_games_soon(bot):
    bot.events = {"americanfootball_nfl": [soon(hours=30)], "baseball_ncaa": [soon()]}
    bot.run()
    assert [c["sport_key"] for c in bot.calls] == ["baseball_ncaa"]
    books = bot.calls[0]["bookmakers"].split(",")
    assert len(set(books)) == 10 and {"ballybet", "betmgm", "betrivers"} <= set(books)
    assert "run-rule" in bot.sent[0][1]


def test_one_broken_feed_does_not_stop_the_rest(bot):
    bot.events, bot.broken = {"basketball_nba": [soon()]}, {"americanfootball_nfl"}
    bot.run()
    assert "[NBA]" in bot.sent[0][1]


def test_nj_filter_is_college_only(bot):
    bot.events = {"baseball_ncaa": [soon(home="Rutgers Scarlet Knights")]}
    bot.run()
    assert bot.sent == []


def test_leagues():
    assert [l.sport_key for l in alert_bot.LEAGUES] == ["americanfootball_nfl", "basketball_nba", "baseball_ncaa"]
    assert [l.name for l in alert_bot.LEAGUES if l.college] == ["NCAA Baseball"]


@pytest.mark.parametrize("missing,target", [("MLB_DISCORD_WEBHOOKS_ARB_MIDDLE", "https://mid"),
                                            ("MLB_DISCORD_WEBHOOKS_MIDDLE", "https://arb")])
def test_one_channel_gets_both_kinds(bot, monkeypatch, missing, target):
    from tests.test_college_baseball import MID
    monkeypatch.delenv(missing)
    now = datetime.now(timezone.utc)
    mid = game(MID, start=(now + timedelta(hours=2)).isoformat(), stamp=now.isoformat(), gid="2")
    bot.events = {"baseball_ncaa": [soon(gid="1"), mid]}
    bot.run()
    assert [u for u, _ in bot.sent] == [target, target]


def test_bot_restarts_itself_when_monthly_credits_reset(bot):
    bot.events, bot.left = {"americanfootball_nfl": [soon()]}, 50
    bot.run()
    assert bot.calls == []            # too low, so it holds off
    bot.left = 20000
    bot.run()
    assert len(bot.calls) == 1 and len(bot.sent) == 1


def test_each_kind_goes_to_its_own_channel_for_every_league(bot):
    from tests.test_college_baseball import MID
    now = datetime.now(timezone.utc)
    start = (now + timedelta(hours=2)).isoformat()
    for i, league in enumerate(alert_bot.LEAGUES):
        bot.events[league.sport_key] = [soon(gid=f"a{i}"), game(MID, start=start, stamp=now.isoformat(), gid=f"m{i}")]
    bot.run()
    for league in alert_bot.LEAGUES:
        assert {u for u, t in bot.sent if f"[{league.name}]" in t} == {"https://arb", "https://mid"}


def test_college_baseball_gets_its_own_channel(bot, monkeypatch):
    monkeypatch.setenv("MLB_DISCORD_WEBHOOKS_CBB", "https://cbb")
    bot.events = {"baseball_ncaa": [soon(gid="1")], "americanfootball_nfl": [soon(gid="2")]}
    bot.run()
    assert sorted((u, "[NCAA Baseball]" in t) for u, t in bot.sent) == [("https://arb", False), ("https://cbb", True)]
