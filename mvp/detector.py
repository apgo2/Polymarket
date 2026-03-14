"""Trade Detector: monitor the `trades` table for new entries from watched wallets.

MVP approach:
- After each indexer poll cycle, query for new trades from watched wallets.
- Emit copy signals to Redis stream for the executor to consume.
- Deduplication via a set of already-signalled tx hashes.

In a production system this would be replaced by a direct WSS subscription
filtered to watched addresses. The MVP uses a poll-based approach over the
DB to keep the architecture simple and testable.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Optional

import redis.asyncio as aioredis
from sqlalchemy import select

from config import settings
from db import async_session, Trade, Wallet
from log import get_logger

log = get_logger("detector")

SIGNAL_STREAM = "copy_signals"
SEEN_TTL_SECONDS = 3600  # remember seen tx hashes for 1 hour


class TradeDetector:
    """Polls for new trades from watched wallets and emits copy signals."""

    def __init__(self, redis_url: str = settings.redis_url):
        self._redis: Optional[aioredis.Redis] = None
        self._redis_url = redis_url
        self._last_check: dt.datetime = dt.datetime.now(dt.timezone.utc)

    async def _ensure_redis(self):
        if self._redis is None:
            self._redis = aioredis.from_url(self._redis_url, decode_responses=True)

    async def _get_watchlist(self) -> set[str]:
        async with async_session() as session:
            rows = (
                await session.execute(
                    select(Wallet.address, Wallet.tier, Wallet.score)
                    .where(Wallet.is_watched == True)
                )
            ).all()
        return {r[0]: {"tier": r[1], "score": r[2]} for r in rows}

    async def scan_once(self) -> list[dict]:
        """Check for new trades from watched wallets since last scan."""
        await self._ensure_redis()

        watchlist = await self._get_watchlist()
        if not watchlist:
            return []

        addresses = list(watchlist.keys())
        cutoff = self._last_check
        now = dt.datetime.now(dt.timezone.utc)

        async with async_session() as session:
            new_trades = (
                await session.execute(
                    select(Trade)
                    .where(
                        Trade.wallet_address.in_(addresses),
                        Trade.block_timestamp > cutoff,
                        Trade.side == "BUY",  # MVP: only copy BUY signals
                    )
                    .order_by(Trade.block_timestamp)
                )
            ).scalars().all()

        self._last_check = now

        signals = []
        for t in new_trades:
            # Dedup check
            seen_key = f"seen:{t.tx_hash}:{t.wallet_address}:{t.token_id}"
            already = await self._redis.get(seen_key)
            if already:
                continue

            info = watchlist.get(t.wallet_address, {})
            signal = {
                "tx_hash": t.tx_hash,
                "block_number": t.block_number,
                "wallet_address": t.wallet_address,
                "wallet_tier": info.get("tier", "B"),
                "wallet_score": info.get("score", 0.0),
                "market_id": t.market_id,
                "token_id": t.token_id,
                "outcome": t.outcome,
                "side": t.side,
                "price": t.price,
                "size_tokens": t.size_tokens,
                "cost_usdc": t.cost_usdc,
                "block_timestamp": t.block_timestamp.isoformat(),
                "detected_at": now.isoformat(),
            }

            # Publish to Redis stream
            await self._redis.xadd(SIGNAL_STREAM, {"data": json.dumps(signal)})
            await self._redis.setex(seen_key, SEEN_TTL_SECONDS, "1")

            signals.append(signal)
            log.info(
                "copy_signal_emitted",
                wallet=t.wallet_address[:10] + "…",
                token=t.token_id[:12] + "…",
                price=t.price,
                cost=t.cost_usdc,
                tier=info.get("tier"),
            )

        return signals

    async def run_loop(self):
        """Continuous detection loop."""
        log.info("detector_started")
        while True:
            try:
                await self.scan_once()
            except Exception as exc:
                log.error("detector_error", error=str(exc))
            await asyncio.sleep(settings.event_poll_seconds + 1)
