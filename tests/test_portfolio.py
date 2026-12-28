from __future__ import annotations

import json
from pathlib import Path

import pytest

from polyautomate.portfolio import (
    equity_curve,
    load_state,
    render_data_api_html,
    render_html,
    realized_activity_summary,
    summarize,
    write_report,
)


def sample_state():
    return {
        "last_run_at": "2026-08-22T12:00:00+00:00",
        "last_candidates": 7,
        "open_positions": {
            "open-market": {
                "slug": "open-market",
                "question": "Will this still be open?",
                "at": "2026-08-21T10:00:00+00:00",
                "yes_price": 0.22,
                "no_price": 0.78,
                "entry_notional_usd": 3.5,
                "end_date": "2026-09-01T00:00:00+00:00",
            }
        },
        "closed_positions": [
            {
                "slug": "win-market",
                "question": "Winning market",
                "at": "2026-08-20T10:00:00+00:00",
                "closed_at": "2026-08-21T10:00:00+00:00",
                "no_price": 0.70,
                "close_no_price": 0.95,
                "entry_order_size": 10,
                "pnl_usd": 2.5,
                "closed_reason": "resolved",
            },
            {
                "slug": "loss-market",
                "question": "Losing market",
                "at": "2026-08-21T10:00:00+00:00",
                "closed_at": "2026-08-22T10:00:00+00:00",
                "no_price": 0.70,
                "close_no_price": 0.10,
                "entry_order_size": 10,
                "pnl_usd": -6.0,
                "closed_reason": "resolved",
            },
        ],
    }


def test_summarize_portfolio_state():
    summary = summarize(sample_state())

    assert summary.open_count == 1
    assert summary.closed_count == 2
    assert summary.realized_pnl_usd == pytest.approx(-3.5)
    assert summary.open_entry_notional_usd == pytest.approx(3.5)
    assert summary.wins == 1
    assert summary.losses == 1
    assert summary.win_rate == pytest.approx(0.5)
    assert summary.best_closed_pnl_usd == pytest.approx(2.5)
    assert summary.worst_closed_pnl_usd == pytest.approx(-6.0)


def test_equity_curve_is_chronological_and_cumulative():
    points = equity_curve(sample_state())

    assert [p["slug"] for p in points] == ["win-market", "loss-market"]
    assert points[0]["cumulative_pnl_usd"] == pytest.approx(2.5)
    assert points[1]["cumulative_pnl_usd"] == pytest.approx(-3.5)


def test_load_state_migrates_legacy_traded_schema(tmp_path: Path):
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"traded": {"legacy": {"slug": "legacy"}}}), encoding="utf-8")

    state = load_state(state_path)

    assert "legacy" in state["open_positions"]
    assert state["closed_positions"] == []


def test_write_report_contains_positions(tmp_path: Path):
    state_path = tmp_path / "state.json"
    out_path = tmp_path / "portfolio.html"
    state_path.write_text(json.dumps(sample_state()), encoding="utf-8")

    write_report(state_path, out_path)

    html = out_path.read_text(encoding="utf-8")
    assert "Longshot Portfolio" in html
    assert "Winning market" in html
    assert "Losing market" in html
    assert "Will this still be open?" in html


def test_render_escapes_market_text():
    state = sample_state()
    state["open_positions"]["open-market"]["question"] = "<script>alert(1)</script>"

    html = render_html(state)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_render_data_api_html_shows_live_position_metrics():
    payload = {
        "user": "0xae5abda8ceea453dd43adaa3458a1fff4cdce2b0",
        "fetched_at": "2026-08-22T14:00:00+00:00",
        "value": [{"user": "0xae5abda8ceea453dd43adaa3458a1fff4cdce2b0", "value": 66.03}],
        "positions": [
            {
                "title": "Will Trump acquire Greenland before 2027?",
                "slug": "will-trump-acquire-greenland-before-2027",
                "outcome": "No",
                "size": 22.3,
                "avgPrice": 0.9244,
                "curPrice": 0.9655,
                "currentValue": 21.5306,
                "cashPnl": 0.9148,
                "percentPnl": 4.4373,
                "initialValue": 20.6157,
                "realizedPnl": 0,
            }
        ],
        "activity": [{"type": "DEPOSIT", "timestamp": 1787403750, "usdcSize": 30}],
    }

    html = render_data_api_html(payload, spendable_usdc=2.09)

    assert "Portfolio value" in html
    assert "$66.03" in html
    assert "$2.09" in html
    assert "Will Trump acquire Greenland before 2027?" in html
    assert "Below typical 5-share minimum" in html
    assert "Total P&L since 2026" in html


