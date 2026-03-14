"""Test fixtures and seed helpers.

Requires:
- PostgreSQL running (docker compose up -d)
- .env configured with valid DATABASE_URL
- Redis running (for executor tests)

Every test gets a clean database via the `clean_db` autouse fixture.
"""

from __future__ import annotations

import datetime as dt
from typing import Optional

import pytest

from db import (
    Base,
    CopyTrade,
    Market,
    PerformanceSnapshot,
    PortfolioState,
    TokenMarketMap,
    Trade,
    Wallet,
    async_session,
    engine,
)


# ── Database lifecycle ───────────────────────────────────────────────

@pytest.fixture(autouse=True)
async def clean_db():
    """Drop and recreate all tables before each test.

    This guarantees perfect isolation.  Slower than TRUNCATE but
    immune to foreign-key ordering issues and stale sequences.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    yield  # test runs here

    # No teardown needed — next test will drop_all again.


@pytest.fixture
async def portfolio() -> PortfolioState:
    """Seed the singleton portfolio row at $1000."""
    row = PortfolioState(
        id=1,
        nav=1000.0,
        peak_nav=1000.0,
        daily_pnl=0.0,
        daily_pnl_reset_date=dt.date.today(),
        open_positions=0,
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


# ── Seed helpers ─────────────────────────────────────────────────────

async def seed_token_map(
    token_id: str,
    condition_id: str,
    outcome: str,
) -> TokenMarketMap:
    """Insert a token→market mapping row."""
    row = TokenMarketMap(
        token_id=token_id,
        condition_id=condition_id,
        outcome=outcome,
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def seed_market(
    market_id: str,
    question: str = "Test market?",
    resolution: Optional[str] = None,
    active: bool = True,
) -> Market:
    """Insert a market metadata row."""
    row = Market(
        market_id=market_id,
        question=question,
        resolution=resolution,
        resolved_at=dt.datetime.now(dt.timezone.utc) if resolution else None,
        active=active,
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def seed_copy_trade(
    signal_tx_hash: str,
    source_wallet: str,
    market_id: str,
    token_id: str,
    outcome: str = "YES",
    side: str = "BUY",
    signal_price: float = 0.50,
    exec_price: float = 0.50,
    filled_size_usdc: float = 5.0,
    status: str = "FILLED",
) -> CopyTrade:
    """Insert a paper copy trade."""
    row = CopyTrade(
        signal_tx_hash=signal_tx_hash,
        source_wallet=source_wallet,
        market_id=market_id,
        token_id=token_id,
        outcome=outcome,
        side=side,
        signal_price=signal_price,
        exec_price=exec_price,
        intended_size_usdc=filled_size_usdc,
        filled_size_usdc=filled_size_usdc,
        slippage=0.0,
        status=status,
        paper=True,
        filled_at=dt.datetime.now(dt.timezone.utc),
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def seed_wallet(
    address: str,
    n_trades: int = 0,
    total_volume: float = 0.0,
    is_watched: bool = False,
    tier: Optional[str] = None,
    score: Optional[float] = None,
) -> Wallet:
    """Insert a wallet row."""
    now = dt.datetime.now(dt.timezone.utc)
    row = Wallet(
        address=address,
        first_seen=now - dt.timedelta(days=30),
        last_active=now,
        tier=tier,
        score=score,
        is_watched=is_watched,
        n_trades=n_trades,
        total_volume=total_volume,
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def seed_trade(
    tx_hash: str,
    wallet_address: str,
    market_id: str,
    token_id: str,
    outcome: str = "YES",
    side: str = "BUY",
    price: float = 0.40,
    size_tokens: float = 25.0,
    cost_usdc: float = 10.0,
    block_number: int = 50_000_000,
    timestamp_offset_hours: int = 0,
) -> Trade:
    """Insert an on-chain trade row."""
    row = Trade(
        tx_hash=tx_hash,
        block_number=block_number,
        block_timestamp=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=timestamp_offset_hours),
        wallet_address=wallet_address,
        market_id=market_id,
        token_id=token_id,
        outcome=outcome,
        side=side,
        price=price,
        size_tokens=size_tokens,
        cost_usdc=cost_usdc,
    )
    async with async_session() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def set_portfolio(
    nav: float = 1000.0,
    daily_pnl: float = 0.0,
    daily_pnl_reset_date: Optional[dt.date] = None,
    open_positions: int = 0,
    peak_nav: Optional[float] = None,
):
    """Overwrite the portfolio_state row."""
    from sqlalchemy import update as sa_update

    if daily_pnl_reset_date is None:
        daily_pnl_reset_date = dt.date.today()
    if peak_nav is None:
        peak_nav = nav

    async with async_session() as session:
        await session.execute(
            sa_update(PortfolioState)
            .where(PortfolioState.id == 1)
            .values(
                nav=nav,
                peak_nav=peak_nav,
                daily_pnl=daily_pnl,
                daily_pnl_reset_date=daily_pnl_reset_date,
                open_positions=open_positions,
            )
        )
        await session.commit()


async def get_portfolio() -> PortfolioState:
    """Read the current portfolio row."""
    async with async_session() as session:
        return await session.get(PortfolioState, 1)


async def get_copy_trade(signal_tx_hash: str) -> Optional[CopyTrade]:
    """Read a copy trade by its signal hash."""
    from sqlalchemy import select

    async with async_session() as session:
        result = await session.execute(
            select(CopyTrade).where(CopyTrade.signal_tx_hash == signal_tx_hash)
        )
        return result.scalars().first()


async def count_copy_trades(status: Optional[str] = None) -> int:
    """Count copy trades, optionally filtered by status."""
    from sqlalchemy import select, func

    async with async_session() as session:
        q = select(func.count(CopyTrade.id))
        if status:
            q = q.where(CopyTrade.status == status)
        return (await session.execute(q)).scalar_one()
