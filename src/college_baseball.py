"""College baseball (NCAA) arbitrage and middle scanner.

Reads The Odds API's ``baseball_ncaa`` moneyline / run line / total prices. In
the worker (COLLEGE_BASEBALL_ENABLED=true) finds go through the same tables,
stake sizing and Discord channels as every other league. The command line below
only writes a private local log.

Every market is reduced to one question, "is a number OVER or UNDER a line?":

* totals: the number is total runs.
* run line and moneyline: the number is the HOME MARGIN (home runs - away runs).
    home at h covers when margin > -h   -> OVER  -h
    away at a covers when margin <  a   -> UNDER  a
    moneyline is the same thing at line 0.

That handles the favorite/underdog sign once, and lets a moneyline pair with a
run line (home ML + away +1.5 both win when the home team wins by exactly 1).

Stakes are split so either bet returns the same amount. With c = the two
implied probabilities added together:
    one bet wins:   1/c - 1        both win:   2/c - 1
A middle breaks even when it hits with probability c - 1. If one bet pushes the
other wins, which beats the worst case. If both bets share a whole-number line
and it lands exactly, both are refunded: no loss, but no arb profit (flagged).

Usage:
    python -m src.college_baseball scan                 # one live scan (uses credits)
    python -m src.college_baseball replay FILE [FILE..] # saved snapshots, no credits
    python -m src.college_baseball report
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

SPORT_KEY = "baseball_ncaa"
DEFAULT_LOG = "data/college_baseball_log.db"
MAX_PRICE_AGE = timedelta(minutes=15)
# Real cross-book arbs are small. Anything bigger is almost always a bad line,
# a mismatched game or a stale price, so it is logged as SUSPECT, not as an arb.
SUSPECT_ROI = 0.08
# Exchanges charge fees that are not in the quoted price.
EXCHANGES = frozenset({"novig", "prophetx", "kalshi", "polymarket"})
# NJ bans bets on its own college teams and on college games played there.
# Neutral-site games in NJ between out-of-state teams can't be seen in the feed.
NJ_TEAMS = ("rutgers", "seton hall", "princeton", "rider ", "monmouth", "njit",
            "fairleigh dickinson", "fdu", "saint peter", "st. peter", "st peter")


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _decimal(american: float) -> float | None:
    if american >= 100:
        return 1 + american / 100
    if american <= -100:
        return 1 + 100 / -american
    return None


def is_nj_game(game: dict) -> bool:
    return any((game.get(k) or "").lower().startswith(NJ_TEAMS) for k in ("home_team", "away_team"))


def legs_from_game(game: dict, now: datetime) -> list[dict]:
    """Flatten one game into OVER/UNDER legs, dropping stale or malformed prices."""
    home, away, legs = game["home_team"], game["away_team"], []
    for bm in game.get("bookmakers", []):
        for m in bm.get("markets", []):
            stamp = m.get("last_update") or bm.get("last_update")
            if not stamp or now - _ts(stamp) > MAX_PRICE_AGE:
                continue
            for o in m.get("outcomes", []):
                name, pt = o.get("name"), o.get("point")
                dec = _decimal(o["price"]) if o.get("price") is not None else None
                if dec is None:
                    continue
                if m["key"] == "totals" and pt is not None and name in ("Over", "Under"):
                    number, side, line, bet = "total", name.upper(), float(pt), f"{name} {pt:g}"
                elif m["key"] == "h2h" and name in (home, away):
                    number, side, line, bet = "margin", "OVER" if name == home else "UNDER", 0.0, f"{name} ML"
                elif m["key"] == "spreads" and pt is not None and name in (home, away):
                    number, bet = "margin", f"{name} {pt:+g}"
                    side, line = ("OVER", -float(pt)) if name == home else ("UNDER", float(pt))
                else:
                    continue
                legs.append({"number": number, "side": side, "line": line + 0.0, "book": bm["key"],
                             "price": o["price"], "dec": dec, "bet": bet})
    return legs


def fair_over(legs: list[dict]) -> dict[tuple, float]:
    """No-vig P(number > line): median over books quoting both sides of the line.
    Whole-number lines can push, so they're skipped (moneyline can't tie)."""
    pairs: dict[tuple, dict] = defaultdict(dict)
    for g in legs:
        if g["line"] % 1 == 0.5 or (g["number"] == "margin" and g["line"] == 0):
            pairs[g["number"], g["line"], g["book"]][g["side"]] = 1 / g["dec"]
    probs = defaultdict(list)
    for (number, line, _), p in pairs.items():
        if len(p) == 2:
            probs[number, line].append(p["OVER"] / (p["OVER"] + p["UNDER"]))
    return {k: median(v) for k, v in probs.items()}


def find_opportunities(game: dict, now: datetime, college: bool = True) -> list[dict]:
    """*college* turns on the NJ filter and the shortened-game warning."""
    if _ts(game["commence_time"]) <= now or (college and is_nj_game(game)):
        return []
    legs, out = legs_from_game(game, now), []
    fair = fair_over(legs)
    best: dict[tuple, list[dict]] = defaultdict(list)
    for g in legs:
        best[g["number"], g["side"], g["line"]].append(g)
    for (number, side, low), overs in best.items():
        if side != "OVER":
            continue
        for (n2, s2, high), unders in best.items():
            # low > high would leave a gap where BOTH bets lose.
            if n2 != number or s2 != "UNDER" or high < low:
                continue
            combos = [(a, b) for a in overs for b in unders if a["book"] != b["book"]]
            if not combos:
                continue
            a, b = max(combos, key=lambda ab: -(1 / ab[0]["dec"] + 1 / ab[1]["dec"]))
            c = 1 / a["dec"] + 1 / b["dec"]
            # A whole number strictly inside the window makes both bets win. Home
            # margin 0 can't be a final score, so it never counts as a hit.
            hits = [k for k in range(math.floor(low) + 1, math.ceil(high)) if not (number == "margin" and k == 0)]
            p = None
            if hits and (number, low) in fair and (number, high) in fair:
                p = max(0.0, fair[number, low] - fair[number, high])
            ev = None if p is None else (1 + p) / c - 1
            if c < 1 - 1e-9:  # exact break-even (+110 / -110) is not an arb
                kind = "SUSPECT" if 1 / c - 1 > SUSPECT_ROI else "ARB"
            elif hits and ev is not None and ev > 0:
                kind = "MIDDLE"
            else:
                continue
            flags = []
            if college and (number == "total" or low != 0 or high != 0):
                flags.append("check run-rule/7-inning settlement at both books")
            if low == high and low % 1 == 0 and not (number == "margin" and low == 0):
                flags.append("whole-number line: refund, not profit, if it lands exactly")
            if {a["book"], b["book"]} & EXCHANGES:
                flags.append("exchange fees not included")
            if game.get("_doubleheader"):
                flags.append("doubleheader: confirm both bets are the same game")
            out.append({
                "id": "|".join([game["id"], number, f"{low:g}", f"{high:g}", a["book"], b["book"]]),
                "kind": kind, "game": f"{game['away_team']} @ {game['home_team']}",
                "start": game["commence_time"], "number": number, "low": low, "high": high,
                "bet_a": a["bet"], "book_a": a["book"], "price_a": a["price"], "dec_a": a["dec"],
                "bet_b": b["bet"], "book_b": b["book"], "price_b": b["price"], "dec_b": b["dec"],
                "stake_a": 1 / a["dec"] / c, "stake_b": 1 / b["dec"] / c,
                "worst": 1 / c - 1, "both_win": 2 / c - 1 if hits else None,
                "hit_prob": p, "ev": ev, "flags": flags,
            })
    return out


def scan_games(games: list[dict], now: datetime, college: bool = True) -> list[dict]:
    starts = defaultdict(list)
    for g in games:
        starts[frozenset((g["home_team"], g["away_team"]))].append(_ts(g["commence_time"]))
    found = []
    for g in games:
        t = _ts(g["commence_time"])
        near = [s for s in starts[frozenset((g["home_team"], g["away_team"]))] if abs(s - t) < timedelta(hours=12)]
        found += find_opportunities({**g, "_doubleheader": len(near) > 1}, now, college)
    return found


def log_opportunities(path: str, found: list[dict], now: datetime) -> int:
    """Record each opportunity once and extend last_seen after. Returns new rows."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS opps (id TEXT PRIMARY KEY, kind TEXT, first_seen TEXT, "
               "last_seen TEXT, scans INTEGER, worst REAL, ev REAL, data TEXT)")
    new = 0
    for o in found:
        t = now.isoformat()
        if db.execute("UPDATE opps SET last_seen=?, scans=scans+1 WHERE id=?", (t, o["id"])).rowcount == 0:
            db.execute("INSERT INTO opps VALUES (?,?,?,?,1,?,?,?)",
                       (o["id"], o["kind"], t, t, o["worst"], o["ev"], json.dumps(o)))
            new += 1
    db.commit()
    db.close()
    return new


