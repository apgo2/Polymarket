"""Risk Management Engine.

Synchronous gate on every copy signal.
Enforces:
- Max 1% risk per trade (MVP)
- Daily loss limit 3%
- Max concurrent bets
- No duplicate market exposure (via condition_id, not token_id)
- Slippage threshold (enforced in executor, not here)

Patch notes vs original:
- BUG-002 FIX: daily_pnl_reset_date is now a Date column; comparison
  with dt.date.today() works correctly.
- BUG-004 FIX: _has_open_position_in_market resolves token_id →
  condition_id via TokenMarketMap and checks ALL tokens under that
  condition, preventing opposing positions on the same market.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select, func, update

from config import settings
from db import async_session, PortfolioState, CopyTrade, TokenMarketMap, get_or_init_portfolio
from log import get_logger

log = get_logger("risk")


@dataclass
class RiskDecision:
    allow: bool
    reason: str
    max_position_usdc: float = 0.0


class RiskEngine:
    """Stateless risk checks — reads current portfolio state from DB each call."""

    async def check(self, signal: dict) -> RiskDecision:
        """Run all risk gates against a copy signal.  Returns allow/deny + reason."""
        portfolio = await get_or_init_portfolio()

        # ── Reset daily PnL if new day ───────────────────────────────
        # BUG-002 FIX: daily_pnl_reset_date is now DATE, not TIMESTAMP.
        # dt.date == dt.date comparison works correctly.
        today = dt.date.today()
        if portfolio.daily_pnl_reset_date is None or portfolio.daily_pnl_reset_date != today:
            async with async_session() as session:
                await session.execute(
                    update(PortfolioState)
                    .where(PortfolioState.id == 1)
                    .values(daily_pnl=0.0, daily_pnl_reset_date=today)
                )
                await session.commit()
            portfolio.daily_pnl = 0.0

        nav = portfolio.nav

        # Gate 1: NAV sanity
        if nav <= 0:
            return RiskDecision(False, "nav_zero_or_negative")

        # Gate 2: Daily loss limit
        daily_loss_limit = nav * settings.daily_loss_limit
        if portfolio.daily_pnl <= -daily_loss_limit:
            log.warning("daily_loss_limit_hit", daily_pnl=portfolio.daily_pnl, limit=-daily_loss_limit)
            return RiskDecision(False, "daily_loss_limit_hit")

        # Gate 3: Max concurrent positions
        open_count = await self._count_open_positions()
        if open_count >= settings.max_concurrent_bets:
            return RiskDecision(False, "max_concurrent_bets")

        # Gate 4: No duplicate market exposure (BUG-004 FIX)
        already = await self._has_open_position_in_market(signal["token_id"])
        if already:
            return RiskDecision(False, "already_exposed_to_market")

        # Gate 5: Compute allowed position size
        max_risk = nav * settings.max_risk_per_trade  # 1% of NAV

        # Tier adjustment
        tier = signal.get("wallet_tier", "B")
        tier_factor = {"S": 1.0, "A": 0.75, "B": 0.50}.get(tier, 0.50)
        position = round(max_risk * tier_factor, 2)

        if position < 1.0:
            return RiskDecision(False, "position_too_small")

        log.info(
            "risk_approved",
            nav=nav,
            daily_pnl=portfolio.daily_pnl,
            open=open_count,
            tier=tier,
            max_position=position,
        )

        return RiskDecision(True, "approved", max_position_usdc=position)

    # ── Helpers ──────────────────────────────────────────────────────

    async def _count_open_positions(self) -> int:
        async with async_session() as session:
            result = await session.execute(
                select(func.count(CopyTrade.id))
                .where(CopyTrade.status == "FILLED")
                .where(CopyTrade.resolved_at.is_(None))
            )
            return result.scalar_one()

    async def _has_open_position_in_market(self, token_id: str) -> bool:
        """BUG-004 FIX: resolve token_id → condition_id, then check if
        ANY open copy_trade holds a token under the same condition_id.

        Fallback: if no mapping exists yet, compare on raw token_id
        (same behaviour as before — no worse, will improve once resolver
        populates the mapping).
        """
        async with async_session() as session:
            # Look up this token's condition_id
            mapping = await session.get(TokenMarketMap, token_id)

            if mapping is not None:
                # Find all token_ids under the same condition
                sibling_rows = (
                    await session.execute(
                        select(TokenMarketMap.token_id).where(
                            TokenMarketMap.condition_id == mapping.condition_id
                        )
                    )
                ).scalars().all()
                sibling_token_ids = set(sibling_rows)
            else:
                # No mapping yet — fall back to exact token_id match
                sibling_token_ids = {token_id}

            result = await session.execute(
                select(func.count(CopyTrade.id))
                .where(CopyTrade.token_id.in_(sibling_token_ids))
                .where(CopyTrade.status == "FILLED")
                .where(CopyTrade.resolved_at.is_(None))
            )
            return result.scalar_one() > 0

    # ── Post-trade state updates ─────────────────────────────────────

    async def record_fill(self, size_usdc: float):
        """Call after a trade is filled to update open position count."""
        async with async_session() as session:
            await session.execute(
                update(PortfolioState)
                .where(PortfolioState.id == 1)
                .values(open_positions=PortfolioState.open_positions + 1)
            )
            await session.commit()
