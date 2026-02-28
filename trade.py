"""
Polymarket proxy wallet trading demo.

The hot signing key signs all orders locally (<1ms).
The derived Gnosis Safe is the maker/funder — USDC is drawn from there on settlement.
No Fordefi API calls happen during trading.

Architecture:
  - signature_type=2 (POLY_GNOSIS_SAFE)
  - maker  = getSafeAddress(hot_key)  — the derived Safe that holds USDC
  - signer = hot_key                  — signs EIP-712 orders locally

Prerequisites:
    - Run setup.py first to deploy the Safe, fund it, set approvals, and get CLOB creds
    - Set CLOB_API_KEY, CLOB_SECRET, CLOB_PASS_PHRASE in .env from setup.py output

Usage:
    python3 trade.py
"""

import time
from eth_account import Account
from web3 import Web3
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds, OrderArgs
from py_clob_client.order_builder.constants import BUY, SELL

import config

# signature_type=2: POLY_GNOSIS_SAFE — exchange verifies getSafeAddress(signer)==maker
PROXY_SIG_TYPE = 2

# Minimal ABI to call getSafeAddress on the CTF exchange
_GET_SAFE_ABI = [
    {
        "inputs": [{"name": "_addr", "type": "address"}],
        "name": "getSafeAddress",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    }
]


def get_derived_safe_address() -> str:
    """Compute the deterministic Gnosis Safe address for the hot key."""
    for url in config.POLYGON_RPC_URLS:
        w3 = Web3(Web3.HTTPProvider(url))
        if w3.is_connected():
            hot_key_address = Account.from_key(config.HOT_KEY_PRIVATE_KEY).address
            exchange = w3.eth.contract(
                address=Web3.to_checksum_address(config.CTF_EXCHANGE),
                abi=_GET_SAFE_ABI,
            )
            return exchange.functions.getSafeAddress(
                Web3.to_checksum_address(hot_key_address)
            ).call()
    raise RuntimeError("Could not connect to any Polygon RPC.")


def get_client() -> ClobClient:
    if not all([config.CLOB_API_KEY, config.CLOB_SECRET, config.CLOB_PASS_PHRASE]):
        raise EnvironmentError(
            "CLOB API credentials not set. Run setup.py first and paste the "
            "output into your .env file."
        )

    safe_address = get_derived_safe_address()

    creds = ApiCreds(
        api_key=config.CLOB_API_KEY,
        api_secret=config.CLOB_SECRET,
        api_passphrase=config.CLOB_PASS_PHRASE,
    )

    return ClobClient(
        host=config.CLOB_HOST,
        chain_id=config.CHAIN_ID,
        key=config.HOT_KEY_PRIVATE_KEY,  # local hot key — all signing is local
        creds=creds,
        signature_type=PROXY_SIG_TYPE,  # POLY_GNOSIS_SAFE
        funder=safe_address,            # derived Safe holds the USDC
    ), safe_address


def demo_market_info(client: ClobClient, token_id: str):
    """Fetch and print basic market data for a token."""
    mid = client.get_midpoint(token_id)
    spread = client.get_spread(token_id)
    print(f"  Token:  {token_id}")
    print(f"  Mid:    {mid}")
    print(f"  Spread: {spread}")


def demo_place_limit_order(client: ClobClient, token_id: str, price: float, size: float):
    """
    Place a limit buy order and print the result.

    Order flow (POLY_GNOSIS_SAFE):
      1. OrderBuilder.create_order() builds OrderData:
           maker  = derived_safe_address  (funder — holds USDC, is maker on exchange)
           signer = hot_key_address       (who signs)
           signatureType = 2
      2. UtilsSigner(key=hot_key_private_key).sign() — local EIP-712, <1ms
      3. Exchange verifies: getSafeAddress(signer) == maker
      4. POST signed order to CLOB API
    """
    print(f"\nPlacing limit BUY order: {size} shares @ {price}...")

    t0 = time.perf_counter()
    order_args = OrderArgs(
        token_id=token_id,
        price=price,
        size=size,
        side=BUY,
    )
    signed_order = client.create_order(order_args)
    sign_ms = (time.perf_counter() - t0) * 1000

    print(f"  Order signed in {sign_ms:.2f} ms (local, no MPC round-trip)")
    print(f"  maker  = {signed_order.maker}  (derived Safe)")
    print(f"  signer = {signed_order.signer}  (hot key)")

    t1 = time.perf_counter()
    resp = client.post_order(signed_order)
    post_ms = (time.perf_counter() - t1) * 1000

    print(f"  CLOB POST completed in {post_ms:.2f} ms")
    print(f"  Response: {resp}")
    return resp


def main():
    print("Initializing Polymarket POLY_GNOSIS_SAFE client...")
    client, safe_address = get_client()

    hot_key_address = Account.from_key(config.HOT_KEY_PRIVATE_KEY).address
    print(f"  Signer (hot key):    {hot_key_address}")
    print(f"  Maker (derived Safe): {safe_address}")
    print(f"  Chain:               Polygon mainnet ({config.CHAIN_ID})")

    # -----------------------------------------------------------------
    # Replace TOKEN_ID with a real Polymarket token ID from the markets API.
    # Example: use client.get_markets() to browse available markets.
    # -----------------------------------------------------------------
    TOKEN_ID = "YOUR_TOKEN_ID_HERE"

    if TOKEN_ID == "YOUR_TOKEN_ID_HERE":
        print("\nNo token ID set. Demonstrating market data fetch only.")
        print("To place an order, set TOKEN_ID in trade.py.")

        # Show how to browse markets
        print("\nFetching sampling markets as an example...")
        markets = client.get_sampling_simplified_markets()
        if markets and hasattr(markets, "data") and markets.data:
            first = markets.data[0]
            print(f"\nExample market: {first.get('question', 'N/A')}")
            tokens = first.get("tokens", [])
            if tokens:
                print(f"  YES token_id: {tokens[0].get('token_id', 'N/A')}")
                print(f"  NO  token_id: {tokens[1].get('token_id', 'N/A') if len(tokens) > 1 else 'N/A'}")
        return

    # Fetch market info
    print(f"\nMarket info for token {TOKEN_ID}:")
    demo_market_info(client, TOKEN_ID)

    # Place a small limit order (uncomment to execute)
    # demo_place_limit_order(client, TOKEN_ID, price=0.45, size=1.0)


if __name__ == "__main__":
    main()
