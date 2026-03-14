"""ABI fragments for Polymarket CTF Exchange contracts.

We only need the events we index:
- OrderFilled  (CLOB exchange)
- TransferSingle / TransferBatch (ERC-1155 conditional tokens)
"""

# ── Polymarket CLOB Exchange — OrderFilled ───────────────────────────
# Emitted when a limit order is matched.
# Indexed fields: orderHash, maker, taker.
# Data fields: makerAssetId, takerAssetId, makerAmountFilled, takerAmountFilled, fee.

ORDER_FILLED_ABI = {
    "anonymous": False,
    "inputs": [
        {"indexed": True,  "name": "orderHash",          "type": "bytes32"},
        {"indexed": True,  "name": "maker",               "type": "address"},
        {"indexed": True,  "name": "taker",               "type": "address"},
        {"indexed": False, "name": "makerAssetId",        "type": "uint256"},
        {"indexed": False, "name": "takerAssetId",        "type": "uint256"},
        {"indexed": False, "name": "makerAmountFilled",   "type": "uint256"},
        {"indexed": False, "name": "takerAmountFilled",   "type": "uint256"},
        {"indexed": False, "name": "fee",                 "type": "uint256"},
    ],
    "name": "OrderFilled",
    "type": "event",
}

# ── ERC-1155 TransferSingle ──────────────────────────────────────────
TRANSFER_SINGLE_ABI = {
    "anonymous": False,
    "inputs": [
        {"indexed": True,  "name": "operator", "type": "address"},
        {"indexed": True,  "name": "from",     "type": "address"},
        {"indexed": True,  "name": "to",       "type": "address"},
        {"indexed": False, "name": "id",       "type": "uint256"},
        {"indexed": False, "name": "value",    "type": "uint256"},
    ],
    "name": "TransferSingle",
    "type": "event",
}

# Minimal contract ABI list (used by web3.py contract object)
CTF_EXCHANGE_ABI = [ORDER_FILLED_ABI]
ERC1155_ABI = [TRANSFER_SINGLE_ABI]
