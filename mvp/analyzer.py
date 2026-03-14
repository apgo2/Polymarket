"""Wallet Analyzer: compute performance metrics for all wallets.

Runs as a batch job (called by the ranker on a schedule).
Reads from `trades` + `token_market_map` + `markets`.
Writes to `performance_snapshots`, updates `wallets`.

Patch notes vs original:
- LOGIC-001 FIX: PnL calculation now incorporates market resolution.
  Hold-to-resolution traders (the dominant Polymarket strategy) are
  no longer penalised.  Unmatched buys on resolved markets produce
  PnL = size_tokens × payout − cost_usdc.  Unresolved positions are
  excluded from realized PnL.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import numpy as np
from sqlalchemy import select, func

from config import settings
from db import async_session, Trade, Market, TokenMarketMap
from log import get_logger

log = get_logger("analyzer")


@dataclass
class WalletMetrics:
    wallet_address: str
    n_trades: int
    n_markets: int
    total_volume: float
    realized_pnl: float
    roi: float
    win_rate: float
    profit_factor: float
    consistency: float
    timing_alpha: float
    score: float = 0.0


async def compute_all_metrics(window_days: int = 90) -> list[WalletMetrics]:
    """Compute performance metrics for every wallet with enough activity."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)

    async with async_session() as session:
        wallet_rows = (
            await session.execute(
                select(Trade.wallet_address)
                .where(Trade.block_timestamp >= cutoff)
                .group_by(Trade.wallet_address)
                .having(func.count(Trade.id) >= settings.min_trades_for_ranking)
            )
        ).all()

    wallet_addresses = [r[0] for r in wallet_rows]
    log.info("analyzing_wallets", count=len(wallet_addresses))

    # Pre-load resolution data once (shared across all wallets)
    token_map, resolved_markets = await _load_resolution_data()

    results: list[WalletMetrics] = []

    for addr in wallet_addresses:
        try:
            m = await _analyze_single(addr, cutoff, token_map, resolved_markets)
            if m and m.total_volume >= settings.min_volume_for_ranking:
                results.append(m)
        except Exception as exc:
            log.warning("analyze_wallet_error", wallet=addr, error=str(exc))

    log.info("analysis_complete", qualified_wallets=len(results))
    return results


async def _load_resolution_data() -> tuple[dict, dict]:
    """Load all token→market mappings and resolved markets in one pass.

    Returns:
        token_map:        {token_id: {"condition_id": str, "outcome": str}}
        resolved_markets: {condition_id: resolution_string}
    """
    async with async_session() as session:
        tmm_rows = (await session.execute(select(TokenMarketMap))).scalars().all()
        mkt_rows = (
            await session.execute(
                select(Market).where(Market.resolution.isnot(None))
            )
        ).scalars().all()

    token_map = {
        r.token_id: {"condition_id": r.condition_id, "outcome": r.outcome}
        for r in tmm_rows
    }
    resolved_markets = {m.market_id: m.resolution for m in mkt_rows}

    log.debug(
        "resolution_data_loaded",
        token_mappings=len(token_map),
        resolved_markets=len(resolved_markets),
    )
    return token_map, resolved_markets


