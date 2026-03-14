"""REMAINING TESTS 5–10.

5. Schema: daily_pnl_reset_date is DATE, token_market_map exists.
6. scipy imports without error.
7. Fail closed: no trade created when CLOB price unavailable.
8. Unresolved positions untouched by resolver.
9. Concurrent position slots freed after settlement.
10. Position sizing: 1% cap with tier adjustment.
"""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest

from db import PortfolioState, async_session, engine
from tests.conftest import (
    count_copy_trades,
    get_copy_trade,
    get_portfolio,
    seed_copy_trade,
    seed_market,
    seed_token_map,
    set_portfolio,
)


# ═══════════════════════════════════════════════════════════════════════
# TEST 5: Schema verification
# ═══════════════════════════════════════════════════════════════════════


class TestSchema:
    async def test_daily_pnl_reset_date_is_date_type(self):
        """BUG-002 regression: column must be DATE, not TIMESTAMP."""
        from sqlalchemy import text

        async with engine.connect() as conn:
            result = await conn.execute(text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'portfolio_state' "
                "AND column_name = 'daily_pnl_reset_date'"
            ))
            row = result.one()
            assert row[0] == "date", f"Expected 'date', got '{row[0]}'"

    async def test_token_market_map_exists(self):
        """BUG-004 regression: table must exist with correct columns."""
        from sqlalchemy import text

        async with engine.connect() as conn:
            result = await conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'token_market_map' "
                "ORDER BY ordinal_position"
            ))
            cols = [r[0] for r in result.all()]
            assert "token_id" in cols
            assert "condition_id" in cols
            assert "outcome" in cols

    async def test_portfolio_state_seeded(self, portfolio):
        """init_db + seed creates the singleton row."""
        p = await get_portfolio()
        assert p is not None
        assert p.id == 1
        assert p.nav == 1000.0


# ═══════════════════════════════════════════════════════════════════════
# TEST 6: scipy import
# ═══════════════════════════════════════════════════════════════════════


class TestScipy:
    def test_scipy_importable(self):
        """BUG-001 regression: scipy must be installed."""
        from scipy.stats import percentileofscore

        result = percentileofscore([1, 2, 3, 4, 5], 3, kind="rank")
        assert 0 < result <= 100

    def test_ranker_importable(self):
        """The ranker module must import without ModuleNotFoundError."""
        import ranker  # noqa: F401

        assert hasattr(ranker, "score_wallets")
        assert hasattr(ranker, "run_ranking_refresh")


# ═══════════════════════════════════════════════════════════════════════
# TEST 7: Fail closed when CLOB price unavailable
# ═══════════════════════════════════════════════════════════════════════


class TestFailClosed:
    """Prove that the executor creates NO copy_trade when it cannot
    fetch a live price from the CLOB API."""

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        pass

    def _make_signal(self) -> dict:
        return {
            "tx_hash": "0xfail_closed",
            "block_number": 1,
            "wallet_address": "0x" + "a" * 40,
            "wallet_tier": "S",
            "wallet_score": 0.9,
            "market_id": "mkt_fc",
            "token_id": "tok_fc",
            "outcome": "YES",
            "side": "BUY",
            "price": 0.50,
            "size_tokens": 10.0,
            "cost_usdc": 5.0,
            "block_timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "detected_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }

    async def test_no_trade_on_price_failure(self):
        """When _fetch_current_price returns None, no trade is recorded."""
        from executor import PaperExecutor

        ex = PaperExecutor()
        # Mock the price fetch to return None (simulates unreachable CLOB)
        ex._fetch_current_price = AsyncMock(return_value=None)

        await ex._process_signal(self._make_signal())

        ct = await get_copy_trade("0xfail_closed")
        assert ct is None, "Trade was created despite missing price data"

    async def test_no_trade_on_excessive_slippage(self):
        """When current price deviates >4% from signal, no trade is recorded."""
        from executor import PaperExecutor

        ex = PaperExecutor()
        # Signal price is 0.50; return 0.55 → 10% slippage > 4% limit
        ex._fetch_current_price = AsyncMock(return_value=0.55)

        signal = self._make_signal()
        signal["tx_hash"] = "0xslip_excess"
        await ex._process_signal(signal)

        ct = await get_copy_trade("0xslip_excess")
        assert ct is None, "Trade was created despite excessive slippage"

    async def test_trade_created_on_valid_price(self):
        """When price is available and within slippage, a trade IS created."""
        from executor import PaperExecutor

        ex = PaperExecutor()
        # Signal price is 0.50; return 0.51 → 2% slippage < 4% limit
        ex._fetch_current_price = AsyncMock(return_value=0.51)

        signal = self._make_signal()
        signal["tx_hash"] = "0xslip_ok"
        await ex._process_signal(signal)

        ct = await get_copy_trade("0xslip_ok")
        assert ct is not None, "Trade was NOT created despite valid price"
        assert ct.status == "FILLED"
        assert ct.exec_price == pytest.approx(0.51)


# ═══════════════════════════════════════════════════════════════════════
# TEST 8: Unresolved positions untouched by resolver
# ═══════════════════════════════════════════════════════════════════════


