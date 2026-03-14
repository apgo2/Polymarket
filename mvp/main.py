"""Main CLI — orchestrates all MVP modules.

Usage:
    python main.py init              # Create DB tables + seed portfolio
    python main.py resetdb           # DROP all tables, recreate, re-seed (use after schema changes)
    python main.py backfill          # Historical event backfill
    python main.py rank              # Run ranking refresh (one-shot)
    python main.py resolve           # Run settlement pass (one-shot)
    python main.py run               # Start all services (indexer + detector + executor + resolver + scheduler)
    python main.py status            # Print portfolio state + watchlist
"""

from __future__ import annotations

import asyncio
import sys

import click

from config import settings
from log import get_logger

log = get_logger("main")


@click.group()
def cli():
    """Polymarket Copy-Trade MVP"""
    pass


@cli.command()
def init():
    """Initialise database tables and portfolio state."""
    async def _init():
        from db import init_db, get_or_init_portfolio
        await init_db()
        p = await get_or_init_portfolio()
        log.info("db_initialised", nav=p.nav, paper=settings.paper_trade)

    asyncio.run(_init())


@cli.command()
@click.confirmation_option(prompt="This will DELETE all data.  Continue?")
def resetdb():
    """Drop all tables, recreate schema, re-seed portfolio.

    Required after column-type changes (e.g. DateTime → Date).
    """
    async def _reset():
        from db import reset_db, get_or_init_portfolio
        await reset_db()
        p = await get_or_init_portfolio()
        log.info("db_reset_complete", nav=p.nav)

    asyncio.run(_reset())


@cli.command()
@click.option("--days", default=settings.backfill_days, help="Days of history to backfill")
def backfill(days: int):
    """Backfill historical on-chain events."""
    async def _backfill():
        from db import init_db
        from indexer import backfill as do_backfill
        await init_db()
        await do_backfill(days)

    asyncio.run(_backfill())


@cli.command()
def rank():
    """Run a one-shot ranking refresh."""
    async def _rank():
        from db import init_db
        from ranker import run_ranking_refresh
        await init_db()
        top = await run_ranking_refresh()
        if top:
            click.echo(f"\nTop {len(top)} wallets:")
            for i, m in enumerate(top, 1):
                click.echo(
                    f"  {i}. {m.wallet_address[:12]}…  "
                    f"score={m.score:.4f}  roi={m.roi:.2%}  "
                    f"wr={m.win_rate:.1%}  trades={m.n_trades}  "
                    f"vol=${m.total_volume:,.0f}"
                )
        else:
            click.echo("No wallets qualified for ranking.")

    asyncio.run(_rank())


@cli.command()
def resolve():
    """Run a single settlement pass — resolve any markets and settle positions."""
    async def _resolve():
        from db import init_db
        from resolver import settle_once
        await init_db()
        n = await settle_once()
        click.echo(f"Settled {n} position(s).")

    asyncio.run(_resolve())


