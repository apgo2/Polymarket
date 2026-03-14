"""Trader Ranker: score all analysed wallets and pick the top N to watch.

Runs on a schedule (default every 6 hours).
- Calls the analyzer to recompute metrics.
- Applies the composite scoring formula with Bayesian shrinkage.
- Persists snapshots and updates the `wallets.is_watched` flag.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
from scipy.stats import percentileofscore
from sqlalchemy import update

from analyzer import WalletMetrics, compute_all_metrics
from config import settings
from db import async_session, Wallet, PerformanceSnapshot
from log import get_logger

log = get_logger("ranker")

# Composite weights (tuned for risk-adjusted returns)
WEIGHTS = {
    "roi": 0.20,
    "win_rate": 0.10,
    "profit_factor": 0.15,
    "consistency": 0.20,
    "timing_alpha": 0.20,
    "volume_norm": 0.15,  # reward higher volume (more signal)
}

SHRINKAGE_K = 50  # sample-size constant for Bayesian shrinkage


def _bayesian_shrink(value: float, pop_mean: float, n_trades: int) -> float:
    alpha = n_trades / (n_trades + SHRINKAGE_K)
    return alpha * value + (1 - alpha) * pop_mean


def _percentile_norm(value: float, population: list[float]) -> float:
    if not population:
        return 0.5
    return percentileofscore(population, value, kind="rank") / 100.0


def score_wallets(metrics_list: list[WalletMetrics]) -> list[WalletMetrics]:
    """Apply composite scoring to a list of wallet metrics."""
    if not metrics_list:
        return []

    # Build population arrays
    pop = {
        "roi": [m.roi for m in metrics_list],
        "win_rate": [m.win_rate for m in metrics_list],
        "profit_factor": [m.profit_factor for m in metrics_list],
        "consistency": [m.consistency for m in metrics_list],
        "timing_alpha": [m.timing_alpha for m in metrics_list],
        "volume_norm": [np.log1p(m.total_volume) for m in metrics_list],
    }
    pop_means = {k: float(np.mean(v)) for k, v in pop.items()}

    for m in metrics_list:
        score = 0.0
        raw = {
            "roi": m.roi,
            "win_rate": m.win_rate,
            "profit_factor": m.profit_factor,
            "consistency": m.consistency,
            "timing_alpha": m.timing_alpha,
            "volume_norm": np.log1p(m.total_volume),
        }
        for key, weight in WEIGHTS.items():
            shrunk = _bayesian_shrink(raw[key], pop_means[key], m.n_trades)
            normed = _percentile_norm(shrunk, pop[key])
            score += weight * normed

        m.score = round(score, 4)

    # Sort descending
    metrics_list.sort(key=lambda m: m.score, reverse=True)
    return metrics_list


async def run_ranking_refresh():
    """Full ranking pipeline: analyze → score → persist → update watchlist."""
    log.info("ranking_refresh_start")

    # Step 1: compute metrics
    metrics = await compute_all_metrics()
    if not metrics:
        log.warning("no_qualified_wallets")
        return []

    # Step 2: score
    scored = score_wallets(metrics)

    # Step 3: persist snapshots
    now = dt.datetime.now(dt.timezone.utc)
    async with async_session() as session:
        for m in scored:
            session.add(PerformanceSnapshot(
                wallet_address=m.wallet_address,
                computed_at=now,
                n_trades=m.n_trades,
                n_markets=m.n_markets,
                total_volume=m.total_volume,
                realized_pnl=m.realized_pnl,
                roi=m.roi,
                win_rate=m.win_rate,
                profit_factor=m.profit_factor,
                consistency=m.consistency,
                timing_alpha=m.timing_alpha,
                score=m.score,
            ))
        await session.commit()

    # Step 4: update watchlist — top N wallets
    top_n = scored[:settings.top_n_wallets]
    top_addresses = {m.wallet_address for m in top_n}

    async with async_session() as session:
        # Clear old watchlist
        await session.execute(
            update(Wallet).values(is_watched=False, tier=None)
        )
        # Set new watchlist
        for m in top_n:
            tier = "S" if m.score >= 0.85 else ("A" if m.score >= 0.70 else "B")
            await session.execute(
                update(Wallet)
                .where(Wallet.address == m.wallet_address)
                .values(is_watched=True, tier=tier, score=m.score,
                        n_trades=m.n_trades, total_volume=m.total_volume)
            )
        await session.commit()

    log.info(
        "ranking_refresh_done",
        total_scored=len(scored),
        watched=len(top_addresses),
        top_wallets=[
            {"addr": m.wallet_address[:10] + "…", "score": m.score, "roi": m.roi, "wr": m.win_rate}
            for m in top_n
        ],
    )

    return top_n