class TestUnresolvedUntouched:
    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        # Market that has NOT resolved
        await seed_token_map("tok_open", "cond_open", "YES")
        await seed_market("cond_open", resolution=None, active=True)

        # Open paper trade on the unresolved market
        await seed_copy_trade(
            signal_tx_hash="tx_open",
            source_wallet="0xopen",
            market_id="cond_open",
            token_id="tok_open",
        )
        await set_portfolio(open_positions=1)

    async def test_unresolved_position_not_settled(self):
        from resolver import settle_once

        n = await settle_once()
        assert n == 0

        ct = await get_copy_trade("tx_open")
        assert ct.status == "FILLED"
        assert ct.pnl is None
        assert ct.resolved_at is None

    async def test_nav_unchanged(self):
        from resolver import settle_once

        await settle_once()
        p = await get_portfolio()
        assert p.nav == 1000.0

    async def test_open_positions_unchanged(self):
        from resolver import settle_once

        await settle_once()
        p = await get_portfolio()
        assert p.open_positions == 1

    async def test_settles_after_resolution_added(self):
        """Once the market is marked as resolved, the next pass settles it."""
        from resolver import settle_once
        from sqlalchemy import update as sa_update

        # First pass: nothing to settle
        n1 = await settle_once()
        assert n1 == 0

        # Now resolve the market
        from db import Market

        async with async_session() as session:
            await session.execute(
                sa_update(Market)
                .where(Market.market_id == "cond_open")
                .values(resolution="YES", resolved_at=dt.datetime.now(dt.timezone.utc), active=False)
            )
            await session.commit()

        # Second pass: should settle
        n2 = await settle_once()
        assert n2 == 1

        ct = await get_copy_trade("tx_open")
        assert ct.status == "RESOLVED"
        assert ct.pnl is not None


# ═══════════════════════════════════════════════════════════════════════
# TEST 9: Concurrent position slots freed
# ═══════════════════════════════════════════════════════════════════════


class TestConcurrentSlots:
    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        pass

    async def test_blocked_at_max(self):
        """At max_concurrent_bets (10), new trades are rejected."""
        from risk import RiskEngine

        await set_portfolio(open_positions=0)
        # Insert 10 open copy_trades
        for i in range(10):
            await seed_copy_trade(
                signal_tx_hash=f"tx_slot_{i}",
                source_wallet="0xslot",
                market_id=f"mkt_slot_{i}",
                token_id=f"tok_slot_{i}",
            )

        d = await RiskEngine().check({"token_id": "tok_new", "wallet_tier": "S"})
        assert d.allow is False
        assert d.reason == "max_concurrent_bets"

    async def test_allowed_after_resolution_frees_slots(self):
        """After settlement reduces open count, new trades are allowed."""
        from risk import RiskEngine

        # 10 open positions in copy_trades BUT we resolve 5 of them
        for i in range(10):
            ct = await seed_copy_trade(
                signal_tx_hash=f"tx_slot2_{i}",
                source_wallet="0xslot2",
                market_id=f"mkt_slot2_{i}",
                token_id=f"tok_slot2_{i}",
            )

        # Manually resolve 5 (simulating resolver's effect)
        from sqlalchemy import update as sa_update
        from db import CopyTrade

        async with async_session() as session:
            for i in range(5):
                await session.execute(
                    sa_update(CopyTrade)
                    .where(CopyTrade.signal_tx_hash == f"tx_slot2_{i}")
                    .values(status="RESOLVED", resolved_at=dt.datetime.now(dt.timezone.utc), pnl=1.0)
                )
            await session.commit()

        # open count is now 5 (the unresolved ones)
        d = await RiskEngine().check({"token_id": "tok_new2", "wallet_tier": "S"})
        assert d.allow is True


# ═══════════════════════════════════════════════════════════════════════
# TEST 10: Position sizing — 1% cap with tier adjustment
# ═══════════════════════════════════════════════════════════════════════


class TestPositionSizing:
    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        pass

    async def test_s_tier_gets_full_1_percent(self):
        from risk import RiskEngine

        await set_portfolio(nav=1000.0)
        d = await RiskEngine().check({"token_id": "tok_sz_s", "wallet_tier": "S"})
        assert d.allow is True
        assert d.max_position_usdc == pytest.approx(10.0)  # 1000 × 0.01 × 1.0

    async def test_a_tier_gets_75_percent(self):
        from risk import RiskEngine

        await set_portfolio(nav=1000.0)
        d = await RiskEngine().check({"token_id": "tok_sz_a", "wallet_tier": "A"})
        assert d.allow is True
        assert d.max_position_usdc == pytest.approx(7.5)  # 1000 × 0.01 × 0.75

    async def test_b_tier_gets_50_percent(self):
        from risk import RiskEngine

        await set_portfolio(nav=1000.0)
        d = await RiskEngine().check({"token_id": "tok_sz_b", "wallet_tier": "B"})
        assert d.allow is True
        assert d.max_position_usdc == pytest.approx(5.0)  # 1000 × 0.01 × 0.50

    async def test_low_nav_blocks_on_position_too_small(self):
        """NAV=$50 → 1% = $0.50 → below $1 minimum → rejected."""
        from risk import RiskEngine

        await set_portfolio(nav=50.0)
        d = await RiskEngine().check({"token_id": "tok_sz_tiny", "wallet_tier": "B"})
        # 50 × 0.01 × 0.50 = 0.25 < 1.0
        assert d.allow is False
        assert d.reason == "position_too_small"
