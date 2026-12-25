"""Background worker for MLB VIP Model automation.

Runs as a persistent process (or one-shot for cron services).
Handles: schedule refresh, morning scan, pregame checks, grading,
closing-price capture, adaptive learning, backup, stale-job recovery.

Usage:
    # Persistent mode (for always-on services)
    python -m src.worker

    # One-shot mode (for cron services — run all due jobs once)
    python -m src.worker --run-once

    # Run a specific job type
    python -m src.worker --job morning-run
    python -m src.worker --job grading
    python -m src.worker --job backup
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from src.production_config import load_config
from src.structured_logging import setup_logging
from database.db_manager import get_connection
from database.connection import DB, get_connection_dialect_name, get_database_url

logger = logging.getLogger(__name__)

# ── API quota alert state (avoid spam) ───────────────────────────
_last_quota_alert_date: str = ""

# ── Configuration ─────────────────────────────────────────────────

WORKER_HEARTBEAT_INTERVAL = 60  # seconds
STALE_JOB_THRESHOLD_MINUTES = 30
GRADING_CHECK_INTERVAL_MINUTES = 15
PREGAME_CHECK_INTERVAL_MINUTES = 10
# NFL/WNBA scheduling-CHECK cadence — how often the worker loop asks "is
# a job due yet". This is deliberately coarser than MLB's, and separate
# from the actual job cadence those checks decide (see
# src/league_schedule.py) — checking every 20-30 min is plenty responsive
# for kickoff/tip-off windows measured in hours, and keeps schedule
# discovery calls (NFL: rate-limited API; WNBA: free but still a network
# call) from firing every worker tick.
NFL_SCHEDULE_CHECK_INTERVAL_MINUTES = 30
# A failed league scan is not re-queued for this long (persistent provider failures).
FAILED_SCAN_RETRY_COOLDOWN_MINUTES = 60
CFB_SCHEDULE_CHECK_INTERVAL_MINUTES = 30
WNBA_SCHEDULE_CHECK_INTERVAL_MINUTES = 20
# MLB's supplemental props check (added 2026-08-22) reads the local
# games table rather than calling a live API, so this interval only
# controls how often that cheap local check runs, not any API cost.
MLB_PROPS_SCHEDULE_CHECK_INTERVAL_MINUTES = 20
# Arbitrage/middle detection only reads odds a normal scan already
# ingested (no API cost), so this can run more often than the
# credit-metered scans above without any budget concern.
ARB_MIDDLE_SCAN_INTERVAL_MINUTES = 15
WEATHER_EDGE_SETTLE_INTERVAL_MINUTES = 360
# Per-customer Polymarket Auto-Bet (2026-09-21): re-evaluates today's
# already-computed Stage 2B opportunities (no extra API cost) against
# every connected, Auto-Bet-enabled customer's own credentials/risk
# settings. Tighter than the arbitrage/middle interval above since a
# customer's queued LIVE orders and fresh-price re-checks are more
# time-sensitive than a display-only opportunity list.
CUSTOMER_AUTOBET_SCAN_INTERVAL_MINUTES = 5

from src.failure_diagnostics import sanitize_message  # noqa: E402
from src.runtime_metrics import (  # noqa: E402
    WORKER_STATE, HeartbeatThread, record_job_outcome, rss_mb, sport_for_job, summarize_result,
)

# ── Arbitrage/middle-only mode ────────────────────────────────────
# The only jobs this mode runs: the odds scans that feed detection, the
# detection/alert job itself, and backups. No college football, EV-pick
# alerts, results posts, grading, Auto-Bet or Weather Edge.
ARB_MIDDLE_ONLY_JOBS = frozenset({
    "morning-run", "pregame-check", "schedule-refresh", "mlb-props-scan",
    "morning-run-nfl", "pregame-check-nfl", "nfl-props-scan",
    "wnba-odds-scan", "wnba-props-scan",
    "college-baseball-scan", "arb-middle-scan", "backup",
})
COLLEGE_BASEBALL_SCAN_INTERVAL_MINUTES = 30


def _college_baseball_enabled() -> bool:
    return os.environ.get("COLLEGE_BASEBALL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _arb_middle_only() -> bool:
    """ARB_MIDDLE_ONLY=true/false. When unset it defaults to ON in
    production, so a missing setting can never re-enable the other alerts."""
    raw = os.environ.get("ARB_MIDDLE_ONLY", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    return os.environ.get("MLB_ENVIRONMENT", "").strip().lower() == "production"


def _job_allowed(job_type: str) -> bool:
    return not _arb_middle_only() or job_type in ARB_MIDDLE_ONLY_JOBS


TZ_NAME = os.environ.get("MLB_SCHEDULER_TIMEZONE", os.environ.get("MLB_TIMEZONE", "America/New_York"))


def _get_tz():
    """Return the configured timezone object."""
    import zoneinfo
    return zoneinfo.ZoneInfo(TZ_NAME)


def _now_local() -> datetime:
    """Return current time in the configured timezone."""
    return datetime.now(_get_tz())


# ── Job locking ───────────────────────────────────────────────────


def _acquire_lock(conn: DB, job_type: str) -> str | None:
    """Attempt to acquire a distributed lock for a job type.

    The SELECT below is a fast-path only — under real concurrency two
    callers can both pass it before either inserts. Correctness comes from
    the partial unique index ``idx_sj_running_lock`` on
    ``scheduled_jobs(job_type) WHERE status='running' AND metadata='worker-lock'``
    (see ``database/db_manager.py::init_db``): a second concurrent INSERT
    for the same job_type violates that constraint and raises, which the
    ``except Exception`` below already turns into "lock not acquired".
    Returns the lock job_id or None if already locked.
    """
    # Fast-path check for an existing running lock of this type
    existing = conn.execute(
        "SELECT 1 FROM scheduled_jobs "
        "WHERE job_type = ? AND status = 'running' AND metadata = 'worker-lock'",
        (job_type,),
    ).fetchone()
    if existing:
        return None

    lock_key = f"{job_type}_{uuid.uuid4().hex[:12]}"
    try:
        conn.execute(
            "INSERT INTO scheduled_jobs (job_id, job_type, status, scheduled_at, metadata) "
            "VALUES (?, ?, 'running', ?, ?)",
            (lock_key, job_type, datetime.now(timezone.utc).isoformat(), "worker-lock"),
        )
        conn.commit()
        return lock_key
    except Exception:
        return None


def _release_lock(conn, lock_key: str) -> None:
    """Release a job lock by marking it completed."""
    try:
        conn.execute(
            "UPDATE scheduled_jobs SET status = 'completed', completed_at = datetime('now') "
            "WHERE job_id = ? AND status = 'running'",
            (lock_key,),
        )
        conn.commit()
    except Exception:
        pass


# ── Heartbeat ─────────────────────────────────────────────────────


def _write_heartbeat(conn) -> None:
    """Write a worker heartbeat to the database (see src/runtime_metrics.py)."""
    from src.runtime_metrics import write_heartbeat
    write_heartbeat(conn)


def _read_heartbeat(conn) -> dict | None:
    """Read the last worker heartbeat."""
    try:
        row = conn.execute(
            "SELECT last_heartbeat, worker_pid FROM worker_heartbeat WHERE id = 1"
        ).fetchone()
        if row:
            return {"last_heartbeat": row["last_heartbeat"], "worker_pid": row["worker_pid"]}
    except Exception:
        pass
    return None


# ── Stale job recovery ────────────────────────────────────────────


def _recover_stale_jobs(conn: DB) -> int:
    """Reset jobs stuck in 'running' for too long."""
    threshold = (datetime.now(timezone.utc) - timedelta(minutes=STALE_JOB_THRESHOLD_MINUTES)).isoformat()
    cursor = conn.execute(
        "UPDATE scheduled_jobs SET status = 'pending', error_message = 'Recovered from stale running state' "
        "WHERE status = 'running' AND started_at < ?",
        (threshold,),
    )
    conn.commit()
    count = cursor.rowcount
    if count:
        logger.info("Recovered %d stale job(s)", count)
    return count


FAILED_JOB_RETENTION_DAYS = 7
STALE_PENDING_HOURS = 24


def _maintenance_cleanup(conn: DB) -> int:
    """Delete old failed jobs, stale pending jobs, and old worker-lock rows.

    Bounds the ``scheduled_jobs`` table so counters and storage don't grow
    without limit. Runs once per day from the worker loop.
    """
    now = datetime.now(timezone.utc)
    failed_cutoff = (now - timedelta(days=FAILED_JOB_RETENTION_DAYS)).strftime("%Y-%m-%d")
    pending_cutoff = (now - timedelta(hours=STALE_PENDING_HOURS)).isoformat()
    total = 0

    cursor = conn.execute(
        "DELETE FROM scheduled_jobs WHERE status = 'failed' AND completed_at IS NOT NULL AND completed_at < ?",
        (failed_cutoff,),
    )
    conn.commit()
    total += cursor.rowcount

    cursor = conn.execute(
        "DELETE FROM scheduled_jobs WHERE status = 'pending' AND scheduled_at IS NOT NULL AND scheduled_at < ?",
        (pending_cutoff,),
    )
    conn.commit()
    total += cursor.rowcount

    cursor = conn.execute(
        "DELETE FROM scheduled_jobs WHERE metadata = 'worker-lock' AND created_at < ?",
        (failed_cutoff,),
    )
    conn.commit()
    total += cursor.rowcount

    if total:
        logger.info("Maintenance cleanup removed %d stale job(s)", total)
    return total


# ── Job execution ─────────────────────────────────────────────────


def _run_morning_scan(config, league: str = "MLB") -> dict:
    """Execute the full morning pipeline for *league*.

    Defaults to MLB, matching current production scheduling (one worker
    service per league, e.g. ``mlb-vip-worker``). A future multi-league
    scheduler can call this per league with its own cadence — NFL runs
    weekly, not daily, so that is a scheduling-policy decision left for
    when a second league is actually put into production, not a data
    engine gap.
    """
    from src.daily_pipeline import run_pipeline, PipelineConfig
    pipeline_config = PipelineConfig(
        output_dir=config.output_dir, live=True,
        challenger_shadow=(league == "MLB"),  # challenger models are MLB-only research tools
        league=league,
    )
    exit_code = run_pipeline(pipeline_config)
    # EXIT_SUCCESS_NO_RECS (1) means the pipeline ran fine and found zero
    # qualifying opportunities that day — a normal outcome, not a failure.
    # Every other job runner in this file already treats it this way; this
    # one didn't, so a real "no picks today" NFL/MLB run was showing up as
    # a red FAILED job on the Multi-League Health tab.
    return {"status": "success" if exit_code in (0, 1) else "failed", "exit_code": exit_code}


def _initialize_worker_schema(config) -> None:
    """Initialize the complete schema before any worker database activity."""
    from database.connection import describe_database_backend
    from database.db_manager import init_db

    logger.info("DATABASE_BACKEND service=worker %s", describe_database_backend())
    try:
        init_db(config.database_path)
    except Exception as exc:
        logger.exception("Worker database schema initialization failed")
        raise RuntimeError("Worker database schema initialization failed") from exc


def _run_pregame_checks(conn: DB, config) -> dict:
    """Schedule pregame checks for upcoming games."""
    from src.automation import schedule_pregame_checks
    count = schedule_pregame_checks(conn)
    return {"status": "success", "jobs_scheduled": count}


def _run_pregame_scan(conn: DB, config, event_id: str | None = None, league: str = "MLB") -> dict:
    """Run a scheduled pregame pipeline so it records a scan_run.

    Lock is scoped per-league (``pregame-pipeline-{league}``) — a
    long-running MLB pregame pipeline must never block an NFL or WNBA one
    that becomes due at the same time, and vice versa.
    """
    from src.daily_pipeline import run_pipeline, PipelineConfig

    lock_key = _acquire_lock(conn, f"pregame-pipeline-{league}")
    if not lock_key:
        logger.warning("[%s] PREGAME JOB SKIPPED reason=another_pregame_running event_id=%s", league, event_id)
        return {"status": "success", "skipped": True, "reason": "another_pregame_running"}
    started = time.monotonic()
    logger.info("[%s] PREGAME JOB START event_id=%s games_targeted=%s", league, event_id, 1 if event_id else "all")
    try:
        exit_code = run_pipeline(PipelineConfig(
            live=True,
            use_cache=False,
            auto=True,
            output_dir=config.output_dir,
            actionable_only=True,
            lifecycle_snapshot_kind="pregame",
            event_id=event_id,
            challenger_shadow=(league == "MLB"),  # challenger models are MLB-only research tools
            league=league,
        ))
        result = {
            "status": "success" if exit_code in (0, 1) else "failed",
            "exit_code": exit_code,
        }
        logger.info(
            "[%s] PREGAME JOB COMPLETE elapsed=%.1fs event_id=%s games_targeted=%s exit_code=%s",
            league, time.monotonic() - started, event_id, 1 if event_id else "all", exit_code,
        )
        return result
    finally:
        _release_lock(conn, lock_key)


def _run_wnba_odds_scan(config) -> dict:
    """WNBA game-market-only scan (moneyline/spread/total) — a flat,
    cheap 3-credit call regardless of slate size. Never fetches props;
    see _run_wnba_props_scan for that, gated much harder on credits."""
    from src.daily_pipeline import run_pipeline, PipelineConfig
    exit_code = run_pipeline(PipelineConfig(
        output_dir=config.output_dir, live=True, challenger_shadow=False,
        league="WNBA", fetch_props=False,
    ))
    return {"status": "success" if exit_code in (0, 1) else "failed", "exit_code": exit_code}


def _run_wnba_props_scan(config) -> dict:
    """WNBA player-prop scan — the credit-expensive path. Only reached
    when src.league_schedule.wnba_should_fetch_props already said yes
    (checked again against real-time budget inside fetch_and_parse_props
    itself, via src.odds_api_credits.credit_budget_check, as a second
    line of defense against a stale scheduling decision)."""
    from src.daily_pipeline import run_pipeline, PipelineConfig
    exit_code = run_pipeline(PipelineConfig(
        output_dir=config.output_dir, live=True, challenger_shadow=False,
        league="WNBA", fetch_props=True,
    ))
    return {"status": "success" if exit_code in (0, 1) else "failed", "exit_code": exit_code}


def _run_mlb_props_scan(config) -> dict:
    """MLB supplemental Odds-API props scan (added 2026-08-22 — see
    src/mlb_props_parser.py). Unlike WNBA, MLB's primary provider IS
    SportsGameOdds, so this run's SportsGameOdds fetch (unavoidable —
    fetch_props=True only ADDS the Odds-API merge, it doesn't replace the
    primary path) is not free: it costs a genuinely new SportsGameOdds
    call unless another MLB job already refreshed that 15-minute client
    cache (cfg.LIVE_CACHE_TTL_SECONDS) recently. In an active game window
    that's usually true (morning-run/pregame-check jobs already run
    often), but isn't guaranteed — a real, accepted tradeoff, not a free
    lunch, in exchange for reusing the same well-tested scan/qualification
    pipeline instead of building a second one."""
    from src.daily_pipeline import run_pipeline, PipelineConfig
    exit_code = run_pipeline(PipelineConfig(
        output_dir=config.output_dir, live=True, challenger_shadow=False,
        league="MLB", fetch_props=True,
    ))
    return {"status": "success" if exit_code in (0, 1) else "failed", "exit_code": exit_code}


def _run_nfl_props_scan(config) -> dict:
    """NFL supplemental Odds-API props scan — see _run_mlb_props_scan's
    docstring for the SportsGameOdds-cache interaction tradeoff, which
    applies identically here."""
    from src.daily_pipeline import run_pipeline, PipelineConfig
    exit_code = run_pipeline(PipelineConfig(
        output_dir=config.output_dir, live=True, challenger_shadow=False,
        league="NFL", fetch_props=True,
    ))
    return {"status": "success" if exit_code in (0, 1) else "failed", "exit_code": exit_code}


def _run_arb_middle_scan(conn: DB, config) -> dict:
    """Arbitrage/middle detection (2026-09-09) — reads whatever odds a
    normal scan already ingested for each league (zero extra API cost)
    and syncs any opportunities found. Each league's pass is isolated so
    one league's empty/thin data never blocks the others.

    Also the delivery point for real-time Discord alerts (2026-09-10):
    whatever's newly active this pass — arbitrage, middles, and any EV
    picks not yet alerted — gets pushed to Discord right here, since
    this job already runs on a tight interval
    (ARB_MIDDLE_SCAN_INTERVAL_MINUTES) across every league. EV picks,
    arbitrage, and middles each go to their own webhook channel —
    config.discord_webhook_urls (EV), discord_webhook_urls_arb_middle
    (arbitrage), discord_webhook_urls_middle (middles) — with no
    fallback between them, so leaving one unconfigured just means that
    category doesn't alert yet, not that it spills into another
    channel."""
    from src.arb_middle_scan import run_scan

    results: dict[str, dict] = {}
    for league in ("MLB", "NFL", "WNBA"):
        try:
            results[league] = run_scan(conn, league=league)
        except Exception:
            logger.exception("[%s] Arbitrage/middle scan failed", league)
            results[league] = {"error": True}

    if config is not None:
        # run_scan (above) claims every newly-ACTIVE arbitrage/middle
        # opportunity unconditionally, regardless of whether any Discord
        # webhook is configured (see sync_arbitrage_opportunities/
        # sync_middle_opportunities -- the claim is folded into "is this
        # new" for race-safety). If a channel has no webhook configured,
        # that claim must be released again right here, or the
        # opportunity would be permanently stuck looking "already sent"
        # even though nothing was ever delivered -- so it would never
        # alert even after the operator configures that webhook later.
        _release_undeliverable_claims(conn, config, results)

        if (
            getattr(config, "discord_webhook_urls", "")
            or getattr(config, "discord_webhook_urls_arb_middle", "")
            or getattr(config, "discord_webhook_urls_middle", "")
        ):
            _deliver_new_opportunity_alerts(conn, config, results)

    return {"status": "success", "results": results}


def _run_college_baseball_scan(conn: DB, config) -> dict:
    """College baseball: fetch odds, find arbs/middles, alert on new ones."""
    from src.college_baseball import LEAGUE, run_scan

    if not _college_baseball_enabled():
        return {"status": "success", "skipped": True, "reason": "COLLEGE_BASEBALL_ENABLED is not set"}
    results = {LEAGUE: run_scan(conn)}
    _release_undeliverable_claims(conn, config, results)
    _deliver_new_opportunity_alerts(conn, config, results)
    return {"status": "success", "results": results}


def _run_customer_autobet_scan(config) -> dict:
    """Per-customer Polymarket Auto-Bet pass (2026-09-21) -- the real
    production entry point for src/execution/customer_autobet.py.
    Reuses the same qualified Stage 2B opportunities the execution-
    layer scan already computes, then attempts execution for every
    customer with polymarket_connected=1 AND autobet_enabled=1 under
    THEIR OWN decrypted credentials and risk settings. PAPER vs LIVE,
    and (for LIVE) auto-approve-under-cap vs. queue-for-manual-approval,
    are decided per customer inside that module -- this handler is a
    thin dispatch wrapper, matching every other job in this table.
    run_customer_autobet_pass manages its own DB connection (mirroring
    _run_backup/_run_morning_scan's self-contained style below), so no
    conn is threaded through here."""
    from src.execution.customer_autobet import run_customer_autobet_pass

    try:
        result = run_customer_autobet_pass(config)
    except Exception:
        logger.exception("Customer Auto-Bet pass failed")
        return {"status": "failed"}
    return {"status": "success", **result}


def _run_weather_edge_scan(conn: DB, config) -> dict:
    """Weather Edge market scan (analysis + paper trading + optional Discord alert only).

    Off unless WEATHER_EDGE_ENABLED is set: Open-Meteo's free tier is non-commercial, so an
    operator must opt in deliberately. Uses public read-only provider endpoints; no credentials."""
    from src.weather_edge.config import WeatherEdgeConfig
    from src.weather_edge.scanner import run_scan

    cfg = WeatherEdgeConfig.from_env()
    if not cfg.enabled:
        return {"status": "skipped", "reason": "WEATHER_EDGE_ENABLED is not set"}
    try:
        summary = run_scan(conn, cfg)
    except Exception:
        logger.exception("Weather Edge scan failed")
        return {"status": "failed"}
    return {"status": "success" if summary.status != "failed" else "failed", "scan_id": summary.scan_id,
            "signals": summary.signals, "contracts_modeled": summary.contracts_modeled}


def _run_weather_edge_settle(conn: DB, config) -> dict:
    from src.weather_edge.config import WeatherEdgeConfig
    from src.weather_edge.settlement import run_settlement

    if not WeatherEdgeConfig.from_env().enabled:
        return {"status": "skipped", "reason": "WEATHER_EDGE_ENABLED is not set"}
    try:
        out = run_settlement(conn, datetime.now(timezone.utc))
    except Exception:
        logger.exception("Weather Edge settlement failed")
        return {"status": "failed"}
    return {"status": "success", **{k: v for k, v in out.items() if k != "errors"}}


def _release_undeliverable_claims(conn: DB, config, results: dict[str, dict]) -> None:
    """Release the claim run_scan already made (see _run_arb_middle_scan's
    docstring above) for any channel that has no webhook configured --
    for that channel specifically, nothing was or will be attempted, so
    the opportunity must stay reclaimable rather than being silently
    burned. A channel that DOES have a webhook configured is left alone
    here; _deliver_new_opportunity_alerts handles its claim (releasing
    it only if the actual send fails)."""
    from database.db_manager import release_arbitrage_discord_claim, release_middle_discord_claim

    arb_urls = [
        u.strip() for u in getattr(config, "discord_webhook_urls_arb_middle", "").split(",") if u.strip()
    ]
    middle_urls = [
        u.strip() for u in getattr(config, "discord_webhook_urls_middle", "").split(",") if u.strip()
    ]
    for result in results.values():
        if not arb_urls:
            ids = [o["opportunity_id"] for o in (result.get("new_arbitrage") or []) if o.get("opportunity_id")]
            release_arbitrage_discord_claim(conn, ids)
        if not middle_urls:
            ids = [o["opportunity_id"] for o in (result.get("new_middles") or []) if o.get("opportunity_id")]
            release_middle_discord_claim(conn, ids)


def _deliver_new_opportunity_alerts(conn: DB, config, results: dict[str, dict]) -> None:
    """Push new arbitrage opportunities, new middle opportunities, and
    not-yet-alerted EV picks to Discord — each to its own channel. A
    delivery failure here never fails the scan job — the opportunities
    are already synced to the DB either way, so a missed alert just
    means the next 15-minute pass catches up (EV picks are dedup'd so
    they simply retry; arbitrage/middles are dedup'd by their own
    still-ACTIVE status, so a missed one is silent unless it re-expires
    before the retry).

    2026-09-18: result["new_arbitrage"]/["new_middles"] are now already
    the ATOMICALLY CLAIMED set, not just a freshness diff -- see
    database.db_manager.sync_arbitrage_opportunities/sync_middle_
    opportunities, which claim (discord_sent 0->1, checked via rowcount)
    each newly-ACTIVE opportunity as the very same DB operation that
    decides it's new, closing the race window a separate read-then-claim
    step would leave open. This function's only added responsibility is
    releasing that claim (discord_sent back to 0) when the send actually
    fails, so the opportunity is retried next scan instead of stuck
    forever looking "already sent"."""
    from database.db_manager import release_arbitrage_discord_claim, release_middle_discord_claim

    ev_urls = [u.strip() for u in config.discord_webhook_urls.split(",") if u.strip()]
    if _arb_middle_only():
        ev_urls = []
    arb_urls = [
        u.strip() for u in getattr(config, "discord_webhook_urls_arb_middle", "").split(",") if u.strip()
    ]
    middle_urls = [
        u.strip() for u in getattr(config, "discord_webhook_urls_middle", "").split(",") if u.strip()
    ]
    logger.info("[DISCORD] EV webhook configured: %s", "yes" if ev_urls else "no")
    logger.info("[DISCORD] Arbitrage webhook configured: %s", "yes" if arb_urls else "no")
    logger.info("[DISCORD] Middle webhook configured: %s", "yes" if middle_urls else "no")

    if arb_urls or middle_urls:
        from src.discord_delivery import deliver_arbitrage_alerts, deliver_middle_alerts

        for league, result in results.items():
            new_arbs = result.get("new_arbitrage") or []
            arb_detected = (result.get("arbitrage") or {}).get("detected", 0)
            arb_skipped = arb_detected - len(new_arbs)
            if arb_skipped > 0 and arb_urls:
                logger.info(
                    "[DISCORD] Duplicate skipped: %d [%s] arbitrage opportunit(y/ies) already active",
                    arb_skipped, league,
                )
            if new_arbs and arb_urls:
                arb_ids = [o["opportunity_id"] for o in new_arbs if o.get("opportunity_id")]
                try:
                    for opp_id in arb_ids:
                        logger.info("[DISCORD] Sending arbitrage recommendation id=%s", opp_id)
                    arb_result = deliver_arbitrage_alerts(new_arbs, arb_urls)
                    if arb_result.get("errors", 0) == 0:
                        for opp_id in arb_ids:
                            logger.info("[DISCORD] Arbitrage recommendation id=%s delivered successfully", opp_id)
                    else:
                        logger.error("[DISCORD] Delivery failed for arbitrage recommendation id(s)=%s", arb_ids)
                        release_arbitrage_discord_claim(conn, arb_ids)
                except Exception:
                    logger.exception("[%s] Discord arbitrage alert delivery failed", league)
                    release_arbitrage_discord_claim(conn, arb_ids)

            # Only alert middles the model actually judges worth betting
            # (verdict="WORTH_IT", see src/middling.py) -- a
            # NOT_WORTH_IT/UNKNOWN middle is still detected and
            # persisted (so it shows in the dashboard), but pushing it
            # to Discord as if it were an actionable alert would defeat
            # the entire point of estimating true EV.
            new_mids = [m for m in (result.get("new_middles") or []) if m.get("verdict") == "WORTH_IT"]
            mid_detected = (result.get("middles") or {}).get("detected", 0)
            mid_skipped = mid_detected - len(result.get("new_middles") or [])
            if mid_skipped > 0 and middle_urls:
                logger.info(
                    "[DISCORD] Duplicate skipped: %d [%s] middle opportunit(y/ies) already active",
                    mid_skipped, league,
                )
            if new_mids and middle_urls:
                mid_ids = [o["opportunity_id"] for o in new_mids if o.get("opportunity_id")]
                try:
                    for opp_id in mid_ids:
                        logger.info("[DISCORD] Sending middle recommendation id=%s", opp_id)
                    mid_result = deliver_middle_alerts(new_mids, middle_urls)
                    if mid_result.get("errors", 0) == 0:
                        for opp_id in mid_ids:
                            logger.info("[DISCORD] Middle recommendation id=%s delivered successfully", opp_id)
                    else:
                        logger.error("[DISCORD] Delivery failed for middle recommendation id(s)=%s", mid_ids)
                        release_middle_discord_claim(conn, mid_ids)
                except Exception:
                    logger.exception("[%s] Discord middle alert delivery failed", league)
                    release_middle_discord_claim(conn, mid_ids)

    if ev_urls:
        from src.discord_delivery import deliver_new_recommendation_alerts

        try:
            deliver_new_recommendation_alerts(
                config.database_path, ev_urls,
                min_confidence=config.min_confidence_score,
                min_ev_pct=config.min_ev_pct,
            )
        except Exception:
            logger.exception("Discord new-EV-pick alert delivery failed")


def _run_grading(conn: DB, config) -> dict:
    """Catch up grading from verified stored final-stat results."""
    from src.automation import schedule_grading

    catchup = _run_catchup_grading(conn)
    scheduled = schedule_grading(conn)
    return {
        "status": "success",
        **catchup,
        "grading_jobs": scheduled,
    }


def _run_catchup_grading(conn: DB) -> dict:
    """Fetch authoritative results per league, then grade unresolved recommendations.

    Every league's ``ingest_results_for_recommendations`` shares the same
    interface (``src/sports/<league>.py::get_settlement_module()``), so
    unresolved recommendations are grouped by their ``league`` column and
    each group is routed to its own verified results source (MLB StatsAPI,
    ESPN NFL, ESPN WNBA). A league with no settlement module is skipped
    rather than guessed.

    Each league's ingest runs inside its own try/except: a result-source
    outage or API exhaustion for one league (e.g. WNBA hitting its
    monthly credit ceiling) must never prevent MLB/NFL's ingest — or the
    grading passes below, which cover every league at once — from
    running. A single unhandled exception here previously meant one
    league's failure could silently stop grading for all three.
    """
    from database.db_manager import get_unsettled_recommendations
    from src.automatic_grading import grade_available_recommendations, grade_available_game_recommendations
    from src.sports import get_league

    unresolved = get_unsettled_recommendations(conn)
    by_league: dict[str, list] = {}
    for rec in unresolved:
        by_league.setdefault(rec.get("league") or "MLB", []).append(rec)

    results_by_league: dict[str, dict] = {}
    for league, recs in by_league.items():
        try:
            settlement_module = get_league(league).get_settlement_module()
        except ValueError:
            settlement_module = None
        if settlement_module is None:
            results_by_league[league] = {"skipped": True, "recommendations": len(recs)}
            continue
        try:
            results_by_league[league] = settlement_module.ingest_results_for_recommendations(conn, recs)
        except Exception:
            logger.exception("[%s] Result ingestion failed — other leagues continue", league)
            results_by_league[league] = {"error": True, "recommendations": len(recs)}

    try:
        result = grade_available_recommendations(conn)
    except Exception:
        logger.exception("Player-prop grading pass failed")
        result = {"graded": 0, "error": True}
    try:
        game_result = grade_available_game_recommendations(conn)
    except Exception:
        logger.exception("Game-market grading pass failed")
        game_result = {"graded": 0, "error": True}

    combined = {"results": results_by_league, "grading": result, "game_grading": game_result}
    total_facts_saved = sum(r.get("facts_saved", 0) for r in results_by_league.values())
    if result.get("graded") or game_result.get("graded") or total_facts_saved:
        logger.info("Automatic grading catch-up: %s", combined)
    return combined


def _run_backup(config) -> dict:
    """Create a database backup.

    ``backup_database`` uses the SQLite online-backup API and only makes
    sense for the local SQLite database. Production runs PostgreSQL
    (``DATABASE_URL`` set), which Render backs up externally — calling
    the SQLite backup path there would silently create an empty file at
    ``config.database_path`` (a stale SQLite default, not the real
    production data) and report false success.
    """
    if get_database_url():
        logger.info("Skipping SQLite backup: PostgreSQL backups are managed externally")
        return {"status": "skipped", "reason": "postgresql_managed_externally"}

    from src.backup_database import backup_database
    backup_dir = os.environ.get("MLB_BACKUP_DIR", "backups")
    backup_path = backup_database(
        db_path=config.database_path,
        backup_dir=backup_dir,
        retention_count=config.backup_retention_count,
        compress=config.backup_compression,
    )
    return {"status": "success", "backup_path": str(backup_path)}


def _run_adaptive_learning(conn: DB, config) -> dict:
    """Collect adaptive learning data."""
    try:
        from src.adaptive_learning import AdaptiveLearningEngine
        engine = AdaptiveLearningEngine(db_path=config.database_path)
        engine.collect_observations(conn)
        return {"status": "success"}
    except Exception as e:
        return {"status": "skipped", "reason": str(e)}


def _run_health_check(config) -> dict:
    """Run health checks."""
    from src.health_check import run_health_checks
    report = run_health_checks(
        db_path=config.database_path,
        api_key=config.api_key,
        output_dir=config.output_dir,
        freshness_threshold=config.freshness_threshold_seconds,
        environment=config.environment,
        timezone_name=config.timezone,
        backup_dir=config.backup_dir,
        scheduler_enabled=config.scheduler_enabled,
        scheduling_pregame_interval_minutes=config.scheduling_pregame_interval_minutes,
    )
    return {"status": report.overall_status, "report": report.to_dict()}


def _run_test_mlb_discord(config) -> dict:
    """2026-09-19 (operator request): a real, triggerable production
    connectivity test for MLB_DISCORD_WEBHOOKS specifically -- queue a
    'test-mlb-discord' job and this runs on the actual worker process,
    reading the actual production config, so it answers "is this env
    var really working right now" directly rather than via inference
    from job/DB history. See src/discord_delivery.py::
    test_mlb_discord_connection for what it actually does (sends the
    literal text "MLB Discord connection test", never touches dedup
    state, never logs the webhook URL)."""
    from src.discord_delivery import test_mlb_discord_connection
    result = test_mlb_discord_connection(config)
    return {"status": "success", **result}


def _run_replay_arbitrage_delivery(config) -> dict:
    """2026-09-19 (operator request): live end-to-end verification found
    EV-pick and middle Discord delivery both actually succeeding for
    real opportunities, but zero arbitrage opportunities have EVER been
    delivered (0 of 935 all-time rows). Queue a 'replay-arbitrage-
    delivery' job to replay ONLY the Discord-delivery portion of the
    real pipeline for the single most recent real, active,
    not-yet-claimed arbitrage opportunity -- see
    src/discord_delivery.py::replay_most_recent_arbitrage_delivery for
    what it actually does (real claim/send/release functions, no
    fabricated data, dedup preserved either way)."""
    from src.discord_delivery import replay_most_recent_arbitrage_delivery
    result = replay_most_recent_arbitrage_delivery(config)
    return {"status": "success", **result}


def _run_daily_results_summary(conn: DB, config) -> dict:
    """2026-09-21 (operator request): end-of-day record+profit summary
    to the dedicated Results Discord channel -- see
    src/discord_delivery.py::deliver_daily_results_summary. Computes
    "today" as midnight in the configured local timezone (the same
    _now_local()/TZ_NAME this module's other daily scheduling already
    uses), converted to UTC for the DB query."""
    from src.discord_delivery import deliver_daily_results_summary
    now_local = _now_local()
    today_midnight_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_iso = today_midnight_local.astimezone(timezone.utc).isoformat()
    date_label = now_local.strftime("%Y-%m-%d")
    result = deliver_daily_results_summary(config, today_start_iso=today_start_iso, date_label=date_label)
    return {"status": "success", **result}


# ── API quota alerts ──────────────────────────────────────────────


def _check_api_quota_and_alert(conn: DB, config) -> None:
    """Check API quota usage and send a Discord alert if running low or key has failed.

    Only sends one alert per day to avoid spam.
    """
    global _last_quota_alert_date
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _last_quota_alert_date == today:
        return  # already alerted today

    try:
        # Check quota from api_usage table
        from src.api_usage import check_quota_warning, USAGE_TABLE
        quota = check_quota_warning(conn, daily_limit=1000.0, warn_pct=80.0)
        messages = []

        if quota:
            messages.append(
                f"**API Quota Warning**\n"
                f"Usage: {quota['used']:.0f}/{quota['limit']:.0f} ({quota['pct']}%)\n"
                f"Key will need renewal soon."
            )

        # Check for 401/403 responses indicating a dead key
        failed = conn.execute(f"""
            SELECT COUNT(*) as cnt FROM {USAGE_TABLE}
            WHERE request_timestamp LIKE '{today}%'
            AND http_status IN (401, 403)
        """).fetchone()
        if failed and failed[0] > 0:
            messages.append(
                f"**API Key Failure**\n"
                f"{failed[0]} requests returned HTTP 401/403 today.\n"
                f"The API key may be invalid or out of credits."
            )

        if not messages:
            return

        alert_text = "\n\n".join(messages)

        # Send to all configured Discord webhooks
        if config.discord_webhook_urls and not _arb_middle_only():
            from src.discord_delivery import send_webhook_message
            urls = [u.strip() for u in config.discord_webhook_urls.split(",") if u.strip()]
            for url in urls:
                send_webhook_message(url, alert_text, embed_color=0xFF0000)
            logger.warning("API quota alert sent to Discord: %s", alert_text[:120])
        else:
            logger.warning("API quota alert (no Discord configured): %s", alert_text[:120])

        _last_quota_alert_date = today
    except Exception as e:
        logger.debug("Quota check skipped: %s", e)


# ── Job dispatcher ────────────────────────────────────────────────


def _execute_job(job_type: str, conn: DB, config, event_id: str | None = None) -> dict:
    """Dispatch and execute a single job.

    NFL/WNBA job types are separate entries rather than a league
    parameter on the shared ones — each league's cadence and credit
    profile is different enough (see src/league_schedule.py) that
    keeping them distinct in scheduled_jobs makes the job history/logs
    self-explanatory without needing to inspect metadata.
    """
    if not _job_allowed(job_type):
        # Also covers jobs left queued in the database from before.
        return {"status": "success", "skipped": True, "reason": "ARB_MIDDLE_ONLY"}
    dispatch = {
        "morning-run": lambda: _run_morning_scan(config),
        "pregame-check": lambda: _run_pregame_scan(conn, config, event_id),
        "morning-run-nfl": lambda: _run_morning_scan(config, league="NFL"),
        "pregame-check-nfl": lambda: _run_pregame_scan(conn, config, event_id, league="NFL"),
        "morning-run-cfb": lambda: _run_morning_scan(config, league="NCAAF"),
        "pregame-check-cfb": lambda: _run_pregame_scan(conn, config, event_id, league="NCAAF"),
        "wnba-odds-scan": lambda: _run_wnba_odds_scan(config),
        "wnba-props-scan": lambda: _run_wnba_props_scan(config),
        "mlb-props-scan": lambda: _run_mlb_props_scan(config),
        "nfl-props-scan": lambda: _run_nfl_props_scan(config),
        "college-baseball-scan": lambda: _run_college_baseball_scan(conn, config),
        "arb-middle-scan": lambda: _run_arb_middle_scan(conn, config),
        "weather-edge-scan": lambda: _run_weather_edge_scan(conn, config),
        "weather-edge-settle": lambda: _run_weather_edge_settle(conn, config),
        "customer-autobet-scan": lambda: _run_customer_autobet_scan(config),
        "grading": lambda: _run_grading(conn, config),
        "backup": lambda: _run_backup(config),
        "adaptive-learning": lambda: _run_adaptive_learning(conn, config),
        "health-check": lambda: _run_health_check(config),
        "schedule-refresh": lambda: _run_pregame_checks(conn, config),
        "test-mlb-discord": lambda: _run_test_mlb_discord(config),
        "replay-arbitrage-delivery": lambda: _run_replay_arbitrage_delivery(config),
        "daily-results-summary": lambda: _run_daily_results_summary(conn, config),
    }
    handler = dispatch.get(job_type)
    if not handler:
        return {"status": "skipped", "reason": f"Unknown job type: {job_type}"}
    return handler()


# ── Scheduler loop ────────────────────────────────────────────────


def _process_pending_jobs(conn: DB, config) -> int:
    """Find and execute all due pending jobs. Returns count executed.

    Jobs scheduled for a future time are skipped until their scheduled_at
    has been reached. Jobs with no scheduled_at run immediately.
    """
    from src.automation import get_pending_jobs, update_job_status
    pending = get_pending_jobs(conn)
    executed = 0
    now = datetime.now(timezone.utc)

    for job in pending:
        job_id = job["job_id"]
        job_type = job["job_type"]

        # Only run jobs whose scheduled time has been reached.
        scheduled_at = job.get("scheduled_at")
        if scheduled_at:
            try:
                sched_dt = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
                if sched_dt.tzinfo is None:
                    sched_dt = sched_dt.replace(tzinfo=timezone.utc)
                if sched_dt > now:
                    continue
            except (ValueError, TypeError):
                pass  # Unparseable schedule → treat as due

        # Try to acquire lock
        lock_key = _acquire_lock(conn, f"exec_{job_id}")
        if not lock_key:
            continue

        sport = sport_for_job(job_type)
        rss_before = rss_mb()
        started_mono = time.monotonic()
        WORKER_STATE.start_job(job_type)
        logger.info("JOB_START job=%s run_id=%s sport=%s rss_mb=%s", job_type, job_id, sport, rss_before)
        outcome_status, outcome_summary, outcome_error = "error", {}, None
        try:
            update_job_status(conn, job_id, "running")

            result = _execute_job(job_type, conn, config, job.get("event_id"))
            outcome_status = str(result.get("status", "unknown"))
            outcome_summary = summarize_result(result)
            if outcome_status != "success":
                outcome_error = str(result)

            ts = datetime.now(timezone.utc).isoformat()
            if result.get("status") == "success":
                try:
                    metadata_json = json.dumps(result, default=str)
                except (TypeError, ValueError):
                    metadata_json = None
                conn.execute(
                    "UPDATE scheduled_jobs SET status = 'completed', completed_at = ?, metadata = ? WHERE job_id = ?",
                    (ts, metadata_json, job_id),
                )
                conn.commit()
            else:
                conn.execute(
                    "UPDATE scheduled_jobs SET status = 'failed', error_message = ?, completed_at = ? WHERE job_id = ?",
                    (str(result), ts, job_id),
                )
                conn.commit()
            executed += 1

        except Exception as e:
            logger.error("Job %s failed: %s", job_id[:8], type(e).__name__)
            outcome_status, outcome_error = "error", f"{type(e).__name__}: {e}"
            ts = datetime.now(timezone.utc).isoformat()
            try:
                conn.rollback()   # a failed statement leaves a PostgreSQL transaction aborted
            except Exception:
                pass
            try:
                conn.execute(
                    "UPDATE scheduled_jobs SET status = 'failed', error_message = ?, completed_at = ? WHERE job_id = ?",
                    (sanitize_message(str(e)), ts, job_id),
                )
                conn.commit()
            except Exception:
                pass
        finally:
            _release_lock(conn, lock_key)
            WORKER_STATE.end_job()
            rss_after = rss_mb()
            logger.info(
                "JOB_END job=%s run_id=%s sport=%s status=%s duration_s=%.1f rss_before_mb=%s rss_after_mb=%s "
                "rss_delta_mb=%s summary=%s error=%s",
                job_type, job_id, sport, outcome_status, time.monotonic() - started_mono, rss_before, rss_after,
                (round(rss_after - rss_before, 1) if rss_before is not None and rss_after is not None else None),
                outcome_summary, sanitize_message(outcome_error or "", 200) or None,
            )
            record_job_outcome(conn, job_type, outcome_status == "success", outcome_error)

    return executed


def _discover_nfl_game_times() -> list:
    """Discover today's/upcoming NFL kickoff times via the same
    SportsGameOdds client/cache MLB and NFL scans already use — no extra
    rate cost beyond what a normal scan would incur, since the client's
    own disk cache absorbs repeated calls inside its TTL. Real schedule,
    never a day-of-week assumption — see src/league_schedule.py.

    There is no "date" query parameter on this API (verified live
    2026-08-20 — see SportsGameOddsClient.get_events's docstring);
    without an explicit startsAfter/startsBefore window the API returns
    an arbitrary default page, not "this week's games". A 9-day window
    (1 day back, 8 ahead) is wide enough to always see the full current
    NFL week regardless of which day this check runs on.

    On a real SportsGameOdds 429 (quota/rate-limit — confirmed live in
    production 2026-08-2x, the underlying cause of NFL scheduling going
    silent for days since an empty return here means _check_and_schedule_nfl
    never queues a job at all) falls back to The Odds API's free /events
    endpoint (0 credits), the same already-integrated provider
    src/sports/nfl.py's ODDS_API_SPORT_KEY / fetch_game_odds_via_odds_api
    quota-exhaustion fallback uses for game odds, and the identical
    "except requests.exceptions.HTTPError, check status == 429" pattern
    src/daily_pipeline.py already uses there — not a new architecture.
    Any other exception (network error, parse error, non-429 HTTP error)
    still degrades to "no games discovered" rather than raising, same as
    before.
    """
    import requests
    from src.api_client import SportsGameOddsClient
    from src.league_schedule import extract_game_start_times
    now = _now_local().astimezone(timezone.utc)
    try:
        client = SportsGameOddsClient(max_cache_age=900.0)
        data, _from_cache = client.get_events(
            league="NFL", odds_available=False,
            starts_after=(now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            starts_before=(now + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        events = data.get("data", data.get("events", [])) or []
        return extract_game_start_times(events)
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status != 429:
            logger.warning("[NFL] Could not discover game schedule", exc_info=True)
            return []
        logger.warning(
            "[NFL] SportsGameOdds returned 429 (quota/rate-limit) — "
            "falling back to The Odds API for schedule discovery"
        )
        try:
            from src.odds_api_client import OddsAPIClient, OddsAPIKeyError, EVENTS_CACHE_TTL_SECONDS
            from src.sports.nfl import ODDS_API_SPORT_KEY
            fb_client = OddsAPIClient(max_cache_age=EVENTS_CACHE_TTL_SECONDS)
            fb_events, _from_cache = fb_client.get_events(sport_key=ODDS_API_SPORT_KEY)
            return extract_game_start_times(fb_events)
        except OddsAPIKeyError:
            return []  # no Odds API key configured — silently unavailable, not an error
        except Exception:
            logger.warning("[NFL] Odds API fallback also failed", exc_info=True)
            return []
    except Exception:
        logger.warning("[NFL] Could not discover game schedule", exc_info=True)
        return []


def _discover_cfb_game_times() -> list:
    """Discover today's/upcoming CFB kickoff times — identical shape to
    _discover_nfl_game_times (same SportsGameOdds client/cache, same
    429-to-Odds-API fallback pattern), just leagueID="NCAAF" and an
    8-day-ahead window wide enough to always see the current CFB week's
    Tuesday-through-Saturday slate regardless of which day this runs."""
    import requests
    from src.api_client import SportsGameOddsClient
    from src.league_schedule import extract_game_start_times
    now = _now_local().astimezone(timezone.utc)
    try:
        client = SportsGameOddsClient(max_cache_age=900.0)
        data, _from_cache = client.get_events(
            league="NCAAF", odds_available=False,
            starts_after=(now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            starts_before=(now + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        events = data.get("data", data.get("events", [])) or []
        return extract_game_start_times(events)
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status != 429:
            logger.warning("[CFB] Could not discover game schedule", exc_info=True)
            return []
        logger.warning(
            "[CFB] SportsGameOdds returned 429 (quota/rate-limit) — "
            "falling back to The Odds API for schedule discovery"
        )
        try:
            from src.odds_api_client import OddsAPIClient, OddsAPIKeyError, EVENTS_CACHE_TTL_SECONDS
            from src.sports.cfb import ODDS_API_SPORT_KEY
            fb_client = OddsAPIClient(max_cache_age=EVENTS_CACHE_TTL_SECONDS)
            fb_events, _from_cache = fb_client.get_events(sport_key=ODDS_API_SPORT_KEY)
            return extract_game_start_times(fb_events)
        except OddsAPIKeyError:
            return []  # no Odds API key configured — silently unavailable, not an error
        except Exception:
            logger.warning("[CFB] Odds API fallback also failed", exc_info=True)
            return []
    except Exception:
        logger.warning("[CFB] Could not discover game schedule", exc_info=True)
        return []


def _discover_wnba_game_times() -> list:
    """Discover today's/upcoming WNBA game times via the FREE /events
    endpoint (0 credits, confirmed live — see src/odds_api_client.py) —
    safe to call often regardless of the monthly credit budget.

    get_events() takes no time-varying params, so without an explicit
    max_cache_age the client's cache would serve the same frozen
    response forever after the first real call (see EVENTS_CACHE_TTL_SECONDS's
    docstring — a real bug found and fixed 2026-08-22, reproduced locally
    with a 2-day-stale cache file still being served unconditionally)."""
    from src.odds_api_client import OddsAPIClient, OddsAPIKeyError, EVENTS_CACHE_TTL_SECONDS
    from src.league_schedule import extract_game_start_times
    try:
        client = OddsAPIClient(max_cache_age=EVENTS_CACHE_TTL_SECONDS)
        events, _from_cache = client.get_events()
        return extract_game_start_times(events)
    except OddsAPIKeyError:
        return []  # no WNBA key configured — silently unavailable, not an error
    except Exception:
        logger.warning("[WNBA] Could not discover game schedule", exc_info=True)
        return []


def _get_last_completed_job_at(conn: DB, job_type: str):
    """Most recent completion time for a job_type, or None. Backs the
    "last_fetch"/"last_check" inputs src/league_schedule.py's decision
    functions need — persisted in scheduled_jobs so it survives worker
    restarts and works identically in one-shot (cron) mode.
    """
    row = conn.execute(
        "SELECT completed_at FROM scheduled_jobs "
        "WHERE job_type = ? AND status = 'completed' AND completed_at IS NOT NULL "
        "ORDER BY completed_at DESC LIMIT 1",
        (job_type,),
    ).fetchone()
    if not row or not row["completed_at"]:
        return None
    try:
        dt = datetime.fromisoformat(row["completed_at"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _create_job_if_not_queued(conn: DB, job_type: str, failure_cooldown_minutes: int = 0) -> str | None:
    """Create *job_type* unless one is already pending or running —
    prevents a scheduling check that fires every loop tick from queuing
    the same job repeatedly while the prior one is still in flight.

    *failure_cooldown_minutes* > 0 additionally refuses to queue a new job
    while the MOST RECENT job of this type FAILED less than that long ago
    (launch audit 2026-09-24): without it a scan failing for a persistent
    reason (e.g. an exhausted provider quota) is re-queued on every
    scheduling check forever, burning provider requests."""
    if not _job_allowed(job_type):
        return None
    existing = conn.execute(
        "SELECT 1 FROM scheduled_jobs WHERE job_type = ? AND status IN ('pending','running') LIMIT 1",
        (job_type,),
    ).fetchone()
    if existing:
        return None
    if failure_cooldown_minutes > 0:
        latest = conn.execute(
            "SELECT status, completed_at FROM scheduled_jobs WHERE job_type = ? ORDER BY created_at DESC LIMIT 1",
            (job_type,),
        ).fetchone()
        if latest and latest["status"] == "failed" and latest["completed_at"]:
            try:
                done = datetime.fromisoformat(str(latest["completed_at"]).replace("Z", "+00:00"))
                if done.tzinfo is None:
                    done = done.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - done) < timedelta(minutes=failure_cooldown_minutes):
                    return None
            except ValueError:
                pass
    from src.automation import create_job
    return create_job(conn, job_type=job_type, scheduled_at=datetime.now(timezone.utc).isoformat())


def _check_and_schedule_nfl(conn: DB) -> None:
    """NFL: daily scan + pregame tracking, but only on actual game days
    and around actual kickoff times — see src/league_schedule.py. Skips
    entirely (no API calls beyond the cheap, cached schedule discovery)
    on the many NFL-week days with no games at all.
    """
    from src.league_schedule import nfl_should_run_daily_scan, nfl_should_run_pregame_check

    now = _now_local()
    game_times = _discover_nfl_game_times()
    if not game_times:
        return

    last_scan = _get_last_completed_job_at(conn, "morning-run-nfl")
    already_ran_today = bool(
        last_scan and last_scan.astimezone(now.tzinfo).date() == now.date()
    )
    scan_decision = nfl_should_run_daily_scan(now, game_times, already_ran_today)
    if scan_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "morning-run-nfl", failure_cooldown_minutes=FAILED_SCAN_RETRY_COOLDOWN_MINUTES)
        if job_id:
            logger.info("[NFL] Scheduled daily scan: %s (%s)", job_id[:8], scan_decision.reason)

    pregame_decision = nfl_should_run_pregame_check(now, game_times)
    if pregame_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "pregame-check-nfl", failure_cooldown_minutes=FAILED_SCAN_RETRY_COOLDOWN_MINUTES)
        if job_id:
            logger.info("[NFL] Scheduled pregame check: %s (%s)", job_id[:8], pregame_decision.reason)

    # Supplemental Odds-API props (added 2026-08-22 — see
    # src/nfl_props_parser.py), reusing the kickoff times already
    # discovered above so this adds no extra SportsGameOdds API cost.
    from src.league_schedule import nfl_should_fetch_props
    from src.odds_api_credits import get_latest_credit_status

    try:
        status = get_latest_credit_status(conn)
    except Exception:
        status = None
    credits_remaining = status.get("requests_remaining") if status else None

    last_props = _get_last_completed_job_at(conn, "nfl-props-scan")
    props_decision = nfl_should_fetch_props(now, game_times, last_props, credits_remaining)
    if props_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "nfl-props-scan")
        if job_id:
            logger.info("[NFL] Scheduled props scan: %s (%s)", job_id[:8], props_decision.reason)


def _check_and_schedule_cfb(conn: DB) -> None:
    """CFB: daily scan + pregame tracking, same policy as NFL's own
    scheduling — but no props branch at all, since CFB has no player
    props (see src/sports/cfb.py's module docstring)."""
    if not _job_allowed("morning-run-cfb"):
        return
    from src.league_schedule import cfb_should_run_daily_scan, cfb_should_run_pregame_check

    now = _now_local()
    game_times = _discover_cfb_game_times()
    if not game_times:
        return

    last_scan = _get_last_completed_job_at(conn, "morning-run-cfb")
    already_ran_today = bool(
        last_scan and last_scan.astimezone(now.tzinfo).date() == now.date()
    )
    scan_decision = cfb_should_run_daily_scan(now, game_times, already_ran_today)
    if scan_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "morning-run-cfb", failure_cooldown_minutes=FAILED_SCAN_RETRY_COOLDOWN_MINUTES)
        if job_id:
            logger.info("[CFB] Scheduled daily scan: %s (%s)", job_id[:8], scan_decision.reason)

    pregame_decision = cfb_should_run_pregame_check(now, game_times)
    if pregame_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "pregame-check-cfb", failure_cooldown_minutes=FAILED_SCAN_RETRY_COOLDOWN_MINUTES)
        if job_id:
            logger.info("[CFB] Scheduled pregame check: %s (%s)", job_id[:8], pregame_decision.reason)


def _mlb_game_times_from_db(conn: DB) -> list:
    """MLB's own upcoming game times, read from the local ``games`` table
    rather than a new live API call — that table is already populated by
    the daily morning SportsGameOdds ingest, so this costs nothing extra
    against either provider's budget (unlike NFL's/WNBA's discovery,
    which needs a live call since MLB has no per-tick discovery step of
    its own — its primary scan runs on a fixed daily window instead)."""
    from src.league_schedule import extract_game_start_times
    try:
        rows = conn.execute(
            "SELECT start_time FROM games WHERE league = 'MLB' "
            "AND start_time >= datetime('now', '-1 hours')"
        ).fetchall()
    except Exception:
        logger.warning("[MLB] Could not read game times from games table", exc_info=True)
        return []
    events = [{"status": {"startsAt": r["start_time"]}} for r in rows if r["start_time"]]
    return extract_game_start_times(events)


def _check_and_schedule_mlb_props(conn: DB) -> None:
    """MLB: supplemental Odds-API props only (added 2026-08-22 — see
    src/mlb_props_parser.py). MLB's primary daily scan is already handled
    by _check_and_schedule_morning_run; this only schedules the second,
    independent props source, gated on the local games table rather than
    a live discovery call (see _mlb_game_times_from_db)."""
    from src.league_schedule import mlb_should_fetch_props
    from src.odds_api_credits import get_latest_credit_status

    now = _now_local()
    game_times = _mlb_game_times_from_db(conn)
    if not game_times:
        return

    try:
        status = get_latest_credit_status(conn)
    except Exception:
        status = None
    credits_remaining = status.get("requests_remaining") if status else None

    last_props = _get_last_completed_job_at(conn, "mlb-props-scan")
    props_decision = mlb_should_fetch_props(now, game_times, last_props, credits_remaining)
    if props_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "mlb-props-scan")
        if job_id:
            logger.info("[MLB] Scheduled props scan: %s (%s)", job_id[:8], props_decision.reason)


