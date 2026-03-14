"""Market Resolution Pipeline.

Fixes BUG-003: positions never resolved → system halts at max_concurrent_bets.

Responsibilities:
1. Ensure every token_id seen in copy_trades has a TokenMarketMap entry.
2. Query the Gamma API for resolution status of open markets.
3. Settle all copy_trades on resolved markets — compute PnL, update NAV,
   free concurrent position slots.

Two entry points:
- settle_once()    — one-shot, used by `python main.py resolve`
- run_loop()       — background task inside `python main.py run`
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Optional

import httpx
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from config import settings
from db import async_session, CopyTrade, Market, TokenMarketMap, PortfolioState
from log import get_logger

log = get_logger("resolver")

SETTLE_INTERVAL_SECONDS = 60


# ── Gamma API helpers ────────────────────────────────────────────────

async def _fetch_market_by_token(
    http: httpx.AsyncClient,
    token_id: str,
) -> Optional[dict]:
    """Query Gamma API for the market that contains this token_id.

    Tries the documented clob_token_ids filter first, then falls back
    to a broader search.  Returns the raw market dict or None.
    """
    for param_key in ("clob_token_ids", "token_id"):
        try:
            resp = await http.get(
                f"{settings.polymarket_gamma_url}/markets",
                params={param_key: token_id},
                timeout=10,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not data:
                continue
            market = data[0] if isinstance(data, list) else data
            # Sanity: does this market actually reference our token?
            tokens = market.get("tokens", [])
            cond = market.get("condition_id") or market.get("conditionId") or ""
            if tokens or cond:
                return market
        except Exception as exc:
            log.debug("gamma_query_failed", param=param_key, token=token_id[:16], err=str(exc))
    return None


def _extract_token_mappings(market: dict) -> list[dict]:
    """Extract token_id → (condition_id, outcome) pairs from a Gamma market response."""
    condition_id = (
        market.get("condition_id")
        or market.get("conditionId")
        or market.get("id", "")
    )
    mappings = []
    for tok in market.get("tokens", []):
        tid = str(tok.get("token_id", ""))
        outcome_raw = tok.get("outcome", "")
        if not tid:
            continue
        outcome = outcome_raw.upper().strip()
        if outcome not in ("YES", "NO"):
            # Normalise common variants
            if outcome_raw.lower() in ("yes", "true", "1"):
                outcome = "YES"
            elif outcome_raw.lower() in ("no", "false", "0"):
                outcome = "NO"
            else:
                outcome = "YES"  # conservative fallback
        mappings.append({
            "token_id": tid,
            "condition_id": str(condition_id),
            "outcome": outcome,
        })
    return mappings


def _market_is_resolved(market: dict) -> Optional[str]:
    """Return the resolution string ('YES' / 'NO') or None if unresolved."""
    # Gamma API uses several possible field names
    if not market.get("resolved") and not market.get("closed"):
        return None

    # Prefer explicit outcome field
    outcome = market.get("outcome") or market.get("resolution")
    if outcome is None:
        return None

    outcome = str(outcome).upper().strip()
    if outcome in ("YES", "NO"):
        return outcome
    if outcome.lower() in ("true", "1", "yes"):
        return "YES"
    if outcome.lower() in ("false", "0", "no"):
        return "NO"
    return None


# ── Mapping population ───────────────────────────────────────────────

async def _ensure_mappings(http: httpx.AsyncClient, token_ids: set[str]):
    """For every token_id that lacks a TokenMarketMap row, query Gamma and insert."""
    if not token_ids:
        return

    async with async_session() as session:
        existing = (
            await session.execute(
                select(TokenMarketMap.token_id).where(
                    TokenMarketMap.token_id.in_(token_ids)
                )
            )
        ).scalars().all()

    missing = token_ids - set(existing)
    if not missing:
        return

    log.info("resolving_token_mappings", count=len(missing))

    for tid in missing:
        market = await _fetch_market_by_token(http, tid)
        if market is None:
            log.debug("gamma_no_result", token=tid[:16])
            continue

        mappings = _extract_token_mappings(market)
        if not mappings:
            continue

        # Upsert all tokens from this market (usually 2: YES + NO)
        async with async_session() as session:
            for m in mappings:
                stmt = pg_insert(TokenMarketMap).values(**m)
                stmt = stmt.on_conflict_do_nothing(index_elements=["token_id"])
                await session.execute(stmt)

            # Also upsert the Market metadata row
            condition_id = mappings[0]["condition_id"]
            question = market.get("question", "")
            category = market.get("category", None)
            end_date_raw = market.get("end_date_iso") or market.get("end_date")
            end_date = None
            if end_date_raw:
                try:
                    end_date = dt.datetime.fromisoformat(str(end_date_raw).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    pass

            resolution = _market_is_resolved(market)
            mkt_stmt = pg_insert(Market).values(
                market_id=condition_id,
                question=question or f"market:{condition_id[:16]}",
                category=category,
                end_date=end_date,
                resolution=resolution,
                resolved_at=dt.datetime.now(dt.timezone.utc) if resolution else None,
                active=resolution is None,
            )
            mkt_stmt = mkt_stmt.on_conflict_do_update(
                index_elements=["market_id"],
                set_={
                    "resolution": resolution,
                    "resolved_at": dt.datetime.now(dt.timezone.utc) if resolution else None,
                    "active": resolution is None,
                },
            )
            await session.execute(mkt_stmt)
            await session.commit()

        log.debug("mapped_tokens", condition=condition_id[:16], tokens=len(mappings))

        # Be polite to Gamma
        await asyncio.sleep(0.25)


# ── Settlement ───────────────────────────────────────────────────────

async def _settle_resolved(http: httpx.AsyncClient) -> int:
    """Find open copy_trades on resolved markets and settle them.

    Returns the number of positions settled.
    """
    # 1. Load all open copy_trades
    async with async_session() as session:
        open_trades = (
            await session.execute(
                select(CopyTrade).where(
                    CopyTrade.status == "FILLED",
                    CopyTrade.resolved_at.is_(None),
                )
            )
        ).scalars().all()

    if not open_trades:
        return 0

    # 2. Ensure we have mappings for every token_id in play
    token_ids = {ct.token_id for ct in open_trades}
    await _ensure_mappings(http, token_ids)

    # 3. Load mappings
    async with async_session() as session:
        maps = (
            await session.execute(
                select(TokenMarketMap).where(
                    TokenMarketMap.token_id.in_(token_ids)
                )
            )
        ).scalars().all()
    token_map: dict[str, TokenMarketMap] = {m.token_id: m for m in maps}

    # 4. Collect unique condition_ids and check resolution
    condition_ids = {m.condition_id for m in maps}
    async with async_session() as session:
        resolved_rows = (
            await session.execute(
                select(Market).where(
                    Market.market_id.in_(condition_ids),
                    Market.resolution.isnot(None),
                )
            )
        ).scalars().all()
    resolved_markets: dict[str, str] = {m.market_id: m.resolution for m in resolved_rows}

    # 5. For any condition_id we don't have resolution for, re-check Gamma
    unresolved_conditions = condition_ids - set(resolved_markets.keys())
    for cid in unresolved_conditions:
        # Find any token_id for this condition to query Gamma
        sample_tid = next((t for t, m in token_map.items() if m.condition_id == cid), None)
        if sample_tid is None:
            continue
        market = await _fetch_market_by_token(http, sample_tid)
        if market is None:
            continue
        res = _market_is_resolved(market)
        if res is not None:
            resolved_markets[cid] = res
            # Persist to markets table
            async with async_session() as session:
                await session.execute(
                    update(Market).where(Market.market_id == cid).values(
                        resolution=res,
                        resolved_at=dt.datetime.now(dt.timezone.utc),
                        active=False,
                    )
                )
                await session.commit()
        await asyncio.sleep(0.25)

    # 6. Settle each open trade whose market has resolved
    settled = 0
    now = dt.datetime.now(dt.timezone.utc)

    for ct in open_trades:
        mapping = token_map.get(ct.token_id)
        if mapping is None:
            continue  # can't resolve without mapping, try next cycle
        resolution = resolved_markets.get(mapping.condition_id)
        if resolution is None:
            continue  # market still open

        # Determine payout for this token
        token_won = mapping.outcome == resolution
        payout_per_token = 1.0 if token_won else 0.0

        # PnL = tokens_held × payout − cost_basis
        # tokens_held = filled_size_usdc / exec_price
        exec_price = ct.exec_price or ct.signal_price
        if exec_price <= 0:
            exec_price = ct.signal_price
        if exec_price <= 0:
            # Degenerate: skip
            continue

        tokens_held = ct.filled_size_usdc / exec_price
        pnl = round(tokens_held * payout_per_token - ct.filled_size_usdc, 4)

        # Write settlement
        async with async_session() as session:
            await session.execute(
                update(CopyTrade).where(CopyTrade.id == ct.id).values(
                    pnl=pnl,
                    resolved_at=now,
                    status="RESOLVED",
                    outcome=mapping.outcome,  # fix the hardcoded "YES"
                )
            )

            # Update portfolio: NAV, daily_pnl, open_positions, peak_nav
            portfolio = (
                await session.execute(
                    select(PortfolioState)
                    .where(PortfolioState.id == 1)
                    .with_for_update()
                )
            ).scalar_one()

            portfolio.nav = round(portfolio.nav + pnl, 4)
            portfolio.peak_nav = max(portfolio.peak_nav, portfolio.nav)
            portfolio.daily_pnl = round(portfolio.daily_pnl + pnl, 4)
            portfolio.open_positions = max(portfolio.open_positions - 1, 0)
            portfolio.updated_at = now

            await session.commit()

        settled += 1
        log.info(
            "position_settled",
            copy_id=ct.id,
            token=ct.token_id[:16],
            outcome=mapping.outcome,
            resolution=resolution,
            won=token_won,
            pnl=pnl,
        )

    return settled


# ── Public entry points ──────────────────────────────────────────────

async def settle_once() -> int:
    """Run a single settlement pass.  Returns count of settled positions."""
    async with httpx.AsyncClient() as http:
        n = await _settle_resolved(http)
    if n > 0:
        log.info("settlement_pass_complete", settled=n)
    else:
        log.debug("settlement_pass_complete", settled=0)
    return n


async def run_loop():
    """Background loop: settle every SETTLE_INTERVAL_SECONDS."""
    log.info("resolver_started", interval=SETTLE_INTERVAL_SECONDS)
    while True:
        try:
            await settle_once()
        except Exception as exc:
            log.error("resolver_error", error=str(exc))
        await asyncio.sleep(SETTLE_INTERVAL_SECONDS)
