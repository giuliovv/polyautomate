"""
Tests for the self-correcting bankroll changes in longshot_executor.py.

All Polymarket API calls are mocked — no real credentials required.
"""
from __future__ import annotations

import os
import sys
import types
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from polyautomate.runtime.longshot_executor import (
    _scan_candidates,
    InsufficientBalanceError,
    _compute_order_size,
    _fetch_usdc_balance,
    _maybe_send_insufficient_balance_notice,
    _place_order_signed,
)
from polyautomate.clients.live_data import GammaLiveDataAdapter
from polyautomate.exceptions import PolymarketAPIError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_VALID_CREDS = {
    "POLYMARKET_API_KEY": "test-key",
    # base64url("testsecret") — valid decodable string
    "POLYMARKET_SIGNING_KEY": "dGVzdHNlY3JldA==",
    "POLYMARKET_PASSPHRASE": "test-passphrase",
    "POLYMARKET_ADDRESS": "0x0000000000000000000000000000000000000001",
}


def _mock_response(json_body, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = str(json_body)
    resp.json.return_value = json_body
    return resp


class _FakeHttpSession:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.headers = {}
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _mock_response(self.payloads.pop(0))


class _FakeAcceptedOrder:
    def __init__(self, order_id="order-1", status="live"):
        self.order_id = order_id
        self.status = status


class _FakeRejectedOrder:
    def __init__(self, code, message):
        self.code = code
        self.message = message


class _FakeApiKeyCreds:
    @classmethod
    def model_validate(cls, payload):
        return payload


class _FakeBook:
    min_order_size = "5"
    tick_size = Decimal("0.01")


class _FakeSecureClientFactory:
    def __init__(self, client):
        self.client = client

    def create(self, **_kwargs):
        return self.client


class _FakeSecureClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.place_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get_order_book(self, token_id):
        return _FakeBook()

    def place_limit_order(self, **kwargs):
        self.place_calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _FakeRequestRejectedError(Exception):
    pass


def _install_fake_polymarket(monkeypatch, client):
    polymarket_mod = types.SimpleNamespace(
        AcceptedOrder=_FakeAcceptedOrder,
        ApiKeyCreds=_FakeApiKeyCreds,
        RejectedOrder=_FakeRejectedOrder,
        SecureClient=_FakeSecureClientFactory(client),
    )
    errors_mod = types.SimpleNamespace(RequestRejectedError=_FakeRequestRejectedError)
    monkeypatch.setitem(sys.modules, "polymarket", polymarket_mod)
    monkeypatch.setitem(sys.modules, "polymarket.errors", errors_mod)


# ---------------------------------------------------------------------------
# _fetch_usdc_balance
# ---------------------------------------------------------------------------

class TestFetchUsdcBalance:
    """Covers all response-shape variants and failure paths."""

    def _fetch(self, json_body, status_code=200):
        """Patch requests.get and valid env creds; return _fetch_usdc_balance()."""
        with patch.dict(os.environ, _VALID_CREDS, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get",
                   return_value=_mock_response(json_body, status_code)):
            return _fetch_usdc_balance()

    # --- flat-dict response shapes ---

    def test_flat_usdc_key(self):
        assert self._fetch({"USDC": "10.50"}) == pytest.approx(10.50)

    def test_flat_usdc_key_lowercase(self):
        assert self._fetch({"usdc": "7.00"}) == pytest.approx(7.00)

    def test_flat_free_key(self):
        assert self._fetch({"free": "3.25"}) == pytest.approx(3.25)

    def test_flat_available_key(self):
        assert self._fetch({"available": "99.0"}) == pytest.approx(99.0)

    def test_flat_collateral_key(self):
        assert self._fetch({"collateral": "50.0"}) == pytest.approx(50.0)

    def test_flat_balance_key(self):
        assert self._fetch({"balance": "42.0"}) == pytest.approx(42.0)

    # --- nested-list response shapes ---

    def test_nested_balances_list(self):
        payload = {"balances": [{"asset": "USDC", "balance": "12.34"}]}
        assert self._fetch(payload) == pytest.approx(12.34)

    def test_nested_data_list(self):
        payload = {"data": [{"asset": "ETH", "balance": "0"}, {"asset": "USDC", "balance": "5.0"}]}
        assert self._fetch(payload) == pytest.approx(5.0)

    def test_nested_collateral_asset(self):
        payload = {"balances": [{"asset": "COLLATERAL", "balance": "20.0"}]}
        assert self._fetch(payload) == pytest.approx(20.0)

    # --- value type variants ---

    def test_float_value_not_string(self):
        assert self._fetch({"USDC": 8.5}) == pytest.approx(8.5)

    def test_zero_balance(self):
        assert self._fetch({"USDC": "0.00"}) == pytest.approx(0.0)

    def test_refreshes_stale_low_balance(self):
        responses = [
            _mock_response({"balance": "2092376"}),
            _mock_response({}),
            _mock_response({"balance": "36949124"}),
        ]
        with patch.dict(os.environ, _VALID_CREDS, clear=False), \
             patch(
                 "polyautomate.runtime.longshot_executor.requests.get",
                 side_effect=responses,
             ) as mock_get:
            result = _fetch_usdc_balance()

        assert result == pytest.approx(36.949124)
        urls = [call.args[0] for call in mock_get.call_args_list]
        assert urls == [
            "https://clob.polymarket.com/balance-allowance",
            "https://clob.polymarket.com/balance-allowance/update",
            "https://clob.polymarket.com/balance-allowance",
        ]

    # --- error / unrecognised shapes ---

    def test_http_error_returns_none(self):
        assert self._fetch({"USDC": "10"}, status_code=401) is None

    def test_api_raises_exception(self):
        with patch.dict(os.environ, _VALID_CREDS, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get",
                   side_effect=Exception("network error")):
            assert _fetch_usdc_balance() is None

    def test_non_dict_response(self):
        assert self._fetch(None) is None
        assert self._fetch([]) is None
        assert self._fetch("bad") is None

    def test_unparseable_dict(self):
        # Dict with no recognised keys → None
        assert self._fetch({"foo": "bar"}) is None

    def test_bad_value_type_falls_through(self):
        # Unparseable value in flat key → None, no crash
        assert self._fetch({"USDC": "not-a-number"}) is None

    # --- missing credentials ---

    def test_missing_all_credentials_returns_none(self):
        no_creds = {
            "POLYMARKET_API_KEY": "",
            "POLYMARKET_SIGNING_KEY": "",
            "POLYMARKET_PASSPHRASE": "",
            "POLYMARKET_ADDRESS": "",
        }
        with patch.dict(os.environ, no_creds, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get") as mock_get:
            result = _fetch_usdc_balance()
        assert result is None
        mock_get.assert_not_called()

    def test_missing_secret_returns_none(self):
        creds = {**_VALID_CREDS, "POLYMARKET_SIGNING_KEY": ""}
        with patch.dict(os.environ, creds, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get") as mock_get:
            result = _fetch_usdc_balance()
        assert result is None
        mock_get.assert_not_called()

    def test_invalid_secret_encoding_returns_none(self):
        # Python's base64 module silently strips non-alphabet chars, so a
        # string like "!!!not-base64!!!" will still "decode" to garbage bytes.
        # The function should make the request (with a garbage signature), get
        # an unrecognised response shape, and return None without crashing.
        creds = {**_VALID_CREDS, "POLYMARKET_SIGNING_KEY": "!!!not-base64!!!"}
        with patch.dict(os.environ, creds, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get",
                   return_value=_mock_response({"unrecognised_key": "10.0"})):
            result = _fetch_usdc_balance()
        assert result is None

    def test_signs_request_with_poly_headers(self):
        """Verify that POLY_* headers are sent (not X-* headers)."""
        with patch.dict(os.environ, _VALID_CREDS, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get",
                   return_value=_mock_response({"USDC": "1.0"})) as mock_get:
            _fetch_usdc_balance()
        _, call_kwargs = mock_get.call_args
        headers = call_kwargs.get("headers", {})
        assert "POLY_API_KEY" in headers
        assert "POLY_SIGNATURE" in headers
        assert "POLY_TIMESTAMP" in headers
        assert "POLY_PASSPHRASE" in headers
        # Must NOT use the old ed25519 header scheme
        assert "X-API-Key" not in headers
        assert "X-Signature" not in headers

    def test_uses_correct_endpoint(self):
        """Verify the correct endpoint and query param are used."""
        with patch.dict(os.environ, _VALID_CREDS, clear=False), \
             patch("polyautomate.runtime.longshot_executor.requests.get",
                   return_value=_mock_response({"USDC": "1.0"})) as mock_get:
            _fetch_usdc_balance()
        call_args, call_kwargs = mock_get.call_args
        url = call_args[0] if call_args else call_kwargs.get("url", "")
        assert "/balance-allowance" in url
        params = call_kwargs.get("params", {})
        assert params.get("asset_type") == "COLLATERAL"


# ---------------------------------------------------------------------------
# _place_order_signed — post-only configuration
# ---------------------------------------------------------------------------

class TestPlaceOrderSigned:
    BASE_ENV = {
        "LONGSHOT_MIN_ORDER_SIZE_SHARES": "5",
        "LONGSHOT_ALLOW_TAKER_FALLBACK": "1",
    }

    def _place(self, monkeypatch, client, extra_env=None, live_bankroll_usd=None):
        env = dict(self.BASE_ENV)
        if extra_env:
            env.update(extra_env)
        _install_fake_polymarket(monkeypatch, client)
        with patch.dict(os.environ, env, clear=False):
            return _place_order_signed(
                token_id="token-1",
                side="buy",
                price=0.711,
                size=2.0,
                api_key="api",
                api_secret="secret",
                api_passphrase="pass",
                private_key="pk",
                funder="wallet",
                signature_type=1,
                live_bankroll_usd=live_bankroll_usd,
            )

    def test_default_places_non_post_only_order(self, monkeypatch):
        client = _FakeSecureClient([_FakeAcceptedOrder()])

        order_id, status, submitted_size, min_order_size, clamped, taker_fallback = self._place(
            monkeypatch,
            client,
        )

        assert order_id == "order-1"
        assert status == "live"
        assert submitted_size == pytest.approx(5.0)
        assert min_order_size == pytest.approx(5.0)
        assert clamped is True
        assert taker_fallback is False
        assert client.place_calls == [
            {
                "token_id": "token-1",
                "price": 0.71,
                "size": 5.0,
                "side": "BUY",
                "post_only": False,
            }
        ]

    def test_explicit_post_only_retries_as_taker_on_crossing_error(self, monkeypatch):
        client = _FakeSecureClient(
            [
                _FakeRequestRejectedError("invalid post-only order: order crosses book"),
                _FakeAcceptedOrder(order_id="order-2"),
            ]
        )

        order_id, _, _, _, _, taker_fallback = self._place(
            monkeypatch,
            client,
            extra_env={"LONGSHOT_POST_ONLY": "1"},
        )

        assert order_id == "order-2"
        assert taker_fallback is True
        assert [call["post_only"] for call in client.place_calls] == [True, False]

    def test_raises_insufficient_balance_below_required_notional(self, monkeypatch):
        """min order clamps to 5 shares @ 0.71 = $3.55 required; $3.00 isn't enough."""
        client = _FakeSecureClient([_FakeAcceptedOrder()])

        with pytest.raises(InsufficientBalanceError):
            self._place(monkeypatch, client, live_bankroll_usd=3.0)

        # The whole point is to not even attempt an order we know will be
        # rejected — confirm no API call was made.
        assert client.place_calls == []

    def test_proceeds_when_balance_covers_required_notional(self, monkeypatch):
        client = _FakeSecureClient([_FakeAcceptedOrder()])

        order_id, *_ = self._place(monkeypatch, client, live_bankroll_usd=4.0)

        assert order_id == "order-1"
        assert len(client.place_calls) == 1

    def test_no_balance_check_when_live_bankroll_usd_omitted(self, monkeypatch):
        """Default (None) preserves old behaviour — no check, order proceeds."""
        client = _FakeSecureClient([_FakeAcceptedOrder()])

        order_id, *_ = self._place(monkeypatch, client)

        assert order_id == "order-1"


# ---------------------------------------------------------------------------
# _maybe_send_insufficient_balance_notice — daily dedup
# ---------------------------------------------------------------------------

class TestInsufficientBalanceNotice:
    def test_sends_once_per_day(self):
        from datetime import datetime, timezone
        from polyautomate.runtime import longshot_executor as mod

        state: dict = {}
        now = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)

        with patch.object(mod, "_send_telegram_message") as mock_send:
            _maybe_send_insufficient_balance_notice(state, now, "balance too low")
            _maybe_send_insufficient_balance_notice(state, now, "balance too low")

        assert mock_send.call_count == 1
        assert state["insufficient_balance_notified_day"] == "2026-08-20"

    def test_sends_again_on_a_new_day(self):
        from datetime import datetime, timezone
        from polyautomate.runtime import longshot_executor as mod

        state = {"insufficient_balance_notified_day": "2026-08-19"}
        now = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)

        with patch.object(mod, "_send_telegram_message") as mock_send:
            _maybe_send_insufficient_balance_notice(state, now, "still too low")

        assert mock_send.call_count == 1
        assert state["insufficient_balance_notified_day"] == "2026-08-20"


# ---------------------------------------------------------------------------
# _compute_order_size — bankroll_usd parameter
# ---------------------------------------------------------------------------

class TestComputeOrderSizeBankroll:
    """Verifies that explicit bankroll_usd overrides the env var."""

    BASE_ENV = {
        "LONGSHOT_USE_KELLY": "1",
        "LONGSHOT_KELLY_FRACTION": "0.25",
        "LONGSHOT_MAX_BANKROLL_FRACTION": "0.03",
        "LONGSHOT_MIN_NOTIONAL_USD": "2",
        "LONGSHOT_MAX_NOTIONAL_USD": "25",
    }

    def _size(self, bankroll_usd=None, yes_price=0.30, no_price=0.70, extra_env=None):
        env = dict(self.BASE_ENV)
        if extra_env:
            env.update(extra_env)
        with patch.dict(os.environ, env, clear=False):
            return _compute_order_size(
                yes_price=yes_price,
                no_price=no_price,
                fallback_size=5.0,
                bankroll_usd=bankroll_usd,
            )

    def test_explicit_bankroll_used(self):
        """Passing bankroll_usd=10 should give a different result than bankroll=500."""
        s_small = self._size(bankroll_usd=10.0)
        s_large = self._size(bankroll_usd=500.0)
        # Both clamp to min_notional=2 for very small bankroll, but notional differs
        assert s_small.notional_usd <= s_large.notional_usd

    def test_none_falls_back_to_env_var(self):
        """When bankroll_usd=None, should read LONGSHOT_BANKROLL_USD from env."""
        s_env = self._size(bankroll_usd=None, extra_env={"LONGSHOT_BANKROLL_USD": "200"})
        s_explicit = self._size(bankroll_usd=200.0)
        assert s_env.notional_usd == pytest.approx(s_explicit.notional_usd)

    def test_small_bankroll_clamps_to_min_notional(self):
        """bankroll=10, max_fraction=3% → $0.30 → clamped up to min_notional=$2."""
        s = self._size(bankroll_usd=10.0)
        assert s.notional_usd == pytest.approx(2.0)
        assert s.method == "kelly"

    def test_large_bankroll_clamps_to_max_notional(self):
        """bankroll=10000, 3% = $300 → clamped down to max_notional=$25."""
        s = self._size(bankroll_usd=10_000.0)
        assert s.notional_usd == pytest.approx(25.0)

    def test_mid_range_bankroll_unclamped(self):
        """bankroll=300 → 3% = $9 → within [2, 25], no clamping."""
        s = self._size(bankroll_usd=300.0)
        assert 2.0 <= s.notional_usd <= 25.0
        assert s.notional_usd == pytest.approx(9.0, abs=1.0)

    def test_kelly_disabled_uses_fixed_fallback(self):
        s = self._size(bankroll_usd=10.0, extra_env={"LONGSHOT_USE_KELLY": "0"})
        assert s.method == "fixed"
        assert s.size == pytest.approx(5.0)

    def test_zero_bankroll_uses_fixed_fallback(self):
        s = self._size(bankroll_usd=0.0)
        assert s.method == "fixed"


# ---------------------------------------------------------------------------
# run_once — balance-check integration (mocked at the boundary)
# ---------------------------------------------------------------------------

class TestRunOnceBalanceGuard:
    """
    Exercises the early-exit path when balance < min_notional, and the
    fallback path when _fetch_usdc_balance returns None.
    Only the balance fetch and state I/O are mocked; no PMD calls made.
    """

    BASE_ENV = {
        "DRY_RUN": "0",
        "POLYMARKETDATA_API_KEY": "test-pmd-key",
        "POLYMARKET_API_KEY": "test-pm-key",
        "POLYMARKET_SIGNING_KEY": "aa" * 32,  # 64-char hex for ed25519
        "LONGSHOT_MIN_NOTIONAL_USD": "2",
        "LONGSHOT_BANKROLL_USD": "500",
        "LONGSHOT_STATE_PATH": "/tmp/test-longshot-state.json",
        "POLYMARKET_PASSPHRASE": "test-passphrase",
        "POLYMARKET_ADDRESS": "0x0000000000000000000000000000000000000001",
    }

    def _run(self, balance_return, extra_env=None):
        """
        Run run_once() with:
        - _fetch_usdc_balance patched to return balance_return
        - PMDClient patched to return empty market list (no candidates)
        - State I/O patched to avoid filesystem access
        """
        from polyautomate.runtime import longshot_executor as mod

        env = dict(self.BASE_ENV)
        if extra_env:
            env.update(extra_env)

        with patch.dict(os.environ, env, clear=False), \
             patch.object(mod, "_fetch_usdc_balance", return_value=balance_return), \
             patch.object(mod, "PMDClient") as mock_pmd_cls, \
             patch.object(mod, "_load_state", return_value={}), \
             patch.object(mod, "_save_state"):

            # PMD returns no markets → no candidates → returns 0 actions
            mock_pmd_cls.return_value.list_markets.return_value = iter([])
            mock_pmd_cls.return_value.get_market.side_effect = Exception("no open positions")

            return mod.run_once()

    def test_balance_below_min_notional_skips_cycle(self):
        """Balance of $1 with min_notional=$2 → return 0 immediately."""
        result = self._run(balance_return=1.0)
        assert result == 0

    def test_balance_at_min_notional_proceeds(self):
        """Balance of exactly $2 should not trigger the skip guard."""
        result = self._run(balance_return=2.0)
        assert result == 0  # 0 actions because no candidates, but didn't short-circuit

    def test_balance_above_min_notional_proceeds(self):
        result = self._run(balance_return=10.0)
        assert result == 0

    def test_fetch_failure_falls_back_to_env_bankroll(self):
        """None return from _fetch_usdc_balance → use LONGSHOT_BANKROLL_USD, don't crash."""
        result = self._run(balance_return=None)
        assert result == 0  # no candidates, but completed normally

    def test_dry_run_skips_balance_fetch(self):
        """In dry-run mode the balance fetch should never be called."""
        from polyautomate.runtime import longshot_executor as mod

        env = dict(self.BASE_ENV)
        env["DRY_RUN"] = "1"

        with patch.dict(os.environ, env, clear=False), \
             patch.object(mod, "_fetch_usdc_balance") as mock_fetch, \
             patch.object(mod, "PMDClient") as mock_pmd_cls, \
             patch.object(mod, "_load_state", return_value={}), \
             patch.object(mod, "_save_state"):

            mock_pmd_cls.return_value.list_markets.return_value = iter([])
            mock_pmd_cls.return_value.get_market.side_effect = Exception("skip")

            mod.run_once()

        mock_fetch.assert_not_called()


# ---------------------------------------------------------------------------
# GammaLiveDataAdapter / feature-flagged live data provider
# ---------------------------------------------------------------------------

class TestGammaLiveDataProvider:
    MARKET = {
        "id": "m1",
        "slug": "sample-longshot-market",
        "question": "Will sample happen?",
        "active": True,
        "closed": False,
        "endDate": "2026-12-31T00:00:00Z",
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.20", "0.80"]',
        "clobTokenIds": '["yes-token", "no-token"]',
        "spread": "0.02",
    }

    def test_adapter_normalizes_gamma_market_for_candidate_scan(self):
        session = _FakeHttpSession([[self.MARKET], self.MARKET, self.MARKET])
        adapter = GammaLiveDataAdapter(session=session)

        candidates = _scan_candidates(
            adapter,
            now=__import__("datetime").datetime(2026, 9, 9, tzinfo=__import__("datetime").timezone.utc),
            lookback_minutes=240,
            market_limit=10,
            min_days_left=2,
            longshot_threshold=0.40,
            min_price=0.02,
            max_price=0.96,
            max_spread=0.03,
            max_rel_spread=0.15,
            open_positions={},
        )

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.slug == "sample-longshot-market"
        assert candidate.yes_token_id == "yes-token"
        assert candidate.no_token_id == "no-token"
        assert candidate.yes_price == pytest.approx(0.20)
        assert candidate.no_price == pytest.approx(0.80)
        assert candidate.avg_spread == pytest.approx(0.02)

    def test_gamma_provider_does_not_require_polymarketdata_key(self):
        from polyautomate.runtime import longshot_executor as mod

        env = {
            "LONGSHOT_DATA_PROVIDER": "gamma_clob",
            "POLYMARKETDATA_API_KEY": "",
            "DRY_RUN": "1",
            "LONGSHOT_STATE_PATH": "/tmp/test-longshot-state.json",
        }

        with patch.dict(os.environ, env, clear=False), \
             patch.object(mod, "GammaLiveDataAdapter") as mock_gamma_cls, \
             patch.object(mod, "PMDClient") as mock_pmd_cls, \
             patch.object(mod, "_load_state", return_value={}), \
             patch.object(mod, "_save_state"):
            mock_gamma_cls.return_value.list_markets.return_value = iter([])

            assert mod.run_once() == 0

        mock_gamma_cls.assert_called_once()
        mock_pmd_cls.assert_not_called()


class TestLivePositionDedup:
    def test_stale_local_position_does_not_abort_dry_run(self):
        from polyautomate.runtime import longshot_executor as mod

        state = {"open_positions": {"old-market": {"slug": "old-market"}}, "closed_positions": []}
        env = {"LONGSHOT_DATA_PROVIDER": "gamma_clob", "DRY_RUN": "1",
               "LONGSHOT_DRY_RUN_LIVE_CHECKS": "1", "POLYMARKET_API_KEY": "key",
               "POLYMARKET_SIGNING_KEY": "secret", "POLYMARKET_PASSPHRASE": "pass",
               "POLYMARKET_ADDRESS": "0x0000000000000000000000000000000000000001"}
        with patch.dict(os.environ, env, clear=False), \
             patch.object(mod, "_fetch_usdc_balance", return_value=50), \
             patch.object(mod, "_fetch_live_position_slugs", return_value=set()), \
             patch.object(mod, "_load_state", return_value=state), \
             patch.object(mod, "_save_state"), \
             patch.object(mod, "_scan_candidates", return_value=[]) as scan, \
             patch.object(mod, "GammaLiveDataAdapter") as adapter:
            adapter.return_value.get_market.side_effect = PolymarketAPIError(404, "not found")
            assert mod.run_once() == 0

        assert "old-market" in state["open_positions"]
        assert "old-market" in scan.call_args.kwargs["open_positions"]

    def test_fetch_live_position_slugs_filters_positive_positions(self):
        from polyautomate.runtime import longshot_executor as mod

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [
                    {"slug": "owned-market", "current_size": 5},
                    {"slug": "zero-market", "current_size": 0},
                ], "pagination": {"has_more": False, "next_cursor": None}}

        with patch("polyautomate.runtime.longshot_executor.requests.get", return_value=Response()):
            assert mod._fetch_live_position_slugs("0xabc") == {"owned-market"}

    def test_fetch_live_position_slugs_fails_closed_on_missing_slug(self):
        from polyautomate.runtime import longshot_executor as mod

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"slug": "", "current_size": 3}],
                        "pagination": {"has_more": False, "next_cursor": None}}

        with patch("polyautomate.runtime.longshot_executor.requests.get", return_value=Response()):
            assert mod._fetch_live_position_slugs("0xabc") is None

    def test_fetch_live_position_slugs_returns_none_on_api_failure(self):
        from polyautomate.runtime import longshot_executor as mod

        with patch("polyautomate.runtime.longshot_executor.requests.get", side_effect=RuntimeError("boom")):
            assert mod._fetch_live_position_slugs("0xabc") is None

    def test_run_once_skips_candidate_already_owned_live(self):
        from polyautomate.runtime import longshot_executor as mod

        env = {
            "LONGSHOT_DATA_PROVIDER": "gamma_clob",
            "DRY_RUN": "0",
            "POLYMARKET_API_KEY": "test-pm-key",
            "POLYMARKET_SIGNING_KEY": "aa" * 32,
            "POLYMARKET_PASSPHRASE": "test-passphrase",
            "POLYMARKET_PRIVATE_KEY": "bb" * 32,
            "POLYMARKET_ADDRESS": "0x0000000000000000000000000000000000000001",
            "LONGSHOT_STATE_PATH": "/tmp/test-longshot-state.json",
        }
        candidate = mod.Candidate(
            slug="owned-market",
            question="Will owned happen?",
            yes_token_id="yes-token",
            no_token_id="no-token",
            yes_price=0.2,
            no_price=0.8,
            end_date=None,
            avg_spread=0.01,
            rel_spread=0.01,
        )

        with patch.dict(os.environ, env, clear=False), \
             patch.object(mod, "_fetch_usdc_balance", return_value=500), \
             patch.object(mod, "_fetch_live_position_slugs", return_value={"owned-market"}), \
             patch.object(mod, "_scan_candidates", return_value=[candidate]), \
             patch.object(mod, "_place_order_signed") as mock_place_order, \
             patch.object(mod, "_load_state", return_value={}), \
             patch.object(mod, "_save_state"):
            assert mod.run_once() == 0

        mock_place_order.assert_not_called()