def _check_and_schedule_wnba(conn: DB) -> None:
    """WNBA: schedule discovery is free; game odds are a cheap flat rate;
    props are rationed hard against the monthly credit budget — see
    src/league_schedule.py and src/odds_api_credits.py.
    """
    from src.league_schedule import wnba_should_fetch_game_odds, wnba_should_fetch_props
    from src.odds_api_credits import get_latest_credit_status

    now = _now_local()
    game_times = _discover_wnba_game_times()
    if not game_times:
        return  # no key configured, or genuinely no games today/soon

    last_odds = _get_last_completed_job_at(conn, "wnba-odds-scan")
    odds_decision = wnba_should_fetch_game_odds(now, game_times, last_odds)
    if odds_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "wnba-odds-scan")
        if job_id:
            logger.info("[WNBA] Scheduled odds scan: %s (%s)", job_id[:8], odds_decision.reason)

    try:
        status = get_latest_credit_status(conn)
    except Exception:
        status = None
    credits_remaining = status.get("requests_remaining") if status else None

    last_props = _get_last_completed_job_at(conn, "wnba-props-scan")
    props_decision = wnba_should_fetch_props(now, game_times, last_props, credits_remaining)
    if props_decision.should_run:
        job_id = _create_job_if_not_queued(conn, "wnba-props-scan")
        if job_id:
            logger.info("[WNBA] Scheduled props scan: %s (%s)", job_id[:8], props_decision.reason)


