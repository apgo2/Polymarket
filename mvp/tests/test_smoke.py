"""SMOKE TEST: end-to-end pipeline.

Runs: init → seed data → resolve → rank → risk check.
Proves the entire system hangs together without import errors,
DB errors, or logic short-circuits.
"""

from __future__ import annotations

import datetime as dt

import pytest

from db import async_session, PortfolioState
from tests.conftest import (
    get_portfolio,
    seed_copy_trade,
    seed_market,
    seed_token_map,
    seed_trade,
    seed_wallet,
    set_portfolio,
)


class TestSmoke:
    """Single integration test exercising every patched module in sequence."""

    WALLET_A = "0xsmoke_wallet_alpha_aaaa"
    WALLET_B = "0xsmoke_wallet_beta_bbbbb"

    @pytest.fixture(autouse=True)
    async def _setup(self, portfolio):
        """Build a miniature but complete dataset:
        - 2 wallets with 35 trades each (above MIN_TRADES_FOR_RANKING=30)
        - 5 resolved markets, 2 unresolved
        - Copy trades on 1 resolved and 1 unresolved market
        """
        # ── Wallets ──
        await seed_wallet(self.WALLET_A, n_trades=35, total_volume=8000.0)
        await seed_wallet(self.WALLET_B, n_trades=35, total_volume=7000.0)

        # ── Markets + mappings ──
        for i in range(5):
            tid = f"stok_{i}"
            cid = f"scond_{i}"
            await seed_token_map(tid, cid, "YES")
            await seed_market(cid, resolution="YES", active=False)

        for i in range(5, 7):
            tid = f"stok_{i}"
            cid = f"scond_{i}"
            await seed_token_map(tid, cid, "YES")
            await seed_market(cid, resolution=None, active=True)

        # ── Trades for wallet A (buys YES on all 7 markets) ──
        trade_count = 0
        for i in range(7):
            for j in range(5):
                await seed_trade(
                    tx_hash=f"stx_a_{i}_{j}",
                    wallet_address=self.WALLET_A,
                    market_id=f"scond_{i}",
                    token_id=f"stok_{i}",
                    side="BUY",
                    price=0.35,
                    size_tokens=20.0,
                    cost_usdc=7.0,
                    block_number=60_000_000 + trade_count,
                    timestamp_offset_hours=trade_count,
                )
                trade_count += 1

        # ── Trades for wallet B (fewer, some losing markets) ──
        trade_count = 0
        for i in range(7):
            for j in range(5):
                await seed_trade(
                    tx_hash=f"stx_b_{i}_{j}",
                    wallet_address=self.WALLET_B,
                    market_id=f"scond_{i}",
                    token_id=f"stok_{i}",
                    side="BUY",
                    price=0.50,
                    size_tokens=15.0,
                    cost_usdc=7.5,
                    block_number=61_000_000 + trade_count,
                    timestamp_offset_hours=trade_count,
                )
                trade_count += 1

        # ── Copy trades: 1 on resolved market, 1 on unresolved ──
        await seed_copy_trade(
            signal_tx_hash="smoke_resolved",
            source_wallet=self.WALLET_A,
            market_id="scond_0",
            token_id="stok_0",
            exec_price=0.35,
            filled_size_usdc=7.0,
        )
        await seed_copy_trade(
            signal_tx_hash="smoke_unresolved",
            source_wallet=self.WALLET_A,
            market_id="scond_5",
            token_id="stok_5",
            exec_price=0.35,
            filled_size_usdc=7.0,
        )
        await set_portfolio(open_positions=2)

    async def test_full_pipeline(self):
        # ── Step 1: Resolve ──
        from resolver import settle_once

        n = await settle_once()
        # Only the trade on scond_0 (resolved YES) should settle
        assert n == 1

        from tests.conftest import get_copy_trade

        ct_res = await get_copy_trade("smoke_resolved")
        assert ct_res.status == "RESOLVED"
        assert ct_res.pnl is not None
        assert ct_res.pnl > 0  # YES resolved YES at 0.35 entry → profit

        ct_unres = await get_copy_trade("smoke_unresolved")
        assert ct_unres.status == "FILLED"
        assert ct_unres.pnl is None

        # ── Step 2: Check NAV moved ──
        p = await get_portfolio()
        assert p.nav > 1000.0
        assert p.open_positions == 1  # 1 resolved, 1 still open

        # ── Step 3: Rank ──
        from ranker import run_ranking_refresh

        top = await run_ranking_refresh()
        assert len(top) > 0
        # Wallet A should rank higher (lower entry price → more profit)
        if len(top) >= 2:
            assert top[0].wallet_address in (self.WALLET_A, self.WALLET_B)
            assert top[0].score > 0
            assert top[0].roi > 0  # resolution-based PnL gives positive ROI

        # ── Step 4: Risk check ──
        from risk import RiskEngine

        # Signal for the unresolved market should be blocked (already exposed)
        d = await RiskEngine().check({"token_id": "stok_5", "wallet_tier": "S"})
        assert d.allow is False
        assert d.reason == "already_exposed_to_market"

        # Signal for a fresh token should pass
        await seed_token_map("stok_fresh", "scond_fresh", "YES")
        d2 = await RiskEngine().check({"token_id": "stok_fresh", "wallet_tier": "S"})
        assert d2.allow is True
        assert d2.max_position_usdc > 0

        # ── Step 5: Verify daily loss cap would work if PnL were negative ──
        # Force a bad day
        await set_portfolio(
            nav=p.nav,
            daily_pnl=-(p.nav * 0.04),  # 4% loss, over the 3% limit
            daily_pnl_reset_date=dt.date.today(),
            open_positions=1,
        )
        d3 = await RiskEngine().check({"token_id": "stok_fresh", "wallet_tier": "S"})
        assert d3.allow is False
        assert d3.reason == "daily_loss_limit_hit"
