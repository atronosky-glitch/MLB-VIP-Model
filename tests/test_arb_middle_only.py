"""ARB_MIDDLE_ONLY: the worker sends arbitrage and middle alerts, nothing else."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src import worker

CFG = SimpleNamespace(discord_webhook_urls="https://ev", discord_webhook_urls_arb_middle="https://arb",
                      discord_webhook_urls_middle="https://mid", database_path="x",
                      min_confidence_score=40, min_ev_pct=2)
RESULTS = {"NFL": {"new_arbitrage": [{"opportunity_id": "a"}], "arbitrage": {"detected": 1},
                   "new_middles": [{"opportunity_id": "m", "verdict": "WORTH_IT"}], "middles": {"detected": 1}}}


@pytest.fixture
def only(monkeypatch):
    monkeypatch.setenv("ARB_MIDDLE_ONLY", "true")


@pytest.mark.parametrize("flag,env,expected", [
    ("true", "", True), ("false", "production", False), (None, "production", True), (None, "", False)])
def test_flag(monkeypatch, flag, env, expected):
    monkeypatch.delenv("ARB_MIDDLE_ONLY", raising=False)
    if flag:
        monkeypatch.setenv("ARB_MIDDLE_ONLY", flag)
    monkeypatch.setenv("MLB_ENVIRONMENT", env)
    assert worker._arb_middle_only() is expected


@pytest.mark.parametrize("mode,ev_calls", [("true", 0), ("false", 1)])
def test_only_arb_and_middle_alerts_are_sent(monkeypatch, mode, ev_calls):
    monkeypatch.setenv("ARB_MIDDLE_ONLY", mode)
    with patch("src.discord_delivery.deliver_arbitrage_alerts", return_value={"errors": 0}) as arb, \
         patch("src.discord_delivery.deliver_middle_alerts", return_value={"errors": 0}) as mid, \
         patch("src.discord_delivery.deliver_new_recommendation_alerts") as ev:
        worker._deliver_new_opportunity_alerts(MagicMock(), CFG, RESULTS)
    assert arb.call_args[0][1] == ["https://arb"]
    assert mid.call_args[0][1] == ["https://mid"]
    assert ev.call_count == ev_calls


@pytest.mark.parametrize("job", ["morning-run-cfb", "pregame-check-cfb", "customer-autobet-scan",
                                 "daily-results-summary", "grading", "weather-edge-scan", "test-mlb-discord"])
def test_other_jobs_never_queue_or_run(only, job):
    conn = MagicMock()
    assert worker._create_job_if_not_queued(conn, job) is None
    assert worker._execute_job(job, conn, CFG)["reason"] == "ARB_MIDDLE_ONLY"
    conn.execute.assert_not_called()


def test_college_football_is_never_looked_up(only):
    with patch.object(worker, "_discover_cfb_game_times") as d:
        worker._check_and_schedule_cfb(MagicMock())
    d.assert_not_called()


def test_grading_and_results_are_not_scheduled(only):
    conn = MagicMock()
    worker._check_and_schedule_grading(conn)
    worker._check_and_schedule_daily_results_summary(conn)
    conn.execute.assert_not_called()


def test_arb_scan_still_runs(only):
    with patch.object(worker, "_run_arb_middle_scan", return_value={"status": "success"}) as run:
        worker._execute_job("arb-middle-scan", MagicMock(), CFG)
    run.assert_called_once()
