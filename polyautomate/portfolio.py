from __future__ import annotations

import argparse
import html
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from polyautomate.clients.data_api_v2 import fetch_pages, fetch_value

DEFAULT_STATE_PATH = Path("/var/lib/polyautomate/longshot-state.json")
SINCE_2026_TS = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


@dataclass(frozen=True)
class PortfolioSummary:
    open_count: int
    closed_count: int
    realized_pnl_usd: float
    open_entry_notional_usd: float
    wins: int
    losses: int
    win_rate: float
    avg_closed_pnl_usd: float
    best_closed_pnl_usd: float | None
    worst_closed_pnl_usd: float | None
    last_run_at: str | None
    last_candidates: int | None


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        value = str(raw).replace("Z", "+00:00")
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _format_dt(raw: Any) -> str:
    dt = _parse_dt(raw)
    if dt is None:
        return "-"
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _money(value: float | None) -> str:
    if value is None:
        return "-"
    sign = "+" if value > 0 else ""
    return f"{sign}${value:,.2f}"


def _usd(value: float | None) -> str:
    if value is None:
        return "-"
    return f"${value:,.2f}"


def load_state(path: Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"open_positions": {}, "closed_positions": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"state file must contain a JSON object: {path}")
    if "open_positions" not in data:
        traded = data.get("traded", {})
        data["open_positions"] = traded if isinstance(traded, dict) else {}
    if "closed_positions" not in data:
        data["closed_positions"] = []
    return data


def _open_positions(state: dict[str, Any]) -> list[dict[str, Any]]:
    positions = state.get("open_positions", {})
    if isinstance(positions, dict):
        return [p for p in positions.values() if isinstance(p, dict)]
    if isinstance(positions, list):
        return [p for p in positions if isinstance(p, dict)]
    return []


def _closed_positions(state: dict[str, Any]) -> list[dict[str, Any]]:
    positions = state.get("closed_positions", [])
    if isinstance(positions, list):
        return [p for p in positions if isinstance(p, dict)]
    return []


def summarize(state: dict[str, Any]) -> PortfolioSummary:
    open_positions = _open_positions(state)
    closed_positions = _closed_positions(state)
    closed_pnls = [_as_float(p.get("pnl_usd")) for p in closed_positions if p.get("pnl_usd") is not None]
    wins = sum(1 for pnl in closed_pnls if pnl > 0)
    losses = sum(1 for pnl in closed_pnls if pnl < 0)
    closed_count = len(closed_positions)
    realized = sum(closed_pnls)
    return PortfolioSummary(
        open_count=len(open_positions),
        closed_count=closed_count,
        realized_pnl_usd=realized,
        open_entry_notional_usd=sum(_as_float(p.get("entry_notional_usd")) for p in open_positions),
        wins=wins,
        losses=losses,
        win_rate=wins / max(wins + losses, 1),
        avg_closed_pnl_usd=realized / max(len(closed_pnls), 1),
        best_closed_pnl_usd=max(closed_pnls) if closed_pnls else None,
        worst_closed_pnl_usd=min(closed_pnls) if closed_pnls else None,
        last_run_at=state.get("last_run_at"),
        last_candidates=_as_int(state.get("last_candidates")),
    )