async def _analyze_single(
    address: str,
    cutoff: dt.datetime,
    token_map: dict,
    resolved_markets: dict,
) -> WalletMetrics | None:
    """Compute metrics for a single wallet."""
    async with async_session() as session:
        trades = (
            await session.execute(
                select(Trade)
                .where(Trade.wallet_address == address, Trade.block_timestamp >= cutoff)
                .order_by(Trade.block_timestamp)
            )
        ).scalars().all()

    if not trades:
        return None

    buys = [t for t in trades if t.side == "BUY"]

    # ── Phase 1: FIFO match buys to sells on same token_id ───────────
    # This captures intra-market round-trips (buy low, sell high).
    pnl_per_trade: list[float] = []
    pnl_timestamps: list[dt.datetime] = []
    buy_book: dict[str, list[Trade]] = {}

    for t in trades:
        if t.side == "BUY":
            buy_book.setdefault(t.token_id, []).append(t)
        elif t.side == "SELL":
            pending = buy_book.get(t.token_id, [])
            if pending:
                entry = pending.pop(0)
                pnl = (t.price - entry.price) * min(t.size_tokens, entry.size_tokens)
                pnl_per_trade.append(pnl)
                pnl_timestamps.append(t.block_timestamp)

    # ── Phase 2: Resolution-based PnL for unmatched buys ─────────────
    # LOGIC-001 FIX: For every remaining buy in buy_book, if the market
    # has resolved, compute PnL = size_tokens × payout − cost_usdc.
    # If the market has NOT resolved, the position is excluded from
    # realized PnL entirely (not counted as zero, just skipped).
    for token_id, remaining_buys in buy_book.items():
        mapping = token_map.get(token_id)
        if mapping is None:
            continue  # no mapping → can't resolve → skip

        condition_id = mapping["condition_id"]
        token_outcome = mapping["outcome"]  # YES or NO

        resolution = resolved_markets.get(condition_id)
        if resolution is None:
            continue  # market still open → skip (not penalised)

        # Token pays out $1 if its outcome matches the resolution
        payout = 1.0 if token_outcome == resolution else 0.0

        for entry in remaining_buys:
            pnl = entry.size_tokens * payout - entry.cost_usdc
            pnl_per_trade.append(pnl)
            pnl_timestamps.append(entry.block_timestamp)

    # ── Aggregate metrics ────────────────────────────────────────────
    total_volume = sum(t.cost_usdc for t in trades)
    total_cost = sum(t.cost_usdc for t in buys) or 1.0
    realized_pnl = sum(pnl_per_trade)
    roi = realized_pnl / total_cost if total_cost > 0 else 0.0

    wins = [p for p in pnl_per_trade if p > 0]
    losses = [p for p in pnl_per_trade if p <= 0]
    win_rate = len(wins) / len(pnl_per_trade) if pnl_per_trade else 0.0

    gross_profit = sum(wins) if wins else 0.0
    gross_loss = abs(sum(losses)) if losses else 1.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else gross_profit

    # ── Consistency (coefficient of variation of weekly PnL) ─────────
    weekly_pnl = _bucket_pnl_weekly(pnl_per_trade, pnl_timestamps)
    if len(weekly_pnl) >= 2 and np.mean(weekly_pnl) != 0:
        consistency = max(0.0, 1.0 - (np.std(weekly_pnl) / abs(np.mean(weekly_pnl))))
    else:
        consistency = 0.0

    # ── Timing alpha ─────────────────────────────────────────────────
    # Measures correctness × conviction: for resolved buys, how much
    # profit per unit of entry price distance from 0.5.  Traders who
    # buy far from 0.5 AND are correct score highest.
    timing_alpha = _compute_timing_alpha(buys, token_map, resolved_markets)

    # Deduplicate markets using condition_id where available
    seen_conditions = set()
    for t in trades:
        mapping = token_map.get(t.token_id)
        if mapping:
            seen_conditions.add(mapping["condition_id"])
        else:
            seen_conditions.add(t.token_id)  # fallback
    n_markets = len(seen_conditions)

    return WalletMetrics(
        wallet_address=address,
        n_trades=len(trades),
        n_markets=n_markets,
        total_volume=round(total_volume, 2),
        realized_pnl=round(realized_pnl, 2),
        roi=round(roi, 6),
        win_rate=round(win_rate, 4),
        profit_factor=round(profit_factor, 4),
        consistency=round(consistency, 4),
        timing_alpha=round(timing_alpha, 4),
    )


def _compute_timing_alpha(
    buys: list,
    token_map: dict,
    resolved_markets: dict,
) -> float:
    """Timing alpha = mean profit-per-trade on resolved markets,
    weighted by how far entry was from 0.5 (conviction).

    Only resolved markets contribute.  Traders who enter at extreme
    prices AND are correct get high alpha.  Wrong conviction is negative.
    """
    alphas: list[float] = []
    for t in buys:
        mapping = token_map.get(t.token_id)
        if mapping is None:
            continue
        resolution = resolved_markets.get(mapping["condition_id"])
        if resolution is None:
            continue
        payout = 1.0 if mapping["outcome"] == resolution else 0.0
        profit_per_token = payout - t.price
        # Weight by distance from 0.5 (conviction)
        conviction = abs(t.price - 0.5)
        if conviction > 0:
            alphas.append(profit_per_token * conviction)
        else:
            alphas.append(profit_per_token * 0.01)  # tiny weight at 0.5
    return float(np.mean(alphas)) if alphas else 0.0


def _bucket_pnl_weekly(
    pnl_per_trade: list[float],
    timestamps: list[dt.datetime],
) -> list[float]:
    """Group PnL values by ISO week using actual timestamps.

    Weeks with zero trades contribute 0 to fill gaps, ensuring
    consistency penalises intermittent traders.
    """
    if not pnl_per_trade or not timestamps:
        return []

    weekly: dict[tuple[int, int], float] = {}
    for pnl, ts in zip(pnl_per_trade, timestamps):
        iso = ts.isocalendar()
        key = (iso[0], iso[1])  # (year, week)
        weekly[key] = weekly.get(key, 0.0) + pnl

    if not weekly:
        return []

    # Fill zero-weeks between min and max
    keys = sorted(weekly.keys())
    filled: list[float] = []
    yr, wk = keys[0]
    end_yr, end_wk = keys[-1]

    while (yr, wk) <= (end_yr, end_wk):
        filled.append(weekly.get((yr, wk), 0.0))
        # Advance one ISO week
        wk += 1
        # ISO weeks per year vary (52 or 53); 53 is safe ceiling
        if wk > 53 or (wk > 52 and (yr + 1, 1) <= (end_yr, end_wk)):
            wk = 1
            yr += 1

    return filled
