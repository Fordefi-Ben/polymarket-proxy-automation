"""
Utilities for deploying and interacting with the Polymarket Gnosis Safe.

The Polymarket Safe is a CREATE2-deployed Gnosis Safe where the user's EOA
is the single owner (threshold=1). The derived Safe address is deterministic:
    getSafeAddress(signer_eoa) == safe_address

Architecture:
  - compute_safe_address() — reads on-chain via exchange.getSafeAddress()
  - deploy_safe()          — deploys via Polymarket relayer-v2 using builder credentials
                             (RelayClient from py-builder-relayer-client handles signing + polling)
  - exec_safe_tx()         — signs a Gnosis Safe tx and calls execTransaction locally
  - send_hot_key_tx()      — helper: build, sign, and broadcast a raw tx from an EOA

Safe Factory details (Polygon mainnet):
  address:    0xaacFeEa03eb1561C4e67d661e40682Bd20E3541b

Polymarket Relayer-v2:
  URL:     https://relayer-v2.polymarket.com
  Auth:    HMAC builder headers (POLY_BUILDER_API_KEY, POLY_BUILDER_PASSPHRASE,
           POLY_BUILDER_TIMESTAMP, POLY_BUILDER_SIGNATURE)
  Deploy:  RelayClient(url, chain_id, private_key, builder_config).deploy()
"""

import time

from eth_account import Account
from py_builder_relayer_client.client import RelayClient
from py_builder_signing_sdk.config import BuilderConfig
from web3 import Web3

import config

# --- Polymarket Relayer ---
RELAYER_URL = "https://relayer-v2.polymarket.com"

# --- ABIs (minimal fragments) ---

GNOSIS_SAFE_ABI = [
    {
        "inputs": [],
        "name": "nonce",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "data", "type": "bytes"},
            {"name": "operation", "type": "uint8"},
            {"name": "safeTxGas", "type": "uint256"},
            {"name": "baseGas", "type": "uint256"},
            {"name": "gasPrice", "type": "uint256"},
            {"name": "gasToken", "type": "address"},
            {"name": "refundReceiver", "type": "address"},
            {"name": "_nonce", "type": "uint256"},
        ],
        "name": "getTransactionHash",
        "outputs": [{"name": "", "type": "bytes32"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "data", "type": "bytes"},
            {"name": "operation", "type": "uint8"},
            {"name": "safeTxGas", "type": "uint256"},
            {"name": "baseGas", "type": "uint256"},
            {"name": "gasPrice", "type": "uint256"},
            {"name": "gasToken", "type": "address"},
            {"name": "refundReceiver", "type": "address"},
            {"name": "signatures", "type": "bytes"},
        ],
        "name": "execTransaction",
        "outputs": [{"name": "success", "type": "bool"}],
        "stateMutability": "payable",
        "type": "function",
    },
]

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


# --- Public helpers ---

def compute_safe_address(exchange_contract, hot_key_address: str) -> str:
    """
    Returns the deterministic Polymarket Gnosis Safe address for a given signer EOA.
    Calls exchange.getSafeAddress(hot_key) on-chain — no crypto needed.
    """
    return exchange_contract.functions.getSafeAddress(
        Web3.to_checksum_address(hot_key_address)
    ).call()


def send_hot_key_tx(w3: Web3, account: Account, to: str, data: str, value: int = 0) -> dict:
    """
    Signs and broadcasts a raw transaction from the hot key EOA.
    Returns the transaction receipt.
    Uses a high gas price buffer (50%) and extended timeout (300 s) to handle
    Polygon network congestion and slow RPC propagation.
    """
    nonce = w3.eth.get_transaction_count(account.address, "pending")
    gas_price = w3.eth.gas_price
    tx = {
        "nonce": nonce,
        "to": Web3.to_checksum_address(to),
        "value": value,
        "data": data,
        "gas": 200_000,
        "gasPrice": int(gas_price * 1.5),   # 50% buffer for faster inclusion
        "chainId": config.CHAIN_ID,
    }
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    print(f"    tx: {tx_hash.hex()}")
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=300)
    if receipt["status"] != 1:
        raise RuntimeError(f"Transaction reverted: {tx_hash.hex()}")
    return receipt


