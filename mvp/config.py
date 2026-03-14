"""Centralised configuration loaded from .env."""

from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    # ── RPC ──
    polygon_rpc_http: str
    polygon_rpc_wss: str

    # ── Persistence ──
    database_url: str
    redis_url: str = "redis://localhost:6379/0"

    # ── Polymarket endpoints ──
    polymarket_clob_url: str = "https://clob.polymarket.com"
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"

    # ── Wallet (live mode) ──
    wallet_private_key: str = ""
    wallet_address: str = ""

    # ── Contracts ──
    ctf_exchange: str = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
    neg_risk_ctf_exchange: str = "0xC5d563A36AE78145C45a50134d48A1215220f80a"

    # ── MVP Tuning ──
    paper_trade: bool = True
    starting_balance: float = 1000.0
    max_risk_per_trade: float = 0.01
    daily_loss_limit: float = 0.03
    max_slippage: float = 0.04
    max_concurrent_bets: int = 10
    top_n_wallets: int = 5
    min_trades_for_ranking: int = 30
    min_volume_for_ranking: float = 5000.0
    backfill_days: int = 90
    ranking_refresh_hours: int = 6
    event_poll_seconds: int = 4

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()  # type: ignore[call-arg]