def test_realized_activity_summary_matches_redeems_to_buys():
    activity = [
        {
            "type": "TRADE",
            "side": "BUY",
            "timestamp": 1767225600,
            "conditionId": "condition-1",
            "outcomeIndex": 1,
            "title": "Resolved winner",
            "slug": "resolved-winner",
            "outcome": "No",
            "size": 5,
            "usdcSize": 4.25,
        },
        {
            "type": "REDEEM",
            "timestamp": 1767312000,
            "conditionId": "condition-1",
            "outcomeIndex": 1,
            "title": "Resolved winner",
            "slug": "resolved-winner",
            "outcome": "No",
            "size": 5,
            "usdcSize": 5,
        },
        {
            "type": "TRADE",
            "side": "BUY",
            "timestamp": 1767398400,
            "conditionId": "condition-open",
            "outcomeIndex": 1,
            "size": 5,
            "usdcSize": 4.5,
        },
    ]

    summary = realized_activity_summary(activity)

    assert summary["closed_count"] == 1
    assert summary["wins"] == 1
    assert summary["realized_pnl"] == pytest.approx(0.75)
    assert summary["open_cost_basis_from_activity"] == pytest.approx(4.5)


def test_resolved_loser_moves_from_current_to_closed():
    from polyautomate.portfolio import render_data_api_html
    payload = {
        "user": "0x1", "fetched_at": "2026-01-01T00:00:00+00:00", "activity": [], "value": [{"value": 5}],
        "positions": [
            {"title": "LiveMkt", "slug": "live", "outcome": "Yes", "size": 5, "curPrice": 0.9,
             "currentValue": 4.5, "initialValue": 4.0, "cashPnl": 0.5},
            {"title": "DeadMkt", "slug": "dead", "outcome": "Yes", "size": 5, "curPrice": 0,
             "currentValue": 0, "initialValue": 3.0, "cashPnl": -3.0},
        ],
    }
    html = render_data_api_html(payload)
    current, closed = html.split("Closed / Redeemed Since 2026")
    assert "DeadMkt" not in current and "DeadMkt" in closed and "LiveMkt" in current


def test_window_returns_by_entry_cohort():
    from datetime import datetime, timezone
    from polyautomate.portfolio import window_returns
    now = datetime(2026, 6, 10, tzinfo=timezone.utc)
    ts = lambda d: int(datetime(2026, 6, d, 12, tzinfo=timezone.utc).timestamp())
    act = [
        {"type": "TRADE", "side": "BUY", "slug": "a", "outcome": "Y", "usdcSize": 10, "timestamp": ts(9)},
        {"type": "TRADE", "side": "BUY", "slug": "b", "outcome": "Y", "usdcSize": 10, "timestamp": ts(1)},
        {"type": "REDEEM", "slug": "b", "outcome": "Y", "usdcSize": 15, "timestamp": ts(5)},
        {"type": "TRADE", "side": "BUY", "slug": "c", "outcome": "Y", "usdcSize": 10, "timestamp": ts(2)},
    ]
    pos = [{"slug": "a", "outcome": "Y", "currentValue": 12}, {"slug": "c", "outcome": "Y", "currentValue": 0}]
    r = {w["label"]: w for w in window_returns(act, pos, now=now)}
    assert r["24h"]["trades"] == 1
    assert r["7d"]["trades"] == 1 and round(r["7d"]["return_pct"], 1) == 20.0
    assert r["30d"]["trades"] == 3
    assert round(r["30d"]["pnl"], 2) == -3.0


def test_capital_return_on_deposits():
    from polyautomate.portfolio import capital_return
    act = [{"type": "DEPOSIT", "usdcSize": 100}, {"type": "WITHDRAWAL", "usdcSize": 10}]
    c = capital_return(act, 100.0, 5.0)
    assert round(c["pnl"], 2) == 15.0 and round(c["return_pct"], 1) == 15.0


def test_history_returns_exclude_deposits():
    from polyautomate.portfolio import append_snapshot, history_returns
    day = 86400
    hist = [{"ts": 0, "equity": 100.0, "deposits": 100.0, "withdrawals": 0.0}]
    cur = {"ts": 2 * day, "equity": 160.0, "deposits": 150.0, "withdrawals": 0.0}
    r = {x["label"]: x for x in history_returns(hist, cur)}
    assert round(r["24h"]["pnl"], 2) == 10.0  # +60 equity, +50 deposited
    assert round(r["24h"]["return_pct"], 2) == round(10 / 150 * 100, 2)
    assert r["7d"]["return_pct"] is None and r["7d"]["since"] == 0
    assert append_snapshot(hist, {"ts": 60, "equity": 1, "deposits": 1, "withdrawals": 0}) is hist
    assert len(append_snapshot(hist, {"ts": 7200, "equity": 1, "deposits": 1, "withdrawals": 0})) == 2