def equity_curve(state: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[tuple[datetime, dict[str, Any]]] = []
    for pos in _closed_positions(state):
        dt = _parse_dt(pos.get("closed_at")) or _parse_dt(pos.get("at"))
        if dt is not None:
            rows.append((dt, pos))
    rows.sort(key=lambda item: item[0])

    cumulative = 0.0
    points: list[dict[str, Any]] = []
    for dt, pos in rows:
        pnl = _as_float(pos.get("pnl_usd"))
        cumulative += pnl
        points.append(
            {
                "date": dt.date().isoformat(),
                "timestamp": dt.isoformat(),
                "pnl_usd": pnl,
                "cumulative_pnl_usd": cumulative,
                "slug": pos.get("slug", ""),
            }
        )
    return points


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _short_addr(address: str) -> str:
    return f"{address[:8]}...{address[-6:]}" if len(address) > 16 else address


def _activity_time(row: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(_as_int(row.get("timestamp")) or 0, tz=timezone.utc)


def _trade_key(row: dict[str, Any]) -> tuple[str, str]:
    outcome_index = row.get("outcomeIndex")
    return (str(row.get("conditionId") or row.get("slug") or ""),
            str(outcome_index if outcome_index is not None else row.get("outcome") or ""))


def realized_activity_summary(activity: list[dict[str, Any]], *, since_ts: int = SINCE_2026_TS) -> dict[str, Any]:
    """Estimate realized P&L from activity cashflows.

    Polymarket's Data API gives us account activity, not a formal tax-lot ledger.
    For this bot's current behavior, it only buys and later redeems winning shares,
    so matching REDEEM proceeds against prior BUY cost per condition/outcome is a
    practical realized-P&L estimate. Open buys remain excluded from realized P&L.
    """
    rows = [a for a in activity if isinstance(a, dict) and (_as_int(a.get("timestamp")) or 0) >= since_ts]
    rows.sort(key=lambda a: _as_int(a.get("timestamp")) or 0)

    buys: dict[tuple[str, str], list[dict[str, Any]]] = {}
    closed: list[dict[str, Any]] = []
    total_bought = 0.0
    total_redeemed = 0.0

    for row in rows:
        kind = str(row.get("type") or "").upper()
        key = _trade_key(row)
        if kind == "TRADE" and str(row.get("side") or "").upper() == "BUY":
            size = _as_float(row.get("size"))
            cost = _as_float(row.get("usdcSize") if row.get("usdcSize") is not None else row.get("size"))
            total_bought += cost
            buys.setdefault(key, []).append(
                {
                    "remaining_size": size,
                    "remaining_cost": cost,
                    "title": row.get("title"),
                    "slug": row.get("slug"),
                    "outcome": row.get("outcome"),
                    "timestamp": row.get("timestamp"),
                }
            )
        elif kind == "REDEEM":
            redeem_size = _as_float(row.get("size"))
            proceeds = _as_float(row.get("usdcSize") if row.get("usdcSize") is not None else row.get("size"))
            remaining_size = redeem_size
            matched_cost = 0.0
            lots = buys.get(key, [])
            for lot in lots:
                if remaining_size <= 0:
                    break
                lot_size = _as_float(lot.get("remaining_size"))
                lot_cost = _as_float(lot.get("remaining_cost"))
                if lot_size <= 0:
                    continue
                used_size = min(lot_size, remaining_size)
                used_cost = lot_cost * (used_size / lot_size)
                matched_cost += used_cost
                lot["remaining_size"] = lot_size - used_size
                lot["remaining_cost"] = lot_cost - used_cost
                remaining_size -= used_size

            total_redeemed += proceeds
            pnl = proceeds - matched_cost
            closed.append(
                {
                    "timestamp": row.get("timestamp"),
                    "title": row.get("title"),
                    "slug": row.get("slug"),
                    "outcome": row.get("outcome"),
                    "size": redeem_size,
                    "proceeds": proceeds,
                    "cost": matched_cost,
                    "pnl": pnl,
                }
            )

    realized_pnl = sum(_as_float(row.get("pnl")) for row in closed)
    wins = sum(1 for row in closed if _as_float(row.get("pnl")) > 0)
    losses = sum(1 for row in closed if _as_float(row.get("pnl")) < 0)
    open_cost_basis = sum(_as_float(lot.get("remaining_cost")) for lots in buys.values() for lot in lots)
    return {
        "since_ts": since_ts,
        "trades_bought": sum(1 for row in rows if str(row.get("type") or "").upper() == "TRADE"),
        "closed_count": len(closed),
        "wins": wins,
        "losses": losses,
        "win_rate": wins / max(wins + losses, 1),
        "realized_pnl": realized_pnl,
        "total_bought": total_bought,
        "total_redeemed": total_redeemed,
        "open_cost_basis_from_activity": open_cost_basis,
        "closed": closed,
    }


def fetch_data_api_portfolio(user: str, *, timeout: int = 20) -> dict[str, Any]:
    position_rows = fetch_pages("positions", {"user": user, "status": "OPEN", "limit": 500}, timeout=timeout)
    value_payload = fetch_value(user, timeout=timeout)
    activity_rows = fetch_pages("activity", {
        "user": user,
        "limit": 500,
        "start": SINCE_2026_TS,
        "exclude_deposits_withdrawals": "false",
    }, timeout=timeout)

    for row in position_rows:
        if not isinstance(row.get("slug"), str) or not row["slug"]:
            raise ValueError("v2 position missing slug")
        for field in ("current_size", "current_value", "entry_cost_usdc", "unrealized_pnl", "avg_price", "current_price"):
            if not isinstance(row.get(field), (int, float)):
                raise ValueError(f"v2 position missing numeric {field}")
    for row in activity_rows:
        if row.get("type") in {"TRADE", "REDEEM"}:
            for field in ("condition_id", "outcome_index", "size", "usdc_size"):
                if row.get(field) is None:
                    raise ValueError(f"v2 activity missing {field}")

    # Keep the renderer's established field names while reading v2's snake_case contract.
    positions = [
        {
            "title": row.get("title"), "slug": row.get("slug"), "outcome": row.get("outcome"),
            "size": row.get("current_size"), "avgPrice": row.get("avg_price"),
            "curPrice": row.get("current_price"), "currentValue": row.get("current_value"),
            "cashPnl": row.get("unrealized_pnl"), "percentPnl": row.get("percent_pnl"),
            "initialValue": row.get("entry_cost_usdc"), "realizedPnl": row.get("realized_pnl"),
        }
        for row in position_rows
    ]
    activity_payload = [
        {**row, "conditionId": row.get("condition_id"),
         "outcomeIndex": row.get("outcome_index"), "usdcSize": row.get("usdc_size")}
        for row in activity_rows
    ]

    return {
        "user": user,
        "positions": positions,
        "value": [value_payload],
        "activity": activity_payload,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _fmt_return(pct: float | None) -> str:
    return "-" if pct is None else f"{pct:+.1f}%"


RETURN_WINDOWS = (("24h", 1), ("7d", 7), ("30d", 30), ("90d", 90), ("Since 2026", None))


def window_returns(
    activity: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    since_ts: int = SINCE_2026_TS,
) -> list[dict[str, Any]]:
    """Return on capital for trades *entered* in each time window.

    Trades are grouped per market/outcome and assigned to the window of their first
    BUY. Value returned = redemptions + sale proceeds + current value of any still
    held shares (lost positions are worth 0), so the result includes unrealized P&L.
    """
    now = now or datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    trades: dict[tuple[str, str], dict[str, float]] = {}
    for row in activity:
        if not isinstance(row, dict) or (_as_int(row.get("timestamp")) or 0) < since_ts:
            continue
        kind = str(row.get("type") or "").upper()
        side = str(row.get("side") or "").upper()
        usdc = _as_float(row.get("usdcSize") if row.get("usdcSize") is not None else row.get("size"))
        key = (str(row.get("slug") or row.get("conditionId") or ""), str(row.get("outcome") or ""))
        t = trades.setdefault(key, {"first": float("inf"), "cost": 0.0, "returned": 0.0})
        ts = _as_int(row.get("timestamp")) or 0
        if kind == "TRADE" and side == "BUY":
            t["first"] = min(t["first"], ts)
            t["cost"] += usdc
        elif kind == "REDEEM" or (kind == "TRADE" and side == "SELL"):
            t["returned"] += usdc
    for pos in positions:
        key = (str(pos.get("slug") or ""), str(pos.get("outcome") or ""))
        if key in trades:
            trades[key]["returned"] += _as_float(pos.get("currentValue"))

    out = []
    for label, days in RETURN_WINDOWS:
        cutoff = since_ts if days is None else max(since_ts, now_ts - days * 86400)
        cohort = [t for t in trades.values() if t["cost"] > 0 and t["first"] >= cutoff]
        cost = sum(t["cost"] for t in cohort)
        returned = sum(t["returned"] for t in cohort)
        out.append({
            "label": label, "trades": len(cohort), "invested": cost, "returned": returned,
            "pnl": returned - cost, "return_pct": (returned - cost) / cost * 100 if cost > 0 else None,
        })
    return out


def capital_return(
    activity: list[dict[str, Any]], portfolio_value: float, cash: float | None
) -> dict[str, float | None]:
    """Overall return on net deposited capital (equity vs. money put in)."""
    deposits = withdrawals = 0.0
    for row in activity:
        kind = str(row.get("type") or "").upper()
        amount = _as_float(row.get("usdcSize") if row.get("usdcSize") is not None else row.get("size"))
        if kind == "DEPOSIT":
            deposits += amount
        elif kind == "WITHDRAWAL":
            withdrawals += amount
    equity = portfolio_value + (cash or 0.0)
    pnl = equity + withdrawals - deposits
    return {
        "deposits": deposits, "withdrawals": withdrawals, "equity": equity, "pnl": pnl,
        "return_pct": pnl / deposits * 100 if deposits > 0 else None,
    }


HISTORY_MIN_GAP_S = 3600
HISTORY_WINDOWS = (("24h", 1), ("7d", 7), ("30d", 30), ("90d", 90))


def make_snapshot(
    payload: dict[str, Any], spendable_usdc: float | None, *, now: datetime | None = None
) -> dict[str, float]:
    cap = capital_return(
        [a for a in payload.get("activity", []) if isinstance(a, dict)],
        _portfolio_value(payload), spendable_usdc,
    )
    return {
        "ts": int((now or datetime.now(timezone.utc)).timestamp()),
        "equity": float(cap["equity"] or 0.0),
        "deposits": float(cap["deposits"] or 0.0),
        "withdrawals": float(cap["withdrawals"] or 0.0),
    }


def append_snapshot(history: list[dict[str, Any]], snap: dict[str, float]) -> list[dict[str, Any]]:
    """Append at most one snapshot per hour so the series stays small."""
    if history and snap["ts"] - int(history[-1].get("ts", 0)) < HISTORY_MIN_GAP_S:
        return history
    return [*history, snap]


def history_returns(history: list[dict[str, Any]], current: dict[str, float]) -> list[dict[str, Any]]:
    """Flow-adjusted equity return per window: deposits/withdrawals are not counted as gains."""
    rows = sorted((h for h in history if isinstance(h, dict) and "ts" in h), key=lambda h: h["ts"])
    out = []
    for label, days in HISTORY_WINDOWS:
        target = current["ts"] - days * 86400
        past = [h for h in rows if h["ts"] <= target]
        if not past:
            out.append({"label": label, "pnl": None, "return_pct": None,
                        "since": rows[0]["ts"] if rows else None})
            continue
        then = past[-1]
        flow = (current["deposits"] - current["withdrawals"]) - (then["deposits"] - then["withdrawals"])
        pnl = (current["equity"] - then["equity"]) - flow
        base = then["equity"] + max(flow, 0.0)
        out.append({"label": label, "pnl": pnl, "since": then["ts"],
                    "return_pct": pnl / base * 100 if base > 0 else None})
    return out


def _is_lost_position(p: dict[str, Any]) -> bool:
    """A position priced at 0 with no value is a resolved loser, not an open one."""
    return (
        _as_float(p.get("size")) > 0
        and _as_float(p.get("curPrice")) <= 0
        and _as_float(p.get("currentValue")) <= 0
    )


def _with_lost_positions(summary: dict[str, Any], lost: list[dict[str, Any]]) -> dict[str, Any]:
    if not lost:
        return summary
    rows = [
        {
            "timestamp": None, "title": p.get("title"), "slug": p.get("slug"),
            "outcome": p.get("outcome"), "size": _as_float(p.get("size")),
            "proceeds": 0.0, "cost": _as_float(p.get("initialValue")),
            "pnl": -_as_float(p.get("initialValue")), "lost": True,
        }
        for p in lost
    ]
    out = dict(summary)
    out["closed"] = list(summary.get("closed", [])) + rows
    out["closed_count"] = len(out["closed"])
    out["losses"] = _as_float(summary.get("losses")) + len(rows)
    out["realized_pnl"] = _as_float(summary.get("realized_pnl")) + sum(r["pnl"] for r in rows)
    out["win_rate"] = _as_float(summary.get("wins")) / max(out["wins"] + out["losses"], 1)
    return out


def _portfolio_value(payload: dict[str, Any]) -> float:
    rows = payload.get("value") or []
    if isinstance(rows, list) and rows:
        return _as_float(rows[0].get("value"))
    return sum(_as_float(p.get("currentValue")) for p in payload.get("positions", []))


def _fetch_spendable_usdc_from_env() -> float | None:
    try:
        from polyautomate.runtime.longshot_executor import _fetch_usdc_balance

        return _fetch_usdc_balance()
    except Exception:
        return None


def render_data_api_html(
    payload: dict[str, Any],
    *,
    spendable_usdc: float | None = None,
    history: list[dict[str, Any]] | None = None,
) -> str:
    all_positions = [p for p in payload.get("positions", []) if isinstance(p, dict)]
    # Resolved losers stay in the API's OPEN list at price 0 until cleared; they are
    # already closed, so treat them as realized losses rather than current positions.
    lost_positions = [p for p in all_positions if _is_lost_position(p)]
    positions = sorted(
        [p for p in all_positions if not _is_lost_position(p)],
        key=lambda p: _as_float(p.get("currentValue")),
        reverse=True,
    )
    user = str(payload.get("user") or "")
    fetched_at = str(payload.get("fetched_at") or "")
    total_value = _portfolio_value(payload)
    total_initial = sum(_as_float(p.get("initialValue")) for p in positions)
    unrealized_pnl = sum(_as_float(p.get("cashPnl")) for p in positions)
    activity_summary = realized_activity_summary([a for a in payload.get("activity", []) if isinstance(a, dict)])
    activity_summary = _with_lost_positions(activity_summary, lost_positions)
    realized_pnl = _as_float(activity_summary.get("realized_pnl"))
    total_pnl = realized_pnl + unrealized_pnl
    winners = sum(1 for p in positions if _as_float(p.get("cashPnl")) > 0)
    losers = sum(1 for p in positions if _as_float(p.get("cashPnl")) < 0)
    pnl_class = "good" if total_pnl >= 0 else "bad"

    max_value = max([_as_float(p.get("currentValue")) for p in positions] or [1.0])
    bars = "".join(
        f'<div class="bar {"good" if _as_float(p.get("cashPnl")) >= 0 else "bad"}" '
        f'title="{_esc(p.get("title"))}: {_money(_as_float(p.get("cashPnl")))}" '
        f'style="height:{max(8, min(130, _as_float(p.get("currentValue")) / max_value * 130)):.0f}px"></div>'
        for p in positions
    ) or '<div class="empty">No current positions returned by the Data API.</div>'

    rows = "".join(
        f"<tr>"
        f"<td><strong>{_esc(p.get('title'))}</strong><div class='sub'>{_esc(p.get('slug'))}</div></td>"
        f"<td>{_esc(p.get('outcome'))}</td>"
        f"<td>{_as_float(p.get('size')):.4g}</td>"
        f"<td>{_as_float(p.get('avgPrice')):.3f}</td>"
        f"<td>{_as_float(p.get('curPrice')):.3f}</td>"
        f"<td>{_usd(_as_float(p.get('currentValue')))}</td>"
        f"<td class='{ 'good' if _as_float(p.get('cashPnl')) >= 0 else 'bad' }'>{_money(_as_float(p.get('cashPnl')))}</td>"
        f"<td>{_as_float(p.get('percentPnl')):.1f}%</td>"
        f"</tr>"
        for p in positions
    ) or '<tr><td colspan="8" class="empty">No current positions.</td></tr>'

    returns_rows = "".join(
        f"<tr><td>{_esc(r['label'])}</td><td>{r['trades']}</td><td>{_usd(r['invested'])}</td>"
        f"<td>{_usd(r['returned'])}</td>"
        f"<td class='{'good' if r['pnl'] >= 0 else 'bad'}'>{_money(r['pnl'])}</td>"
        f"<td class='{'good' if r['pnl'] >= 0 else 'bad'}'>"
        f"{_fmt_return(r['return_pct'])}</td></tr>"
        for r in window_returns([a for a in payload.get("activity", []) if isinstance(a, dict)], all_positions)
    )

    cap = capital_return([a for a in payload.get("activity", []) if isinstance(a, dict)], total_value, spendable_usdc)
    if cap["return_pct"] is not None:
        cap_cls = "good" if cap["pnl"] >= 0 else "bad"
        returns_rows += (
            f"<tr><td><strong>Overall, on deposited capital</strong></td><td>-</td><td>{_usd(cap['deposits'])}</td>"
            f"<td>{_usd(cap['equity'])}</td><td class='{cap_cls}'>{_money(cap['pnl'])}</td>"
            f"<td class='{cap_cls}'><strong>{_fmt_return(cap['return_pct'])}</strong></td></tr>"
        )

    history_rows = ""
    if history is not None:
        snap = make_snapshot(payload, spendable_usdc)
        for r in history_returns(history, snap):
            if r["return_pct"] is None:
                since = ""
                if r["since"]:
                    since = f" (tracking since {datetime.fromtimestamp(r['since'], tz=timezone.utc):%Y-%m-%d %H:%M} UTC)"
                history_rows += f"<tr><td>Last {r['label']}</td><td colspan='2' class='sub'>collecting data{since}</td></tr>"
            else:
                cls = "good" if r["pnl"] >= 0 else "bad"
                history_rows += (
                    f"<tr><td>Last {r['label']}</td><td class='{cls}'>{_money(r['pnl'])}</td>"
                    f"<td class='{cls}'><strong>{_fmt_return(r['return_pct'])}</strong></td></tr>"
                )

    closed_rows = "".join(
        f"<tr><td><strong>{_esc(a.get('title'))}</strong><div class='sub'>{_esc(a.get('slug'))}</div></td>"
        f"<td>{'Resolved (lost)' if a.get('lost') else _activity_time(a).strftime('%Y-%m-%d %H:%M UTC')}</td>"
        f"<td>{_esc(a.get('outcome'))}</td>"
        f"<td>{_as_float(a.get('size')):.4g}</td>"
        f"<td>{_usd(_as_float(a.get('cost')))}</td>"
        f"<td>{_usd(_as_float(a.get('proceeds')))}</td>"
        f"<td class='{ 'good' if _as_float(a.get('pnl')) >= 0 else 'bad' }'>{_money(_as_float(a.get('pnl')))}</td></tr>"
        for a in sorted(activity_summary.get("closed", []), key=lambda r: (r.get("lost") is None, _as_int(r.get("timestamp")) or 0))[-25:][::-1]
    ) or '<tr><td colspan="7" class="empty">No redeemed/closed trades since 2026-01-01.</td></tr>'

    recent_activity = [
        a for a in payload.get("activity", []) if isinstance(a, dict) and a.get("type") in {"DEPOSIT", "WITHDRAWAL", "TRADE", "REDEEM"}
    ][:12]
    activity_rows = "".join(
        f"<tr><td>{_esc(a.get('type'))}</td>"
        f"<td>{datetime.fromtimestamp(_as_int(a.get('timestamp')) or 0, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</td>"
        f"<td>{_money(_as_float(a.get('usdcSize') or a.get('size')))}</td>"
        f"<td>{_esc(a.get('outcome'))}</td>"
        f"<td>{_esc(a.get('title'))}</td></tr>"
        for a in recent_activity
    ) or '<tr><td colspan="5" class="empty">No recent activity.</td></tr>'

    spendable_text = _usd(spendable_usdc)
    spendable_note = ""
    if spendable_usdc is not None and spendable_usdc < 5:
        spendable_note = "Below typical 5-share minimum order notional for expensive NO tokens."

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="60">
  <title>Polyautomate Portfolio</title>
  <style>
    :root {{ color-scheme: dark; --bg:#09110d; --card:#111d17; --line:#234031; --text:#eef7ef; --muted:#8aa092; --good:#49d17d; --bad:#ff6b6b; --gold:#e6c56b; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: radial-gradient(circle at top left, #203b2d 0, #09110d 38%, #050806 100%); color:var(--text); }}
    main {{ max-width:1200px; margin:0 auto; padding:32px 20px 56px; }}
    header {{ display:flex; justify-content:space-between; gap:24px; align-items:flex-end; margin-bottom:28px; }}
    h1 {{ margin:0; font-size:40px; letter-spacing:-0.04em; }}
    h2 {{ margin:0 0 14px; font-size:18px; }}
    .sub {{ color:var(--muted); margin-top:6px; font-size:13px; }}
    .grid {{ display:grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap:14px; margin-bottom:18px; }}
    .card {{ background:linear-gradient(180deg, rgba(255,255,255,.05), rgba(255,255,255,.02)); border:1px solid var(--line); border-radius:18px; padding:18px; box-shadow:0 24px 80px rgba(0,0,0,.22); }}
    .label {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.12em; }}
    .value {{ font-size:30px; font-weight:800; margin-top:8px; letter-spacing:-0.03em; }}
    .good {{ color:var(--good); }} .bad {{ color:var(--bad); }} .gold {{ color:var(--gold); }}
    .chart {{ display:flex; align-items:flex-end; gap:5px; height:160px; padding-top:20px; border-bottom:1px solid var(--line); overflow:hidden; }}
    .bar {{ width:18px; min-width:8px; border-radius:8px 8px 0 0; opacity:.85; }}
    .bar.good {{ background:linear-gradient(var(--good), rgba(73,209,125,.18)); }}
    .bar.bad {{ background:linear-gradient(var(--bad), rgba(255,107,107,.18)); }}
    table {{ width:100%; border-collapse:collapse; font-size:14px; }}
    th, td {{ padding:12px 10px; border-bottom:1px solid rgba(255,255,255,.07); text-align:left; vertical-align:top; }}
    th {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.08em; }}
    td:first-child {{ max-width:520px; }}
    .stack {{ display:grid; grid-template-columns: 1fr; gap:18px; }}
    .empty {{ color:var(--muted); padding:20px; text-align:center; }}
    .pill {{ border:1px solid var(--line); border-radius:999px; padding:7px 10px; color:var(--muted); font-size:13px; }}
    .note {{ color:var(--muted); margin:-6px 0 12px; font-size:13px; line-height:1.45; }}
    @media (max-width: 800px) {{ header {{ display:block; }} .grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} .value {{ font-size:24px; }} main {{ padding:22px 12px 36px; }} table {{ font-size:12px; }} }}
  </style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>Longshot Portfolio</h1>
      <div class="sub">Live Data API view for {_esc(_short_addr(user))}. Auto-refreshes every 60 seconds.</div>
    </div>
    <div class="pill">Fetched: {_format_dt(fetched_at)}</div>
  </header>

  <section class="grid">
    <div class="card"><div class="label">Portfolio value</div><div class="value">{_usd(total_value)}</div><div class="sub">{len(positions)} current positions</div></div>
    <div class="card"><div class="label">Total P&L since 2026</div><div class="value {pnl_class}">{_money(total_pnl)}</div><div class="sub">Realized {_money(realized_pnl)} · unrealized {_money(unrealized_pnl)}</div></div>
    <div class="card"><div class="label">Spendable CLOB cash</div><div class="value {'gold' if spendable_usdc is not None and spendable_usdc < 5 else ''}">{spendable_text}</div><div class="sub">{_esc(spendable_note)}</div></div>
    <div class="card"><div class="label">Closed trade hit rate</div><div class="value">{_pct(_as_float(activity_summary.get('win_rate')))}</div><div class="sub">{activity_summary.get('wins')} wins · {activity_summary.get('losses')} losses · {activity_summary.get('closed_count')} closed</div></div>
    <div class="card"><div class="label">Current hit rate</div><div class="value">{_pct(winners / max(winners + losers, 1))}</div><div class="sub">{winners} up · {losers} down · basis {_usd(total_initial)}</div></div>
  </section>

  <section class="card" style="margin-bottom:18px">
    <h2>Position Value Bars</h2>
    <div class="chart">{bars}</div>
  </section>

  <div class="stack">
    <section class="card">
      <h2>Returns by Time Frame</h2>
      <div class="note">Windowed rows: return on amount staked for trades entered in each window, (redeemed + current value &minus; staked) &divide; staked. Staked sums every buy, so money recycled into new trades counts again and these percentages understate the return on your own money. The last row is the true overall return: (portfolio value + cash &minus; deposits) &divide; deposits.</div>
      <table><thead><tr><th>Entered in</th><th>Trades</th><th>Staked / deposited</th><th>Value now</th><th>P&L</th><th>Return</th></tr></thead><tbody>{returns_rows}</tbody></table>
    </section>
    <section class="card">
      <h2>Portfolio Return (equity, net of deposits)</h2>
      <div class="note">Change in portfolio value + cash over the window, excluding deposits and withdrawals, divided by starting equity. Built from hourly snapshots, so each window fills in as history accumulates.</div>
      <table><thead><tr><th>Window</th><th>P&L</th><th>Return</th></tr></thead><tbody>{history_rows}</tbody></table>
    </section>
    <section class="card">
      <h2>Current Positions</h2>
      <table><thead><tr><th>Market</th><th>Side</th><th>Size</th><th>Avg</th><th>Now</th><th>Value</th><th>P&L</th><th>%</th></tr></thead><tbody>{rows}</tbody></table>
    </section>
    <section class="card">
      <h2>Closed / Redeemed Since 2026</h2>
      <div class="note">Realized P&L is estimated from Data API activity by matching BUY cost to later REDEEM proceeds for the same market/outcome. Open buys are excluded here and shown as unrealized above.</div>
      <table><thead><tr><th>Market</th><th>Redeemed</th><th>Outcome</th><th>Size</th><th>Cost</th><th>Proceeds</th><th>P&L</th></tr></thead><tbody>{closed_rows}</tbody></table>
    </section>
    <section class="card">
      <h2>Historical Activity</h2>
      <div class="note">Deposits and trades below are past account events from Polymarket. They are not unallocated cash; use the Spendable CLOB cash card above for current capital available to the bot.</div>
      <table><thead><tr><th>Type</th><th>Time</th><th>Event amount</th><th>Outcome</th><th>Market</th></tr></thead><tbody>{activity_rows}</tbody></table>
    </section>
  </div>
</main>
</body>
</html>"""


def render_html(state: dict[str, Any], *, state_path: Path | None = None) -> str:
    summary = summarize(state)
    open_positions = sorted(_open_positions(state), key=lambda p: str(p.get("at") or ""), reverse=True)
    closed_positions = sorted(_closed_positions(state), key=lambda p: str(p.get("closed_at") or p.get("at") or ""), reverse=True)
    curve = equity_curve(state)
    pnl_class = "good" if summary.realized_pnl_usd >= 0 else "bad"
    bars = "".join(
        f'<div class="bar {"good" if point["cumulative_pnl_usd"] >= 0 else "bad"}" '
        f'title="{_esc(point["date"])} {_money(point["cumulative_pnl_usd"])}" '
        f'style="height:{max(8, min(120, abs(point["cumulative_pnl_usd"]) * 18 + 8)):.0f}px"></div>'
        for point in curve[-60:]
    ) or '<div class="empty">No closed positions yet.</div>'

    open_rows = "".join(
        f"<tr><td>{_esc(p.get('question') or p.get('slug'))}</td>"
        f"<td>{_format_dt(p.get('at'))}</td>"
        f"<td>{_as_float(p.get('yes_price')):.3f}</td>"
        f"<td>{_as_float(p.get('no_price')):.3f}</td>"
        f"<td>{_money(_as_float(p.get('entry_notional_usd')))}</td>"
        f"<td>{_format_dt(p.get('end_date'))}</td></tr>"
        for p in open_positions
    ) or '<tr><td colspan="6" class="empty">No open positions.</td></tr>'

    closed_rows = "".join(
        f"<tr><td>{_esc(p.get('question') or p.get('slug'))}</td>"
        f"<td>{_format_dt(p.get('closed_at') or p.get('at'))}</td>"
        f"<td>{_as_float(p.get('no_price')):.3f}</td>"
        f"<td>{_as_float(p.get('close_no_price')):.3f}</td>"
        f"<td class='{ 'good' if _as_float(p.get('pnl_usd')) >= 0 else 'bad' }'>{_money(_as_float(p.get('pnl_usd')))}</td>"
        f"<td>{_esc(p.get('closed_reason') or '-')}</td></tr>"
        for p in closed_positions[:100]
    ) or '<tr><td colspan="6" class="empty">No closed positions.</td></tr>'

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="60">
  <title>Polyautomate Portfolio</title>
  <style>
    :root {{ color-scheme: dark; --bg:#09110d; --card:#111d17; --line:#234031; --text:#eef7ef; --muted:#8aa092; --good:#49d17d; --bad:#ff6b6b; --gold:#e6c56b; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: radial-gradient(circle at top left, #203b2d 0, #09110d 38%, #050806 100%); color:var(--text); }}
    main {{ max-width:1200px; margin:0 auto; padding:32px 20px 56px; }}
    header {{ display:flex; justify-content:space-between; gap:24px; align-items:flex-end; margin-bottom:28px; }}
    h1 {{ margin:0; font-size:40px; letter-spacing:-0.04em; }}
    h2 {{ margin:0 0 14px; font-size:18px; }}
    .sub {{ color:var(--muted); margin-top:8px; }}
    .grid {{ display:grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap:14px; margin-bottom:18px; }}
    .card {{ background:linear-gradient(180deg, rgba(255,255,255,.05), rgba(255,255,255,.02)); border:1px solid var(--line); border-radius:18px; padding:18px; box-shadow:0 24px 80px rgba(0,0,0,.22); }}
    .label {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.12em; }}
    .value {{ font-size:30px; font-weight:800; margin-top:8px; letter-spacing:-0.03em; }}
    .good {{ color:var(--good); }} .bad {{ color:var(--bad); }}
    .chart {{ display:flex; align-items:flex-end; gap:4px; height:150px; padding-top:20px; border-bottom:1px solid var(--line); overflow:hidden; }}
    .bar {{ width:10px; min-width:4px; border-radius:8px 8px 0 0; opacity:.85; }}
    .bar.good {{ background:linear-gradient(var(--good), rgba(73,209,125,.18)); }}
    .bar.bad {{ background:linear-gradient(var(--bad), rgba(255,107,107,.18)); }}
    table {{ width:100%; border-collapse:collapse; font-size:14px; }}
    th, td {{ padding:12px 10px; border-bottom:1px solid rgba(255,255,255,.07); text-align:left; vertical-align:top; }}
    th {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.08em; }}
    td:first-child {{ max-width:520px; }}
    .stack {{ display:grid; grid-template-columns: 1fr; gap:18px; }}
    .empty {{ color:var(--muted); padding:20px; text-align:center; }}
    .pill {{ border:1px solid var(--line); border-radius:999px; padding:7px 10px; color:var(--muted); font-size:13px; }}
    @media (max-width: 800px) {{ header {{ display:block; }} .grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} .value {{ font-size:24px; }} main {{ padding:22px 12px 36px; }} table {{ font-size:12px; }} }}
  </style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>Longshot Portfolio</h1>
      <div class="sub">Read-only view of executor state{f' at <code>{_esc(state_path)}</code>' if state_path else ''}. Auto-refreshes every 60 seconds.</div>
    </div>
    <div class="pill">Last bot cycle: {_format_dt(summary.last_run_at)} · candidates: {summary.last_candidates if summary.last_candidates is not None else '-'}</div>
  </header>

  <section class="grid">
    <div class="card"><div class="label">Realized P&L</div><div class="value {pnl_class}">{_money(summary.realized_pnl_usd)}</div></div>
    <div class="card"><div class="label">Win rate</div><div class="value">{_pct(summary.win_rate)}</div><div class="sub">{summary.wins} wins · {summary.losses} losses</div></div>
    <div class="card"><div class="label">Open exposure</div><div class="value">{_money(summary.open_entry_notional_usd)}</div><div class="sub">{summary.open_count} open positions</div></div>
    <div class="card"><div class="label">Closed trades</div><div class="value">{summary.closed_count}</div><div class="sub">Avg {_money(summary.avg_closed_pnl_usd)} · best {_money(summary.best_closed_pnl_usd)} · worst {_money(summary.worst_closed_pnl_usd)}</div></div>
  </section>

  <section class="card" style="margin-bottom:18px">
    <h2>Equity Curve</h2>
    <div class="chart">{bars}</div>
  </section>

  <div class="stack">
    <section class="card">
      <h2>Open Positions</h2>
      <table><thead><tr><th>Market</th><th>Opened</th><th>YES</th><th>NO</th><th>Entry notional</th><th>End date</th></tr></thead><tbody>{open_rows}</tbody></table>
    </section>

    <section class="card">
      <h2>Closed Positions</h2>
      <table><thead><tr><th>Market</th><th>Closed</th><th>Entry NO</th><th>Close NO</th><th>P&L</th><th>Reason</th></tr></thead><tbody>{closed_rows}</tbody></table>
    </section>
  </div>
</main>
</body>
</html>"""


def write_report(state_path: Path, output_path: Path) -> None:
    state = load_state(state_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_html(state, state_path=state_path), encoding="utf-8")


def write_data_api_report(
    user: str,
    output_path: Path,
    *,
    include_clob_balance: bool = False,
    history: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    """Write the report. If ``history`` is given, returns it with a new snapshot appended."""
    payload = fetch_data_api_portfolio(user)
    spendable_usdc = _fetch_spendable_usdc_from_env() if include_clob_balance else None
    new_history = None
    if history is not None:
        new_history = append_snapshot(history, make_snapshot(payload, spendable_usdc))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        render_data_api_html(payload, spendable_usdc=spendable_usdc, history=new_history),
        encoding="utf-8",
    )
    return new_history


def serve(state_path: Path, host: str, port: int, *, user: str | None = None, include_clob_balance: bool = False) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            if self.path not in {"/", "/index.html"}:
                self.send_response(404)
                self.end_headers()
                return
            try:
                if user:
                    spendable_usdc = _fetch_spendable_usdc_from_env() if include_clob_balance else None
                    body = render_data_api_html(
                        fetch_data_api_portfolio(user),
                        spendable_usdc=spendable_usdc,
                    ).encode("utf-8")
                else:
                    body = render_html(load_state(state_path), state_path=state_path).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:  # pragma: no cover - defensive HTTP fallback
                body = f"portfolio render failed: {exc}".encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"portfolio_dashboard {self.address_string()} {fmt % args}")

    server = ThreadingHTTPServer((host, port), Handler)
    source = f"Data API user {user}" if user else f"state file {state_path}"
    print(f"Serving portfolio dashboard on http://{host}:{port} from {source}")
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="Render a read-only dashboard for the longshot executor state file.")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="Path to longshot-state.json")
    parser.add_argument("--user", help="Polymarket proxy/profile wallet address for Data API mode")
    parser.add_argument("--include-clob-balance", action="store_true", help="Read authenticated CLOB cash balance from POLYMARKET_* env vars")
    parser.add_argument("--out", type=Path, help="Write a static HTML report to this path")
    parser.add_argument("--serve", action="store_true", help="Serve the dashboard over HTTP")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host for --serve")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port for --serve")
    args = parser.parse_args()

    if args.serve:
        serve(args.state, args.host, args.port, user=args.user, include_clob_balance=args.include_clob_balance)
        return
    if args.out:
        if args.user:
            write_data_api_report(args.user, args.out, include_clob_balance=args.include_clob_balance)
        else:
            write_report(args.state, args.out)
        print(f"wrote {args.out}")
        return

    if args.user:
        payload = fetch_data_api_portfolio(args.user)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        state = load_state(args.state)
        summary = summarize(state)
        print(json.dumps(summary.__dict__, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
