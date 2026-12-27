"""Live prediction market trading bot for predicted-predictions-week-01 (Python 3.13, stdlib only).

Strategy: RESOLUTION CONVERGENCE. MPPM(gamma=10) punishes variance ~5x harder
than mean return, so this bot does NOT chase momentum. It buys YES (or NO) at
0.80-0.97 on prediction contracts that resolve INSIDE the race window whose
outcome is already effectively decided, verified from two independent public
sources (Polymarket gamma API + CLOB order book, cross-checked against a live
BTC price feed), and holds to settlement at $1.00.

What counts as "effectively decided" (strict — the whole game):
  * NO on "dip to $X": BTC is above $X by a margin that exceeds any plausible
    move in the time left (margin scales with hours left), so BTC cannot dip
    to $X before the market ends.
  * NO on "reach $X": BTC is below $X by the same scaled margin.
  * YES on "reach $X": BTC is already above $X — the event already happened.
  * YES on "dip to $X": BTC is already below $X — the event already happened.
Sizing: 2-5% of equity per position, 10-20 independent markets, prediction
class only. If the live price ever moves back inside half the required margin
of the threshold, the position is sold to close — a single wrong "decided"
call at 0.95 would otherwise nuke MPPM, so the exit is the safety valve.

Universe: the prediction instruments predicted.gg lists (GET /v1/instruments),
mapped to Polymarket markets for prices. Only BTC price-threshold markets are
traded: they regenerate daily, so the supply of candidates renews through the
week, and the deciding fact (live BTC price) is checkable from a public feed.

Runs on your own infrastructure during the seven-day race window, tagging every
order with client_order_id "mf1.<commit8>.<n>" for repo-to-tape attribution.

Uses real predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions,
GET /v1/orders, GET /v1/instruments and POST /v1/orders (asset_class="prediction",
time_in_force="gtc"). Prices come from Polymarket's public API, no key; BTC
spot comes from CoinGecko's public API, no key. predicted.gg sends no prices.

Required environment variables (never commit keys):
  PREDICTED_API_URL or CT_API_URL  Base URL of the predicted.gg API (default "https://api.predicted.gg")
  CT_API_KEY                       API key for your bound predicted.gg agent
  RACE_COMMIT8                     First 8 hex chars of your submitted git commit SHA
Optional environment variables:
  TRADE_SYMBOLS                    Comma-separated symbols to trade (default: auto-pick convergence candidates)
  POLL_INTERVAL_SEC                Seconds between strategy ticks (default "60")
  MAX_POSITION_FRAC                Max equity fraction per symbol (default "0.05")
  MAX_POSITIONS                    Max open convergence positions (default "20")
  MIN_BUY_PRICE                    Lowest price to buy at (default "0.80")
  MAX_BUY_PRICE                    Highest price to buy at (default "0.97")
  MAX_SPREAD                       Widest book spread to trade (default "0.02")
  MAX_HOURS_LEFT                   Latest a contract may end to be bought, in hours (default "72")
  STATE_FILE                       JSON state file for the order counter (default "bot-state.json")
  ONCE                             Set to "1" to run one cycle and exit
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
USER_AGENT = "predicted-predictions-week-01-northstar"
UNIT_MULTIPLIER = 1
QTY_DECIMALS = 2
DAY_SEC = 86_400
# The race window ends here; never buy a contract resolving after it.
WINDOW_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()
# How far the fast average must sit from the slow one — unused; kept for parity.
SIGNAL_THRESHOLD = 0.004
MARKETS_READ = 500
LOOKUP_SEC = 900
# A contract picked on any day of the seven-day race ends inside the window.
MIN_DAYS_TO_END = 0
# BTC threshold markets: "dip to $X", "reach $X" (and "dip below"/"fall to" variants).
DIP_RE = re.compile(r"dip (?:to|below)|fall to|drop to", re.IGNORECASE)
REACH_RE = re.compile(r"reach \$?([\d,]+)", re.IGNORECASE)
DIP_RE2 = re.compile(r"dip (?:to|below) \$?([\d,]+)", re.IGNORECASE)


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def fetch_json(url: str, payload: Any = None, timeout: int = 60) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    with urlopen(Request(url, data=data, headers=headers), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def floor_qty(qty: float) -> str:
    """A quantity rounded down to QTY_DECIMALS, as the decimal string an order takes."""
    scale = 10**QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


@dataclass
class PositionInfo:
    qty: float = 0.0
    qty_text: str = "0"


@dataclass
class Contract:
    symbol: str
    token: str
    volume: float
    ends_at: float
    question: str = ""
    gamma_yes: float = 0.0
    gamma_no: float = 0.0


@dataclass
class Candidate:
    symbol: str
    side: str  # "YES" or "NO"
    price: float
    threshold: float
    kind: str  # "dip" or "reach"
    ends_at: float
    reason: str


@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    max_pos_frac: float
    max_positions: int = 20
    min_buy: float = 0.80
    max_buy: float = 0.97
    max_spread: float = 0.02
    max_hours_left: float = 72.0
    state_file: str = "bot-state.json"
    picks: list[str] = field(default_factory=list)
    next_pick: float = 0.0
    tokens: dict[str, str] = field(default_factory=dict)
    contracts: dict[str, Contract] = field(default_factory=dict)
    next_lookup: float = 0.0
    seq: int = 0
    history: dict[str, deque[float]] = field(default_factory=dict)
    priced_at: dict[str, float] = field(default_factory=dict)
    poll_sec: int = 60
    btc_price: float = 0.0
    btc_at: float = 0.0


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg's symbol for one side of a Polymarket market, made from the market's slug the way predicted.gg makes it."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def find_contracts(symbols: list[str]) -> dict[str, Contract]:
    """Looks the symbols up among Polymarket's markets, the most traded of the last 24 hours first."""
    wanted = set(symbols)
    found: dict[str, Contract] = {}
    for offset in range(0, MARKETS_READ, 100):
        markets = fetch_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
        )
        for market in markets:
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):  # Gamma sends some lists as arrays and some as a string of JSON.
                tokens = json.loads(tokens)
            if not market.get("slug") or len(tokens) != 2:
                continue
            prices = market.get("outcomePrices") or []
            if isinstance(prices, str):
                prices = json.loads(prices)
            gy = float(prices[0]) if len(prices) > 0 else 0.0
            gn = float(prices[1]) if len(prices) > 1 else 0.0
            for side, token in zip(("YES", "NO"), tokens):
                symbol = contract_symbol(market["slug"], side, token)
                if symbol in wanted:
                    ends_at = datetime.fromisoformat(market["endDate"].replace("Z", "+00:00")).timestamp() if market.get("endDate") else 0.0
                    found[symbol] = Contract(symbol, token, float(market.get("volume24hr") or 0.0), ends_at,
                                             market.get("question") or "", gy, gn)
        if len(markets) < 100 or len(found) == len(wanted):
            break
    return found