@cli.command()
def status():
    """Print current portfolio state and watchlist."""
    async def _status():
        from db import init_db, get_or_init_portfolio, async_session
        from db import Wallet, CopyTrade
        from sqlalchemy import select, func
        await init_db()

        p = await get_or_init_portfolio()
        drawdown = ((p.peak_nav - p.nav) / p.peak_nav * 100) if p.peak_nav > 0 else 0

        click.echo("\n══════════════════════════════════════")
        click.echo("  PORTFOLIO STATUS")
        click.echo("══════════════════════════════════════")
        click.echo(f"  NAV:            ${p.nav:,.2f}")
        click.echo(f"  Peak NAV:       ${p.peak_nav:,.2f}")
        click.echo(f"  Drawdown:       {drawdown:.1f}%")
        click.echo(f"  Daily PnL:      ${p.daily_pnl:,.2f}")
        click.echo(f"  Open positions: {p.open_positions}")
        click.echo(f"  Mode:           {'PAPER' if settings.paper_trade else 'LIVE'}")
        click.echo(f"  Risk/trade:     {settings.max_risk_per_trade:.0%}")
        click.echo(f"  Daily limit:    {settings.daily_loss_limit:.0%}")

        async with async_session() as session:
            watched = (
                await session.execute(
                    select(Wallet)
                    .where(Wallet.is_watched == True)
                    .order_by(Wallet.score.desc())
                )
            ).scalars().all()

            total_count = (
                await session.execute(select(func.count(CopyTrade.id)))
            ).scalar_one()

            filled_count = (
                await session.execute(
                    select(func.count(CopyTrade.id))
                    .where(CopyTrade.status == "FILLED")
                    .where(CopyTrade.resolved_at.is_(None))
                )
            ).scalar_one()

            resolved_count = (
                await session.execute(
                    select(func.count(CopyTrade.id))
                    .where(CopyTrade.status == "RESOLVED")
                )
            ).scalar_one()

            # Aggregate realised PnL from resolved trades
            agg = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(CopyTrade.pnl), 0.0),
                        func.count(CopyTrade.id),
                    )
                    .where(CopyTrade.status == "RESOLVED")
                    .where(CopyTrade.pnl.isnot(None))
                )
            ).one()
            total_pnl = agg[0]
            pnl_count = agg[1]

            # Win / loss breakdown
            win_count = (
                await session.execute(
                    select(func.count(CopyTrade.id))
                    .where(CopyTrade.status == "RESOLVED")
                    .where(CopyTrade.pnl > 0)
                )
            ).scalar_one()

        click.echo(f"\n  Watchlist ({len(watched)} wallets):")
        for w in watched:
            score_str = f"{w.score:.4f}" if w.score is not None else "—"
            click.echo(
                f"    [{w.tier or '?'}] {w.address[:14]}…  "
                f"score={score_str}  trades={w.n_trades}"
            )

        click.echo(f"\n  Copy trades:")
        click.echo(f"    Open:          {filled_count}")
        click.echo(f"    Resolved:      {resolved_count}")
        click.echo(f"    Total:         {total_count}")
        if pnl_count > 0:
            wr = win_count / pnl_count * 100
            click.echo(f"    Realised PnL:  ${total_pnl:,.2f}  ({pnl_count} trades, {wr:.0f}% win rate)")
        click.echo("══════════════════════════════════════\n")

    asyncio.run(_status())


@cli.command()
def run():
    """Start all services: indexer, detector, executor, resolver, ranking scheduler."""
    async def _run():
        from db import init_db, get_or_init_portfolio
        from indexer import poll_new_events
        from detector import TradeDetector
        from executor import PaperExecutor
        from ranker import run_ranking_refresh
        from resolver import run_loop as resolver_loop

        await init_db()
        await get_or_init_portfolio()

        log.info(
            "system_starting",
            paper=settings.paper_trade,
            risk_per_trade=settings.max_risk_per_trade,
            daily_limit=settings.daily_loss_limit,
            max_slippage=settings.max_slippage,
            top_n=settings.top_n_wallets,
        )

        # Run an initial ranking if no wallets are watched
        from sqlalchemy import select, func
        from db import async_session, Wallet
        async with async_session() as session:
            count = (await session.execute(
                select(func.count(Wallet.address)).where(Wallet.is_watched == True)
            )).scalar_one()
        if count == 0:
            log.info("no_watchlist_found_running_initial_ranking")
            await run_ranking_refresh()

        # Schedule periodic ranking refresh
        async def ranking_scheduler():
            while True:
                await asyncio.sleep(settings.ranking_refresh_hours * 3600)
                try:
                    await run_ranking_refresh()
                except Exception as exc:
                    log.error("ranking_refresh_error", error=str(exc))

        detector = TradeDetector()
        executor = PaperExecutor()

        log.info("all_services_running")

        await asyncio.gather(
            poll_new_events(),           # indexer: polls new blocks
            detector.run_loop(),         # detector: scans for watched wallet trades
            executor.run_loop(),         # executor: consumes signals, paper trades
            resolver_loop(),             # resolver: settles resolved markets every 60s
            ranking_scheduler(),         # ranker: refreshes every N hours
        )

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        log.info("shutdown_requested")
        sys.exit(0)


if __name__ == "__main__":
    cli()
