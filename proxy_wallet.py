"""
proxy_wallet.py — Programmatic Polymarket proxy wallet creation and funding.

Wraps the setup.py flow into a reusable factory for customers who need to create and
fund one proxy wallet per trade (or pre-create a pool of approved Safes).

Architecture recap:
  - Hot key EOA: generates one per wallet, signs orders locally (<1ms), pays gas
  - Gnosis Safe: deterministically derived from hot key via getSafeAddress(hot_key),
                  holds USDC, is the "maker" address on all exchange orders
  - Fordefi vault: one-time MATIC + USDC funding source (not involved in trading)
  - signature_type=2 (POLY_GNOSIS_SAFE): exchange verifies getSafeAddress(signer)==maker

Usage:
    factory = ProxyWalletFactory(w3, fordefi, builder_config)

    # Pattern A: one wallet per trade
    wallet = factory.create_wallet(usdc_amount=50 * 10**6)
    client = wallet.get_client()
    # client.post_order(...)

    # Pattern B: pre-approve pool, fund per trade (cheaper on relayer quota)
    wallet = factory.create_wallet(fund=False)   # deploy + approve, no USDC yet
    factory.fund_wallet(wallet, usdc_amount=50 * 10**6)  # fund at trade time
    client = wallet.get_client()
    # client.post_order(...)

Rate limits:
    - Polymarket builder relayer: 100 Safe deployments/day (free tier)
    - Each new wallet consumes 1 relayer slot (Safe deployment)
    - Approvals (7 Safe txs per wallet) are one-time and never expire
    - MATIC needed per wallet: ~0.1 MATIC for gas on approval transactions
"""

import time

from eth_account import Account
from py_builder_signing_sdk.config import BuilderConfig
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds
from web3 import Web3

import config
from fordefi_client import FordefiClient
from safe_utils import compute_safe_address, deploy_safe, exec_safe_tx


# --- ABI fragments (copied from setup.py — same ground truth) ---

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

# Re-approve USDC if allowance has dropped below this threshold
APPROVAL_THRESHOLD = 10**12


# ---------------------------------------------------------------------------
# ProxyWallet — a fully provisioned wallet ready to trade
# ---------------------------------------------------------------------------

class ProxyWallet:
    """
    A Polymarket proxy wallet: one hot key EOA paired with its derived Gnosis Safe.

    The hot key signs orders locally. The Safe holds USDC and is the maker address.
    Call get_client() to obtain a ClobClient ready to place orders.

    Attributes:
        hot_key_private_key  Hex private key of the signing EOA. Keep secret.
        hot_key_address      Checksum address of the hot key.
        safe_address         Checksum address of the Gnosis Safe (maker/USDC holder).
        clob_api_key         CLOB API key (derived deterministically from hot key).
        clob_secret          CLOB API secret.
        clob_passphrase      CLOB API passphrase.
    """

    def __init__(
        self,
        hot_key_private_key: str,
        hot_key_address: str,
        safe_address: str,
        clob_api_key: str,
        clob_secret: str,
        clob_passphrase: str,
    ):
        self.hot_key_private_key = hot_key_private_key
        self.hot_key_address = hot_key_address
        self.safe_address = safe_address
        self.clob_api_key = clob_api_key
        self.clob_secret = clob_secret
        self.clob_passphrase = clob_passphrase

    def get_client(self) -> ClobClient:
        """
        Returns a ClobClient configured for POLY_GNOSIS_SAFE (signature_type=2).

        Order flow:
          - maker  = safe_address  (Gnosis Safe, holds USDC, debited on fill)
          - signer = hot_key       (signs EIP-712 orders locally, <1ms)
          - Exchange verifies: getSafeAddress(signer) == maker

        Stateless — calling get_client() multiple times is safe and cheap.
        """
        return ClobClient(
            host=config.CLOB_HOST,
            chain_id=config.CHAIN_ID,
            key=self.hot_key_private_key,
            creds=ApiCreds(
                api_key=self.clob_api_key,
                api_secret=self.clob_secret,
                api_passphrase=self.clob_passphrase,
            ),
            signature_type=2,           # POLY_GNOSIS_SAFE
            funder=self.safe_address,   # Safe is the maker
        )

    def __repr__(self) -> str:
        return f"ProxyWallet(hot_key={self.hot_key_address}, safe={self.safe_address})"