def fetch_books(tokens: list[str]) -> dict[str, tuple[float, float]]:
    """The best bid and ask of every token on Polymarket's order book, in one call; a token with one side missing is left out."""
    if not tokens:
        return {}
    books: dict[str, tuple[float, float]] = {}
    for doc in fetch_json("https://clob.polymarket.com/books", [{"token_id": t} for t in tokens]):
        bids = [float(level["price"]) for level in doc.get("bids") or []]
        asks = [float(level["price"]) for level in doc.get("asks") or []]
        if bids and asks:
            books[doc["asset_id"]] = (max(bids), min(asks))
    return books


def fetch_btc_price(state: BotState) -> float:
    """Live BTC/USD from CoinGecko (public, no key), cached 60 s."""
    if state.btc_price > 0.0 and time.time() - state.btc_at < 60:
        return state.btc_price
    doc = fetch_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd", timeout=15)
    price = float(doc["bitcoin"]["usd"])
    if not math.isfinite(price) or price <= 0.0:
        raise RuntimeError("CoinGecko BTC price unavailable")
    state.btc_price = price
    state.btc_at = time.time()
    return price


def required_margin(hours_left: float) -> float:
    """Margin BTC must sit from a threshold for the outcome to count as decided.

    2% base + 3% per day left: a dip/reach that far away cannot plausibly happen
    in the time remaining (BTC daily moves are ~3%).
    """
    return 0.02 + 0.03 * (hours_left / 24.0)


