#!/usr/bin/env python3
"""Nusantara Calm Predictions live paper-trading bot for predicted.gg.

Designed for make.fun bounty predicted-predictions-week-01 (annualized MPPM,
gamma=10 over 8 UTC calendar-day splits). Aims for a small positive return
with minimal variance by deploying a spread YES-side Polymarket basket at tiny
gross size, banking small gains, cutting small losses, rotating modestly for
fill count, and flattening cleanly ahead of race close.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib import error, request

STRATEGY_NAME = "Nusantara Calm Predictions"
DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_STATE_PATH = "./bot-state.json"
DEFAULT_BASKET_SIZE = 12
DEFAULT_QTY_PER_CONTRACT = "10"
DEFAULT_MAX_ROTATIONS = 3
DEFAULT_MAX_ORDERS = 60
DEFAULT_POLL_SEC = 3600
DEFAULT_TIMEOUT_SEC = 30
DEFAULT_RETRY_AFTER_SEC = 30
ROTATION_BATCH_SIZE = 3

BANK_THRESHOLD = Decimal("0.0003")
CUT_THRESHOLD = Decimal("-0.0005")
DRY_RUN_EQUITY = Decimal("100000")

FLATTEN_AT_UTC = datetime(2027, 1, 2, 20, 0, 0, tzinfo=timezone.utc)
STOP_AT_UTC = datetime(2027, 1, 2, 23, 0, 0, tzinfo=timezone.utc)
EXCLUDED_NAME_TERMS = ("december 2026", "january 2027")
ALLOWED_VENUE = "POLYMARKET"


@dataclass(frozen=True)
class Config:
    """Runtime configuration loaded from environment variables."""

    api_url: str
    api_key: str
    commit8: str
    state_path: Path
    basket_size: int
    qty_per_contract: str
    trade_symbols: tuple[str, ...]
    start_equity_override: Decimal | None
    max_rotations: int
    max_orders: int
    poll_sec: int
    dry_run: bool


class OrderRefusedError(RuntimeError):
    """Raised when predicted.gg refuses an order with HTTP 422."""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def utc_day(now: datetime) -> str:
    """Format a UTC datetime as YYYY-MM-DD."""
    return now.strftime("%Y-%m-%d")


def log(level: str, message: str) -> None:
    """Print a UTC-timestamped log line without any credentials."""
    ts = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} [{level}] {message}", flush=True)


def parse_decimal(value: Any) -> Decimal | None:
    """Safely convert a value to Decimal, returning None on failure."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def parse_int_env(name: str, default: int, minimum: int = 1) -> int:
    """Parse an integer environment variable with a minimum bound."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}, got {value}")
    return value


def parse_bool_env(name: str) -> bool:
    """Parse a truthy flag environment variable."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> Config:
    """Build Config from process environment variables."""
    dry_run = parse_bool_env("DRY_RUN")
    api_url = (os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL).rstrip("/")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not dry_run and not api_key:
        raise ValueError("Missing required environment variable: CT_API_KEY")

    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if not commit8:
        raise ValueError("Missing required environment variable: RACE_COMMIT8")

    state_path = Path(os.environ.get("BOT_STATE", DEFAULT_STATE_PATH).strip() or DEFAULT_STATE_PATH)
    basket_size = parse_int_env("BASKET_SIZE", DEFAULT_BASKET_SIZE, minimum=1)
    qty_per_contract = os.environ.get("QTY_PER_CONTRACT", DEFAULT_QTY_PER_CONTRACT).strip() or DEFAULT_QTY_PER_CONTRACT
    qty_dec = parse_decimal(qty_per_contract)
    if qty_dec is None or qty_dec <= 0:
        raise ValueError(f"Invalid QTY_PER_CONTRACT: {qty_per_contract!r}")

    trade_symbols_raw = os.environ.get("TRADE_SYMBOLS", "").strip()
    trade_symbols = tuple(sym.strip() for sym in trade_symbols_raw.split(",") if sym.strip())

    start_eq_raw = os.environ.get("START_EQUITY", "").strip()
    start_equity_override: Decimal | None = None
    if start_eq_raw:
        start_equity_override = parse_decimal(start_eq_raw)
        if start_equity_override is None or start_equity_override <= 0:
            raise ValueError(f"Invalid START_EQUITY: {start_eq_raw!r}")

    return Config(
        api_url=api_url,
        api_key=api_key,
        commit8=commit8,
        state_path=state_path,
        basket_size=basket_size,
        qty_per_contract=qty_per_contract,
        trade_symbols=trade_symbols,
        start_equity_override=start_equity_override,
        max_rotations=parse_int_env("MAX_ROTATIONS", DEFAULT_MAX_ROTATIONS, minimum=0),
        max_orders=parse_int_env("MAX_ORDERS", DEFAULT_MAX_ORDERS, minimum=1),
        poll_sec=parse_int_env("POLL_SEC", DEFAULT_POLL_SEC, minimum=1),
        dry_run=dry_run,
    )


