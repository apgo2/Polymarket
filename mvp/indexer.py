"""Blockchain indexer: backfill historical trades & poll for new events.

MVP approach:
- Polls confirmed logs every N seconds (no mempool).
- Decodes OrderFilled events from CTF Exchange.
- Persists decoded trades to the `trades` table.
- Upserts wallets on first sight.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from web3 import AsyncWeb3, AsyncHTTPProvider
from web3.contract import AsyncContract

from abi import CTF_EXCHANGE_ABI
from config import settings
from db import async_session, Trade, Wallet, engine
from log import get_logger

log = get_logger("indexer")

# USDC on Polygon has 6 decimals; conditional tokens have 6 as well on Polymarket
USDC_DECIMALS = 6
CT_DECIMALS = 6


def _get_w3() -> AsyncWeb3:
    return AsyncWeb3(AsyncHTTPProvider(settings.polygon_rpc_http))


def _get_contract(w3: AsyncWeb3) -> AsyncContract:
    return w3.eth.contract(
        address=w3.to_checksum_address(settings.ctf_exchange),
        abi=CTF_EXCHANGE_ABI,
    )


def _decode_order_filled(event: dict) -> dict[str, Any]:
    """Turn a raw OrderFilled log into a normalised trade dict.

    Polymarket CLOB convention:
    - makerAssetId = 0 means maker sells USDC (buys outcome tokens).
    - makerAssetId != 0 means maker sells outcome tokens (sells position).
    The taker is the opposite side.

    For MVP we record BOTH maker and taker as separate trade rows so we
    capture every wallet that interacts.
    """
    args = event["args"]
    maker = args["maker"].lower()
    taker = args["taker"].lower()
    maker_asset = int(args["makerAssetId"])
    taker_asset = int(args["takerAssetId"])
    maker_filled = int(args["makerAmountFilled"]) / (10 ** CT_DECIMALS)
    taker_filled = int(args["takerAmountFilled"]) / (10 ** CT_DECIMALS)

    # Determine which asset is USDC (id=0) and which is the conditional token
    if maker_asset == 0:
        # Maker paid USDC, received conditional tokens → maker is BUYER
        buyer, seller = maker, taker
        cost_usdc = maker_filled
        size_tokens = taker_filled
        token_id = str(taker_asset)
    else:
        # Maker paid conditional tokens, received USDC → maker is SELLER
        buyer, seller = taker, maker
        cost_usdc = taker_filled
        size_tokens = maker_filled
        token_id = str(maker_asset)

    price = cost_usdc / size_tokens if size_tokens > 0 else 0.0

    rows = []
    # Buyer row
    rows.append({
        "wallet_address": buyer,
        "token_id": token_id,
        "side": "BUY",
        "price": round(price, 6),
        "size_tokens": round(size_tokens, 6),
        "cost_usdc": round(cost_usdc, 6),
    })
    # Seller row
    rows.append({
        "wallet_address": seller,
        "token_id": token_id,
        "side": "SELL",
        "price": round(price, 6),
        "size_tokens": round(size_tokens, 6),
        "cost_usdc": round(cost_usdc, 6),
    })

    return {
        "tx_hash": event["transactionHash"].hex(),
        "block_number": event["blockNumber"],
        "token_id": token_id,
        "rows": rows,
    }


async def _persist_trades(decoded_batch: list[dict], block_timestamps: dict[int, dt.datetime]):
    """Bulk-upsert decoded trades and upsert wallets."""
    if not decoded_batch:
        return

    trade_rows = []
    wallet_set: dict[str, dt.datetime] = {}

    for d in decoded_batch:
        ts = block_timestamps.get(d["block_number"], dt.datetime.now(dt.timezone.utc))
        for r in d["rows"]:
            trade_rows.append({
                "tx_hash": d["tx_hash"],
                "block_number": d["block_number"],
                "block_timestamp": ts,
                "wallet_address": r["wallet_address"],
                "market_id": d["token_id"],  # MVP: use token_id as market_id proxy
                "token_id": d["token_id"],
                "outcome": "YES",  # resolved later via Gamma API
                "side": r["side"],
                "price": r["price"],
                "size_tokens": r["size_tokens"],
                "cost_usdc": r["cost_usdc"],
            })
            w = r["wallet_address"]
            if w not in wallet_set or ts > wallet_set[w]:
                wallet_set[w] = ts

    async with async_session() as session:
        # Upsert trades (skip conflicts)
        stmt = pg_insert(Trade).values(trade_rows)
        stmt = stmt.on_conflict_do_nothing(constraint="uq_trade")
        await session.execute(stmt)

        # Upsert wallets
        for addr, ts in wallet_set.items():
            w_stmt = pg_insert(Wallet).values(
                address=addr, first_seen=ts, last_active=ts,
            ).on_conflict_do_update(
                index_elements=["address"],
                set_={"last_active": ts},
            )
            await session.execute(w_stmt)

        await session.commit()

    log.info("persisted_trades", count=len(trade_rows), wallets=len(wallet_set))


async def _fetch_block_timestamps(w3: AsyncWeb3, block_numbers: set[int]) -> dict[int, dt.datetime]:
    """Fetch timestamps for a set of block numbers."""
    result = {}
    for bn in block_numbers:
        try:
            block = await w3.eth.get_block(bn)
            result[bn] = dt.datetime.fromtimestamp(block["timestamp"], tz=dt.timezone.utc)
        except Exception:
            result[bn] = dt.datetime.now(dt.timezone.utc)
    return result


# ── Backfill ─────────────────────────────────────────────────────────

async def backfill(days: int | None = None):
    """Fetch historical OrderFilled events and persist them."""
    days = days or settings.backfill_days
    w3 = _get_w3()
    contract = _get_contract(w3)

    latest_block = await w3.eth.block_number
    # Polygon ~2s blocks → ~43200 blocks/day
    blocks_per_day = 43200
    from_block = latest_block - (days * blocks_per_day)

    log.info("backfill_start", from_block=from_block, to_block=latest_block, days=days)

    chunk = 2000
    current = from_block
    total_events = 0

    while current <= latest_block:
        end = min(current + chunk - 1, latest_block)
        try:
            events = await contract.events.OrderFilled.get_logs(  # type: ignore[attr-defined]
                fromBlock=current, toBlock=end,
            )
        except Exception as exc:
            log.warning("backfill_chunk_error", from_block=current, to_block=end, error=str(exc))
            # Shrink chunk on error (RPC may limit range)
            chunk = max(chunk // 2, 100)
            await asyncio.sleep(1)
            continue

        if events:
            decoded = [_decode_order_filled(e) for e in events]
            block_nums = {d["block_number"] for d in decoded}
            timestamps = await _fetch_block_timestamps(w3, block_nums)
            await _persist_trades(decoded, timestamps)
            total_events += len(events)

        log.debug("backfill_progress", current=end, target=latest_block,
                  pct=round((end - from_block) / max(latest_block - from_block, 1) * 100, 1))

        current = end + 1
        await asyncio.sleep(0.15)  # rate-limit courtesy

    log.info("backfill_done", total_events=total_events)


# ── Real-time Polling ────────────────────────────────────────────────

async def poll_new_events(from_block: int | None = None):
    """Continuously poll for new OrderFilled events.

    Yields decoded trade batches via a callback registered externally.
    Returns the last processed block number.
    """
    w3 = _get_w3()
    contract = _get_contract(w3)

    if from_block is None:
        from_block = await w3.eth.block_number

    log.info("poll_start", from_block=from_block)

    cursor = from_block

    while True:
        try:
            latest = await w3.eth.block_number
            if latest <= cursor:
                await asyncio.sleep(settings.event_poll_seconds)
                continue

            events = await contract.events.OrderFilled.get_logs(  # type: ignore[attr-defined]
                fromBlock=cursor + 1, toBlock=latest,
            )

            if events:
                decoded = [_decode_order_filled(e) for e in events]
                block_nums = {d["block_number"] for d in decoded}
                timestamps = await _fetch_block_timestamps(w3, block_nums)
                await _persist_trades(decoded, timestamps)
                log.info("poll_new_events", count=len(events), blocks=f"{cursor+1}-{latest}")

            cursor = latest

        except Exception as exc:
            log.error("poll_error", error=str(exc))

        await asyncio.sleep(settings.event_poll_seconds)