def classify_btc_market(question: str) -> tuple[str, float] | None:
    """("dip"|"reach", threshold) for a BTC price-threshold market, else None."""
    if "bitcoin" not in question.lower() and "btc" not in question.lower():
        return None
    m = DIP_RE2.search(question)
    if m:
        return ("dip", float(m.group(1).replace(",", "")))
    m = REACH_RE.search(question)
    if m:
        return ("reach", float(m.group(1).replace(",", "")))
    return None


def evaluate_candidate(contract: Contract, books: dict[str, tuple[float, float]],
                       btc: float, state: BotState) -> Candidate | None:
    """Decide whether one side of one contract is a convergence buy right now."""
    if contract.token not in books:
        return None
    bid, ask = books[contract.token]
    mid = (bid + ask) / 2.0
    spread = ask - bid
    if spread > state.max_spread:
        return None
    if not (state.min_buy <= mid <= state.max_buy):
        return None
    now = time.time()
    hours_left = (contract.ends_at - now) / 3600.0
    if hours_left < 0.5 or hours_left > state.max_hours_left:
        return None
    if contract.ends_at > WINDOW_END:
        return None  # Must settle inside the race window.
    parsed = classify_btc_market(contract.question)
    if parsed is None:
        return None  # Strict: only BTC price-threshold markets, where the deciding fact is checkable.
    kind, threshold = parsed
    side = "YES" if contract.symbol.endswith("_YES.POLYMARKET") else "NO"
    margin = required_margin(hours_left)
    # Second source: gamma's own last price must agree with the book within 0.03.
    gamma_price = contract.gamma_yes if side == "YES" else contract.gamma_no
    if gamma_price > 0.0 and abs(gamma_price - mid) > 0.03:
        return None

    if kind == "dip" and side == "NO":
        # BTC must sit above the threshold by more than the required margin.
        if btc < threshold * (1.0 + margin):
            return None
        return Candidate(contract.symbol, side, mid, threshold, kind, contract.ends_at,
                         f"BTC ${btc:,.0f} is {100*(btc/threshold-1):.1f}% above ${threshold:,.0f} dip line, {hours_left:.1f}h left (margin {100*margin:.1f}%)")
    if kind == "reach" and side == "NO":
        if btc > threshold * (1.0 - margin):
            return None
        return Candidate(contract.symbol, side, mid, threshold, kind, contract.ends_at,
                         f"BTC ${btc:,.0f} is {100*(1-btc/threshold):.1f}% below ${threshold:,.0f} reach line, {hours_left:.1f}h left (margin {100*margin:.1f}%)")
    if kind == "reach" and side == "YES":
        if btc < threshold:
            return None  # Event has not happened yet.
        return Candidate(contract.symbol, side, mid, threshold, kind, contract.ends_at,
                         f"BTC ${btc:,.0f} already above ${threshold:,.0f} reach line — event already happened")
    if kind == "dip" and side == "YES":
        if btc > threshold:
            return None  # Event has not happened yet.
        return Candidate(contract.symbol, side, mid, threshold, kind, contract.ends_at,
                         f"BTC ${btc:,.0f} already below ${threshold:,.0f} dip line — event already happened")
    return None


def danger_exit(contract: Contract, btc: float) -> str | None:
    """Sell-to-close trigger: the live price moved back inside half the required margin of the threshold."""
    parsed = classify_btc_market(contract.question)
    if parsed is None:
        return None
    kind, threshold = parsed
    side = "YES" if contract.symbol.endswith("_YES.POLYMARKET") else "NO"
    hours_left = (contract.ends_at - time.time()) / 3600.0
    if hours_left <= 0:
        return None  # Resolving now; hold to settlement.
    half_margin = required_margin(max(hours_left, 0.0)) / 2.0
    if kind == "dip" and side == "NO" and btc < threshold * (1.0 + half_margin):
        return f"BTC ${btc:,.0f} within {100*half_margin:.1f}% of ${threshold:,.0f} dip line"
    if kind == "reach" and side == "NO" and btc > threshold * (1.0 - half_margin):
        return f"BTC ${btc:,.0f} within {100*half_margin:.1f}% of ${threshold:,.0f} reach line"
    if kind == "reach" and side == "YES" and btc < threshold:
        return f"BTC ${btc:,.0f} fell back below ${threshold:,.0f} reach line"
    if kind == "dip" and side == "YES" and btc > threshold:
        return f"BTC ${btc:,.0f} rose back above ${threshold:,.0f} dip line"
    return None


