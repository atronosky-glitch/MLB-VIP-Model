"""Low-cost arbitrage/middle alerts: The Odds API -> Discord, nothing else.

Replaces src.worker when only the Discord alerts matter. No PostgreSQL, website,
SportsGameOdds or Pinnacle feed: one small process and a SQLite file (which remembers what was already sent and how it did). Fetches moneyline, spread/run line and total
prices, and looks for arbs and middles the moment they arrive, so alerts are
never built from an older scan. Player props are NOT covered.

Discord links (Render environment):
    MLB_DISCORD_WEBHOOKS_MIDDLE      NFL/NBA middles
    MLB_DISCORD_WEBHOOKS_ARB_MIDDLE  NFL/NBA arbs
    MLB_DISCORD_WEBHOOKS_CBB         college baseball, both kinds (optional)
    Result_Webhook                   weekly report (optional)

    python -m src.alert_bot          # run forever
    python -m src.alert_bot --once   # one pass, then exit
"""

from __future__ import annotations

import argparse
import copy
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Up to 10 named books cost 3 credits a call; 11 or more cost 6. Kalshi and
# Polymarket are left out: their fees aren't in the quoted price.
BOOKS = "williamhill_us,betrivers,betmgm,draftkings,fanduel,fanatics,hardrockbet,espnbet,novig,prophetx"
# College swaps ProphetX for Bally Bet, whose run-rule refunds matter there.
COLLEGE_BOOKS = BOOKS.replace("prophetx", "ballybet")
CREDITS_PER_SCAN = 3
SCAN_MINUTES = int(os.environ.get("ALERT_SCAN_MINUTES", "15"))
LEAD = timedelta(hours=4)      # start scanning this long before a game
WINDOW = timedelta(hours=24)   # look for prices on games starting within this


@dataclass(frozen=True)
class League:
    name: str
    sport_key: str
    sport: str
    college: bool = False


LEAGUES = (
    League("NFL", "americanfootball_nfl", "football"),
    League("NBA", "basketball_nba", "basketball"),
    League("NCAA Baseball", "baseball_ncaa", "baseball", college=True),
)


def scan_league(conn, league: League, now: datetime | None = None) -> dict:
    """One league, one pass. Same result shape as src.arb_middle_scan.run_scan."""
    from database.db_manager import sync_arbitrage_opportunities, sync_middle_opportunities
    from src.college_baseball import _ts, scan_games, to_shared_schema
    from src.odds_api_client import OddsAPIClient
    from src.odds_api_credits import credit_budget_check, record_client_quota

    now = now or datetime.now(timezone.utc)
    client = OddsAPIClient(max_cache_age=60)
    events, cached = client.get_events(league.sport_key)  # free
    if not cached and getattr(client, "last_quota", None):
        # The free call also reports the credits left. Without this, a low reading
        # would block every scan for good, even after the monthly reset.
        record_client_quota(conn, client, endpoint=f"/sports/{league.sport_key}/events", job_type="alert-bot")
    games, note = [], "no games starting soon"
    if any(now < _ts(e["commence_time"]) <= now + LEAD for e in events):
        ok, note = credit_budget_check(conn, CREDITS_PER_SCAN)
        if ok:
            fmt = "%Y-%m-%dT%H:%M:%SZ"
            games, _ = client.get_odds(
                sport_key=league.sport_key, bookmakers=COLLEGE_BOOKS if league.college else BOOKS, markets="h2h,spreads,totals",
                commence_time_from=now.strftime(fmt), commence_time_to=(now + WINDOW).strftime(fmt))
            record_client_quota(conn, client, endpoint=f"/sports/{league.sport_key}/odds", job_type="alert-bot")
        else:
            logger.warning("[%s] Not scanning, odds credits are low: %s", league.name, note)
    arbs, middles = to_shared_schema(scan_games(games, now, league.college), league.name, league.sport)
    new_arb = set(sync_arbitrage_opportunities(conn, league.name, arbs).get("new_ids", []))
    new_mid = set(sync_middle_opportunities(conn, league.name, middles).get("new_ids", []))
    logger.info("[%s] games=%d arbs=%d middles=%d new=%d (%s)", league.name, len(games), len(arbs),
                len(middles), len(new_arb) + len(new_mid), note)
    return {"arbitrage": {"detected": len(arbs)}, "middles": {"detected": len(middles)},
            "new_arbitrage": [a for a in arbs if a["opportunity_id"] in new_arb],
            "new_middles": [m for m in middles if m["opportunity_id"] in new_mid]}


def run_pass(conn, config) -> None:
    from src.failure_diagnostics import sanitize_message
    from src.alert_results import log_sent, post_weekly
    from src.worker import _deliver_new_opportunity_alerts, _release_undeliverable_claims

    college_url = os.environ.get("MLB_DISCORD_WEBHOOKS_CBB", "").strip()
    for league in LEAGUES:
        try:
            results = {league.name: scan_league(conn, league)}
            to = config
            if league.college and college_url:  # its own channel, for arbs and middles alike
                to = copy.copy(config)
                to.discord_webhook_urls_arb_middle = to.discord_webhook_urls_middle = college_url
            _release_undeliverable_claims(conn, to, results)
            _deliver_new_opportunity_alerts(conn, to, results)
            log_sent(conn, league.name, results[league.name])
        except Exception as exc:  # one league's outage must not stop the others
            logger.error("[%s] pass failed: %s: %s", league.name, type(exc).__name__, sanitize_message(str(exc)))
    try:
        post_weekly(conn, config.results_webhook_url)
    except Exception as exc:
        logger.error("[RESULTS] %s: %s", type(exc).__name__, sanitize_message(str(exc)))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    # Use the SQLite file even if the old PostgreSQL address is still set on
    # the service, and never send anything but arbs and middles.
    os.environ.pop("DATABASE_URL", None)
    os.environ["ARB_MIDDLE_ONLY"] = "true"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from database.db_manager import get_connection, init_db
    from src.production_config import load_config

    config = load_config()
    # With only one of the two channels set up, it gets both kinds of alert.
    arb, middle = config.discord_webhook_urls_arb_middle, config.discord_webhook_urls_middle
    config.discord_webhook_urls_arb_middle, config.discord_webhook_urls_middle = arb or middle, middle or arb
    if not (arb or middle):
        logger.error("No arbitrage or middle Discord webhook is set, so nothing can be sent")
    path = os.environ.get("ALERT_DB_PATH", "data/alerts.db")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    init_db(path)
    conn = get_connection(path)
    while True:
        run_pass(conn, config)
        if args.once:
            return
        time.sleep(SCAN_MINUTES * 60)


if __name__ == "__main__":
    main()
