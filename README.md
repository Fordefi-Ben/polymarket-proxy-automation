# Polymarket Proxy Wallet Demo

Demo code for trading on Polymarket using a Fordefi-managed vault as the funding source and a
locally held hot key for order signing. Uses Polymarket's `POLY_GNOSIS_SAFE` (signature_type=2)
integration.

---

## Architecture

Three addresses are in play:

| Role | What it is | Holds funds |
|------|-----------|-------------|
| Fordefi vault | MPC vault, source of USDC and POL for setup | Yes |
| Hot key | Local EOA, single Safe owner, signs orders and Safe txs | No |
| Gnosis Safe | Derived from hot key via CREATE2, maker on all orders | Yes (USDC) |

The hot key signs orders locally (sub-millisecond EIP-712, no network call). The Safe is
the `maker` on every order; USDC is drawn from it at settlement. Fordefi is only involved
during setup: funding the hot key with POL for gas and the Safe with USDC.

Safe address derivation is deterministic:

```
safe_address = CTFExchange.getSafeAddress(hot_key_address)
```

One hot key produces exactly one Safe address. Generating a new Safe requires a new hot key.

### Order flow

```
1. ClobClient.create_order()  ->  OrderData { maker=safe, signer=hot_key, signatureType=2 }
2. EIP-712 signing              ->  local, <1ms
3. POST to CLOB API
4. Exchange verifies: getSafeAddress(signer) == maker
5. On fill: USDC pulled from safe_address
```

### Setup flow (one-time per Safe)

```
Fordefi vault --(POL)-->  hot key        [gas for approval txs]
Fordefi vault --(USDC)--> Safe           [trading capital]
hot key --> Safe execTransaction x4      [USDC approve MAX_UINT256 to each spender]
hot key --> Safe execTransaction x3      [CTF setApprovalForAll to each spender]
hot key --> CLOB API                     [derive API credentials]
```

Approvals are permanent and never need to be repeated for a given Safe.

---

## Contracts (Polygon mainnet)

| Contract | Address |
|----------|---------|
| USDC (PoS) | `0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174` |
| CTF Contract | `0x4D97DCd97eC945f40cF65F87097ACe5EA0476045` |
| CTF Exchange | `0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E` |
| Neg Risk CTF Exchange | `0xC5d563A36AE78145C45a50134d48A1215220f80a` |
| Neg Risk Adapter | `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296` |
| Safe Factory | `0xaacFeEa03eb1561C4e67d661e40682Bd20E3541b` |

USDC approvals (4 spenders): CTF Contract, Neg Risk Adapter, CTF Exchange, Neg Risk CTF Exchange.

CTF ERC-1155 `setApprovalForAll` (3 spenders): CTF Exchange, Neg Risk CTF Exchange, Neg Risk Adapter.

---

## Files

| File | Description |
|------|-------------|
| `config.py` | All config loaded from `.env`. Contract addresses, chain ID, RPC URLs. |
| `fordefi_client.py` | Minimal Fordefi REST wrapper. Signs requests with ECDSA+SHA256 using the PEM key. |
| `safe_utils.py` | `compute_safe_address`, `deploy_safe`, `exec_safe_tx`, `send_hot_key_tx`. |
| `setup.py` | Interactive one-time setup for a single proxy wallet. |
| `proxy_wallet.py` | `ProxyWallet` and `ProxyWalletFactory` for programmatic multi-wallet creation. |
| `example_multi_wallet.py` | Usage examples for `ProxyWalletFactory` (two patterns). |
| `trade.py` | Order placement demo using the output of `setup.py`. |

---

## Prerequisites

### Fordefi

1. Create an API signer in the Fordefi web app and download the PEM private key file.
2. Create or identify a vault on Polygon mainnet. Note the vault UUID and EVM address.
3. Fund the vault with POL (for hot key gas) and USDC (trading capital).
   - POL per wallet: approximately `200_000 * gas_price * 1.5 * 7 * 1.25` wei. At 100 gwei base
     fee this is ~0.26 POL. The node reserves `gas_limit * gas_price` before execution and refunds
     unused gas; actual spend per tx at 100 gwei is ~0.0085 POL (85k gas used).
   - USDC per wallet: however much you want in the Safe for trading.