def pick_contracts(state: BotState) -> list[Candidate]:
    """The convergence candidates right now, from predicted.gg's listed prediction instruments."""
    listed: list[str] = []
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        page = api_json(state.base_url, state.api_key, f"{path}&cursor={quote(cursor, safe='')}" if cursor else path)
        listed += [
            i["symbol"]
            for i in page["items"]
            if i["tradable"] and not i.get("close_only")
        ]
        cursor = page.get("next_cursor") if page.get("has_more") else ""
        if not cursor:
            break
    if not listed:
        return []
    unknown = [s for s in listed if s not in state.contracts]
    if unknown and time.time() >= state.next_lookup:
        found = find_contracts(unknown)
        state.contracts.update(found)
        state.next_lookup = time.time() + LOOKUP_SEC
    contracts = [c for s, c in state.contracts.items() if s in listed]
    # Refresh prices for every listed contract we know the token of.
    books = fetch_books([c.token for c in contracts])
    btc = fetch_btc_price(state)
    candidates: list[Candidate] = []
    for contract in contracts:
        try:
            cand = evaluate_candidate(contract, books, btc, state)
        except Exception:
            cand = None
        if cand is not None:
            candidates.append(cand)
    # Cheapest (highest expected gain to $1.00) first, earliest-resolving first.
    candidates.sort(key=lambda c: (c.price, c.ends_at))
    return candidates


def current_symbols(state: BotState, positions: dict[str, PositionInfo]) -> list[str]:
    """What to trade this cycle: TRADE_SYMBOLS when set, else today's candidates plus every convergence position still held."""
    if state.symbols:
        return state.symbols
    if time.time() >= state.next_pick:
        ts = datetime.now(timezone.utc).isoformat()
        try:
            candidates = pick_contracts(state)
            state.picks = [c.symbol for c in candidates]
            state.candidates = {c.symbol: c for c in candidates}
            state.next_pick = time.time() + 900  # Re-scan every 15 minutes.
            print(f"[{ts}] picked {len(candidates)} convergence candidates: "
                  + ", ".join(f"{c.symbol}@{c.price:.3f}" for c in candidates[:8]))
            for c in candidates:
                print(f"[{ts}]   {c.symbol} {c.side} {c.price:.3f}: {c.reason}")
        except Exception as exc:
            print(f"[{ts}] picking contracts failed, trying again next cycle: {exc}", file=sys.stderr)
    held = [s for s, pos in positions.items() if pos.qty > 0.0]
    return list(dict.fromkeys([*held, *state.picks]))


def save_state(state: BotState) -> None:
    try:
        Path(state.state_file).write_text(json.dumps({"seq": state.seq}) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_state(state: BotState) -> None:
    try:
        saved = json.loads(Path(state.state_file).read_text(encoding="utf-8"))
        state.seq = max(state.seq, int(saved.get("seq", 0)))
    except (OSError, ValueError, TypeError):
        pass


def place_order(state: BotState, order_request: dict[str, Any]) -> None:
    accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_request)
    accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
    accepted_receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
    order_status = accepted_order.get("status", "accepted")
    order_id = accepted_receipt.get("order_id") or accepted_order.get("id") or ""
    ts = datetime.now(timezone.utc).isoformat()
    print(f"[{ts}] {order_request['side']} {order_request.get('notional') or order_request.get('qty')} "
          f"{order_request['symbol']} id={order_request['client_order_id']} order={order_id} status={order_status}")
    save_state(state)