def describe(o: dict) -> str:
    s = (f"[{o['kind']}] {o['game']}\n  {o['stake_a']:.1%} on {o['bet_a']} {o['price_a']:+g} ({o['book_a']})"
         f"\n  {o['stake_b']:.1%} on {o['bet_b']} {o['price_b']:+g} ({o['book_b']})\n  one wins: {o['worst']:+.2%}")
    if o["both_win"] is not None:
        s += f", both win: {o['both_win']:+.1%}"
    if o["hit_prob"] is not None:
        s += f", est. chance {o['hit_prob']:.1%}, EV {o['ev']:+.2%}"
    return s + "".join(f"\n  ! {f}" for f in o["flags"])


# ── Worker integration ────────────────────────────────────────────

LEAGUE = "NCAA Baseball"
CREDITS_PER_SCAN = 6      # 3 markets x 2 (more than 10 named books costs double)
SCAN_LEAD = timedelta(hours=4)    # same lead time as the NFL pregame window
MAX_WORST_CASE_LOSS = 0.05        # same cap as src/middling.py


def to_shared_schema(found: list[dict], league: str = LEAGUE, sport: str = "baseball") -> tuple[list[dict], list[dict]]:
    """(arbitrage, middles) in the dict shape the other leagues use. SUSPECT
    finds and middles that risk more than 5% are left out."""
    from src.middling import compute_middle_stake_units

    arbs, middles = [], []
    for o in found:
        base = {"league": league, "sport": sport, "event_id": o["id"].split("|")[0], "matchup": o["game"],
                "event_start_time": o["start"], "player_id": None, "notes": o["flags"],
                "market_type": "game_total" if o["number"] == "total" else "run_line_/_moneyline" if sport == "baseball" else "spread_/_moneyline",
                "player_name": "Game"}
        if o["kind"] == "ARB":
            arbs.append({**base, "group_key": f"ncaabb|{base['event_id']}|{o['number']}|{o['low']:g}|{o['high']:g}",
                         "line": o["low"], "guaranteed_roi_pct": round(o["worst"] * 100, 4),
                         **{f"side_{s}{k}": v for s in "ab" for k, v in {
                             "": o[f"bet_{s}"], "_book": o[f"book_{s}"], "_sportsbook": o[f"book_{s}"],
                             "_price": o[f"price_{s}"], "_decimal_odds": o[f"dec_{s}"],
                             "_stake_pct": round(o[f"stake_{s}"], 6)}.items()}})
        elif o["kind"] == "MIDDLE" and o["worst"] >= -MAX_WORST_CASE_LOSS:
            best, worst = round(o["both_win"] * 100, 4), round(o["worst"] * 100, 4)
            middles.append({**base, "window_width": o["high"] - o["low"], "worst_case_roi_pct": worst,
                            "best_case_roi_pct": best, "hit_probability": round(o["hit_prob"], 6),
                            "hit_probability_confidence": "DEVIGGED", "true_ev_pct": round(o["ev"] * 100, 4),
                            "verdict": "WORTH_IT",
                            "recommended_stake_units": compute_middle_stake_units(o["hit_prob"], best, worst),
                            **{f"{n}_{k}": v for s, n in (("a", "over"), ("b", "under")) for k, v in {
                                "line": o["low"] if s == "a" else o["high"], "bet": o[f"bet_{s}"],
                                "sportsbook": o[f"book_{s}"], "price": o[f"price_{s}"],
                                "decimal_odds": o[f"dec_{s}"], "stake_pct": round(o[f"stake_{s}"], 6)}.items()}})
    return arbs, middles


