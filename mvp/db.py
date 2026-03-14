"""Database models and async engine — simplified MVP schema.

Patch notes vs original:
- BUG-002: daily_pnl_reset_date changed from DateTime to Date.
- BUG-004: added TokenMarketMap table (token_id → condition_id + outcome).
- Added reset_db() for schema migration after column type changes.
"""

from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import (
    String, Float, Integer, Boolean, DateTime, Date, BigInteger, Text,
    UniqueConstraint, Index, func,
)
from sqlalchemy.ext.asyncio import (
    AsyncAttrs, async_sessionmaker, create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from config import settings

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=10,
    max_overflow=5,
)

async_session = async_sessionmaker(engine, expire_on_commit=False)


class Base(AsyncAttrs, DeclarativeBase):
    pass


# ── Wallets ──────────────────────────────────────────────────────────
class Wallet(Base):
    __tablename__ = "wallets"

    address: Mapped[str] = mapped_column(String(42), primary_key=True)
    first_seen: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    last_active: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    tier: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_watched: Mapped[bool] = mapped_column(Boolean, default=False)
    n_trades: Mapped[int] = mapped_column(Integer, default=0)
    total_volume: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (
        Index("idx_wallets_watched", "is_watched", postgresql_where="is_watched = true"),
    )


# ── On-chain Trades ──────────────────────────────────────────────────
class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tx_hash: Mapped[str] = mapped_column(String(66), nullable=False)
    block_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    block_timestamp: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    wallet_address: Mapped[str] = mapped_column(String(42), nullable=False)
    market_id: Mapped[str] = mapped_column(Text, nullable=False)
    token_id: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(String(4))  # YES / NO
    side: Mapped[str] = mapped_column(String(4))      # BUY / SELL
    price: Mapped[float] = mapped_column(Float)
    size_tokens: Mapped[float] = mapped_column(Float)
    cost_usdc: Mapped[float] = mapped_column(Float)

    __table_args__ = (
        UniqueConstraint("tx_hash", "wallet_address", "token_id", name="uq_trade"),
        Index("idx_trades_wallet_ts", "wallet_address", "block_timestamp"),
        Index("idx_trades_market", "market_id"),
    )


# ── Token → Market mapping (populated by resolver) ──────────────────
class TokenMarketMap(Base):
    """Maps a Polymarket conditional-token ID to its parent market
    (condition_id) and the outcome label that token represents.

    Populated lazily by the resolver when it queries the Gamma API.
    Used by the risk engine for same-market deduplication and by the
    analyzer for resolution-based PnL.
    """
    __tablename__ = "token_market_map"

    token_id: Mapped[str] = mapped_column(Text, primary_key=True)
    condition_id: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(String(4), nullable=False)  # YES / NO

    __table_args__ = (
        Index("idx_tmm_condition", "condition_id"),
    )


# ── Markets (metadata cache) ────────────────────────────────────────
class Market(Base):
    __tablename__ = "markets"

    market_id: Mapped[str] = mapped_column(Text, primary_key=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    end_date: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    resolved_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# ── Performance Snapshots ────────────────────────────────────────────
class PerformanceSnapshot(Base):
    __tablename__ = "performance_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    wallet_address: Mapped[str] = mapped_column(String(42), nullable=False)
    computed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    n_trades: Mapped[int] = mapped_column(Integer)
    n_markets: Mapped[int] = mapped_column(Integer)
    total_volume: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float)
    roi: Mapped[float] = mapped_column(Float)
    win_rate: Mapped[float] = mapped_column(Float)
    profit_factor: Mapped[float] = mapped_column(Float)
    consistency: Mapped[float] = mapped_column(Float)
    timing_alpha: Mapped[float] = mapped_column(Float)
    score: Mapped[float] = mapped_column(Float)

    __table_args__ = (
        Index("idx_perf_wallet", "wallet_address", "computed_at"),
    )


# ── Paper / Copy Trades ─────────────────────────────────────────────
class CopyTrade(Base):
    __tablename__ = "copy_trades"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    signal_tx_hash: Mapped[str] = mapped_column(String(66))
    source_wallet: Mapped[str] = mapped_column(String(42))
    market_id: Mapped[str] = mapped_column(Text)
    token_id: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(4))
    side: Mapped[str] = mapped_column(String(4))
    signal_price: Mapped[float] = mapped_column(Float)
    exec_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    intended_size_usdc: Mapped[float] = mapped_column(Float)
    filled_size_usdc: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    pnl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    filled_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    paper: Mapped[bool] = mapped_column(Boolean, default=True)


# ── Portfolio State (single row, running account) ────────────────────
class PortfolioState(Base):
    __tablename__ = "portfolio_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    nav: Mapped[float] = mapped_column(Float)
    peak_nav: Mapped[float] = mapped_column(Float)
    daily_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    # BUG-002 FIX: was DateTime, now Date.  Python dt.date ↔ SQL DATE.
    daily_pnl_reset_date: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    open_positions: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Helpers ──────────────────────────────────────────────────────────

async def init_db():
    """Create all tables.  Idempotent for NEW tables but cannot ALTER
    existing columns.  Use reset_db() after schema changes."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def reset_db():
    """DROP and re-CREATE all tables.  Destroys all data.
    Required after column-type changes (e.g. DateTime → Date)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


async def get_or_init_portfolio() -> PortfolioState:
    """Ensure a single portfolio row exists."""
    async with async_session() as session:
        row = await session.get(PortfolioState, 1)
        if row is None:
            row = PortfolioState(
                id=1,
                nav=settings.starting_balance,
                peak_nav=settings.starting_balance,
                daily_pnl=0.0,
                daily_pnl_reset_date=dt.date.today(),
                open_positions=0,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
        return row
