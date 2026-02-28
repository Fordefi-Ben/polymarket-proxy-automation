"""
One-time proxy wallet setup script.

Run this once before trading. It:
  1. Validates config, computes the derived Gnosis Safe address
  3a. Funds the hot key with MATIC (for gas) from the Fordefi vault
  2. Deploys the Safe (if not already deployed) — hot key signs EIP-712 + pays gas
  3b. Funds the Safe with USDC from the Fordefi vault
  4. Sends USDC approvals from the Safe to all Polymarket spenders
  5. Sends ERC-1155 setApprovalForAll from the Safe to all Polymarket spenders
  6. Creates CLOB API credentials signed by the hot key

Architecture:
  - Derived Safe (getSafeAddress(hot_key)) = maker / USDC holder
  - Hot key = single Safe owner (threshold=1), signs all Safe txs locally
  - Fordefi vault = one-time funding source (USDC → Safe, MATIC → hot key)
  - signature_type=2 (POLY_GNOSIS_SAFE): exchange verifies getSafeAddress(signer)==maker

After running, paste the printed CLOB credentials into your .env file, then run trade.py.

Usage:
    python3 setup.py
"""

import sys
from eth_account import Account
from py_builder_signing_sdk.config import BuilderConfig
from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
from web3 import Web3

import config
from fordefi_client import FordefiClient
from safe_utils import compute_safe_address, deploy_safe, exec_safe_tx


# --- ABI fragments (only the functions we need) ---