def _check_and_schedule_pregame(conn: DB) -> None:
    """Check if pregame checks need scheduling (hourly during game windows)."""
    now = _now_local()
    # Only schedule pregame checks between 1 PM and 11 PM ET (game window)
    if 13 <= now.hour <= 22:
        from src.automation import schedule_pregame_checks
        count = schedule_pregame_checks(conn)
        if count:
            logger.info("Scheduled %d pregame check(s)", count)


def _check_and_schedule_grading(conn: DB) -> None:
    """Check if grading needs scheduling (after games complete)."""
    if not _job_allowed("grading"):
        return
    # Final games can complete after 2 AM ET, so catch-up must run all day.
    from src.automation import schedule_catchup_grading, schedule_grading
    count = schedule_grading(conn)
    if count:
        logger.info("Scheduled %d grading job(s)", count)
    # Provider-independent trigger (see schedule_catchup_grading): settlement
    # must not depend on the odds provider still marking games final.
    catchup_job = schedule_catchup_grading(conn)
    if catchup_job:
        logger.info("Scheduled catch-up grading job %s (unsettled games past their start)", catchup_job[:8])


def _is_backup_time(now: datetime) -> bool:
    """Check if it's time for the daily backup (3:30 AM ET)."""
    return now.hour == 3 and now.minute == 30


