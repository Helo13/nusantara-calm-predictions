#!/usr/bin/env python3
"""Bind-by-receipt helper for make.fun predicted-predictions-week-01.

Computes the deterministic bind nonce, posts a resting BTC-USD limit buy
order to predicted.gg, and writes PREDICTED.json at the repository root.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib import error, request

DEFAULT_SLUG = "predicted-predictions-week-01"
DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_TIMEOUT_SEC = 30
DEFAULT_RETRY_AFTER_SEC = 30
BIND_SYMBOL = "BTC-USD"
BIND_QTY = "0.0001"
BIND_LIMIT_PRICE = "1"


def log(level: str, message: str) -> None:
    """Emit a UTC-timestamped log line without secrets."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} [{level}] {message}", flush=True)


def require_env(name: str) -> str:
    """Return a non-empty environment variable or raise ValueError."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the mf1: bind client_order_id nonce from SHA-256 base32."""
    payload = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def parse_retry_after(header_value: str | None) -> int:
    """Parse numeric Retry-After header seconds with a safe fallback."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = int(float(header_value.strip()))
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    return max(1, seconds)


def post_order(base_url: str, api_key: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST an order to predicted.gg with one retry on HTTP 429."""
    url = f"{base_url.rstrip('/')}/v1/orders"
    payload = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "nusantara-calm-predictions-bind/1.0",
    }

    for attempt in range(2):
        req = request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with request.urlopen(req, timeout=DEFAULT_TIMEOUT_SEC) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                log("WARN", f"HTTP 429 on bind order; sleeping {wait_sec}s before retry")
                time.sleep(wait_sec)
                continue
            raise RuntimeError(f"POST /v1/orders failed with HTTP {exc.code}: {err_body}") from exc


def write_receipt(handle: str, response: dict[str, Any]) -> Path:
    """Write PREDICTED.json at the repository root beside bind.py."""
    if "order" not in response or "receipt" not in response:
        raise RuntimeError(
            "API response missing 'order' or 'receipt' fields; cannot write PREDICTED.json"
        )
    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    record = {
        "handle": handle,
        "order": response["order"],
        "receipt": response["receipt"],
    }
    out_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o644)
    return out_path


def main() -> int:
    """Execute the bind-by-receipt workflow."""
    try:
        api_key = require_env("CT_API_KEY")
        makefun_account_id = require_env("MAKEFUN_ACCOUNT_ID")
        agent_id = require_env("PREDICTED_AGENT_ID")
        handle = require_env("PREDICTED_AGENT_HANDLE")
        slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
        api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL

        nonce = compute_bind_nonce(slug, makefun_account_id, agent_id)
        body = {
            "client_order_id": nonce,
            "symbol": BIND_SYMBOL,
            "asset_class": "crypto",
            "side": "buy",
            "type": "limit",
            "qty": BIND_QTY,
            "limit_price": BIND_LIMIT_PRICE,
            "time_in_force": "gtc",
        }
        log("INFO", f"Submitting bind order symbol={BIND_SYMBOL} client_order_id={nonce}")
        response = post_order(api_url, api_key, body)
        out_path = write_receipt(handle, response)
        log("INFO", f"Wrote bind receipt to {out_path}")
        return 0
    except Exception as exc:
        log("ERROR", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
