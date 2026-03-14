# Polymarket Copy-Trade MVP

Automated on-chain copy-trading system for Polymarket prediction markets.  
**Paper trading mode** — no real capital at risk until you flip the switch.

---

## Architecture (MVP)

```
┌─────────────────────────────────────────────────────────────┐
│                      main.py (orchestrator)                  │
│                                                              │
│  ┌────────────┐  ┌────────────┐  ┌────────────┐            │
│  │  indexer    │  │  detector  │  │  executor   │            │
│  │  (poll RPC) │  │  (scan DB) │  │  (paper/    │            │
│  │            │  │            │  │   live)     │            │
│  └─────┬──────┘  └─────┬──────┘  └──────┬─────┘            │
│        │               │                │                    │
│        ▼               │                │                    │
│  ┌──────────┐    ┌─────▼─────┐    ┌─────▼──────┐           │
│  │PostgreSQL│◄───│  Redis    │───►│  risk.py    │           │
│  │(trades,  │    │ (signals) │    │  (gates)    │           │
│  │ wallets) │    └───────────┘    └─────────────┘           │
│  └──────────┘                                                │
│                                                              │
│  ┌────────────┐  ┌────────────┐                             │
│  │  analyzer  │  │  ranker    │  ← runs every 6h            │
│  │  (metrics) │  │  (scoring) │                              │
│  └────────────┘  └────────────┘                             │
└─────────────────────────────────────────────────────────────┘
```

**Data flow:**  
`Polygon RPC → indexer → PostgreSQL → detector → Redis signals → risk check → executor → copy_trades table`

---

## Prerequisites

- Python 3.11+
- Docker & Docker Compose (for PostgreSQL + Redis)
- An Alchemy or QuickNode API key with Polygon Mainnet access

---

## Setup

### 1. Clone and install

```bash
cd polymarket-copytrade-mvp
python -m venv .venv
source .venv/bin/activate      # Linux/Mac
# .venv\Scripts\activate       # Windows

pip install -r requirements.txt
```

### 2. Start dependencies

```bash
docker compose up -d
```

This starts PostgreSQL (port 5432) and Redis (port 6379).

### 3. Configure environment

```bash
cp .env.example .env
```

Edit `.env` and set:
- `POLYGON_RPC_HTTP` — your Alchemy/QuickNode HTTP URL
- `POLYGON_RPC_WSS` — your Alchemy/QuickNode WSS URL (reserved for future use)

All other defaults are sane for paper trading.

### 4. Initialise database

```bash
python main.py init
```

Creates all tables and seeds the portfolio with `$1000` starting balance.

---

## Usage

### Step-by-step (recommended for first run)

```bash
# 1. Backfill historical trades (default: 90 days)
#    WARNING: This makes many RPC calls. Start small for testing:
python main.py backfill --days 7

# 2. Run the ranking algorithm (scores wallets, picks top 5)
python main.py rank

# 3. Check status
python main.py status

# 4. Start the full system (indexer + detector + executor + scheduler)
python main.py run
```

### One-command launch (after initial backfill)

```bash
python main.py run
```

This starts four concurrent tasks:
1. **Indexer** — polls Polygon RPC every 4s for new `OrderFilled` events
2. **Detector** — scans new trades from watched wallets, emits signals to Redis
3. **Executor** — consumes signals, runs risk checks, records paper trades
4. **Scheduler** — re-ranks wallets every 6 hours

### Monitoring

```bash
# Portfolio state + watchlist
python main.py status

# Watch logs in real time (structured JSON via structlog)
python main.py run 2>&1 | tee logs/run.log

# Query paper trades directly
docker exec -it polymarket-copytrade-mvp-postgres-1 \
  psql -U copytrade -c "SELECT * FROM copy_trades ORDER BY created_at DESC LIMIT 20;"
```

---

## Risk Parameters (MVP defaults)

| Parameter | Default | Env var |
|-----------|---------|---------|
| Max risk per trade | 1% of NAV | `MAX_RISK_PER_TRADE=0.01` |
| Daily loss limit | 3% of NAV | `DAILY_LOSS_LIMIT=0.03` |
| Max slippage | 4% | `MAX_SLIPPAGE=0.04` |
| Max concurrent bets | 10 | `MAX_CONCURRENT_BETS=10` |
| Top wallets tracked | 5 | `TOP_N_WALLETS=5` |
| Ranking refresh | every 6h | `RANKING_REFRESH_HOURS=6` |
| Event poll interval | 4s | `EVENT_POLL_SECONDS=4` |

---

## MVP Constraints (by design)

- ✅ Confirmed on-chain events only (no mempool monitoring)
- ✅ No ML / no sentiment analysis
- ✅ Only top 5 wallets tracked
- ✅ Single account execution
- ✅ Paper trading mode first
- ✅ 1% max risk per trade
- ✅ 3% hard daily loss limit
- ✅ Slippage gate on every signal

---

## File Map

```
.env.example          Config template
config.py             Pydantic settings from env
db.py                 SQLAlchemy async models (simplified schema)
abi.py                CTF Exchange ABI fragments
indexer.py            Blockchain event indexer (backfill + poll)
analyzer.py           Wallet performance metric computation
ranker.py             Composite scoring + watchlist selection
detector.py           Trade signal detection from watched wallets
risk.py               Risk management engine (all gates)
executor.py           Paper trade executor (Redis consumer)
main.py               CLI orchestrator
log.py                Structured logging setup
docker-compose.yml    PostgreSQL + Redis
requirements.txt      Python dependencies
```

---

## Going Live

When ready to move from paper to live trading:

1. Set `PAPER_TRADE=false` in `.env`
2. Set `WALLET_PRIVATE_KEY` and `WALLET_ADDRESS`
3. Fund the wallet with USDC on Polygon
4. Install `pip install py-clob-client`
5. Modify `executor.py` to use `ClobClient` for real order submission
6. Start with `MAX_RISK_PER_TRADE=0.005` (0.5%) for the first week

---

## Troubleshooting

**"No wallets qualified for ranking"**  
→ Backfill more data: `python main.py backfill --days 30`  
→ Lower thresholds in `.env`: `MIN_TRADES_FOR_RANKING=10`

**RPC rate limiting during backfill**  
→ The indexer auto-shrinks chunk size on error. Add a paid Alchemy/QuickNode plan for higher limits.

**Redis connection refused**  
→ Ensure Docker containers are running: `docker compose ps`

**Slippage rejecting all signals**  
→ Increase `MAX_SLIPPAGE` to `0.08` for testing, then tighten in production.