### Polymarket builder credentials

Required for Safe deployment via `relayer-v2.polymarket.com`. Generate at
`polymarket.com/settings?tab=builder` -> "+ Create New". The key, secret, and passphrase are
shown only at creation time.

Builder relayer quota: **100 Safe deployments per day** on the free tier. Each call to
`create_wallet()` consumes one slot regardless of whether you fund the Safe immediately.

### Python

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

---

## Configuration

Copy `.env.example` to `.env` and fill in all values:

```bash
FORDEFI_API_TOKEN=eyJhbGciOi...         # JWT from Fordefi Settings -> API Signers
FORDEFI_PEM_PATH=./fordefi_secret/private.pem
FORDEFI_VAULT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
FORDEFI_VAULT_ADDRESS=0x...

HOT_KEY_PRIVATE_KEY=0x...               # generate: see below

POLYGON_RPC_URL=https://polygon-rpc.com # optional; public fallbacks included in config.py

BUILDER_API_KEY=...                     # from polymarket.com/settings?tab=builder
BUILDER_SECRET=...
BUILDER_PASS_PHRASE=...

# Leave blank; populated by running setup.py
CLOB_API_KEY=
CLOB_SECRET=
CLOB_PASS_PHRASE=
```

Generate a hot key:

```bash
python3 -c "from eth_account import Account; a=Account.create(); print('key:', a.key.hex()); print('address:', a.address)"
```

---

## Single wallet setup

```bash
python3 setup.py
```

Steps (each is idempotent; re-running after a partial failure skips completed steps):

1. Prints balances and prompts for confirmation.
2. Sends POL from the Fordefi vault to the hot key.
3. Deploys the Safe via the Polymarket relayer-v2.
4. Sends USDC from the Fordefi vault to the Safe.
5. Executes 4 USDC approval txs from the Safe.
6. Executes 3 CTF approval txs from the Safe.
7. Prints CLOB API credentials to paste into `.env`.

After setup:

```bash
python3 trade.py
```

`trade.py` fetches market data to confirm the client is working. To place an order, set
`TOKEN_ID` to a real Polymarket token ID (available from `client.get_markets()`) and
uncomment `demo_place_limit_order`.

---

## Programmatic multi-wallet creation

`proxy_wallet.py` wraps the setup flow into a factory class without the interactive prompt.
`example_multi_wallet.py` shows both usage patterns.

### Building the factory

```python
from web3 import Web3
from proxy_wallet import ProxyWalletFactory
from fordefi_client import FordefiClient
from py_builder_signing_sdk.config import BuilderConfig
from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
import config

w3 = Web3(Web3.HTTPProvider(config.POLYGON_RPC_URLS[0]))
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
factory = ProxyWalletFactory(w3, fordefi, builder_config)
```

### Pattern A: one wallet per trade

```python
wallet = factory.create_wallet(usdc_amount=50 * 10**6)  # 50 USDC
client = wallet.get_client()
# client.post_order(...)
```

`create_wallet()` generates a fresh hot key, deploys a Safe, funds it with USDC, and sets all
approvals in one call. Returns a `ProxyWallet` with:

- `hot_key_private_key` / `hot_key_address`
- `safe_address`
- `clob_api_key` / `clob_secret` / `clob_passphrase`

Call `wallet.get_client()` to get a configured `ClobClient`.

### Pattern B: pre-approve pool, fund per trade

```python
# Pre-create approved Safes with no USDC
pool = [factory.create_wallet(fund=False) for _ in range(10)]

# At trade time, fund one and trade
factory.fund_wallet(pool[0], usdc_amount=50 * 10**6)
client = pool[0].get_client()
# client.post_order(...)
```

The 7 approval txs are done once per Safe during the pre-approval phase. Funding at trade time
is a single Fordefi USDC transfer. Useful for pre-provisioning Safes during off-peak hours and
funding on demand.

### Resuming after a partial failure

Pass the saved hot key to `create_wallet()`. Steps already complete on-chain are skipped:

```python
wallet = factory.create_wallet(hot_key_private_key="0x<saved_key>", fund=False)
```

