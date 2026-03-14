"""Copy Trade Executor (Paper Trading Mode).

Consumes copy signals from Redis stream.
For each signal:
1. Asks RiskEngine for approval + position size.
2. Fetches current market price from Polymarket CLOB API (for slippage check).
3. If approved AND price verifiable, records a paper trade in `copy_trades`.

Patch notes vs original:
- LOGIC-005 FIX: if CLOB price cannot be fetched, the signal is REJECTED
  (fail closed) instead of falling through with slippage=0.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Optional

import httpx
import redis.asyncio as aioredis

from config import settings
from db import async_session, CopyTrade
from risk import RiskEngine, RiskDecision
from log import get_logger

log = get_logger("executor")

SIGNAL_STREAM = "copy_signals"
CONSUMER_GROUP = "executor_group"
CONSUMER_NAME = "executor_0"


class PaperExecutor:
    """Consumes copy signals and simulates trade execution."""

    def __init__(self):
        self._redis: Optional[aioredis.Redis] = None
        self._risk = RiskEngine()
        self._http: Optional[httpx.AsyncClient] = None

    async def _ensure_deps(self):
        if self._redis is None:
            self._redis = aioredis.from_url(settings.redis_url, decode_responses=True)
            try:
                await self._redis.xgroup_create(SIGNAL_STREAM, CONSUMER_GROUP, id="0", mkstream=True)
            except Exception:
                pass
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=10)

    async def _fetch_current_price(self, token_id: str) -> Optional[float]:
        """Fetch the best ask price from Polymarket CLOB for a token.

        Returns None if the API is unreachable or returns no data.
        """
        try:
            url = f"{settings.polymarket_clob_url}/book"
            resp = await self._http.get(url, params={"token_id": token_id})
            if resp.status_code == 200:
                book = resp.json()
                asks = book.get("asks", [])
                if asks:
                    return float(asks[0]["price"])
            return None
        except Exception as exc:
            log.warning("price_fetch_failed", token=token_id[:16], error=str(exc))
            return None

    async def _process_signal(self, signal: dict):
        """Run a single copy signal through the pipeline."""
        token_id = signal["token_id"]
        signal_price = signal["price"]

        # Step 1: Risk check
        decision: RiskDecision = await self._risk.check(signal)
        if not decision.allow:
            log.info("signal_rejected", reason=decision.reason, wallet=signal["wallet_address"][:10])
            return

        # Step 2: Slippage check — fetch current price
        current_price = await self._fetch_current_price(token_id)

        # LOGIC-005 FIX: fail closed.  If we cannot verify the current
        # price, reject the signal entirely.  Do NOT assume slippage=0.
        if current_price is None:
            log.info(
                "signal_rejected_no_price",
                token=token_id[:16],
                reason="clob_price_unavailable",
            )
            return

        slippage = abs(current_price - signal_price) / signal_price if signal_price > 0 else 1.0
        if slippage > settings.max_slippage:
            log.info(
                "signal_rejected_slippage",
                signal_price=signal_price,
                current_price=current_price,
                slippage=round(slippage, 4),
                threshold=settings.max_slippage,
            )
            return

        exec_price = current_price

        # Step 3: Determine fill size
        fill_usdc = min(decision.max_position_usdc, signal["cost_usdc"])
        fill_usdc = round(fill_usdc, 2)

        if fill_usdc < 1.0:
            log.info("signal_rejected_tiny_fill", fill=fill_usdc)
            return

        # Step 4: Record paper trade
        now = dt.datetime.now(dt.timezone.utc)
        copy = CopyTrade(
            signal_tx_hash=signal["tx_hash"],
            source_wallet=signal["wallet_address"],
            market_id=signal["market_id"],
            token_id=signal["token_id"],
            outcome=signal["outcome"],
            side=signal["side"],
            signal_price=signal_price,
            exec_price=exec_price,
            intended_size_usdc=decision.max_position_usdc,
            filled_size_usdc=fill_usdc,
            slippage=round(slippage, 4),
            status="FILLED",
            paper=settings.paper_trade,
            filled_at=now,
        )

        async with async_session() as session:
            session.add(copy)
            await session.commit()

        # Update risk state
        await self._risk.record_fill(fill_usdc)

        log.info(
            "paper_trade_filled",
            wallet=signal["wallet_address"][:10] + "…",
            tier=signal.get("wallet_tier"),
            token=token_id[:16],
            signal_price=signal_price,
            exec_price=exec_price,
            slippage=round(slippage, 4),
            size_usdc=fill_usdc,
        )

    async def run_loop(self):
        """Consume signals from Redis stream in a loop."""
        await self._ensure_deps()
        log.info("executor_started", mode="PAPER" if settings.paper_trade else "LIVE")

        while True:
            try:
                messages = await self._redis.xreadgroup(
                    groupname=CONSUMER_GROUP,
                    consumername=CONSUMER_NAME,
                    streams={SIGNAL_STREAM: ">"},
                    count=10,
                    block=2000,
                )

                if not messages:
                    continue

                for stream_name, entries in messages:
                    for msg_id, fields in entries:
                        try:
                            signal = json.loads(fields["data"])
                            await self._process_signal(signal)
                        except Exception as exc:
                            log.error("signal_processing_error", msg_id=msg_id, error=str(exc))

                        await self._redis.xack(SIGNAL_STREAM, CONSUMER_GROUP, msg_id)

            except Exception as exc:
                log.error("executor_loop_error", error=str(exc))
                await asyncio.sleep(2)
