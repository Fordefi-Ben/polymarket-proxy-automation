"""
example_multi_wallet.py — Programmatic proxy wallet creation for multiple trades.

Demonstrates two patterns for automating one-Safe-per-trade:

  Pattern A: create one wallet per trade (simplest — deploy, approve, and fund in one call)
  Pattern B: pre-approve a pool of Safes, then fund each one only when a trade is needed
             (more efficient — conserves builder relayer quota and Fordefi transactions)

Prerequisites:
  - Run setup.py once first to confirm credentials work end-to-end
  - .env must contain all variables from .env.example
  - Fordefi vault must have enough MATIC and USDC for the number of wallets you create
    (each wallet uses ~0.1 MATIC for gas + however much USDC you fund it with)

Builder relayer quota (free tier): 100 Safe deployments per day.
Plan accordingly — each new wallet consumes one slot regardless of pattern used.

Usage:
    python3 example_multi_wallet.py
"""

from eth_account import Account
from py_builder_signing_sdk.config import BuilderConfig
from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
from web3 import Web3

import config
from fordefi_client import FordefiClient
from proxy_wallet import ProxyWallet, ProxyWalletFactory


# How many wallets to demonstrate
N = 2

# USDC per wallet (raw units — 1 USDC = 1_000_000)
USDC_PER_WALLET = 10 * 10**6   # 10 USDC each (small amount for demo)


def build_w3() -> Web3:
    for url in config.POLYGON_RPC_URLS:
        w3 = Web3(Web3.HTTPProvider(url))
        if w3.is_connected():
            print(f"Connected to Polygon via {url}")
            return w3
    raise RuntimeError("Could not connect to any Polygon RPC. Check POLYGON_RPC_URLS.")


def build_factory(w3: Web3) -> ProxyWalletFactory:
    """Construct a ProxyWalletFactory from environment config."""
    fordefi = FordefiClient(
        api_token=config.FORDEFI_API_TOKEN,
        pem_path=config.FORDEFI_PEM_PATH,
        vault_id=config.FORDEFI_VAULT_ID,
    )
    builder_config = BuilderConfig(
        local_builder_creds=BuilderApiKeyCreds(
            key=config.BUILDER_API_KEY,
            secret=config.BUILDER_SECRET,
            passphrase=config.BUILDER_PASS_PHRASE,
        )
    )
    return ProxyWalletFactory(w3, fordefi, builder_config)


def demo_pattern_a(factory: ProxyWalletFactory):
    """
    Pattern A: create one fully funded wallet per trade.

    Each call to create_wallet() deploys a new Safe, funds it, and sets all approvals.
    The returned wallet is immediately ready to trade.

    When to use: simple use cases, low trade frequency, or when you don't know trade
    parameters in advance.
    """
    print("\n" + "=" * 60)
    print("PATTERN A: One fully funded wallet per trade")
    print("=" * 60)

    wallets = []
    for i in range(N):
        print(f"\n--- Creating wallet {i + 1} of {N} ---")
        wallet = factory.create_wallet(usdc_amount=USDC_PER_WALLET)
        wallets.append(wallet)
        print(f"  Ready: {wallet}")

    print(f"\n{len(wallets)} wallets created. Example trading setup:")
    for wallet in wallets:
        client = wallet.get_client()
        # Verify the client works by fetching market data
        markets = client.get_sampling_simplified_markets()
        market_count = markets["count"] if isinstance(markets, dict) else "?"
        print(f"  {wallet.safe_address}: CLOB client OK ({market_count} markets available)")
        # To place an order:
        # order = client.create_order(OrderArgs(token_id=..., price=..., size=..., side=BUY))
        # resp  = client.post_order(order)

    return wallets


def demo_pattern_b(factory: ProxyWalletFactory):
    """
    Pattern B: pre-approve a pool of Safes, then fund each one at trade time.

    create_wallet(fund=False) deploys the Safe and sets all approvals, but sends no USDC.
    fund_wallet() is called separately when a trade is needed.

    When to use: high-frequency or batch trading where you want to pre-provision
    approved accounts ahead of time and fund them only when needed. This minimises
    the latency between "decide to trade" and "wallet ready".

    Note: The 7 on-chain approvals are permanent — they never expire and are set exactly
    once per Safe. Re-funding a Safe (calling fund_wallet again) is cheap: just one
    Fordefi USDC transfer.
    """
    print("\n" + "=" * 60)
    print("PATTERN B: Pre-approve pool, fund per trade")
    print("=" * 60)

    # Phase 1: pre-create approved-but-unfunded Safes
    # Do this during off-peak hours to stay within the 100/day relayer quota.
    print(f"\n-- Phase 1: pre-approving {N} Safes (no USDC yet) --")
    pool = []
    for i in range(N):
        print(f"\n--- Pre-approving wallet {i + 1} of {N} ---")
        wallet = factory.create_wallet(fund=False)
        pool.append(wallet)
        print(f"  Approved (no USDC): {wallet}")

    # Phase 2: at trade time, fund a wallet and get a client
    print(f"\n-- Phase 2: fund and trade with wallet 1 --")
    wallet = pool[0]
    print(f"\n--- Funding {wallet.safe_address} ---")
    factory.fund_wallet(wallet, usdc_amount=USDC_PER_WALLET)

    client = wallet.get_client()
    markets = client.get_sampling_simplified_markets()
    market_count = markets["count"] if isinstance(markets, dict) else "?"
    print(f"  CLOB client OK ({market_count} markets). Wallet ready to trade.")

    # To place an order now:
    # order = client.create_order(OrderArgs(token_id=..., price=..., size=..., side=BUY))
    # resp  = client.post_order(order)

    return pool


def main():
    print("Polymarket Proxy Wallet — Multi-Wallet Demo")
    print(f"  N = {N} wallets, {USDC_PER_WALLET / 1e6:.0f} USDC each\n")

    w3 = build_w3()
    factory = build_factory(w3)

    # --- Pattern A ---
    wallets_a = demo_pattern_a(factory)

    # --- Pattern B ---
    # Uncomment to run Pattern B as well.
    # Note: each run of this script creates NEW Safes (new hot keys are generated).
    # To reuse an existing Safe, pass hot_key_private_key= to create_wallet().
    #
    # wallets_b = demo_pattern_b(factory)

    print("\n" + "=" * 60)
    print("Summary")
    print("=" * 60)
    for w in wallets_a:
        print(f"  hot_key={w.hot_key_address}  safe={w.safe_address}")
    print(f"\nDone. Each wallet's hot key private key is stored in memory only.")
    print("In production, persist hot_key_private_key securely (e.g. KMS, HSM, secrets manager).")


if __name__ == "__main__":
    main()