The `[SKIP]` prefix in stdout indicates which steps were already done.

### Key persistence

`ProxyWallet.hot_key_private_key` is held in memory only. The code does not write keys to disk.
In production, store keys in a secrets manager before using the wallet.

`retry_wallets.py` shows a pattern for saving keys to a JSON file before calling
`create_wallet()`, so a crash during setup does not lose the key.

---

## Fordefi API authentication

`FordefiClient.send_evm_transaction()` signs each request before sending:

1. Serialize the request body as compact JSON.
2. Build signing payload: `"{path}|{unix_timestamp_seconds}|{body}"`.
3. Sign with ECDSA+SHA256 using the PEM private key, DER-encoded output.
4. Set `Authorization: Bearer <token>`, `x-signature: <base64(DER sig)>`, `x-timestamp: <timestamp>`.

GET requests (used for polling transaction state) require only the `Authorization` header.

Gas is specified as `"type": "priority"` with `"priority_level": "high"`, which lets Fordefi
use the current network rate rather than a hardcoded gwei value.

---

## Gas

Each Safe approval tx uses approximately 85,000 gas. The hot key submits these directly;
Fordefi is not involved after the initial POL funding transfer.

`send_hot_key_tx` sets `gas=200_000` and `gasPrice = current_gas_price * 1.5`. Polygon nodes
reserve `gas * gasPrice` from the hot key balance before execution and refund unused gas after.

`ProxyWalletFactory._fund_matic()` calculates the required POL dynamically at call time:

```
target = 200_000 gas * (gas_price * 1.5) * 7 txns * 1.25 safety factor
```

---

## Rate limits

| Limit | Value |
|-------|-------|
| Builder relayer Safe deployments | 100/day (free tier) |
| Fordefi API | Per your Fordefi plan |
| Polygon RPC | Per provider; config falls back through three public endpoints |
| CLOB API | Per [Polymarket docs](https://docs.polymarket.com) |

---

## CLOB credentials

Credentials are derived deterministically from the hot key via `create_or_derive_api_creds()`.
The same hot key always produces the same `api_key`, `api_secret`, and `api_passphrase`.
Re-running setup or calling `create_wallet()` with the same key does not rotate credentials.

Credentials are tied to the hot key's signing identity. Rotating the hot key produces new
credentials.

---

## Testing

**Single wallet end-to-end**

```bash
python3 setup.py
# paste printed CLOB creds into .env
python3 trade.py
```

**Multi-wallet factory**

```bash
python3 example_multi_wallet.py
```

Default `N=2`. Confirm two distinct Safe addresses are printed. Check the Polymarket builder
dashboard to verify two relayer slots were consumed.

**Idempotency**

Run `create_wallet()` twice with the same key. The second run should print `[SKIP]` for every
step and return a `ProxyWallet` with identical fields.

**CLOB connectivity**

```python
client = wallet.get_client()
markets = client.get_sampling_simplified_markets()
assert markets["count"] > 0
```

---

## Troubleshooting

**`EnvironmentError: Required env var ... is not set`**
Copy `.env.example` to `.env` and fill in all required fields.

**`RuntimeError: Fordefi API error 401`**
JWT token expired. Regenerate it in the Fordefi web app under Settings -> API Signers.

**`RuntimeError: Fordefi API error 403`**
PEM key does not match the API signer. Re-download the PEM from Fordefi.

**`RuntimeError: Fordefi transaction ... ended with state='failed'`**
Vault may be out of POL for gas or USDC. Check balances in the Fordefi web app.

**`insufficient funds for gas * price + value`**
Hot key does not have enough POL to reserve gas. The dynamic POL calculation in
`_fund_matic()` should prevent this; if it occurs, the Fordefi funding transfer may not have
confirmed yet. Re-run and idempotency will skip the already-funded steps.

**`RuntimeError: Transaction reverted`**
Transient RPC error on a Safe `execTransaction`. Re-running is safe; idempotency checks the
on-chain allowance/approval state before retrying.

**`CLOB API credentials not set`**
Run `setup.py` first, then paste the printed credentials into `.env`.