ERC20_ABI = [
    {
        "inputs": [
            {"name": "spender", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "approve",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
        ],
        "name": "allowance",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

ERC1155_ABI = [
    {
        "inputs": [
            {"name": "operator", "type": "address"},
            {"name": "approved", "type": "bool"},
        ],
        "name": "setApprovalForAll",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "account", "type": "address"},
            {"name": "operator", "type": "address"},
        ],
        "name": "isApprovedForAll",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
]

CTF_EXCHANGE_GET_SAFE_ABI = [
    {
        "inputs": [{"name": "_addr", "type": "address"}],
        "name": "getSafeAddress",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
]

# Threshold: if allowance is below this, we (re)approve
APPROVAL_THRESHOLD = 10**12


def setup_web3() -> Web3:
    for url in config.POLYGON_RPC_URLS:
        w3 = Web3(Web3.HTTPProvider(url))
        if w3.is_connected():
            print(f"  Connected to Polygon via {url}")
            return w3
        print(f"  RPC unavailable, trying next: {url}")
    raise RuntimeError("Could not connect to any Polygon RPC. Check your network.")


def step1_validate(w3: Web3) -> tuple[str, str]:
    """
    Validate config, compute the derived Safe address, and return
    (hot_key_address, safe_address).
    """
    hot_key_address = Account.from_key(config.HOT_KEY_PRIVATE_KEY).address

    exchange = w3.eth.contract(
        address=Web3.to_checksum_address(config.CTF_EXCHANGE),
        abi=CTF_EXCHANGE_GET_SAFE_ABI,
    )
    safe_address = compute_safe_address(exchange, hot_key_address)

    print("=" * 60)
    print("PROXY WALLET SETUP")
    print("=" * 60)
    print(f"  Fordefi vault (funder):     {config.FORDEFI_VAULT_ADDRESS}")
    print(f"  Hot signing key (signer):   {hot_key_address}")
    print(f"  Derived Safe (maker/USDC):  {safe_address}")
    print(f"  Chain: Polygon mainnet (chainId={config.CHAIN_ID})")
    print()

    # Show current balances
    vault_cs  = Web3.to_checksum_address(config.FORDEFI_VAULT_ADDRESS)
    hot_cs    = Web3.to_checksum_address(hot_key_address)
    safe_cs   = Web3.to_checksum_address(safe_address)

    vault_matic = w3.eth.get_balance(vault_cs)
    hot_matic   = w3.eth.get_balance(hot_cs)
    safe_code   = w3.eth.get_code(safe_cs)

    usdc = w3.eth.contract(address=Web3.to_checksum_address(config.USDC_ADDRESS), abi=ERC20_ABI)
    vault_usdc = usdc.functions.balanceOf(vault_cs).call()
    safe_usdc  = usdc.functions.balanceOf(safe_cs).call()

    print(f"  Vault MATIC:  {w3.from_wei(vault_matic, 'ether'):.4f}")
    print(f"  Hot key MATIC: {w3.from_wei(hot_matic, 'ether'):.4f}")
    print(f"  Vault USDC:   {vault_usdc / 1e6:.2f}")
    print(f"  Safe USDC:    {safe_usdc / 1e6:.2f}")
    print(f"  Safe deployed: {'YES' if len(safe_code) > 2 else 'NO (will deploy in Step 2)'}")
    print()

    if vault_matic < w3.to_wei(0.05, "ether"):
        print("  WARNING: Vault has < 0.05 MATIC — may not have enough to fund hot key.")

    confirm = input("Proceed with setup? [y/N] ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)

    return hot_key_address, safe_address


def step2_deploy_safe(
    w3: Web3,
    account: Account,
    safe_address: str,
    builder_config: BuilderConfig,
) -> str:
    """
    Deploy the derived Gnosis Safe if not yet deployed.
    Uses the Polymarket relayer-v2 with HMAC builder auth headers.
    Builder credentials are passed via builder_config; generate them at
    polymarket.com/settings?tab=builder.
    Returns the safe address.
    """
    print("\n--- Step 2: Deploy Derived Safe ---")

    safe_cs = Web3.to_checksum_address(safe_address)
    safe_code = w3.eth.get_code(safe_cs)
    if len(safe_code) > 2:
        print(f"  [SKIP] Safe already deployed at {safe_address}")
        return safe_address

    print(f"  Deploying Safe for hot key {account.address} via Polymarket relayer...")
    deployed = deploy_safe(w3, account, builder_config)
    print(f"  Safe deployed at: {deployed}")
    return deployed


def step3a_fund_hot_key_matic(w3: Web3, fordefi: FordefiClient, hot_key_address: str):
    """
    Send MATIC from the Fordefi vault to the hot key so it can pay gas.
    Must happen before step 3b (Safe deployment) since the hot key pays for that tx.
    """
    print("\n--- Step 3a: Fund Hot Key with MATIC (for gas) ---")

    hot_cs = Web3.to_checksum_address(hot_key_address)
    hot_matic = w3.eth.get_balance(hot_cs)
    if hot_matic >= config.MATIC_TRANSFER_AMOUNT:
        print(f"  [SKIP] Hot key MATIC balance {w3.from_wei(hot_matic,'ether'):.4f} >= "
              f"{w3.from_wei(config.MATIC_TRANSFER_AMOUNT,'ether'):.4f} MATIC")
        return

    needed_matic = config.MATIC_TRANSFER_AMOUNT - hot_matic
    print(f"  [SEND] Transferring {w3.from_wei(needed_matic,'ether'):.4f} MATIC "
          f"from vault → hot key ({hot_key_address})...")
    fordefi.send_evm_transaction(
        to=hot_key_address,
        data="0x00",   # Fordefi requires at least one hex byte; empty calldata for MATIC transfer
        value=needed_matic,
        note="MATIC gas funding to hot key",
    )
    # Wait for balance to appear on-chain before continuing
    print("  Waiting for MATIC to arrive on-chain...", end="", flush=True)
    import time
    for _ in range(30):
        time.sleep(5)
        bal = w3.eth.get_balance(hot_cs)
        if bal >= w3.to_wei(0.005, "ether"):
            print(f" confirmed ({w3.from_wei(bal,'ether'):.4f} MATIC)")
            return
        print(".", end="", flush=True)
    print()
    print("  WARNING: MATIC not yet visible on-chain — continuing anyway.")


def step3b_fund_safe_usdc(w3: Web3, fordefi: FordefiClient, safe_address: str):
    """
    Transfer USDC from the Fordefi vault to the derived Safe.
    The Safe must be deployed before this step is useful, but the transfer itself
    works regardless (funds will sit at the address once it's deployed).
    """
    print("\n--- Step 3b: Fund Safe with USDC ---")

    usdc = w3.eth.contract(
        address=Web3.to_checksum_address(config.USDC_ADDRESS),
        abi=ERC20_ABI,
    )
    safe_cs = Web3.to_checksum_address(safe_address)

    safe_usdc = usdc.functions.balanceOf(safe_cs).call()
    if safe_usdc >= config.USDC_TRANSFER_AMOUNT:
        print(f"  [SKIP] Safe USDC balance {safe_usdc/1e6:.2f} >= {config.USDC_TRANSFER_AMOUNT/1e6:.2f} USDC")
        return

    needed = config.USDC_TRANSFER_AMOUNT - safe_usdc
    print(f"  [SEND] Transferring {needed/1e6:.2f} USDC from vault → Safe ({safe_address})...")
    calldata = usdc.encode_abi("transfer", args=[safe_cs, needed])
    fordefi.send_evm_transaction(
        to=config.USDC_ADDRESS,
        data=calldata,
        note="USDC funding to Safe",
    )


def step4_usdc_approvals(w3: Web3, account: Account, safe_address: str):
    """
    Send USDC approve(MAX_UINT256) from the Safe to each Polymarket USDC spender.
    Uses exec_safe_tx — hot key signs the Gnosis Safe transaction locally.
    """
    print("\n--- Step 4: USDC Approvals (from Safe) ---")

    usdc = w3.eth.contract(
        address=Web3.to_checksum_address(config.USDC_ADDRESS),
        abi=ERC20_ABI,
    )
    safe_cs = Web3.to_checksum_address(safe_address)

    for spender_addr, spender_name in config.USDC_SPENDERS:
        spender_cs = Web3.to_checksum_address(spender_addr)

        allowance = usdc.functions.allowance(safe_cs, spender_cs).call()
        if allowance >= APPROVAL_THRESHOLD:
            print(f"  [SKIP] {spender_name}: already approved (allowance={allowance})")
            continue

        print(f"  [SEND] {spender_name}: approve MAX_UINT256 ...")
        calldata = usdc.encode_abi("approve", args=[spender_cs, config.MAX_UINT256])
        exec_safe_tx(w3, account, safe_address, config.USDC_ADDRESS, calldata)
        print(f"  [OK]   {spender_name}: USDC approval confirmed")


def step5_ctf_approvals(w3: Web3, account: Account, safe_address: str):
    """
    Send ERC-1155 setApprovalForAll(true) from the Safe to each Polymarket CTF spender.
    Uses exec_safe_tx — hot key signs the Gnosis Safe transaction locally.
    """
    print("\n--- Step 5: CTF Token (ERC-1155) Approvals (from Safe) ---")

    ctf = w3.eth.contract(
        address=Web3.to_checksum_address(config.CTF_CONTRACT),
        abi=ERC1155_ABI,
    )
    safe_cs = Web3.to_checksum_address(safe_address)

    for spender_addr, spender_name in config.CTF_SPENDERS:
        spender_cs = Web3.to_checksum_address(spender_addr)

        is_approved = ctf.functions.isApprovedForAll(safe_cs, spender_cs).call()
        if is_approved:
            print(f"  [SKIP] {spender_name}: already approved for all")
            continue

        print(f"  [SEND] {spender_name}: setApprovalForAll(true) ...")
        calldata = ctf.encode_abi("setApprovalForAll", args=[spender_cs, True])
        exec_safe_tx(w3, account, safe_address, config.CTF_CONTRACT, calldata)
        print(f"  [OK]   {spender_name}: CTF approval confirmed")


def step6_clob_credentials(safe_address: str):
    """
    Create CLOB API credentials using the local hot key (no Fordefi needed).
    Credentials are derived deterministically from the hot key — same key → same creds.
    """
    print("\n--- Step 6: CLOB API Credentials ---")

    from py_clob_client.client import ClobClient

    temp_client = ClobClient(
        host=config.CLOB_HOST,
        chain_id=config.CHAIN_ID,
        key=config.HOT_KEY_PRIVATE_KEY,
        signature_type=2,    # POLY_GNOSIS_SAFE
        funder=safe_address,
    )
    creds = temp_client.create_or_derive_api_creds()

    print()
    print("  CLOB API credentials created. Add these to your .env file:")
    print(f"  CLOB_API_KEY={creds.api_key}")
    print(f"  CLOB_SECRET={creds.api_secret}")
    print(f"  CLOB_PASS_PHRASE={creds.api_passphrase}")
    print()
    print("  NOTE: These credentials can be re-derived any time by re-running setup.py")
    print("        (same hot key → same credentials).")


def main():
    w3 = setup_web3()
    account = Account.from_key(config.HOT_KEY_PRIVATE_KEY)

    hot_key_address, safe_address = step1_validate(w3)

    # Builder credentials are required for relayer-v2 Safe deployment.
    # Generate them at polymarket.com/settings?tab=builder → "+ Create New".
    if not (config.BUILDER_API_KEY and config.BUILDER_SECRET and config.BUILDER_PASS_PHRASE):
        raise EnvironmentError(
            "Builder credentials not set in .env.\n"
            "Generate them at polymarket.com/settings?tab=builder → '+ Create New',\n"
            "then add to .env:\n"
            "  BUILDER_API_KEY=<key>\n"
            "  BUILDER_SECRET=<secret>\n"
            "  BUILDER_PASS_PHRASE=<passphrase>"
        )
    builder_config = BuilderConfig(
        local_builder_creds=BuilderApiKeyCreds(
            key=config.BUILDER_API_KEY,
            secret=config.BUILDER_SECRET,
            passphrase=config.BUILDER_PASS_PHRASE,
        )
    )

    fordefi = FordefiClient(
        api_token=config.FORDEFI_API_TOKEN,
        pem_path=config.FORDEFI_PEM_PATH,
        vault_id=config.FORDEFI_VAULT_ID,
    )

    # Fund hot key with MATIC FIRST — needed to pay gas for approval txs
    step3a_fund_hot_key_matic(w3, fordefi, hot_key_address)

    # Deploy Safe via Polymarket relayer-v2 (gasless — relayer pays factory tx gas)
    safe_address = step2_deploy_safe(w3, account, safe_address, builder_config)

    # Fund Safe with USDC (can happen any time after Safe address is known)
    step3b_fund_safe_usdc(w3, fordefi, safe_address)

    # Approvals from Safe (hot key signs Safe txs, pays gas)
    step4_usdc_approvals(w3, account, safe_address)
    step5_ctf_approvals(w3, account, safe_address)
    step6_clob_credentials(safe_address)

    print("\n✓ Setup complete. Update .env with the credentials above, then run trade.py.")


if __name__ == "__main__":
    main()
