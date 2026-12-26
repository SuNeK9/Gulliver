"""The cost report adds up, keeps measured apart from estimated, and shows losses as well as savings."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from gulliver import core, cost_report
from gulliver.config import load_settings
from gulliver.cost_report import render_html, render_markdown
from gulliver.sqlsafety import sql_fingerprint
from gulliver.store import Store, iso, now_utc

SLOW = "select user_id from events where date(ts) = '2025-02-01'"
FAST = "SELECT user_id FROM events WHERE ts >= '2025-02-01' AND ts < '2025-02-02'"


@pytest.fixture
def books(state, monkeypatch):
    """A ledger and receipts written by hand, with a fixed clock (noon, so 'today' has hours on both sides)."""
    noon = now_utc().replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(cost_report, "now_utc", lambda: noon)
    monkeypatch.setattr("gulliver.calibration.now_utc", lambda: noon)
    settings = load_settings(dsn=":memory:", budget_overrides={"day_usd": 10.0})
    store = Store(settings.state_dir)
    store._ensure()

    def spend(usd, ago=timedelta(0), agent="a", kind="run", sql="q", **more):
        line = {"at": iso(noon - ago), "agent": agent, "kind": kind, "sql_hash": sql, "cost_usd": usd, "bytes": 1000,
                "elapsed_s": 2.0, **more}
        with store.ledger_path.open("a") as fh:
            fh.write(json.dumps(line) + "\n")

    def receipt(rid, sql, ago=timedelta(0), **more):
        data = {"receipt_id": rid, "action": "run", "status": "ok", "connection": "c", "sql": sql,
                "sql_hash": sql_fingerprint(sql), "created_at": iso(noon - ago), **more}
        (store.receipts_dir / f"{rid}.json").write_text(json.dumps(data))

    return settings, spend, receipt


def _autofix():
    return {"fixed_sql": FAST, "same_result": True, "rules": ["GV005"]}


def test_totals_and_groups_add_up(books):
    settings, spend, _ = books
    spend(1.0)
    spend(2.0, agent="b", kind="rehearsal")
    spend(0.5, agent="b", kind="interrupted", assumed=True)
    spend(9.0, ago=timedelta(days=40))            # outside the window
    r = cost_report.cost_report(settings, days=30)
    assert r["total"]["usd"] == 3.5 and r["total"]["measured_usd"] == 3.0 and r["total"]["assumed_usd"] == 0.5
    assert [(g["agent"], g["usd"]) for g in r["by_agent"]] == [("b", 2.5), ("a", 1.0)]
    assert sum(g["usd"] for g in r["by_kind"]) == sum(g["usd"] for g in r["by_day"]) == 3.5
    assert any("booked at their estimate" in n for n in r["notes"])


def test_the_day_budget_forecast_follows_the_last_hour(books):
    settings, spend, _ = books
    spend(4.0, ago=timedelta(hours=3))
    spend(2.0, ago=timedelta(minutes=10))
    f = cost_report.cost_report(settings)["forecast"]
    assert f["spent_today_usd"] == 6.0 and f["last_hour_usd"] == 2.0
    assert f["day_budget"] == "reached today at this pace" and f["reached_at"][11:16] == "14:00"    # 4 left at 2 an hour
    spend(4.0)
    assert cost_report.cost_report(settings)["forecast"]["day_budget"] == "used up"


def test_a_month_needs_enough_days_and_gets_a_range(books):
    settings, spend, _ = books
    for day in range(1, 4):
        spend(1.0, ago=timedelta(days=day))
    assert cost_report.cost_report(settings)["forecast"]["month"]["value"] is None
    for day, usd in ((5, 3.0), (6, 1.0)):         # day 4 had no spend: it counts as zero
        spend(usd, ago=timedelta(days=day))
    month = cost_report.cost_report(settings)["forecast"]["month"]
    assert month["based_on_days"] == 6 and month["value"] == pytest.approx(30 * 7 / 6, abs=0.001)
    assert month["low"] < month["value"] < month["high"]


def test_a_saving_is_measured_when_both_versions_ran(books):
    settings, _, receipt = books
    receipt("r1", SLOW, ago=timedelta(hours=2), actual={"cost_usd": 1.0, "bytes": 1000}, autofix=_autofix())
    receipt("r2", FAST, ago=timedelta(hours=1), actual={"cost_usd": 0.2, "bytes": 200})
    receipt("r3", FAST, actual={"cost_usd": 0.2, "bytes": 200})
    s = cost_report.cost_report(settings)["savings"]
    assert s["measured_usd"] == pytest.approx(1.6) and s["estimated_usd"] == 0      # 0.8 less, twice
    assert s["items"][0]["basis"] == "measured" and s["items"][0]["bytes_saved"] == 1600


def test_a_saving_is_estimated_when_the_original_never_ran(books):
    settings, _, receipt = books
    receipt("r1", SLOW, action="preflight", status="warn", autofix=_autofix(),
            estimate={"cost_usd": 1.0, "accuracy": "upper_bound"})
    receipt("r2", FAST, actual={"cost_usd": 0.25})
    s = cost_report.cost_report(settings)["savings"]
    assert s["measured_usd"] == 0 and s["estimated_usd"] == pytest.approx(0.75)
    assert s["items"][0]["estimate_accuracy"] == "upper_bound"


def test_a_rewrite_that_costs_more_is_shown_as_a_loss_and_an_unused_one_not_at_all(books):
    settings, _, receipt = books
    receipt("r1", SLOW, ago=timedelta(hours=1), actual={"cost_usd": 0.1}, autofix=_autofix())
    assert cost_report.cost_report(settings)["savings"]["rewrites_used"] == 0
    receipt("r2", FAST, actual={"cost_usd": 0.3})
    r = cost_report.cost_report(settings)
    assert r["savings"]["measured_usd"] == pytest.approx(-0.2)
    assert "-$0.2000" in render_markdown(r) and "-$0.2000" in render_html(r)


def test_stopped_queries_count_once_and_not_when_they_ran_later(books):
    settings, _, receipt = books
    for n in range(3):
        receipt(f"b{n}", "select * from big", status="block", estimate={"cost_usd": 7.0}, reasons=["over the limit"])
    receipt("n1", "select 2", status="needs_approval", gate={"cost_for_gate_usd": 0.5}, ago=timedelta(hours=1))
    receipt("n2", "select 2", actual={"cost_usd": 0.5})
    held = cost_report.cost_report(settings)["not_spent"]
    assert held["queries"] == 1 and held["estimated_usd"] == 7.0 and "Not a saving" in held["meaning"]


def test_values_from_agents_cannot_break_out_of_the_report(books):
    settings, spend, receipt = books
    spend(1.0, agent="<script>alert(1)</script>", sql=sql_fingerprint("select '|</td><img src=x onerror=1>'"))
    receipt("r1", "select '|</td><img src=x onerror=1>'", actual={"cost_usd": 1.0})
    r = cost_report.cost_report(settings)
    page, text = render_html(r), render_markdown(r)
    assert "<script" not in page and "<img" not in page and "&lt;script&gt;" in page
    assert "<img" not in text and "\\|" in text
    assert "http" not in page.replace("http-equiv", "")      # nothing is loaded from elsewhere


def test_cli_writes_every_format_and_refuses_nonsense(settings, state, tmp_path, capsys):
    from gulliver.cli import main

    dsn = settings.connection().params["path"]
    core.run(settings, "select count(*) from users")
    assert main(["--dsn", dsn, "report"]) == 0 and "# Gulliver cost report" in capsys.readouterr().out
    page = tmp_path / "report.html"
    assert main(["--dsn", dsn, "report", "--format", "html", "-o", str(page)]) == 0
    assert page.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    capsys.readouterr()
    assert main(["--dsn", dsn, "--json", "report"]) == 0
    assert json.loads(capsys.readouterr().out)["total"]["executions"] == 1
    assert main(["--dsn", dsn, "report", "--days", "0"]) == 1
    assert main(["--dsn", dsn, "report", "--limit", "0"]) == 1
