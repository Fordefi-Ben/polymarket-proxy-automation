"""
retry_wallets.py — Complete any incomplete wallets in wallets_test.json.

Reads wallets_test.json, skips entries that already have clob_api_key, and calls
create_wallet(hot_key_private_key=..., fund=False) for each incomplete wallet.

All steps are idempotent: if a Safe was already deployed or approvals were partially
done, those steps will be skipped.

After each successful wallet, the JSON is updated immediately so progress is preserved
across any future crashes.
"""

import json
import time

from eth_account import Account
from py_builder_signing_sdk.config import BuilderConfig
from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
from web3 import Web3

import config
from fordefi_client import FordefiClient
from proxy_wallet import ProxyWalletFactory

WALLETS_FILE = "wallets_test.json"
VAULT_ADDRESS = "0xcD82C2787786bf4673a4d7C4cD97C43ac5207851"


def build_w3() -> Web3:
    for url in config.POLYGON_RPC_URLS:
        w3 = Web3(Web3.HTTPProvider(url))
        if w3.is_connected():
            print(f"Connected to Polygon via {url}")
            return w3
    raise RuntimeError("Could not connect to any Polygon RPC")


def build_factory(w3: Web3) -> ProxyWalletFactory:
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


def drain_hot_key(w3: Web3, account: Account, vault: str) -> None:
    """Send all remaining POL from a hot key back to the vault."""
    balance = w3.eth.get_balance(account.address)
    gas_price = w3.eth.gas_price
    gas_cost = 21_000 * gas_price
    if balance <= gas_cost:
        print(f"  [SKIP] drain {account.address}: balance {w3.from_wei(balance, 'ether'):.6f} <= gas cost")
        return
    send_amount = balance - gas_cost
    print(f"  Draining {w3.from_wei(send_amount, 'ether'):.6f} POL from {account.address} → vault")
    nonce = w3.eth.get_transaction_count(account.address, "pending")
    tx = {
        "nonce": nonce,
        "to": Web3.to_checksum_address(vault),
        "value": send_amount,
        "gas": 21_000,
        "gasPrice": gas_price,
        "chainId": config.CHAIN_ID,
    }
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    print(f"  Drained. tx: {tx_hash.hex()}")


def main():
    with open(WALLETS_FILE) as f:
        wallets = json.load(f)

    incomplete = [w for w in wallets if w.get("clob_api_key") is None]
    complete = [w for w in wallets if w.get("clob_api_key") is not None]
    print(f"Wallets: {len(complete)} complete, {len(incomplete)} incomplete")

    if not incomplete:
        print("All wallets complete. Nothing to do.")
        return

    w3 = build_w3()
    factory = build_factory(w3)

    failed = []
    for entry in incomplete:
        idx = entry["index"]
        key_hex = entry["hot_key_private_key"]
        print(f"\n{'='*60}")
        print(f"Wallet {idx} — {entry['hot_key_address']}")
        print(f"{'='*60}")

        start = time.time()
        try:
            wallet = factory.create_wallet(
                hot_key_private_key=key_hex,
                fund=False,
            )
            elapsed = time.time() - start

            # Update the entry in the wallets list
            for w in wallets:
                if w["index"] == idx:
                    w["safe_address"] = wallet.safe_address
                    w["clob_api_key"] = wallet.clob_api_key
                    w["clob_secret"] = wallet.clob_secret
                    w["clob_passphrase"] = wallet.clob_passphrase
                    w["elapsed_s"] = round(elapsed, 1)
                    break

            # Persist immediately after each success
            with open(WALLETS_FILE, "w") as f:
                json.dump(wallets, f, indent=2)
            print(f"  [SAVED] wallet {idx} → {WALLETS_FILE}")

        except Exception as e:
            print(f"  [FAIL] wallet {idx}: {e}")
            failed.append(idx)
            continue

    # Drain remaining POL from all completed hot keys back to vault
    print(f"\n{'='*60}")
    print("Draining remaining POL from hot keys → vault")
    print(f"{'='*60}")
    for entry in wallets:
        if entry.get("hot_key_private_key"):
            account = Account.from_key(entry["hot_key_private_key"])
            bal = w3.eth.get_balance(account.address)
            if bal > 0:
                drain_hot_key(w3, account, VAULT_ADDRESS)

    vault_bal = w3.eth.get_balance(Web3.to_checksum_address(VAULT_ADDRESS))
    print(f"\nVault POL after drain: {w3.from_wei(vault_bal, 'ether'):.4f}")

    print(f"\n{'='*60}")
    print("Summary")
    print(f"{'='*60}")
    with open(WALLETS_FILE) as f:
        wallets = json.load(f)
    for w in wallets:
        status = "OK" if w.get("clob_api_key") else "INCOMPLETE"
        print(f"  [{status}] wallet {w['index']}: hot={w['hot_key_address']} safe={w.get('safe_address','?')}")
    if failed:
        print(f"\nFailed wallets: {failed}")
        print("Re-run this script to retry them.")
    else:
        print("\nAll wallets complete.")


if __name__ == "__main__":
    main()
