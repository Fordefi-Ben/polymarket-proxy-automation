"""
Minimal Fordefi REST API wrapper for sending EVM transactions from a vault.

Used only during setup (one-time on-chain approvals + operator registration).
NOT used in the trading hot path.

Fordefi API authentication (from api-examples/python/evm-contract-calls/):
  1. Build request body JSON string
  2. Build signing payload: "{path}|{unix_timestamp_seconds}|{body}"
  3. Sign payload with ECDSA+SHA256 using the PEM private key (ecdsa library, DER output)
  4. Send TWO headers: x-signature (base64 of DER sig) + x-timestamp (same timestamp string)
  5. GET requests (polling) only need Authorization: Bearer — no signing required
"""

import json
import base64
import hashlib
import time
import datetime
import requests
import ecdsa

from config import FORDEFI_API_URL

_TX_PATH = "/api/v1/transactions"


class FordefiClient:
    def __init__(self, api_token: str, pem_path: str, vault_id: str):
        self.api_token = api_token
        self.vault_id = vault_id

        with open(pem_path, "r") as f:
            self._signing_key = ecdsa.SigningKey.from_pem(f.read())

    def _timestamp(self) -> str:
        """Returns current UTC time as Unix seconds string."""
        return str(int(datetime.datetime.now(datetime.timezone.utc).timestamp()))

    def _sign(self, path: str, timestamp: str, body: str) -> bytes:
        """Signs '{path}|{timestamp}|{body}' with ECDSA+SHA256, DER output."""
        payload = f"{path}|{timestamp}|{body}"
        return self._signing_key.sign(
            data=payload.encode(),
            hashfunc=hashlib.sha256,
            sigencode=ecdsa.util.sigencode_der,
        )

    def _auth_headers(self, signature: bytes, timestamp: str) -> dict:
        """Builds the three required auth headers."""
        return {
            "Authorization": f"Bearer {self.api_token}",
            "x-signature": base64.b64encode(signature),  # bytes — requests handles encoding
            "x-timestamp": timestamp.encode(),            # bytes
        }

    def _post_transaction(self, payload_dict: dict) -> str:
        """Posts a signed transaction to Fordefi. Returns the transaction ID."""
        body = json.dumps(payload_dict, separators=(",", ":"))
        timestamp = self._timestamp()
        signature = self._sign(_TX_PATH, timestamp, body)

        resp = requests.post(
            f"https://api.fordefi.com{_TX_PATH}",
            headers=self._auth_headers(signature, timestamp),
            data=body,
        )
        if not resp.ok:
            raise RuntimeError(
                f"Fordefi API error {resp.status_code}: {resp.text}"
            )
        return resp.json()["id"]

    def _get_transaction(self, tx_id: str) -> dict:
        """Fetches transaction state. GET does not require request signing."""
        resp = requests.get(
            f"https://api.fordefi.com{_TX_PATH}/{tx_id}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        resp.raise_for_status()
        return resp.json()

    def _wait_for_transaction(self, tx_id: str, timeout: int = 300) -> dict:
        """Polls until the transaction is mined or fails. Returns final state dict."""
        deadline = time.time() + timeout
        last_state = None
        while time.time() < deadline:
            data = self._get_transaction(tx_id)
            state = data.get("state", "")
            if state != last_state:
                print(f"  State: {state}")
                last_state = state
            if state in ("completed", "mined"):
                return data
            if state in ("failed", "rejected", "aborted", "cancelled"):
                raise RuntimeError(
                    f"Fordefi transaction {tx_id} ended with state={state!r}. Response: {data}"
                )
            time.sleep(2)
        raise TimeoutError(
            f"Fordefi transaction {tx_id} did not complete within {timeout}s"
        )

    def send_evm_transaction(
        self,
        to: str,
        data: str,
        value: int = 0,
        note: str = "",
    ) -> str:
        """
        Sends an EVM transaction from the vault on Polygon mainnet.
        `data` is the hex-encoded ABI calldata (e.g. '0x095ea7b3...').
        Returns the on-chain transaction hash (or Fordefi tx_id if hash not yet available).
        """
        payload = {
            "signer_type": "api_signer",
            "vault_id": self.vault_id,
            "note": note,
            "sign_mode": "auto",
            "type": "evm_transaction",
            "details": {
                "push_mode": "auto",
                "type": "evm_raw_transaction",
                "chain": "evm_polygon_mainnet",
                "gas": {
                    "type": "priority",
                    "priority_level": "high",  # Fordefi reads current network rate — no hardcoded Gwei
                },
                "to": to,
                "value": str(value),
                "data": {
                    "type": "hex",
                    "hex_data": data,
                },
            },
        }

        tx_id = self._post_transaction(payload)
        print(f"  Fordefi transaction submitted: {tx_id}")
        result = self._wait_for_transaction(tx_id)

        tx_hash = result.get("transaction_hash") or result.get("hash") or tx_id
        print(f"  Mined: {tx_hash}")
        return tx_hash