MORNING_RUN_RETRY_COOLDOWN_MINUTES = 60


def _check_and_schedule_morning_run(conn: DB) -> None:
    """Auto-schedule a morning run at ~9 AM ET if none exists for today.

    Normal target window is 8:30-9:59 AM ET, but this always fires (with a
    catch-up path) any time from 8:30 AM through 11:59 PM ET rather than
    only in that 90-minute window. A worker restart/redeploy landing
    anywhere in that narrow window — not unlikely, since a deploy is
    exactly the kind of thing that happens during normal daytime
    operation — used to mean the entire day's run silently never got
    scheduled at all, with no way to notice short of checking manually.
    The existing-job check below already makes this safe to call any time
    of day: it only ever creates one *pending/running/completed*
    morning-run per calendar day.

    A real production case surfaced the gap in that first fix: the run
    fired on time, hit a transient API failure (exit code 3, 8s — the
    exact signature of exhausting the SportsGameOdds client's 3 retries),
    and a *failed* job used to count as "already ran today" just as much
    as a successful one — so a single transient API hiccup silently lost
    the entire rest of the day, since nothing ever retried it. Only the
    most recent job for today now blocks a retry, and only while it's
    pending/running/completed or still within a cooldown window after
    failing — a failed run past that cooldown gets one more attempt
    rather than waiting for tomorrow.
    """
    from src.automation import create_job
    now = _now_local()
    if now.hour < 8 or (now.hour == 8 and now.minute < 30):
        return
    # Dedup by a local-day UTC WINDOW, never a date-string prefix: scheduled_at
    # is stored in UTC, and from 8 PM ET onward the UTC calendar date has
    # already rolled over, so a LIKE '<local date>%' match can no longer find
    # the job this function created earlier the same ET day. Production
    # evidence (2026-09-23/24): that mismatch queued a NEW morning-run every
    # minute from 8 PM to midnight ET (~50 jobs/hour, ~360 failed runs in 3
    # days) once runs started failing. Same window technique as
    # _check_and_schedule_daily_results_summary.
    local_midnight_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = local_midnight_today.astimezone(timezone.utc).isoformat()
    window_end = (local_midnight_today + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    latest = conn.execute(
        "SELECT status, completed_at FROM scheduled_jobs "
        "WHERE job_type = 'morning-run' AND scheduled_at >= ? AND scheduled_at < ? "
        "ORDER BY created_at DESC, scheduled_at DESC LIMIT 1",
        (window_start, window_end),
    ).fetchone()

    should_schedule = True
    if latest:
        status = latest["status"]
        if status in ("pending", "running", "completed"):
            should_schedule = False
        elif status == "failed":
            # completed_at's exact text shape differs by dialect (SQLite's
            # datetime('now') has no offset; PostgreSQL's NOW()::text does)
            # and fromisoformat() returns a naive datetime for the former —
            # treat a naive result as UTC (both dialects use UTC "now" here)
            # rather than let a naive-vs-aware subtraction raise below.
            completed_at = None
            if latest["completed_at"]:
                try:
                    completed_at = datetime.fromisoformat(latest["completed_at"].replace("Z", "+00:00"))
                    if completed_at.tzinfo is None:
                        completed_at = completed_at.replace(tzinfo=timezone.utc)
                except ValueError:
                    completed_at = None
            if completed_at is not None:
                # Uses the same `now` the window check above already
                # derived from _now_local(), not a fresh datetime.now()
                # call — keeps this consistent with (and testable via)
                # the same clock source as the rest of the function.
                elapsed_minutes = (now.astimezone(timezone.utc) - completed_at).total_seconds() / 60
                should_schedule = elapsed_minutes >= MORNING_RUN_RETRY_COOLDOWN_MINUTES

    if should_schedule:
        # Reuse the same `now` (from _now_local()) the dedup check above
        # already derived `today` from, converted to UTC for storage —
        # NOT an independent datetime.now(timezone.utc) call. A real bug,
        # not just a test artifact: the dedup check's "today" is a local
        # (ET) calendar date, but an independent UTC `now()` call can land
        # on a DIFFERENT calendar date during the ET-evening/UTC-midnight
        # crossover window (~7-8 PM ET onward, well within this
        # function's normal 8:30 AM-11:59 PM ET active window) — letting
        # a later same-ET-day call miss the LIKE-date match against the
        # job it just created and schedule a real duplicate. Caught live
        # 2026-08-23 (reproduced via the test below, not merely a mocked
        # scenario — the real wall clock was in this exact crossover
        # window when it was found).
        job_id = create_job(conn, job_type="morning-run", scheduled_at=now.astimezone(timezone.utc).isoformat())
        logger.info("Auto-scheduled morning run: %s", job_id[:8])


DAILY_RESULTS_SUMMARY_RETRY_COOLDOWN_MINUTES = 60
DAILY_RESULTS_SUMMARY_HOUR = 23  # 11 PM local (see TZ_NAME) -- end of day


def _check_and_schedule_daily_results_summary(conn: DB) -> None:
    """Auto-schedule the end-of-day results summary at
    DAILY_RESULTS_SUMMARY_HOUR local time if none exists for today.

    Unlike _check_and_schedule_morning_run's LIKE-prefix dedup (safe
    there because its normal/catch-up firing window is morning through
    late evening, so the stored UTC scheduled_at usually still starts
    with the same calendar-date string as local "today"), this job is
    designed to fire ONLY late in the local evening -- e.g. 11 PM ET is
    already 3-4 AM UTC the *next* calendar date. A LIKE '{today}%'
    match against that UTC-stored value would never find the row this
    function itself just inserted, scheduling a real duplicate every
    single time. Dedup here instead by a local-day UTC *window*
    (local midnight today through local midnight tomorrow, both
    converted to UTC) rather than a date-string prefix match, so it's
    correct regardless of which UTC calendar date the stored timestamp
    falls on."""
    if not _job_allowed("daily-results-summary"):
        return
    from src.automation import create_job
    now = _now_local()
    if now.hour < DAILY_RESULTS_SUMMARY_HOUR:
        return
    local_midnight_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = local_midnight_today.astimezone(timezone.utc).isoformat()
    window_end = (local_midnight_today + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    latest = conn.execute(
        "SELECT status, completed_at FROM scheduled_jobs "
        "WHERE job_type = 'daily-results-summary' AND scheduled_at >= ? AND scheduled_at < ? "
        "ORDER BY created_at DESC LIMIT 1",
        (window_start, window_end),
    ).fetchone()

    should_schedule = True
    if latest:
        status = latest["status"]
        if status in ("pending", "running", "completed"):
            should_schedule = False
        elif status == "failed":
            completed_at = None
            if latest["completed_at"]:
                try:
                    completed_at = datetime.fromisoformat(latest["completed_at"].replace("Z", "+00:00"))
                    if completed_at.tzinfo is None:
                        completed_at = completed_at.replace(tzinfo=timezone.utc)
                except ValueError:
                    completed_at = None
            if completed_at is not None:
                elapsed_minutes = (now.astimezone(timezone.utc) - completed_at).total_seconds() / 60
                should_schedule = elapsed_minutes >= DAILY_RESULTS_SUMMARY_RETRY_COOLDOWN_MINUTES

    if should_schedule:
        job_id = create_job(
            conn, job_type="daily-results-summary", scheduled_at=now.astimezone(timezone.utc).isoformat(),
        )
        logger.info("Auto-scheduled daily results summary: %s", job_id[:8])


# ── Main loop ─────────────────────────────────────────────────────


def _recover_connection(conn, config):
    """After a loop error: roll back (a failed PostgreSQL statement leaves the
    transaction aborted, failing every later statement) and, if the
    connection is no longer usable (server restart, idle timeout), open a
    fresh one. Without this a single dropped connection would fail every
    iteration until the whole service was restarted. Never raises."""
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        conn.execute("SELECT 1").fetchone()
        return conn
    except Exception:
        logger.warning("Worker DB connection is unusable -- reconnecting")
    try:
        conn.close()
    except Exception:
        pass
    try:
        fresh = get_connection(config.database_path)
        logger.info("Worker DB connection re-established")
        return fresh
    except Exception as exc:
        logger.error("Worker could not reconnect to the database: %s", type(exc).__name__)
        return conn


def run_worker_persistent(config) -> None:
    """Run the worker as a persistent background process."""
    logger.info("Starting persistent worker (pid=%d, tz=%s)", os.getpid(), TZ_NAME)
    _initialize_worker_schema(config)

    conn = get_connection(config.database_path)
    if get_connection_dialect_name(conn) == "sqlite":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")

    _running = True
    _run_catchup_grading(conn)

    # Independent heartbeat (own connection per beat) so a long-running job
    # cannot make a live worker look dead; also carries current job / RSS /
    # last success / last failure for the admin dashboard.
    heartbeat_thread = HeartbeatThread(lambda: get_connection(config.database_path), interval_seconds=30.0)
    heartbeat_thread.start()

    def _handle_signal(signum, frame):
        nonlocal _running
        logger.info("Received signal %d, shutting down...", signum)
        _running = False

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    last_heartbeat = 0
    last_pregame_check = 0
    last_grading_check = 0
    last_morning_check = 0
    last_results_summary_check = 0
    last_nfl_check = 0
    last_cfb_check = 0
    last_wnba_check = 0
    last_mlb_props_check = 0
    last_arb_middle_check = 0
    last_college_baseball_check = 0
    last_weather_edge_check = 0
    last_weather_edge_settle_check = 0
    last_customer_autobet_check = 0
    last_backup_minute = -1
    last_maintenance_day = ""

    while _running:
        try:
            now = time.time()
            now_local = _now_local()

            # Heartbeat
            if now - last_heartbeat >= WORKER_HEARTBEAT_INTERVAL:
                _write_heartbeat(conn)
                last_heartbeat = now

            # Recover stale jobs
            _recover_stale_jobs(conn)

            # Daily maintenance cleanup (once per day)
            day_key = now_local.strftime("%Y-%m-%d")
            if day_key != last_maintenance_day:
                _maintenance_cleanup(conn)
                last_maintenance_day = day_key

            # Process pending jobs
            _process_pending_jobs(conn, config)

            # Check API quota after any job activity
            _check_api_quota_and_alert(conn, config)

            # Auto-schedule morning run (check once per minute in window)
            if now - last_morning_check >= 60:
                _check_and_schedule_morning_run(conn)
                last_morning_check = now

            # Auto-schedule the end-of-day results summary (check once
            # per minute in window, same cadence as morning run above)
            if now - last_results_summary_check >= 60:
                _check_and_schedule_daily_results_summary(conn)
                last_results_summary_check = now

            # Schedule pregame checks (every 10 min during game window)
            if now - last_pregame_check >= PREGAME_CHECK_INTERVAL_MINUTES * 60:
                _check_and_schedule_pregame(conn)
                last_pregame_check = now

            # Schedule grading checks (every 15 min)
            if now - last_grading_check >= GRADING_CHECK_INTERVAL_MINUTES * 60:
                _check_and_schedule_grading(conn)
                last_grading_check = now

            # NFL: daily scan + pregame tracking, only on real game days
            # (see src/league_schedule.py) — a failure here must never
            # affect MLB/WNBA scheduling in the same loop iteration.
            if now - last_nfl_check >= NFL_SCHEDULE_CHECK_INTERVAL_MINUTES * 60:
                try:
                    _check_and_schedule_nfl(conn)
                except Exception:
                    logger.exception("[NFL] Scheduling check failed")
                last_nfl_check = now

            # CFB: daily scan + pregame tracking, only on real game days
            # (see src/league_schedule.py) — isolated the same way.
            if now - last_cfb_check >= CFB_SCHEDULE_CHECK_INTERVAL_MINUTES * 60:
                try:
                    _check_and_schedule_cfb(conn)
                except Exception:
                    logger.exception("[CFB] Scheduling check failed")
                last_cfb_check = now

            # WNBA: schedule/odds/props, credit-aware (see
            # src/odds_api_credits.py) — isolated the same way.
            if now - last_wnba_check >= WNBA_SCHEDULE_CHECK_INTERVAL_MINUTES * 60:
                try:
                    _check_and_schedule_wnba(conn)
                except Exception:
                    logger.exception("[WNBA] Scheduling check failed")
                last_wnba_check = now

            # MLB: supplemental Odds-API props only (2026-08-22) — MLB's
            # own primary daily scan is handled above by
            # _check_and_schedule_morning_run; isolated the same way.
            if now - last_mlb_props_check >= MLB_PROPS_SCHEDULE_CHECK_INTERVAL_MINUTES * 60:
                try:
                    _check_and_schedule_mlb_props(conn)
                except Exception:
                    logger.exception("[MLB] Props scheduling check failed")
                last_mlb_props_check = now

            # College baseball: the scan itself checks (for free) whether any
            # game starts soon before spending odds credits.
            if (_college_baseball_enabled()
                    and now - last_college_baseball_check >= COLLEGE_BASEBALL_SCAN_INTERVAL_MINUTES * 60):
                _create_job_if_not_queued(conn, "college-baseball-scan")
                last_college_baseball_check = now

            # Arbitrage/middle scan: reads whatever odds a normal scan
            # already ingested, zero extra API cost, so this only needs
            # a plain interval check, not a "should I run" decision the
            # way the credit-metered scans above need.
            if now - last_arb_middle_check >= ARB_MIDDLE_SCAN_INTERVAL_MINUTES * 60:
                job_id = _create_job_if_not_queued(conn, "arb-middle-scan")
                if job_id:
                    logger.info("Scheduled arbitrage/middle scan: %s", job_id[:8])
                last_arb_middle_check = now

            # Weather Edge: public weather-market data, no credentials. Both jobs are no-ops
            # (status "skipped") unless WEATHER_EDGE_ENABLED is set, so scheduling is harmless.
            from src.weather_edge.config import WeatherEdgeConfig as _WeatherEdgeConfig
            _we_cfg = _WeatherEdgeConfig.from_env()
            if _we_cfg.enabled and _job_allowed("weather-edge-scan"):
                if now - last_weather_edge_check >= _we_cfg.scan_interval_minutes * 60:
                    job_id = _create_job_if_not_queued(conn, "weather-edge-scan")
                    if job_id:
                        logger.info("Scheduled Weather Edge scan: %s", job_id[:8])
                    last_weather_edge_check = now
                if now - last_weather_edge_settle_check >= WEATHER_EDGE_SETTLE_INTERVAL_MINUTES * 60:
                    job_id = _create_job_if_not_queued(conn, "weather-edge-settle")
                    if job_id:
                        logger.info("Scheduled Weather Edge settlement: %s", job_id[:8])
                    last_weather_edge_settle_check = now

            # Per-customer Polymarket Auto-Bet: reuses whatever the
            # execution-layer scan already computes, zero extra API
            # cost beyond that shared scan -- a plain interval check,
            # same reasoning as the arbitrage/middle scan above.
            if now - last_customer_autobet_check >= CUSTOMER_AUTOBET_SCAN_INTERVAL_MINUTES * 60:
                job_id = _create_job_if_not_queued(conn, "customer-autobet-scan")
                if job_id:
                    logger.info("Scheduled customer Auto-Bet pass: %s", job_id[:8])
                last_customer_autobet_check = now

            # Daily backup at 3:30 AM ET
            if _is_backup_time(now_local) and last_backup_minute != now_local.minute:
                try:
                    backup_result = _run_backup(config)
                    last_backup_minute = now_local.minute
                    if backup_result.get("status") == "skipped":
                        logger.info("Daily backup skipped: %s", backup_result.get("reason"))
                    else:
                        logger.info("Daily backup completed")
                except Exception as e:
                    logger.error("Backup failed: %s", e)

            # API quota check (every ~5 min, alerts only once per day)
            if now_local.minute % 5 == 0 and now_local.second < 10:
                _check_api_quota_and_alert(conn, config)

            # Adaptive learning data collection (hourly)
            if now_local.minute == 0 and now_local.second < 5 and _job_allowed("adaptive-learning"):
                _run_adaptive_learning(conn, config)

            time.sleep(10)

        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error("Worker loop error: %s: %s\n%s", type(e).__name__, sanitize_message(str(e)),
                         traceback.format_exc())
            conn = _recover_connection(conn, config)
            time.sleep(30)

    heartbeat_thread.stop()
    try:
        conn.close()
    except Exception:
        pass
    logger.info("Worker stopped")


def run_worker_once(config) -> None:
    """Run the worker once (for cron-style execution)."""
    logger.info("Running worker once (one-shot mode)")
    _initialize_worker_schema(config)

    conn = get_connection(config.database_path)
    if get_connection_dialect_name(conn) == "sqlite":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")

    try:
        _write_heartbeat(conn)
        _recover_stale_jobs(conn)
        if _job_allowed("grading"):
            _run_catchup_grading(conn)
        executed = _process_pending_jobs(conn, config)
        _check_and_schedule_morning_run(conn)
        _check_and_schedule_daily_results_summary(conn)
        _check_and_schedule_pregame(conn)
        _check_and_schedule_grading(conn)
        # NFL/WNBA/MLB-props scheduling checks — isolated so a failure in
        # one league's discovery/credit check never blocks MLB's own
        # primary one-shot run.
        try:
            _check_and_schedule_nfl(conn)
        except Exception:
            logger.exception("[NFL] Scheduling check failed")
        try:
            _check_and_schedule_wnba(conn)
        except Exception:
            logger.exception("[WNBA] Scheduling check failed")
        try:
            _check_and_schedule_mlb_props(conn)
        except Exception:
            logger.exception("[MLB] Props scheduling check failed")
        # Newly-queued NFL/WNBA/MLB-props jobs from the checks above are due
        # immediately — run them now rather than waiting for the next
        # one-shot invocation (which, on a cron schedule, could be hours
        # away for a job that's actually time-sensitive right now).
        executed += _process_pending_jobs(conn, config)
        _check_api_quota_and_alert(conn, config)

        now_local = _now_local()
        if _is_backup_time(now_local):
            _run_backup(config)

        logger.info("One-shot complete: %d jobs executed", executed)
    finally:
        conn.close()


def run_specific_job(job_type: str, config) -> None:
    """Run a single specific job type."""
    logger.info("Running specific job: %s", job_type)
    _initialize_worker_schema(config)

    conn = get_connection(config.database_path)
    if get_connection_dialect_name(conn) == "sqlite":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")

    try:
        result = _execute_job(job_type, conn, config)
        logger.info("Job %s result: %s", job_type, result)
    finally:
        conn.close()


# ── CLI ───────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(description="MLB VIP Background Worker")
    parser.add_argument("--run-once", action="store_true", help="Run once and exit")
    parser.add_argument("--job", type=str, help="Run a specific job type")
    args = parser.parse_args()

    setup_logging()

    config = load_config()
    errors = config.validate()
    if errors:
        for e in errors:
            logger.error("Config error: %s", e)
        sys.exit(1)

    if args.job:
        run_specific_job(args.job, config)
    elif args.run_once:
        run_worker_once(config)
    else:
        run_worker_persistent(config)


if __name__ == "__main__":
    main()
