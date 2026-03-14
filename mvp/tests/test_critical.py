"""CRITICAL TESTS 1–4.

1. Settlement updates pnl, resolved_at, status, and nav.
2. Daily loss cap blocks on same-day negative pnl; resets on stale date.
3. Same-market dedup blocks opposite token in same condition_id.
4. Hold-to-resolution ranking produces positive roi/win_rate.
"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.conftest import (
    count_copy_trades,
    get_copy_trade,
    get_portfolio,
    seed_copy_trade,
    seed_market,
    seed_token_map,
    seed_trade,
    seed_wallet,
    set_portfolio,
)


# ═══════════════════════════════════════════════════════════════════════
# CRITICAL TEST 1: Settlement pipeline
# ═══════════════════════════════════════════════════════════════════════


class TestSettlement:
    """Prove that resolver.settle_once() correctly computes PnL,
    transitions status to RESOLVED, sets resolved_at, and moves NAV."""

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        """Seed two markets (one win, one loss) and two open paper trades."""
        # Market A resolves YES → our YES token wins
        await seed_token_map("t_win", "cond_a", "YES")
        await seed_market("cond_a", resolution="YES", active=False)

        # Market B resolves NO → our YES token loses
        await seed_token_map("t_lose", "cond_b", "YES")
        await seed_market("cond_b", resolution="NO", active=False)

        # Paper trades
        await seed_copy_trade(
            signal_tx_hash="tx_win",
            source_wallet="0xw1",
            market_id="cond_a",
            token_id="t_win",
            exec_price=0.40,
            filled_size_usdc=5.0,
        )
        await seed_copy_trade(
            signal_tx_hash="tx_lose",
            source_wallet="0xw2",
            market_id="cond_b",
            token_id="t_lose",
            exec_price=0.60,
            filled_size_usdc=5.0,
        )
        await set_portfolio(open_positions=2)

    async def test_winning_trade_pnl(self):
        from resolver import settle_once

        n = await settle_once()
        assert n == 2

        ct = await get_copy_trade("tx_win")
        # tokens = 5.00 / 0.40 = 12.5
        # payout = 12.5 × 1.0 = 12.5
        # pnl = 12.5 − 5.0 = 7.5
        assert ct.status == "RESOLVED"
        assert ct.resolved_at is not None
        assert ct.pnl == pytest.approx(7.5, abs=0.01)

    async def test_losing_trade_pnl(self):
        from resolver import settle_once

        await settle_once()

        ct = await get_copy_trade("tx_lose")
        # tokens = 5.00 / 0.60 = 8.3333
        # payout = 8.3333 × 0.0 = 0.0
        # pnl = 0.0 − 5.0 = −5.0
        assert ct.status == "RESOLVED"
        assert ct.resolved_at is not None
        assert ct.pnl == pytest.approx(-5.0, abs=0.01)

    async def test_nav_changes_from_1000(self):
        from resolver import settle_once

        await settle_once()

        p = await get_portfolio()
        # 1000 + 7.5 + (−5.0) = 1002.5
        assert p.nav == pytest.approx(1002.5, abs=0.01)
        assert p.nav != 1000.0

    async def test_peak_nav_updated(self):
        from resolver import settle_once

        await settle_once()

        p = await get_portfolio()
        assert p.peak_nav >= p.nav

    async def test_daily_pnl_accumulated(self):
        from resolver import settle_once

        await settle_once()

        p = await get_portfolio()
        assert p.daily_pnl == pytest.approx(2.5, abs=0.01)

    async def test_open_positions_decremented_to_zero(self):
        from resolver import settle_once

        await settle_once()

        p = await get_portfolio()
        assert p.open_positions == 0

    async def test_idempotent_second_pass(self):
        """Running settle_once again should settle 0 — already resolved."""
        from resolver import settle_once

        await settle_once()
        n2 = await settle_once()
        assert n2 == 0


# ═══════════════════════════════════════════════════════════════════════
# CRITICAL TEST 2: Daily loss cap
# ═══════════════════════════════════════════════════════════════════════


class TestDailyLossCap:
    """Prove that the 3% daily loss limit blocks trades when hit
    and resets correctly when the date is stale."""

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        pass

    def _signal(self, token_id: str = "tok_daily") -> dict:
        return {"token_id": token_id, "wallet_tier": "S"}

    async def test_allows_when_under_limit(self):
        """daily_pnl = −29.00 with nav=1000 → under 3% ($30) → allow."""
        from risk import RiskEngine

        await set_portfolio(nav=1000.0, daily_pnl=-29.0)
        d = await RiskEngine().check(self._signal())
        assert d.allow is True
        assert d.reason == "approved"

    async def test_blocks_when_at_limit(self):
        """daily_pnl = −31.00 with nav=1000 → over 3% ($30) → block."""
        from risk import RiskEngine

        await set_portfolio(nav=1000.0, daily_pnl=-31.0)
        d = await RiskEngine().check(self._signal())
        assert d.allow is False
        assert d.reason == "daily_loss_limit_hit"

    async def test_resets_on_stale_date(self):
        """If daily_pnl_reset_date is yesterday, daily_pnl is reset to 0
        and the check passes even though the stale value was −31."""
        from risk import RiskEngine

        yesterday = dt.date.today() - dt.timedelta(days=1)
        await set_portfolio(nav=1000.0, daily_pnl=-31.0, daily_pnl_reset_date=yesterday)

        d = await RiskEngine().check(self._signal())
        assert d.allow is True
        assert d.reason == "approved"

        # Verify DB was updated
        p = await get_portfolio()
        assert p.daily_pnl == 0.0
        assert p.daily_pnl_reset_date == dt.date.today()

    async def test_does_not_reset_same_day(self):
        """If daily_pnl_reset_date is today, the accumulated loss persists."""
        from risk import RiskEngine

        await set_portfolio(nav=1000.0, daily_pnl=-31.0, daily_pnl_reset_date=dt.date.today())

        d = await RiskEngine().check(self._signal())
        assert d.allow is False

        p = await get_portfolio()
        assert p.daily_pnl == -31.0  # NOT reset


# ═══════════════════════════════════════════════════════════════════════
# CRITICAL TEST 3: Same-market dedup via condition_id
# ═══════════════════════════════════════════════════════════════════════


class TestMarketDedup:
    """Prove that holding a YES token blocks opening a position on the
    NO token of the same condition_id."""

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        # Two tokens under the same condition
        await seed_token_map("tok_yes_501", "cond_dup", "YES")
        await seed_token_map("tok_no_502", "cond_dup", "NO")

        # Open position on YES token
        await seed_copy_trade(
            signal_tx_hash="tx_dup_yes",
            source_wallet="0xdup",
            market_id="cond_dup",
            token_id="tok_yes_501",
        )
        await set_portfolio(open_positions=1)

    async def test_opposite_token_blocked(self):
        """Signal for the NO token of the same market must be rejected."""
        from risk import RiskEngine

        d = await RiskEngine().check({"token_id": "tok_no_502", "wallet_tier": "S"})
        assert d.allow is False
        assert d.reason == "already_exposed_to_market"

    async def test_same_token_blocked(self):
        """Signal for the same YES token must also be rejected."""
        from risk import RiskEngine

        d = await RiskEngine().check({"token_id": "tok_yes_501", "wallet_tier": "S"})
        assert d.allow is False
        assert d.reason == "already_exposed_to_market"

    async def test_different_market_allowed(self):
        """A token from a completely different condition must be allowed."""
        from risk import RiskEngine

        await seed_token_map("tok_other_999", "cond_other", "YES")
        d = await RiskEngine().check({"token_id": "tok_other_999", "wallet_tier": "S"})
        assert d.allow is True

    async def test_unmapped_token_fallback(self):
        """A token with no TokenMarketMap entry falls back to exact
        token_id comparison and is allowed (different from 'tok_yes_501')."""
        from risk import RiskEngine

        d = await RiskEngine().check({"token_id": "tok_unmapped_777", "wallet_tier": "S"})
        assert d.allow is True


# ═══════════════════════════════════════════════════════════════════════
# CRITICAL TEST 4: Hold-to-resolution ranking
# ═══════════════════════════════════════════════════════════════════════


class TestHoldToResolutionRanking:
    """Prove that a wallet with ONLY buy-and-hold trades on resolved
    markets scores positive roi and win_rate, not zero."""

    WALLET = "0xhodler_test_wallet_aabb"

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        """Create a wallet with 40 BUY trades across 10 resolved markets.
        All markets resolve YES.  No sells — pure hold-to-resolution."""
        await seed_wallet(self.WALLET, n_trades=40, total_volume=10_000.0)

        for i in range(10):
            tid = f"htok_{i}"
            cid = f"hcond_{i}"
            await seed_token_map(tid, cid, "YES")
            await seed_market(cid, resolution="YES", active=False)

            for j in range(4):
                price = 0.30 + j * 0.05  # 0.30, 0.35, 0.40, 0.45
                cost = 25.0 * price
                await seed_trade(
                    tx_hash=f"htx_{i}_{j}",
                    wallet_address=self.WALLET,
                    market_id=cid,
                    token_id=tid,
                    outcome="YES",
                    side="BUY",
                    price=price,
                    size_tokens=25.0,
                    cost_usdc=cost,
                    block_number=50_000_000 + i * 100 + j,
                    timestamp_offset_hours=i * 24,  # spread over days
                )

    async def test_roi_positive(self):
        from analyzer import _analyze_single, _load_resolution_data

        token_map, resolved = await _load_resolution_data()
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
        m = await _analyze_single(self.WALLET, cutoff, token_map, resolved)

        assert m is not None
        assert m.roi > 0, f"roi should be positive for all-winning wallet, got {m.roi}"

    async def test_win_rate_positive(self):
        from analyzer import _analyze_single, _load_resolution_data

        token_map, resolved = await _load_resolution_data()
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
        m = await _analyze_single(self.WALLET, cutoff, token_map, resolved)

        assert m is not None
        assert m.win_rate > 0, f"win_rate should be >0, got {m.win_rate}"

    async def test_realized_pnl_positive(self):
        from analyzer import _analyze_single, _load_resolution_data

        token_map, resolved = await _load_resolution_data()
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
        m = await _analyze_single(self.WALLET, cutoff, token_map, resolved)

        assert m is not None
        assert m.realized_pnl > 0, f"realized_pnl should be >0, got {m.realized_pnl}"

    async def test_losing_wallet_negative_roi(self):
        """A wallet that bought YES on markets that resolved NO must have
        negative roi — proves the resolution logic isn't just returning
        positive for everything."""
        loser = "0xloser_test_wallet_ccdd"
        await seed_wallet(loser, n_trades=40, total_volume=10_000.0)

        for i in range(10):
            tid = f"ltok_{i}"
            cid = f"lcond_{i}"
            await seed_token_map(tid, cid, "YES")
            await seed_market(cid, resolution="NO", active=False)  # resolves against us

            for j in range(4):
                price = 0.60 + j * 0.05
                await seed_trade(
                    tx_hash=f"ltx_{i}_{j}",
                    wallet_address=loser,
                    market_id=cid,
                    token_id=tid,
                    side="BUY",
                    price=price,
                    size_tokens=20.0,
                    cost_usdc=20.0 * price,
                    block_number=51_000_000 + i * 100 + j,
                    timestamp_offset_hours=i * 24,
                )

        from analyzer import _analyze_single, _load_resolution_data

        token_map, resolved = await _load_resolution_data()
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
        m = await _analyze_single(loser, cutoff, token_map, resolved)

        assert m is not None
        assert m.roi < 0, f"roi should be negative for all-losing wallet, got {m.roi}"
        assert m.win_rate == 0.0