def deploy_safe(w3: Web3, account: Account, builder_config: BuilderConfig) -> str:
    """
    Deploys the Polymarket Gnosis Safe for the given EOA via the Polymarket relayer-v2.

    Uses py-builder-relayer-client which handles:
      - EIP-712 CreateProxy signing
      - HMAC builder auth headers (POLY_BUILDER_*)
      - POST /submit + polling until STATE_MINED / STATE_CONFIRMED

    Builder credentials must be obtained at polymarket.com/settings?tab=builder
    and passed in via a BuilderConfig(local_builder_creds=BuilderApiKeyCreds(...)).

    Returns the deployed Safe address.
    """
    relay_client = RelayClient(
        relayer_url=RELAYER_URL,
        chain_id=config.CHAIN_ID,
        private_key=account.key.hex(),
        builder_config=builder_config,
    )

    safe_address = relay_client.get_expected_safe()
    print(f"    Expected Safe: {safe_address}")

    if relay_client.get_deployed(safe_address):
        print(f"    [SKIP] Safe already deployed at {safe_address}")
        return safe_address

    print(f"    Submitting SAFE-CREATE via builder relayer...")
    response = relay_client.deploy()

    print(f"    Waiting for Safe deployment to be mined...")
    response.wait()  # polls until STATE_MINED / STATE_CONFIRMED (max 30 polls)

    # Verify on-chain with retry — RPC propagation can lag a few seconds behind
    # the relayer's STATE_MINED signal.
    safe_cs = Web3.to_checksum_address(safe_address)
    for attempt in range(12):          # up to ~60 s
        safe_code = w3.eth.get_code(safe_cs)
        if len(safe_code) > 2:
            break
        if attempt == 0:
            print(f"    Waiting for code to appear on-chain...", end="", flush=True)
        else:
            print(".", end="", flush=True)
        time.sleep(5)
    else:
        print()
        raise RuntimeError(f"Relayer reported success but no code at Safe {safe_address} after 60 s")
    print()

    print(f"    Safe deployed: {safe_address}")
    return safe_address


def exec_safe_tx(
    w3: Web3,
    account: Account,
    safe_address: str,
    to: str,
    data: str,
    value: int = 0,
) -> dict:
    """
    Executes a transaction FROM the Gnosis Safe.
    The hot key (account) is the single Safe owner (threshold=1).

    Safe tx parameters:
      operation  = 0  (CALL)
      safeTxGas  = 0  (hot key pays gas externally)
      baseGas    = 0
      gasPrice   = 0
      gasToken   = address(0)
      refundReceiver = address(0)

    Gnosis Safe signature encoding (threshold=1, EOA owner, EIP-712 path):
      - Call safe.getTransactionHash() to get the EIP-712 hash the Safe computes
      - Sign that raw hash with unsafe_sign_hash (no eth_sign prefix — Safe already hashed)
      - v stays as 27 or 28 (Safe EIP-712 path: v != 1 and v < 31)
      - Pack signature as r(32) + s(32) + v(1)

    Returns the web3.py transaction receipt.
    """
    safe_cs = Web3.to_checksum_address(safe_address)
    to_cs = Web3.to_checksum_address(to)
    safe = w3.eth.contract(address=safe_cs, abi=GNOSIS_SAFE_ABI)

    nonce = safe.functions.nonce().call()

    # Get the EIP-712 hash the Safe expects
    tx_hash = safe.functions.getTransactionHash(
        to_cs,
        value,
        data,
        0,              # operation: CALL
        0,              # safeTxGas
        0,              # baseGas
        0,              # gasPrice
        ZERO_ADDRESS,   # gasToken
        ZERO_ADDRESS,   # refundReceiver
        nonce,
    ).call()

    # Sign the raw hash (not prefixed — Safe already hashed it via EIP-712)
    sig = account.unsafe_sign_hash(tx_hash)
    # For Gnosis Safe EIP-712 path: v is 27 or 28, no adjustment needed
    v = sig.v
    r = sig.r.to_bytes(32, "big")
    s = sig.s.to_bytes(32, "big")
    signatures = r + s + bytes([v])

    # Encode execTransaction calldata
    exec_calldata = safe.encode_abi(
        "execTransaction",
        args=[
            to_cs,
            value,
            data,
            0,              # operation: CALL
            0,              # safeTxGas
            0,              # baseGas
            0,              # gasPrice
            ZERO_ADDRESS,   # gasToken
            ZERO_ADDRESS,   # refundReceiver
            signatures,
        ],
    )

    return send_hot_key_tx(w3, account, safe_address, exec_calldata)