def default_state() -> dict[str, Any]:
    """Return a clean initial bot state dictionary."""
    return {
        "version": 1,
        "next_order_seq": 1,
        "basket": [],
        "basket_opened": False,
        "opened_symbols": [],
        "start_equity": None,
        "last_action_day": None,
        "rotation_index": 0,
        "rotations_done": 0,
        "rotation_days": [],
        "rotation_in_progress_day": None,
        "rotation_attempted_symbols": [],
        "flattened": False,
        "stopped": False,
        "stop_reason": None,
        "skipped_symbols": [],
        "orders": [],
    }


def load_state(path: Path) -> dict[str, Any]:
    """Load persisted bot state from disk, filling defaults for missing keys."""
    state = default_state()
    if not path.is_file():
        return state
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(loaded, dict):
        state.update(loaded)
    return state


def save_state(path: Path, state: dict[str, Any], dry_run: bool) -> None:
    """Atomically write bot state unless running in DRY_RUN mode."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    content = json.dumps(state, indent=2, sort_keys=False) + "\n"
    with tmp_path.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def parse_retry_after(header_value: str | None) -> int:
    """Parse Retry-After seconds from HTTP headers, falling back to 30s."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = int(float(header_value.strip()))
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    return max(1, seconds)


def extract_list(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Extract a list of dicts from bare-list or keyed API JSON payloads."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


class PredictedClient:
    """Minimal stdlib HTTP client for predicted.gg."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": "nusantara-calm-predictions/1.0",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(2):
            req = request.Request(url, data=data, headers=headers, method=method)
            try:
                with request.urlopen(req, timeout=DEFAULT_TIMEOUT_SEC) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt == 0:
                    wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                    log("WARN", f"HTTP 429 on {method} {path}; sleeping {wait_sec}s before retry")
                    time.sleep(wait_sec)
                    continue
                if exc.code == 422 and "order_refused" in err_body.lower():
                    raise OrderRefusedError(
                        f"HTTP 422 order_refused on {method} {path}",
                        detail=err_body.strip(),
                    ) from exc
                raise RuntimeError(f"{method} {path} failed with HTTP {exc.code}: {err_body}") from exc

    def get_account(self) -> dict[str, Any]:
        """Fetch account summary via GET /v1/account."""
        resp = self._request("GET", "/v1/account")
        if isinstance(resp, dict) and isinstance(resp.get("account"), dict):
            return resp["account"]
        return resp if isinstance(resp, dict) else {}

    def get_positions(self) -> list[dict[str, Any]]:
        """Fetch open positions via GET /v1/positions."""
        resp = self._request("GET", "/v1/positions")
        return extract_list(resp, ("positions", "data", "items"))

    def get_orders(self, after: int = 0) -> list[dict[str, Any]]:
        """Fetch orders via GET /v1/orders?after=<n>."""
        resp = self._request("GET", f"/v1/orders?after={after}")
        return extract_list(resp, ("orders", "data", "items"))

    def get_instruments(self) -> list[dict[str, Any]]:
        """Fetch open prediction instruments via GET /v1/instruments."""
        resp = self._request(
            "GET",
            "/v1/instruments?asset_class=prediction&resolution_status=open&limit=200",
        )
        return extract_list(resp, ("instruments", "data", "items"))

    def submit_order(self, body: dict[str, Any]) -> dict[str, Any]:
        """Submit an order via POST /v1/orders."""
        resp = self._request("POST", "/v1/orders", body=body)
        return resp if isinstance(resp, dict) else {}


def determine_phase(now: datetime) -> str:
    """Return the active race phase for the given UTC timestamp."""
    if now >= STOP_AT_UTC:
        return "stop"
    if now >= FLATTEN_AT_UTC:
        return "flatten"
    return "trading"


def is_eligible_instrument(inst: dict[str, Any]) -> bool:
    """Check whether an instrument matches the strategy universe rules."""
    if inst.get("tradable") is not True:
        return False
    if inst.get("close_only") is not False:
        return False
    if str(inst.get("resolution_status", "")).lower() != "open":
        return False
    if str(inst.get("status", "")).lower() != "active":
        return False
    if str(inst.get("outcome_side", "")).lower() != "yes":
        return False
    if str(inst.get("venue", "")).upper() != ALLOWED_VENUE:
        return False
    symbol = str(inst.get("symbol", "")).strip()
    if not symbol:
        return False
    name = str(inst.get("name", "")).lower()
    if any(term in name for term in EXCLUDED_NAME_TERMS):
        return False
    return True


def spread_pick(symbols: list[str], count: int) -> list[str]:
    """Select up to count symbols evenly spread across a sorted symbol list."""
    if count <= 0 or not symbols:
        return []
    if len(symbols) <= count:
        return list(symbols)
    return [symbols[(i * len(symbols)) // count] for i in range(count)]


def select_basket(config: Config, client: PredictedClient | None) -> list[str]:
    """Choose the trading basket from overrides, dry-run simulation, or API."""
    if config.trade_symbols:
        return list(config.trade_symbols)
    if config.dry_run:
        return [f"SIM{i}" for i in range(1, config.basket_size + 1)]
    assert client is not None
    instruments = client.get_instruments()
    eligible = sorted({str(inst["symbol"]).strip() for inst in instruments if is_eligible_instrument(inst)})
    if not eligible:
        raise RuntimeError("No eligible POLYMARKET YES prediction instruments found")
    return spread_pick(eligible, config.basket_size)


def ensure_basket(config: Config, client: PredictedClient | None, state: dict[str, Any]) -> list[str]:
    """Return persisted basket symbols, selecting and saving once if empty."""
    existing = [str(sym) for sym in state.get("basket", []) if str(sym).strip()]
    if existing:
        return existing
    basket = select_basket(config, client)
    state["basket"] = basket
    save_state(config.state_path, state, config.dry_run)
    log("INFO", f"Selected basket ({len(basket)} symbols): {', '.join(basket)}")
    return basket


def read_account_and_positions(
    config: Config,
    client: PredictedClient | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch account and positions, returning simulated values under DRY_RUN."""
    if config.dry_run:
        return {"equity": str(DRY_RUN_EQUITY)}, []
    assert client is not None
    return client.get_account(), client.get_positions()


def extract_equity(account: dict[str, Any]) -> Decimal:
    """Extract account equity as Decimal from the account payload."""
    for key in ("equity", "net_equity", "total_equity", "portfolio_value", "cash", "balance"):
        value = parse_decimal(account.get(key))
        if value is not None:
            return value
    raise RuntimeError(f"Could not determine equity from account keys: {sorted(account.keys())}")


def resolve_start_equity(
    config: Config,
    state: dict[str, Any],
    current_equity: Decimal,
) -> Decimal:
    """Determine start equity using env override, persisted state, or current equity."""
    if config.start_equity_override is not None:
        if state.get("start_equity") != str(config.start_equity_override):
            state["start_equity"] = str(config.start_equity_override)
            save_state(config.state_path, state, config.dry_run)
        return config.start_equity_override

    saved = parse_decimal(state.get("start_equity"))
    if saved is not None and saved > 0:
        return saved

    state["start_equity"] = str(current_equity)
    save_state(config.state_path, state, config.dry_run)
    log("INFO", f"Recorded start_equity={current_equity}")
    return current_equity


def next_client_order_id(config: Config, state: dict[str, Any]) -> str:
    """Allocate and persist the next tagged client_order_id."""
    seq = int(state.get("next_order_seq", 1))
    state["next_order_seq"] = seq + 1
    return f"mf1.{config.commit8}.{seq}"


def build_market_order(client_order_id: str, symbol: str, side: str, qty: str) -> dict[str, Any]:
    """Construct a prediction market GTC order body using allowed fields only."""
    return {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "prediction",
        "side": side,
        "type": "market",
        "qty": str(qty),
        "time_in_force": "gtc",
    }


def order_cap_reached(config: Config, state: dict[str, Any]) -> bool:
    """Return True when recorded order count reaches MAX_ORDERS."""
    return len(state.get("orders", [])) >= config.max_orders


def mark_symbol_skipped(state: dict[str, Any], symbol: str) -> None:
    """Add a symbol to skipped_symbols without duplicates."""
    skipped = state.setdefault("skipped_symbols", [])
    if symbol not in skipped:
        skipped.append(symbol)


def place_market_order(
    config: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    symbol: str,
    side: str,
    qty: str,
) -> bool:
    """Submit or dry-run a single tagged market order with safety checks.

    Returns True if the order was accepted (or simulated in dry-run), False if
    skipped due to order cap or HTTP 422 order_refused.
    """
    if order_cap_reached(config, state):
        log("WARN", f"Order cap {config.max_orders} reached; skipping {side} {qty} {symbol}")
        return False

    coid = next_client_order_id(config, state)
    body = build_market_order(coid, symbol, side, qty)

    if config.dry_run:
        log("INFO", f"[DRY_RUN] planned order: {json.dumps(body, sort_keys=True)}")
        state.setdefault("orders", []).append(
            {
                "client_order_id": coid,
                "symbol": symbol,
                "side": side,
                "qty": str(qty),
                "status": "simulated",
            }
        )
        return True

    # Persist sequence and pending record before network send to guarantee idempotency.
    record = {
        "client_order_id": coid,
        "symbol": symbol,
        "side": side,
        "qty": str(qty),
        "status": "pending",
    }
    state.setdefault("orders", []).append(record)
    save_state(config.state_path, state, config.dry_run)

    assert client is not None
    try:
        resp = client.submit_order(body)
    except OrderRefusedError as exc:
        log("WARN", f"Order refused for {symbol} ({coid}): {exc.detail}; marking skipped")
        record["status"] = "refused"
        mark_symbol_skipped(state, symbol)
        save_state(config.state_path, state, config.dry_run)
        return False

    order_obj = resp.get("order") if isinstance(resp.get("order"), dict) else {}
    status = str(order_obj.get("status") or resp.get("status") or "accepted")
    record["status"] = status
    save_state(config.state_path, state, config.dry_run)
    log("INFO", f"Order accepted: client_order_id={coid} symbol={symbol} side={side} qty={qty} status={status}")
    return True


def open_prediction_positions(positions: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Return (symbol, exact_qty_str) for open prediction positions with qty > 0."""
    result: list[tuple[str, str]] = []
    for pos in positions:
        asset_class = str(pos.get("asset_class", "prediction")).lower()
        if asset_class != "prediction":
            continue
        symbol = str(pos.get("symbol", "")).strip()
        if not symbol or symbol.upper() == "BTC-USD":
            continue
        raw_qty = None
        for key in ("qty", "quantity", "size"):
            if pos.get(key) is not None:
                raw_qty = str(pos[key]).strip()
                break
        qty_dec = parse_decimal(raw_qty)
        if raw_qty and qty_dec is not None and qty_dec > 0:
            result.append((symbol, raw_qty))
    return result


def sell_all_positions(
    config: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    positions: list[dict[str, Any]],
    reason: str,
) -> int:
    """Sell every open prediction position at market using exact position qty."""
    targets = open_prediction_positions(positions)
    if not targets:
        log("INFO", f"{reason}: no open prediction positions to sell")
        return 0
    sold = 0
    skipped = set(state.get("skipped_symbols", []))
    for symbol, qty in targets:
        if symbol in skipped:
            log("WARN", f"{reason}: skipping previously refused symbol {symbol}")
            continue
        if place_market_order(config, client, state, symbol, "sell", qty):
            sold += 1
    log("INFO", f"{reason}: submitted {sold}/{len(targets)} sell orders")
    return sold


def open_basket(
    config: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    basket: list[str],
    today: str,
) -> None:
    """Buy QTY_PER_CONTRACT market GTC for each basket symbol once."""
    account, _ = read_account_and_positions(config, client)
    equity = extract_equity(account)
    resolve_start_equity(config, state, equity)

    opened = state.setdefault("opened_symbols", [])
    skipped = set(state.get("skipped_symbols", []))
    for symbol in basket:
        if symbol in opened or symbol in skipped:
            continue
        if order_cap_reached(config, state):
            log("WARN", f"Order cap {config.max_orders} reached while opening basket")
            break
        place_market_order(config, client, state, symbol, "buy", config.qty_per_contract)
        opened.append(symbol)
        save_state(config.state_path, state, config.dry_run)

    state["basket_opened"] = True
    state["last_action_day"] = today
    save_state(config.state_path, state, config.dry_run)
    log("INFO", f"Basket open complete ({len(opened)} symbols attempted)")


def run_daily_evaluation(
    config: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    basket: list[str],
    today: str,
) -> None:
    """Evaluate daily P&L to bank, cut, or execute a small basket rotation."""
    account, positions = read_account_and_positions(config, client)
    equity = extract_equity(account)
    start_equity = resolve_start_equity(config, state, equity)

    pnl = equity - start_equity
    pnl_pct = (pnl / start_equity) if start_equity > 0 else Decimal("0")
    log(
        "INFO",
        f"Daily check {today}: equity={equity} start_equity={start_equity} pnl={pnl} pnl_pct={pnl_pct:.6%}",
    )

    if pnl >= start_equity * BANK_THRESHOLD:
        sell_all_positions(config, client, state, positions, reason="bank")
        state["stopped"] = True
        state["stop_reason"] = "bank"
        state["last_action_day"] = today
        save_state(config.state_path, state, config.dry_run)
        return

    if pnl <= start_equity * CUT_THRESHOLD:
        sell_all_positions(config, client, state, positions, reason="cut")
        state["stopped"] = True
        state["stop_reason"] = "cut"
        state["last_action_day"] = today
        save_state(config.state_path, state, config.dry_run)
        return

    rotations_done = int(state.get("rotations_done", 0))
    rotation_days = state.setdefault("rotation_days", [])
    if rotations_done >= config.max_rotations or today in rotation_days:
        log("INFO", f"Holding steady (rotations_done={rotations_done}/{config.max_rotations})")
        state["last_action_day"] = today
        save_state(config.state_path, state, config.dry_run)
        return

    batch_size = min(ROTATION_BATCH_SIZE, len(basket))
    start_idx = int(state.get("rotation_index", 0)) % len(basket)
    batch = [basket[(start_idx + offset) % len(basket)] for offset in range(batch_size)]

    if state.get("rotation_in_progress_day") != today:
        state["rotation_in_progress_day"] = today
        state["rotation_attempted_symbols"] = []
        save_state(config.state_path, state, config.dry_run)

    attempted = state.setdefault("rotation_attempted_symbols", [])
    skipped = set(state.get("skipped_symbols", []))
    for symbol in batch:
        if symbol in attempted or symbol in skipped:
            continue
        if order_cap_reached(config, state):
            log("WARN", f"Order cap {config.max_orders} reached during rotation")
            break
        place_market_order(config, client, state, symbol, "buy", config.qty_per_contract)
        attempted.append(symbol)
        save_state(config.state_path, state, config.dry_run)

    rotation_days.append(today)
    state["rotations_done"] = rotations_done + 1
    state["rotation_index"] = (start_idx + batch_size) % len(basket)
    state["rotation_in_progress_day"] = None
    state["rotation_attempted_symbols"] = []
    state["last_action_day"] = today
    save_state(config.state_path, state, config.dry_run)
    log("INFO", f"Rotation {state['rotations_done']}/{config.max_rotations} complete: {', '.join(batch)}")


def run_flatten_phase(
    config: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
) -> None:
    """Flatten all open prediction positions once and mark bot stopped."""
    if state.get("flattened"):
        log("INFO", "Flatten phase already completed; nothing to do")
        return
    _, positions = read_account_and_positions(config, client)
    sell_all_positions(config, client, state, positions, reason="flatten")
    state["flattened"] = True
    state["stopped"] = True
    state["stop_reason"] = "flatten"
    save_state(config.state_path, state, config.dry_run)


def run_tick(config: Config) -> int:
    """Execute one strategy cycle."""
    now = utc_now()
    today = utc_day(now)
    phase = determine_phase(now)
    state = load_state(config.state_path)
    client = None if config.dry_run else PredictedClient(config.api_url, config.api_key)

    log("INFO", f"{STRATEGY_NAME} tick phase={phase} dry_run={config.dry_run} stopped={state.get('stopped')}")

    if state.get("stopped"):
        log("INFO", f"Bot stopped (reason={state.get('stop_reason')}); no action taken")
        return 0

    if phase == "stop":
        state["stopped"] = True
        state["stop_reason"] = "race_stop_window"
        save_state(config.state_path, state, config.dry_run)
        log("INFO", "Past stop cutoff (2027-01-02T23:00Z); stopping")
        return 0

    if phase == "flatten":
        run_flatten_phase(config, client, state)
        return 0

    basket = ensure_basket(config, client, state)
    if not state.get("basket_opened"):
        open_basket(config, client, state, basket, today)
        return 0

    if state.get("last_action_day") == today:
        log("INFO", f"Already acted on {today}; waiting for next UTC day")
        return 0

    run_daily_evaluation(config, client, state, basket, today)
    return 0


def run_loop(config: Config) -> int:
    """Continuously run ticks every POLL_SEC until stopped."""
    log("INFO", f"Starting {STRATEGY_NAME} loop poll_sec={config.poll_sec} dry_run={config.dry_run}")
    while True:
        try:
            run_tick(config)
        except KeyboardInterrupt:
            log("INFO", "Interrupted; exiting cleanly")
            return 0
        except Exception as exc:
            log("ERROR", f"Tick error: {exc}")

        state = load_state(config.state_path)
        if state.get("stopped") or determine_phase(utc_now()) == "stop":
            log("INFO", f"Loop complete (stopped={state.get('stopped')}, reason={state.get('stop_reason')})")
            return 0

        try:
            time.sleep(config.poll_sec)
        except KeyboardInterrupt:
            log("INFO", "Interrupted during sleep; exiting cleanly")
            return 0


def run_status(config: Config) -> int:
    """Print account, positions, and local state summary."""
    state = load_state(config.state_path)
    client = None if config.dry_run else PredictedClient(config.api_url, config.api_key)
    account, positions = read_account_and_positions(config, client)
    summary = {
        "strategy": STRATEGY_NAME,
        "phase": determine_phase(utc_now()),
        "dry_run": config.dry_run,
        "account": account,
        "positions": positions,
        "state_summary": {
            "state_path": str(config.state_path),
            "next_order_seq": state.get("next_order_seq"),
            "basket_count": len(state.get("basket", [])),
            "basket_opened": state.get("basket_opened"),
            "start_equity": state.get("start_equity"),
            "last_action_day": state.get("last_action_day"),
            "rotations_done": state.get("rotations_done"),
            "orders_recorded": len(state.get("orders", [])),
            "skipped_symbols": state.get("skipped_symbols", []),
            "flattened": state.get("flattened"),
            "stopped": state.get("stopped"),
            "stop_reason": state.get("stop_reason"),
        },
    }
    print(json.dumps(summary, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse CLI command (tick | run | status) and execute."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in {"tick", "run", "status"}:
        print("Usage: python3 bot.py <tick|run|status>", file=sys.stderr)
        return 2

    command = args[0]
    try:
        config = load_config()
        if command == "tick":
            return run_tick(config)
        if command == "run":
            return run_loop(config)
        return run_status(config)
    except Exception as exc:
        log("ERROR", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
