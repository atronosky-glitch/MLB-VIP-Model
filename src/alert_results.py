"""Grades the arbs and middles that were actually sent to Discord and posts a
weekly report to the results channel: Mondays at 9 AM Eastern, for the Monday to
Sunday before. If the bot is down then, it posts when it is back.

Scores come from ESPN's public scoreboard: it is free (no odds credits), and The
Odds API has no college baseball scores. ESPN also gives innings played, which is
how a run-rule finish is recognised.

Records assume both sides were bet at the posted price and size. A college game
that ended early without a 10-run lead (weather, or scheduled for 7 innings)
can't be graded safely, so it is listed for a manual check and left out.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from src.college_baseball import RUN_RULE, RUN_RULE_MARGIN, _ts

logger = logging.getLogger(__name__)

ESPN = "https://site.api.espn.com/apis/site/v2/sports/{}/scoreboard"
ESPN_PATH = {"NFL": "football/nfl", "NBA": "basketball/nba", "NCAA Baseball": "baseball/college-baseball"}
EASTERN = ZoneInfo("America/New_York")
POST_HOUR = 9                      # Mondays, Eastern
GAME_LENGTH = timedelta(hours=3)   # don't look for a final before this
GIVE_UP = timedelta(days=4)        # postponed, cancelled or never matched
SHOWN = 10                         # longest list in a report
ARB_UNITS = 2.0                    # same total the alert shows


def _init(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS alert_log (id TEXT PRIMARY KEY, league TEXT, kind TEXT, matchup TEXT, "
                 "start TEXT, legs TEXT, outcome TEXT, profit REAL, score TEXT, reported INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE IF NOT EXISTS alert_results_posts (week TEXT PRIMARY KEY)")
    conn.commit()


def log_sent(conn, league: str, result: dict) -> None:
    """Remember every alert from this pass that really reached Discord."""
    _init(conn)
    for kind, key, table in (("ARB", "new_arbitrage", "arbitrage_opportunities"),
                             ("MIDDLE", "new_middles", "middle_opportunities")):
        for o in result.get(key) or []:
            row = conn.execute(f"SELECT discord_sent FROM {table} WHERE opportunity_id = ?",
                               (o["opportunity_id"],)).fetchone()
            if not row or not row[0]:
                continue  # the send failed; it is logged when a retry succeeds
            if kind == "ARB":
                legs = [{"bet": o[f"side_{s}"], "book": o[f"side_{s}_book"], "dec": o[f"side_{s}_decimal_odds"],
                         "units": ARB_UNITS * o[f"side_{s}_stake_pct"]} for s in "ab"]
            else:
                legs = [{"bet": o[f"{s}_bet"], "book": o[f"{s}_sportsbook"], "dec": o[f"{s}_decimal_odds"],
                         "units": (o.get("recommended_stake_units") or 0) * o[f"{s}_stake_pct"]} for s in ("over", "under")]
            conn.execute("INSERT OR IGNORE INTO alert_log (id, league, kind, matchup, start, legs) VALUES (?,?,?,?,?,?)",
                         (f"{kind}|{o['opportunity_id']}", league, kind, o["matchup"], o["event_start_time"], json.dumps(legs)))
    conn.commit()


def _key(name: str) -> str:
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return "".join(ch for ch in name if ch.isalnum())


def fetch_games(league: str, day: str) -> list[dict]:
    r = requests.get(ESPN.format(ESPN_PATH[league]), params={"dates": day, "limit": 300}, timeout=20)
    r.raise_for_status()
    out = []
    for e in r.json().get("events", []):
        c = e["competitions"][0]
        out.append({"start": _ts(e["date"]), "final": bool(c["status"]["type"].get("completed")) and
                    c["status"]["type"].get("name") == "STATUS_FINAL", "periods": c["status"].get("period") or 0,
                    "teams": {_key(t["team"]["displayName"]): int(t.get("score") or 0) for t in c["competitors"]}})
    return out


def find_game(games: list[dict], away: str, home: str, start: datetime) -> tuple[int, int, int] | None:
    """(home score, away score, periods). One exact team name is enough, since a
    team only plays one game at a time; doubleheaders use the closest start."""
    best = None
    for g in games:
        gap = abs(g["start"] - start)
        if len(g["teams"]) != 2 or gap > timedelta(hours=4) or not {_key(home), _key(away)} & set(g["teams"]):
            continue
        if best is None or gap < best[0]:
            best = (gap, g)
    if best is None or not best[1]["final"]:
        return None
    teams = best[1]["teams"]
    if _key(home) in teams:
        h = teams[_key(home)]
        a = next(v for k, v in teams.items() if k != _key(home))
    else:
        a = teams[_key(away)]
        h = next(v for k, v in teams.items() if k != _key(away))
    return h, a, best[1]["periods"]


def leg_profit(leg: dict, home: str, h: int, a: int, run_rule: bool) -> float:
    """Units won or lost on one ticket. Refunds are 0."""
    bet = leg["bet"]
    first, last = bet.rsplit(" ", 1)
    total = first in ("Over", "Under")
    if total:
        diff = (h + a - float(last)) * (1 if first == "Over" else -1)
    else:
        diff = (h - a) * (1 if first == home else -1) + (0 if last == "ML" else float(last))
    if run_rule and last != "ML" and RUN_RULE.get(leg["book"], ("settle", "settle"))[total] == "void":
        # A refunded total is still graded once it has gone over.
        if not total or h + a <= float(last):
            return 0.0
    return leg["units"] * (leg["dec"] - 1) if diff > 0 else 0.0 if diff == 0 else -leg["units"]


def grade_pending(conn, now: datetime, before: datetime | None = None) -> None:
    cache: dict[tuple, list[dict] | None] = {}
    for r in [dict(x) for x in conn.execute("SELECT * FROM alert_log WHERE outcome IS NULL").fetchall()]:
        start = _ts(r["start"])
        if now < start + GAME_LENGTH or (before and start >= before):
            continue
        day = start.astimezone(EASTERN).strftime("%Y%m%d")
        if (r["league"], day) not in cache:
            try:
                cache[r["league"], day] = fetch_games(r["league"], day)
            except Exception as exc:  # try again on the next pass
                logger.warning("[%s] Could not load scores for %s: %s", r["league"], day, type(exc).__name__)
                cache[r["league"], day] = None
        if cache[r["league"], day] is None:
            continue
        away, home = r["matchup"].split(" @ ", 1)
        final = find_game(cache[r["league"], day], away, home, start)
        if final is None:
            if now > start + GIVE_UP:
                conn.execute("UPDATE alert_log SET outcome='CHECK', score='no final score found' WHERE id=?", (r["id"],))
            continue
        h, a, periods = final
        early = r["league"] == "NCAA Baseball" and periods < 9
        score = f"{a}-{h}" + (f" in {periods}" if early else "")
        if early and abs(h - a) < RUN_RULE_MARGIN:
            conn.execute("UPDATE alert_log SET outcome='CHECK', score=? WHERE id=?", (f"{score}, short game", r["id"]))
            continue
        pnl = [leg_profit(leg, home, h, a, early) for leg in json.loads(r["legs"])]
        outcome = "BOTH" if min(pnl) > 0 else "WIN" if sum(pnl) > 1e-9 else "LOSS" if sum(pnl) < -1e-9 else "PUSH"
        conn.execute("UPDATE alert_log SET outcome=?, profit=?, score=? WHERE id=?", (outcome, sum(pnl), score, r["id"]))
    conn.commit()


ICON = {"BOTH": "\U0001F3AF", "WIN": "\u2705", "PUSH": "\u2796", "LOSS": "\u274C", "CHECK": "\u2753"}


def _line(name: str, rows: list[dict]) -> str:
    n = lambda *o: sum(r["outcome"] in o for r in rows)
    hits = f" | {ICON['BOTH']} {n('BOTH')} both won" if n("BOTH") else ""
    return f"{name}: **{sum(r['profit'] for r in rows):+.2f}u** | {len(rows)} alerts, {n('BOTH', 'WIN')} up, {n('LOSS')} down, {n('PUSH')} even{hits}"


def format_report(new: list[dict], every: list[dict], span: str) -> str:
    kinds = (("ARB", "Arbs"), ("MIDDLE", "Middles"))
    graded = [r for r in new if r["profit"] is not None]
    lines = [f"**\U0001F4C8 Weekly Report: {span}**", ""]
    lines.append(_line("**Total**", graded) if graded else "No graded alerts this week.")
    for league in ESPN_PATH:
        for kind, name in kinds:
            rows = [r for r in graded if (r["league"], r["kind"]) == (league, kind)]
            if rows:
                lines.append(_line(f"{league} {name}", rows))
    for outcome, title in (("BOTH", "Both sides won"), ("CHECK", "Not counted, check your tickets")):
        rows = [r for r in new if r["outcome"] == outcome]
        if rows:
            lines += ["", f"{ICON[outcome]} **{title}**"]
            lines += [f"[{r['league']}] {r['matchup']} ({r['score']})" + (
                f" {r['profit']:+.2f}u" if r["profit"] is not None else "") for r in rows[:SHOWN]]
            if len(rows) > SHOWN:
                lines.append(f"...and {len(rows) - SHOWN} more")
    total = [r for r in every if r["profit"] is not None]
    if total:
        lines += ["", "**All time**"]
        lines += [_line(name, rows) for kind, name in kinds if (rows := [r for r in total if r["kind"] == kind])]
    lines += ["", "_Assumes both sides were bet at the posted price. 1u = your normal bet._"]
    return "\n".join(lines)


def post_weekly(conn, webhook_urls: str, now: datetime | None = None) -> bool:
    """Returns True if a report was posted."""
    from src.discord_delivery import _deliver_chunks

    urls = [u.strip() for u in (webhook_urls or "").split(",") if u.strip()]
    local = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    if not urls or local < monday.replace(hour=POST_HOUR):
        return False
    _init(conn)
    week = monday.date().isoformat()
    if conn.execute("SELECT 1 FROM alert_results_posts WHERE week=?", (week,)).fetchone():
        return False
    grade_pending(conn, local, before=monday)
    every = [dict(x) for x in conn.execute("SELECT * FROM alert_log WHERE outcome IS NOT NULL ORDER BY start").fetchall()]
    new = [r for r in every if not r["reported"]]
    if not new:
        return False
    first, last = monday - timedelta(days=7), monday - timedelta(days=1)
    if _deliver_chunks(format_report(new, every, f"{first:%b} {first.day} to {last:%b} {last.day}"), urls)["errors"]:
        return False  # nothing is marked as reported, so the next pass retries
    conn.executemany("UPDATE alert_log SET reported=1 WHERE id=?", [(r["id"],) for r in new])
    conn.execute("INSERT INTO alert_results_posts VALUES (?)", (week,))
    conn.commit()
    return True
