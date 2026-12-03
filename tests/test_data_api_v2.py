from unittest.mock import patch

import pytest

from polyautomate.clients.data_api_v2 import fetch_pages, fetch_value
from polyautomate.portfolio import fetch_data_api_portfolio, realized_activity_summary


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def test_fetch_pages_follows_cursor_and_preserves_filters():
    first = Response({"data": [{"slug": "first"}],
                      "pagination": {"has_more": True, "next_cursor": "next"}})
    second = Response({"data": [{"slug": "second"}],
                       "pagination": {"has_more": False, "next_cursor": None}})
    with patch("polyautomate.clients.data_api_v2.requests.get", side_effect=[first, second]) as get:
        rows = fetch_pages("positions", {"user": "0xabc", "status": "OPEN"})
    assert [row["slug"] for row in rows] == ["first", "second"]
    assert get.call_args_list[0].kwargs["params"] == {"user": "0xabc", "status": "OPEN"}
    assert get.call_args_list[1].kwargs["params"] == {"user": "0xabc", "status": "OPEN", "cursor": "next"}
    assert get.call_args_list[1].args[0].endswith("/v2/positions")


@pytest.mark.parametrize("payload", [
    [{"slug": "old-v1-shape"}],
    {"data": [], "pagination": {"has_more": True, "next_cursor": None}},
    {"data": [], "pagination": {"has_more": True, "next_cursor": "same"}},
])
def test_fetch_pages_rejects_incomplete_results(payload):
    responses = [Response(payload)] * 2
    with patch("polyautomate.clients.data_api_v2.requests.get", side_effect=responses):
        with pytest.raises(ValueError):
            fetch_pages("positions", {"user": "0xabc"})


def test_fetch_value_unwraps_v2_data():
    with patch("polyautomate.clients.data_api_v2.requests.get",
               return_value=Response({"data": {"value": 60.4}})):
        assert fetch_value("0xabc")["value"] == 60.4


def test_portfolio_maps_v2_economics_without_zeroing_fields():
    positions = [{"slug": "market", "title": "Market", "outcome": "No",
                  "current_size": 5, "avg_price": 0.8, "current_price": 0.9,
                  "current_value": 4.5, "entry_cost_usdc": 4.0,
                  "unrealized_pnl": 0.5, "percent_pnl": 12.5,
                  "realized_pnl": 0}]
    activity = [{"type": "TRADE", "side": "BUY", "timestamp": 1767225600,
                 "condition_id": "condition", "outcome_index": 0,
                 "size": 5, "usdc_size": 4.0},
                {"type": "REDEEM", "timestamp": 1767312000,
                 "condition_id": "condition", "outcome_index": 0,
                 "size": 5, "usdc_size": 5.0}]

    with patch("polyautomate.portfolio.fetch_pages", side_effect=[positions, activity]) as pages, \
         patch("polyautomate.portfolio.fetch_value", return_value={"value": 4.5}):
        payload = fetch_data_api_portfolio("0xabc")
    assert pages.call_args_list[0].kwargs == {"timeout": 20}
    assert pages.call_args_list[1].args[0] == "activity"
    assert pages.call_args_list[1].args[1]["exclude_deposits_withdrawals"] == "false"
    assert payload["positions"][0]["cashPnl"] == 0.5
    assert payload["positions"][0]["currentValue"] == 4.5
    assert payload["value"][0]["value"] == 4.5
    assert realized_activity_summary(payload["activity"])["realized_pnl"] == 1.0
