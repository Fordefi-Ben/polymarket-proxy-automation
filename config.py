import os
from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise EnvironmentError(f"Required env var {name!r} is not set. See .env.example.")
    return val


def _optional(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


# --- Fordefi ---
FORDEFI_API_URL = "https://api.fordefi.com/api/v1"
FORDEFI_API_TOKEN = _require("FORDEFI_API_TOKEN")
FORDEFI_PEM_PATH = _require("FORDEFI_PEM_PATH")
FORDEFI_VAULT_ID = _require("FORDEFI_VAULT_ID")
FORDEFI_VAULT_ADDRESS = _require("FORDEFI_VAULT_ADDRESS")

# --- Hot signing key (local EOA — never holds funds) ---
HOT_KEY_PRIVATE_KEY = _require("HOT_KEY_PRIVATE_KEY")

# --- Polygon ---
# Try the env var first, then fall back to reliable public endpoints in order
_rpc_from_env = os.environ.get("POLYGON_RPC_URL", "")
POLYGON_RPC_URLS = [u for u in [_rpc_from_env] if u] + [
    "https://rpc.ankr.com/polygon",
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon.drpc.org",
]
CHAIN_ID = 137  # Polygon mainnet

# --- Polymarket contracts (mainnet Polygon, verified from py-clob-client and turnkey example) ---
USDC_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
CTF_EXCHANGE = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
NEG_RISK_CTF_EXCHANGE = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
NEG_RISK_ADAPTER = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"

MAX_UINT256 = 2**256 - 1

# USDC spenders that need ERC-20 approval from the Safe
USDC_SPENDERS = [
    (CTF_CONTRACT, "CTF Contract"),
    (NEG_RISK_ADAPTER, "Neg Risk Adapter"),
    (CTF_EXCHANGE, "CTF Exchange"),
    (NEG_RISK_CTF_EXCHANGE, "Neg Risk CTF Exchange"),
]

# CTF (ERC-1155) spenders that need setApprovalForAll from the Safe
CTF_SPENDERS = [
    (CTF_EXCHANGE, "CTF Exchange"),
    (NEG_RISK_CTF_EXCHANGE, "Neg Risk CTF Exchange"),
    (NEG_RISK_ADAPTER, "Neg Risk Adapter"),
]

# --- Polymarket Safe factory (for proxy wallet deployment) ---
SAFE_FACTORY = "0xaacFeEa03eb1561C4e67d661e40682Bd20E3541b"
SAFE_FACTORY_DOMAIN_NAME = "Polymarket Contract Proxy Factory"

# --- Funding amounts (vault → Safe / hot key, used in setup.py) ---
USDC_TRANSFER_AMOUNT = 50 * 10**6       # 50 USDC  (vault → Safe)
MATIC_TRANSFER_AMOUNT = int(0.5 * 10**18)  # 0.5 POL (vault → hot key, for gas; 7 approvals cost ~0.35 POL at typical gas)

# --- Polymarket Builder credentials (for relayer-v2 Safe deployment) ---
# Generate at polymarket.com/settings?tab=builder → "+ Create New"
# Key, secret, and passphrase are shown only once at creation time.
BUILDER_API_KEY   = _optional("BUILDER_API_KEY")
BUILDER_SECRET    = _optional("BUILDER_SECRET")
BUILDER_PASS_PHRASE = _optional("BUILDER_PASS_PHRASE")

# --- Polymarket CLOB ---
CLOB_HOST = "https://clob.polymarket.com"

# These are populated in .env after running setup.py
CLOB_API_KEY = _optional("CLOB_API_KEY")
CLOB_SECRET = _optional("CLOB_SECRET")
CLOB_PASS_PHRASE = _optional("CLOB_PASS_PHRASE")