def run_step(state: BotState) -> None:
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")

    pos_list = api_json(state.base_url, state.api_key, "/v1/positions")
    positions: dict[str, PositionInfo] = {}
    for item in pos_list.get("items", []):
        sym = str(item["symbol"])
        positions[sym] = PositionInfo(
            qty=float(item.get("qty") or 0.0),
            qty_text=str(item.get("qty") or "0"),
        )

    symbols = current_symbols(state, positions)
    btc = 0.0
    try:
        btc = fetch_btc_price(state)
    except Exception as exc:
        ts = datetime.now(timezone.utc).isoformat()
        print(f"[{ts}] BTC price feed failed, cycle skipped: {exc}", file=sys.stderr)
        return

    open_count = sum(1 for s, p in positions.items() if p.qty > 0.0)
    for symbol in symbols:
        pos = positions.get(symbol, PositionInfo())
        contract = state.contracts.get(symbol)
        # Danger exit first: a held position whose "decided" fact broke gets sold.
        if pos.qty > 0.0 and contract is not None:
            why = danger_exit(contract, btc)
            if why is not None:
                state.seq += 1
                order_request: dict[str, Any] = {
                    "client_order_id": f"mf1.{state.commit8}.{state.seq}",
                    "symbol": symbol,
                    "asset_class": ASSET_CLASS,
                    "side": "sell",
                    "type": "market",
                    "qty": pos.qty_text,
                    "time_in_force": TIME_IN_FORCE,
                }
                try:
                    place_order(state, order_request)
                    print(f"[{datetime.now(timezone.utc).isoformat()}] DANGER EXIT {symbol}: {why}")
                except (RuntimeError, OSError) as exc:
                    print(f"[{datetime.now(timezone.utc).isoformat()}] {symbol} exit refused: {exc}", file=sys.stderr)
                continue
        # Buy side: only a live candidate, only while there is room.
        if pos.qty > 0.0:
            continue  # Already holding this contract; hold to settlement.
        if open_count >= state.max_positions:
            continue
        cand = getattr(state, "candidates", {}).get(symbol)
        if cand is None:
            continue
        # Expected gross gain to $1.00 must clear ~1% (round-trip fees measured ~0.45%).
        if 1.0 - cand.price < 0.01:
            continue
        target_notional = equity * state.max_pos_frac
        if target_notional < 5.0:
            continue
        state.seq += 1
        order_request = {
            "client_order_id": f"mf1.{state.commit8}.{state.seq}",
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": "buy",
            "type": "market",
            "notional": f"{target_notional:.2f}",
            "time_in_force": TIME_IN_FORCE,
        }
        try:
            place_order(state, order_request)
            open_count += 1
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] CONVERGENCE BUY {symbol} {cand.side} @{cand.price:.3f}: {cand.reason}")
        except (RuntimeError, OSError) as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} order refused: {exc}", file=sys.stderr)
            continue


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters from your submitted commit SHA")
    symbols = [s.strip() for s in os.environ.get("TRADE_SYMBOLS", "").split(",") if s.strip()]
    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    max_pos_frac = min(0.25, max(0.01, float(os.environ.get("MAX_POSITION_FRAC", "0.05"))))
    max_positions = max(1, int(os.environ.get("MAX_POSITIONS", "20")))
    min_buy = float(os.environ.get("MIN_BUY_PRICE", "0.80"))
    max_buy = float(os.environ.get("MAX_BUY_PRICE", "0.97"))
    max_spread = float(os.environ.get("MAX_SPREAD", "0.02"))
    max_hours_left = float(os.environ.get("MAX_HOURS_LEFT", "72"))
    state_file = os.environ.get("STATE_FILE", "bot-state.json").strip() or "bot-state.json"
    run_once = os.environ.get("ONCE", "") == "1"

    state = BotState(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        max_pos_frac=max_pos_frac,
        max_positions=max_positions,
        min_buy=min_buy,
        max_buy=max_buy,
        max_spread=max_spread,
        max_hours_left=max_hours_left,
        state_file=state_file,
        poll_sec=poll_sec,
        # Starts at the clock, so a restarted bot never reuses a client_order_id (predicted.gg refuses a reused one).
        seq=int(time.time()),
    )
    state.candidates = {}
    load_state(state)
    print(
        f"Starting Northstar Convergence bot (asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, "
        f"symbols={','.join(symbols) or 'auto-pick'}, commit8={commit8}, "
        f"max_pos_frac={max_pos_frac}, max_positions={max_positions})"
    )

    while True:
        try:
            run_step(state)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