# ---------------------------------------------------------------------------
# ProxyWalletFactory — creates and funds proxy wallets programmatically
# ---------------------------------------------------------------------------

class ProxyWalletFactory:
    """
    Creates and funds Polymarket proxy wallets programmatically.

    Each wallet gets a unique hot key EOA and its deterministic Gnosis Safe.
    All setup steps are idempotent: passing the same hot_key_private_key to
    create_wallet() a second time skips every already-completed step.

    Args:
        w3              Connected Web3 instance (Polygon mainnet).
        fordefi         FordefiClient for MATIC + USDC funding from the vault.
        builder_config  BuilderConfig with Polymarket relayer-v2 credentials.
                        Generate credentials at polymarket.com/settings?tab=builder.
    """

    def __init__(
        self,
        w3: Web3,
        fordefi: FordefiClient,
        builder_config: BuilderConfig,
    ):
        self.w3 = w3
        self.fordefi = fordefi
        self.builder_config = builder_config

        # Shared contract instances (read-only; constructed once)
        self._exchange = w3.eth.contract(
            address=Web3.to_checksum_address(config.CTF_EXCHANGE),
            abi=CTF_EXCHANGE_GET_SAFE_ABI,
        )
        self._usdc = w3.eth.contract(
            address=Web3.to_checksum_address(config.USDC_ADDRESS),
            abi=ERC20_ABI,
        )
        self._ctf = w3.eth.contract(
            address=Web3.to_checksum_address(config.CTF_CONTRACT),
            abi=ERC1155_ABI,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_wallet(
        self,
        hot_key_private_key: str = None,
        usdc_amount: int = config.USDC_TRANSFER_AMOUNT,
        fund: bool = True,
    ) -> ProxyWallet:
        """
        Create a fully provisioned proxy wallet in a single call.

        Steps (each is idempotent — skipped if already complete):
          1. Resolve/generate hot key
          2. Compute deterministic Safe address (read-only)
          3. Fund hot key with MATIC                  [Fordefi tx, skip if balance ok]
          4. Deploy Safe via Polymarket relayer-v2    [1 relayer quota slot, skip if deployed]
          5. Fund Safe with USDC  (if fund=True)      [Fordefi tx, skip if balance ok]
          6. Set 4 USDC approvals from Safe           [≤4 Safe txs, per-approval skip]
          7. Set 3 CTF setApprovalForAll from Safe    [≤3 Safe txs, per-approval skip]
          8. Derive CLOB API credentials              [deterministic, no quota cost]

        Args:
            hot_key_private_key  Provide an existing key to resume/verify a wallet, or
                                 leave None to generate a fresh one.
            usdc_amount          USDC to send to the Safe (raw units; default 50 USDC).
                                 Ignored when fund=False.
            fund                 If False, skip USDC funding. The Safe will be deployed
                                 and approved but hold 0 USDC. Call fund_wallet() later.
                                 Useful for pre-creating an approved pool cheaply.

        Returns:
            ProxyWallet ready to call get_client() and place orders.
        """
        # Step 1: resolve hot key
        if hot_key_private_key is None:
            hot_key_private_key, hot_key_address = self._generate_hot_key()
            print(f"  Generated hot key: {hot_key_address}")
        else:
            account = Account.from_key(hot_key_private_key)
            hot_key_address = account.address

        account = Account.from_key(hot_key_private_key)

        # Step 2: compute deterministic Safe address
        safe_address = compute_safe_address(self._exchange, hot_key_address)
        print(f"  Safe address: {safe_address}")

        # Step 3: fund hot key with MATIC (for gas on approval txs)
        self._fund_matic(hot_key_address)

        # Step 4: deploy Safe via relayer-v2
        self._deploy_safe(account)

        # Step 5: fund Safe with USDC (optional, can be done later)
        if fund:
            self._fund_usdc(safe_address, usdc_amount)

        # Steps 6–7: set all approvals from the Safe
        self._set_usdc_approvals(account, safe_address)
        self._set_ctf_approvals(account, safe_address)

        # Step 8: derive CLOB API credentials (deterministic from hot key)
        api_key, api_secret, api_passphrase = self._derive_clob_creds(
            hot_key_private_key, safe_address
        )

        return ProxyWallet(
            hot_key_private_key=hot_key_private_key,
            hot_key_address=hot_key_address,
            safe_address=safe_address,
            clob_api_key=api_key,
            clob_secret=api_secret,
            clob_passphrase=api_passphrase,
        )

    def fund_wallet(
        self,
        wallet: ProxyWallet,
        usdc_amount: int = config.USDC_TRANSFER_AMOUNT,
    ) -> None:
        """
        Transfer USDC from the Fordefi vault to the Safe.

        Idempotent: skips if the Safe already holds >= usdc_amount.

        Use this to re-fund a previously created (and approved) wallet before
        a new trade without going through the full create_wallet() flow.

        Args:
            wallet      A ProxyWallet returned by create_wallet().
            usdc_amount Raw USDC units to transfer (default 50 USDC = 50_000_000).
        """
        self._fund_usdc(wallet.safe_address, usdc_amount)

    # ------------------------------------------------------------------
    # Private helpers (mirror setup.py step functions, parametrized)
    # ------------------------------------------------------------------

    def _generate_hot_key(self) -> tuple:
        """Generate a fresh random EOA. Returns (private_key_hex, checksum_address)."""
        account = Account.create()
        return account.key.hex(), account.address

    def _fund_matic(self, hot_key_address: str) -> None:
        """Fund the hot key with MATIC if below threshold. Mirrors step3a_fund_hot_key_matic.

        Amount is calculated dynamically from the current gas price so we send exactly
        enough for 7 approval txs (4 USDC + 3 CTF) with a 25% safety buffer, rather
        than a hard-coded constant that may be too high or too low.
        """
        hot_cs = Web3.to_checksum_address(hot_key_address)
        hot_matic = self.w3.eth.get_balance(hot_cs)

        # Calculate the minimum POL needed: gas_limit × buffered_gas_price × n_txns × 1.25
        GAS_LIMIT = 200_000  # matches send_hot_key_tx
        gas_price_buffered = int(self.w3.eth.gas_price * 1.5)
        n_txns = len(config.USDC_SPENDERS) + len(config.CTF_SPENDERS)  # 7
        target = int(GAS_LIMIT * gas_price_buffered * n_txns * 1.25)

        if hot_matic >= target:
            print(
                f"  [SKIP] MATIC: hot key balance "
                f"{self.w3.from_wei(hot_matic, 'ether'):.6f} >= "
                f"{self.w3.from_wei(target, 'ether'):.6f} needed"
            )
            return

        needed = target - hot_matic
        print(
            f"  [SEND] MATIC: transferring "
            f"{self.w3.from_wei(needed, 'ether'):.6f} from vault → {hot_key_address} "
            f"({n_txns} txns × {gas_price_buffered/1e9:.0f} gwei buffered gas)"
        )
        self.fordefi.send_evm_transaction(
            to=hot_key_address,
            data="0x00",
            value=needed,
            note="MATIC gas funding to hot key",
        )

        # Wait for balance to appear on-chain before submitting Safe deployment
        print("  Waiting for MATIC on-chain...", end="", flush=True)
        for _ in range(30):
            time.sleep(5)
            if self.w3.eth.get_balance(hot_cs) >= self.w3.to_wei(0.005, "ether"):
                print(" confirmed")
                return
            print(".", end="", flush=True)
        print()
        print("  WARNING: MATIC not yet visible on-chain — continuing anyway.")

    def _deploy_safe(self, account: Account) -> str:
        """Deploy the Safe via relayer-v2 if not already deployed. Returns safe_address."""
        safe_address = compute_safe_address(self._exchange, account.address)
        safe_cs = Web3.to_checksum_address(safe_address)

        if len(self.w3.eth.get_code(safe_cs)) > 2:
            print(f"  [SKIP] Safe already deployed at {safe_address}")
            return safe_address

        print(f"  [SEND] Deploying Safe for {account.address} via Polymarket relayer...")
        deployed = deploy_safe(self.w3, account, self.builder_config)
        print(f"  [OK]   Safe deployed: {deployed}")
        return deployed

    def _fund_usdc(self, safe_address: str, usdc_amount: int) -> None:
        """Transfer USDC from vault to Safe if below threshold. Mirrors step3b_fund_safe_usdc."""
        safe_cs = Web3.to_checksum_address(safe_address)
        safe_usdc = self._usdc.functions.balanceOf(safe_cs).call()

        if safe_usdc >= usdc_amount:
            print(
                f"  [SKIP] USDC: Safe balance {safe_usdc / 1e6:.2f} >= "
                f"{usdc_amount / 1e6:.2f} USDC"
            )
            return

        needed = usdc_amount - safe_usdc
        print(f"  [SEND] USDC: transferring {needed / 1e6:.2f} from vault → Safe")
        calldata = self._usdc.encode_abi("transfer", args=[safe_cs, needed])
        self.fordefi.send_evm_transaction(
            to=config.USDC_ADDRESS,
            data=calldata,
            note="USDC funding to Safe",
        )
        print(f"  [OK]   USDC funded")

    def _set_usdc_approvals(self, account: Account, safe_address: str) -> None:
        """
        Approve MAX_UINT256 USDC from the Safe to each Polymarket spender.
        Mirrors step4_usdc_approvals. Skips spenders already at MAX allowance.
        """
        safe_cs = Web3.to_checksum_address(safe_address)
        for spender_addr, spender_name in config.USDC_SPENDERS:
            spender_cs = Web3.to_checksum_address(spender_addr)
            allowance = self._usdc.functions.allowance(safe_cs, spender_cs).call()
            if allowance >= APPROVAL_THRESHOLD:
                print(f"  [SKIP] USDC → {spender_name}: already approved")
                continue
            print(f"  [SEND] USDC → {spender_name}: approve MAX_UINT256 ...")
            calldata = self._usdc.encode_abi("approve", args=[spender_cs, config.MAX_UINT256])
            exec_safe_tx(self.w3, account, safe_address, config.USDC_ADDRESS, calldata)
            print(f"  [OK]   USDC → {spender_name}")

    def _set_ctf_approvals(self, account: Account, safe_address: str) -> None:
        """
        Call setApprovalForAll(true) from the Safe to each Polymarket CTF spender.
        Mirrors step5_ctf_approvals. Skips spenders already approved.
        """
        safe_cs = Web3.to_checksum_address(safe_address)
        for spender_addr, spender_name in config.CTF_SPENDERS:
            spender_cs = Web3.to_checksum_address(spender_addr)
            if self._ctf.functions.isApprovedForAll(safe_cs, spender_cs).call():
                print(f"  [SKIP] CTF  → {spender_name}: already approved")
                continue
            print(f"  [SEND] CTF  → {spender_name}: setApprovalForAll(true) ...")
            calldata = self._ctf.encode_abi("setApprovalForAll", args=[spender_cs, True])
            exec_safe_tx(self.w3, account, safe_address, config.CTF_CONTRACT, calldata)
            print(f"  [OK]   CTF  → {spender_name}")

    def _derive_clob_creds(
        self, hot_key_private_key: str, safe_address: str
    ) -> tuple:
        """
        Derive CLOB API credentials from the hot key.
        Deterministic — same key always produces same credentials.
        Returns (api_key, api_secret, api_passphrase).
        """
        temp_client = ClobClient(
            host=config.CLOB_HOST,
            chain_id=config.CHAIN_ID,
            key=hot_key_private_key,
            signature_type=2,
            funder=safe_address,
        )
        creds = temp_client.create_or_derive_api_creds()
        return creds.api_key, creds.api_secret, creds.api_passphrase