def run_scan(conn, now: datetime | None = None) -> dict:
    """One worker pass. Same result shape as src.arb_middle_scan.run_scan.

    The schedule lookup is free, so nothing is spent unless a game starts
    within SCAN_LEAD."""
    from database.db_manager import sync_arbitrage_opportunities, sync_middle_opportunities
    from src.odds_api_client import EVENTS_CACHE_TTL_SECONDS, OddsAPIClient, fetch_fallback_game_odds
    from src.odds_api_credits import credit_budget_check, record_client_quota

    now = now or datetime.now(timezone.utc)
    events, _ = OddsAPIClient(max_cache_age=EVENTS_CACHE_TTL_SECONDS).get_events(SPORT_KEY)
    games, skipped = [], None
    if not any(now < _ts(e["commence_time"]) <= now + SCAN_LEAD for e in events):
        skipped = "no college baseball starting soon"
    else:
        ok, why = credit_budget_check(conn, CREDITS_PER_SCAN)
        if ok:
            games, _, client = fetch_fallback_game_odds(SPORT_KEY)
            record_client_quota(conn, client, endpoint=f"/sports/{SPORT_KEY}/odds", job_type="college-baseball-scan")
        else:
            skipped = f"odds budget: {why}"
    arbs, middles = to_shared_schema(scan_games(games, now))
    # An empty list still syncs, so old alerts expire instead of staying active.
    new_arb = set(sync_arbitrage_opportunities(conn, LEAGUE, arbs).get("new_ids", []))
    new_mid = set(sync_middle_opportunities(conn, LEAGUE, middles).get("new_ids", []))
    return {"league": LEAGUE, "games": len(games), "skipped_reason": skipped,
            "arbitrage": {"detected": len(arbs)}, "middles": {"detected": len(middles)},
            "new_arbitrage": [a for a in arbs if a["opportunity_id"] in new_arb],
            "new_middles": [m for m in middles if m["opportunity_id"] in new_mid]}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["scan", "replay", "report"])
    ap.add_argument("files", nargs="*")
    ap.add_argument("--log", default=DEFAULT_LOG)
    args = ap.parse_args(argv)
    if args.command == "report":
        if not Path(args.log).exists():
            print("Nothing logged yet.")
            return
        db = sqlite3.connect(args.log)
        for row in db.execute("SELECT kind, COUNT(*), AVG(worst), AVG(ev), AVG(scans) FROM opps GROUP BY kind"):
            print("{}: {} found, avg one-win result {:+.2%}, avg EV {}, seen in {:.1f} scans".format(
                row[0], row[1], row[2], "n/a" if row[3] is None else f"{row[3]:+.2%}", row[4]))
        return
    if args.command == "scan":
        from src.odds_api_client import fetch_fallback_game_odds
        games, _, _ = fetch_fallback_game_odds(SPORT_KEY)
        batches = [(games, datetime.now(timezone.utc))]
    else:
        # The Odds API historical snapshots: {"timestamp": ..., "data": [games]}
        batches = [(s["data"], _ts(s["timestamp"])) for s in (json.loads(Path(f).read_text()) for f in args.files)]
    for games, now in batches:
        found = scan_games(games, now)
        new = log_opportunities(args.log, found, now)
        print(f"{now:%Y-%m-%d %H:%M} UTC: {len(games)} games, {len(found)} opportunities, {new} new")
        for o in found:
            print(describe(o))


if __name__ == "__main__":
    main()
