"""Live paper trader for matched Polymarket binary contracts."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR
import hashlib
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

if __package__:
    from .bind import API_URL, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic
else:
    from bind import API_URL, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic


D = Decimal
UTC = timezone.utc
NEAR_END = datetime(2027, 1, 3, tzinfo=UTC)
JAN_END = datetime(2027, 2, 1, tzinfo=UTC) - timedelta(seconds=1)
ENTRY_CUTOFF = datetime(2027, 1, 2, 20, tzinfo=UTC)
CATALOG_SECONDS = 900
ORDER_MAX_AGE = 180
COOLDOWN = timedelta(minutes=90)
STOP_COOLDOWN = timedelta(hours=6)
EVENT_CAP = D("0.05")
GROSS_CAP = D("0.55")
MAX_POSITIONS = 14
MAX_OPENS_PER_CYCLE = 4
GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
BINARY_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_]*_(YES|NO)\.POLYMARKET")
COMMIT = re.compile(r"[a-f0-9]{8}")
LOG = logging.getLogger("harbor-bayes")
REQUEST_ERRORS = (OSError, ValueError, HTTPException, DecimalException)
WORKING = {"open", "working", "accepted", "new", "pending", "resting", "partially_filled",
           "pending_cancel", "cancel_pending"}
TERMINAL = {"filled", "canceled", "cancelled", "rejected", "expired"}
# A timeout or conflict can refer to a submission that already reached the venue.
EXPLICIT_REJECTIONS = {400, 401, 403, 404, 405, 410, 413, 415, 422, 429}


def decimal(value):
    number = D(str(value))
    if not number.is_finite():
        raise ValueError("non-finite number")
    return number


def first(row, *keys):
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must have a timezone")
    return parsed.astimezone(UTC)


def contract_symbol(slug: str, side: str, token: str) -> str:
    suffix = f"_{side}.POLYMARKET"
    name = normalized_slug(slug)
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def normalized_slug(slug):
    return re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")


def eligible_instrument(instrument, closing=False):
    symbol = instrument.get("symbol")
    return (
        isinstance(symbol, str) and len(symbol) <= 64
        and BINARY_SYMBOL.fullmatch(symbol) is not None
        and instrument.get("asset_class") == "prediction"
        and instrument.get("instrument_type") == "binary"
        and instrument.get("status") == "active"
        and instrument.get("resolution_status") == "open"
        and instrument.get("tradable") is True
        and (instrument.get("close_only") is False
             or (closing and instrument.get("close_only") is True))
    )


def pages(request, path, key, **params):
    seen = set()
    while True:
        doc = request(f"{path}?{urlencode(params)}")
        if isinstance(doc, list):
            rows, more, cursor = doc, False, None
        elif isinstance(doc, dict):
            container = doc.get("data", doc)
            if isinstance(container, list):
                rows = container
            else:
                if not isinstance(container, dict):
                    raise ValueError(f"invalid {key} response")
                rows = first(container, key, "items", "results")
            if not isinstance(rows, list):
                raise ValueError(f"missing {key} list")
            page = doc.get("pagination", doc)
            if isinstance(container, dict):
                page = container.get("pagination", page if page is not doc else container)
                if page is container and "has_more" not in page:
                    page = doc
            more = page.get("has_more", False)
            cursor = page.get("next_cursor")
            if not isinstance(more, bool):
                raise ValueError(f"invalid {key} pagination flag")
        else:
            raise ValueError(f"invalid {key} response")
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError(f"invalid {key} row")
        yield from rows
        if not more:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError(f"missing or repeated {key} cursor")
        seen.add(cursor)
        params["cursor"] = cursor


def discover_instruments(request):
    instruments = {}
    duplicates = set()
    for row in pages(request, "/v1/instruments", "instruments",
                     asset_class="prediction", resolution_status="open", limit=200):
        symbol = row.get("symbol")
        if isinstance(symbol, str):
            if symbol in instruments:
                duplicates.add(symbol)
            instruments[symbol] = row
    return {symbol: row for symbol, row in instruments.items() if symbol not in duplicates}


def fetch_markets():
    markets = []
    for offset in range(0, 1000, 100):
        query = f"active=true&closed=false&order=volume24hr&ascending=false&limit=100&offset={offset}"
        page = api_json(GAMMA_URL, None, f"/markets?{query}")
        if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
            raise ValueError("invalid Polymarket market page")
        markets.extend(page[:100])
        if len(page) < 100:
            break
    return markets


def array(value):
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, list) else []


@dataclass(frozen=True)
class Contract:
    symbol: str
    token: str
    event_id: str
    end: datetime
    volume: Decimal
    liquidity: Decimal
    gamma_event_key: str = ""
    slug: str = ""

    @property
    def event_keys(self):
        return {self.event_id, self.gamma_event_key} - {""}


def match_contracts(instruments, markets):
    matches = {}
    ambiguous = set()
    tokens_seen = set()
    token_counts = {}
    slug_counts = {}
    # Count every source occurrence, even rows later excluded for disputes.
    for market in markets:
        if isinstance(market.get("slug"), str):
            name = normalized_slug(market["slug"])
            slug_counts[name] = slug_counts.get(name, 0) + 1
        try:
            ids = set(str(token) for key in ("clobTokenIds", "positionIds")
                      for token in array(market.get(key)) if isinstance(token, (str, int)))
        except ValueError:
            continue
        for token in ids:
            token_counts[token] = token_counts.get(token, 0) + 1
    for market in markets:
        slug = market.get("slug")
        if not isinstance(slug, str) or slug_counts[normalized_slug(slug)] != 1:
            continue
        try:
            outcomes = array(market.get("outcomes"))
            if len(outcomes) != 2 or {str(side).upper() for side in outcomes} != {"YES", "NO"}:
                continue
            token_lists = [array(market[key]) for key in ("clobTokenIds", "positionIds")
                           if market.get(key) is not None]
            if not token_lists or any(
                len(tokens) != 2 or not all(type(token) in (str, int) and str(token).strip()
                                            for token in tokens)
                for tokens in token_lists
            ):
                continue
            token_lists = [list(map(str, tokens)) for tokens in token_lists]
            tokens = token_lists[0]
            if tokens[0] == tokens[1] or any(other != tokens for other in token_lists):
                continue
            pairs = zip((str(side).upper() for side in outcomes), tokens)
            events = market.get("events") or []
            event_ids = {str(event["id"]) for event in events
                         if isinstance(event, dict) and event.get("id")}
            if market.get("eventId"):
                event_ids.add(str(market["eventId"]))
            end_value = first(market, "endDate", "endDateIso")
            end = timestamp(end_value) if isinstance(end_value, str) else None
            volume = decimal(first(market, "volume24hr", "volume24Hr") or 0)
            liquidity = decimal(first(market, "liquidity", "liquidityNum") or 0)
        except (ValueError, DecimalException, TypeError):
            continue
        resolution = str(market.get("resolutionStatus", "")).lower()
        oracle = re.findall(
            r"[a-z]+",
            f"{market.get('umaResolutionStatuses', '')} {market.get('umaResolutionStatus', '')}".lower(),
        )
        blocked = (
            market.get("active") is not True or market.get("closed") is not False
            or market.get("archived") is True or market.get("disputed") is True
            or market.get("acceptingOrders") is False or market.get("enableOrderBook") is False
            or resolution not in ("", "open", "active", "unresolved", "none")
            or any(word.startswith(("disput", "resolv", "propos", "challeng")) for word in oracle)
            or len(event_ids) > 1 or end is None
        )
        for side, token in sorted(pairs):
            symbol = contract_symbol(slug, side, token)
            row = instruments.get(symbol)
            if row is None or not eligible_instrument(row, closing=True):
                continue
            if blocked or token_counts.get(token, 0) != 1:
                ambiguous.add(symbol)
                continue
            native_token = first(row, "token_id", "polymarket_token_id", "position_id")
            if native_token is not None and str(native_token) != token:
                continue
            event_id = str(row.get("event_id") or next(iter(event_ids), ""))
            gamma_key = (
                "gamma:event:" + next(iter(event_ids)) if event_ids else
                "gamma:condition:" + str(market["conditionId"]).lower() if market.get("conditionId") else
                "gamma:slug:" + re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")
            )
            if symbol in matches or token in tokens_seen:
                ambiguous.add(symbol)
            tokens_seen.add(token)
            matches[symbol] = Contract(symbol, token, event_id, end, volume, liquidity, gamma_key, slug)
    return {symbol: contract for symbol, contract in matches.items() if symbol not in ambiguous}


@dataclass(frozen=True)
class Book:
    bid: Decimal
    ask: Decimal | None

    @property
    def mid(self):
        return (self.bid + self.ask) / 2 if self.ask is not None else self.bid


def fetch_books(contracts):
    tokens = sorted({contract.token for contract in contracts.values()})
    books = {}
    for offset in range(0, len(tokens), 50):
        batch = tokens[offset:offset + 50]
        rows = api_json(CLOB_URL, None, "/books", [{"token_id": token} for token in batch])
        if not isinstance(rows, list):
            raise ValueError("invalid order book response")
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            token = str(first(row, "asset_id", "token_id", "position_id"))
            if token not in batch:
                continue
            if token in seen:
                books.pop(token, None)
                continue
            seen.add(token)
            if not row.get("bids"):
                continue
            try:
                bid = max(decimal(level["price"]) for level in row["bids"])
                ask = min((decimal(level["price"]) for level in row.get("asks") or []), default=None)
            except (ValueError, DecimalException, KeyError, TypeError):
                continue
            if 0 < bid <= 1 and (ask is None or bid <= ask <= 1):
                books[token] = Book(bid, ask)
    return {symbol: books[contract.token] for symbol, contract in contracts.items()
            if contract.token in books}

def entry_score(contract, book, now):
    if book.ask is None:
        return None
    spread = book.ask - book.bid
    edge = 1 - book.ask
    if not (
        now < contract.end and D(".86") <= book.ask <= D(".988")
        and 0 <= spread <= D(".025") and edge >= D(".012")
        and (contract.volume >= 5000 or contract.liquidity >= 10000)
    ):
        return None
    days = D(str((contract.end - now).total_seconds())) / 86400
    return edge / max(D(1), days).sqrt() - D("1.5") * spread


def ranked_entries(contracts, books, instruments, blocked_events, now):
    ranked = []
    for symbol, contract in contracts.items():
        if (symbol not in books or contract.event_keys & blocked_events
                or not eligible_instrument(instruments[symbol])):
            continue
        score = entry_score(contract, books[symbol], now)
        if score is not None:
            ranked.append((contract, score))
    for end in (NEAR_END, JAN_END):
        subset = [item for item in ranked if item[0].end <= end]
        if len({contract.gamma_event_key or contract.event_id for contract, _ in subset}) >= 10:
            ranked = subset
            break
    return [contract for contract, _ in sorted(ranked, key=lambda item: (-item[1], item[0].symbol))]


def exit_reason(instrument, book, entry):
    if book.bid >= D(".994"):
        return "take_profit"
    if entry is not None and book.mid <= entry - D(".08"):
        return "stop_loss"
    if instrument["close_only"]:
        if entry is not None and book.mid <= entry - D(".05"):
            return "stop_loss"
        if book.bid >= D(".95"):
            return "close_only"
    return None


def step_round(value, increment, rounding):
    if increment <= 0:
        raise ValueError("increment must be positive")
    return (value / increment).to_integral_value(rounding=rounding) * increment


def limit_price(instrument, touch, buying):
    tick = decimal(instrument.get("price_increment"))
    floor = step_round(D(".001"), tick, ROUND_CEILING)
    ceiling = step_round(D(".999"), tick, ROUND_FLOOR)
    if floor > ceiling:
        raise ValueError("no legal limit price")
    price = step_round(touch, tick, ROUND_CEILING if buying else ROUND_FLOOR)
    # Keep the limit executable at the observed touch, or skip the order.
    price = max(floor, price) if buying else min(ceiling, price)
    if not floor <= price <= ceiling:
        raise ValueError("touch cannot be crossed within the legal limit prices")
    return price


def order_qty(instrument, target, closing=False):
    if closing:
        return target if target > 0 else None
    qty = step_round(target, decimal(instrument.get("qty_increment")), ROUND_FLOOR)
    minimum = max(D(5), decimal(instrument.get("min_qty")))
    return qty if qty >= minimum else None


@dataclass(frozen=True)
class Position:
    qty: Decimal
    entry: Decimal | None
    mark: Decimal | None
    event_id: str


def read_positions(request):
    positions = {}
    for row in pages(request, "/v1/positions", "positions", limit=200):
        qty = decimal(first(row, "qty", "quantity", "position_qty", "net_qty"))
        if not qty:
            continue
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol or symbol in positions:
            raise ValueError("invalid or duplicate position symbol")
        if str(row.get("side", "")).lower() == "short":
            qty = -abs(qty)
        entry = first(row, "avg_cost", "avg_cost_basis", "avg_entry_price", "avg_price", "average_price", "entry_price")
        mark = first(row, "mark_price", "market_price", "current_price")
        average = decimal(entry) if entry is not None else None
        mark = decimal(mark) if mark is not None else None
        positions[symbol] = Position(qty, average if average and 0 < average <= 1 else None,
                                     mark if mark is not None and 0 <= mark <= 1 else None,
                                     str(row.get("event_id") or ""))
    return positions


def read_account(request):
    row = request("/v1/account")
    if isinstance(row, dict):
        row = row.get("data", row)
    if isinstance(row, dict):
        row = row.get("account", row)
    if not isinstance(row, dict):
        raise ValueError("invalid account response")
    equity = decimal(first(row, "equity", "equity_usd", "net_liquidation_value", "portfolio_value"))
    # Only use fields that represent cash available for new orders, or plain cash.
    cash = decimal(first(row, "available_cash", "available_cash_usd", "cash_available", "cash", "cash_usd"))
    return equity, max(D(0), cash)


def portfolio_exposure(positions, contracts, instruments, books, state, working=()):
    gross = D(0)
    reserved = D(0)
    events = set()
    symbols = set(positions)
    incomplete = False
    for symbol, position in positions.items():
        contract = contracts.get(symbol)
        instrument = instruments.get(symbol, {})
        event_id = (contract.event_id if contract else
                    str(instrument.get("event_id") or position.event_id or state["events"].get(symbol, "")))
        gamma_key = (contract.gamma_event_key if contract else
                     state["market_links"].get(symbol, {}).get("gamma_event_key"))
        if (not (event_id or gamma_key) or position.qty < 0 or not BINARY_SYMBOL.fullmatch(symbol)
                or (not contract and not gamma_key)):
            incomplete = True
        events.update({event_id, position.event_id, gamma_key} - {"", None})
        mark = position.mark
        if symbol in books and books[symbol].ask is not None:
            mark = max(mark or D(0), books[symbol].ask)
        gross += abs(position.qty) * max(D(state["entry_prices"].get(symbol, "0")),
                                        mark if mark is not None else D(1))
    pending = state["pending"]
    for order in [*working, *pending.values()]:
        if order.get("side", "").lower() != "buy":
            continue
        symbol = order.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("working buy has no symbol")
        symbols.add(symbol)
        contract = contracts.get(symbol)
        link = state["market_links"].get(symbol, {})
        if contract:
            events.update(contract.event_keys)
        event_id = (order.get("event_id") or instruments.get(symbol, {}).get("event_id")
                    or link.get("event_id"))
        gamma_key = order.get("gamma_event_key") or link.get("gamma_event_key")
        events.update(str(key) for key in (event_id, gamma_key) if key)
        if not contract and not gamma_key and (
            BINARY_SYMBOL.fullmatch(symbol) or order.get("asset_class") in (None, "prediction")
        ):
            incomplete = True
        client_id = order.get("client_order_id")
        if client_id in pending and order is not pending[client_id]:
            continue
        qty = decimal(first(order, "remaining_qty", "leaves_qty", "qty", "quantity"))
        price = decimal(first(order, "limit_price", "price"))
        if qty < 0 or price <= 0:
            raise ValueError("invalid working buy notional")
        cost = qty * price
        gross += cost
        reserved += cost
    return gross, reserved, events, symbols, incomplete


def sized_entry(equity, cash, gross, instrument, contract, book, now):
    price = limit_price(instrument, book.ask, buying=True)
    if price > D(".988") or price - book.bid > D(".025"):
        return None
    allocation = D(".048")
    if contract.end - now > timedelta(days=7):
        allocation -= D(".006")
    if book.ask < D(".91"):
        allocation -= D(".004")
    budget = min(equity * allocation, equity * EVENT_CAP, equity * GROSS_CAP - gross, cash)
    if budget <= 0:
        return None
    qty = order_qty(instrument, budget / price)
    return (qty, price) if qty is not None else None


def fresh_state():
    return {"seq": 0, "pending": {}, "entry_prices": {}, "events": {}, "market_links": {},
            "cooldown": {}, "daily": {}}


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh_state()
    if isinstance(state, dict):
        state.setdefault("market_links", {})
    if (not isinstance(state, dict) or type(state.get("seq")) is not int
            or state["seq"] < 0 or any(not isinstance(state.get(key), dict)
                                      for key in fresh_state() if key != "seq")):
        raise ValueError("invalid state file")
    return state


@contextmanager
def state_lock(path):
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock inode in place so contenders always lock the same file.
    with lock_path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("could not lock the state file; another daemon may own it") from exc
        yield


def update_drawdown(state, equity, now):
    day = now.date().isoformat()
    daily = state["daily"]
    if daily.get("day") != day:
        daily = {"day": day, "peak": str(max(equity, D(0))), "halted": equity <= 0}
        state["daily"] = daily
    peak = max(D(daily["peak"]), equity)
    daily["peak"] = str(peak)
    if equity <= 0 or equity <= peak * D(".975"):
        daily["halted"] = True
    return daily["halted"]


def entries_allowed(state, now):
    return now < ENTRY_CUTOFF and not state["daily"].get("halted", False)


def record_cooldown(state, event_id, reason, now):
    duration = STOP_COOLDOWN if reason == "stop_loss" else COOLDOWN
    expiry = now + duration
    previous = state["cooldown"].get(event_id)
    if previous is None or expiry > timestamp(previous):
        state["cooldown"][event_id] = expiry.isoformat()


def order_row(doc):
    row = doc.get("order", doc)
    if not isinstance(row, dict):
        raise ValueError("invalid order row")
    return row


def exact_order(request, client_id):
    found = []
    for item in pages(request, "/v1/orders", "orders", client_order_id=client_id, limit=200):
        row = order_row(item)
        if row.get("client_order_id") == client_id:
            found.append(row)
    if len(found) > 1:
        raise ValueError("multiple orders share the pending client_order_id")
    return found[0] if found else None


def order_status(row):
    return str(row.get("status", "")).lower().replace("-", "_")


def working_orders(request):
    return [row for item in pages(request, "/v1/orders", "orders", limit=200)
            if order_status(row := order_row(item)) in WORKING]


def market_link(contract):
    return {"token_id": contract.token, "gamma_event_key": contract.gamma_event_key,
            "event_id": contract.event_id, "slug": contract.slug, "end": contract.end.isoformat()}


def held_matches(instruments, catalog, links, positions):
    slugs = {normalized_slug(market["slug"]) for market in catalog if isinstance(market.get("slug"), str)}
    tokens = set()
    for market in catalog:
        for key in ("clobTokenIds", "positionIds"):
            try:
                tokens.update(str(token) for token in array(market.get(key)))
            except ValueError:
                continue
    matches = {}
    for symbol in positions:
        link = links.get(symbol)
        row = instruments.get(symbol, {})
        if (not link or not eligible_instrument(row, closing=True)
                or normalized_slug(link["slug"]) in slugs or link["token_id"] in tokens):
            continue
        side = BINARY_SYMBOL.fullmatch(symbol).group(1)
        if contract_symbol(link["slug"], side, link["token_id"]) == symbol:
            matches[symbol] = Contract(symbol, link["token_id"], link["event_id"],
                                       timestamp(link["end"]), D(0), D(0),
                                       link["gamma_event_key"], link["slug"])
    return matches


class Trader:
    def __init__(self, request, state_path, state, commit, clock=None):
        if not COMMIT.fullmatch(commit):
            raise ValueError("RACE_COMMIT8 must contain 8 lowercase hexadecimal characters")
        self.request = request
        self.path = state_path
        self.state = state
        self.commit = commit
        self.clock = clock or (lambda: datetime.now(UTC))
        self.catalog = []
        self.refresh_at = 0

    def save(self):
        write_json_atomic(self.path, self.state)

    def submit(self, contract, instruments, contracts, books, qty, price, now,
               position=None, reason="entry"):
        symbol = contract.symbol
        instrument = instruments.get(symbol, {})
        buying = position is None
        if any(order["symbol"] == symbol for order in self.state["pending"].values()):
            raise RuntimeError("symbol already has a pending submission")
        if buying and not entries_allowed(self.state, now):
            return False
        next_seq = self.state["seq"] + 1
        client_id = f"mf1.{self.commit}.{next_seq}"
        payload = {
            "symbol": symbol, "asset_class": "prediction", "side": "buy" if buying else "sell",
            "qty": format(qty, "f"), "limit_price": format(price, "f"), "type": "limit",
            "time_in_force": "gtc", "client_order_id": client_id,
        }
        pending = {
            **payload, "event_id": contract.event_id, "gamma_event_key": contract.gamma_event_key,
            "submitted": now.isoformat(),
            "previous_qty": str(position.qty if position else D(0)), "reason": reason,
        }
        # Keep this guard explicit so it also runs under python -O.
        if (payload["asset_class"] != "prediction" or instrument.get("symbol") != symbol
                or not eligible_instrument(instrument, closing=not buying)
                or contracts.get(symbol) != contract or symbol not in books
                or qty <= 0 or (position is not None and qty != position.qty)):
            raise AssertionError("unsafe order refused by the binary prediction purity guard")
        touch = books[symbol].ask if buying else books[symbol].bid
        if (touch is None or price != limit_price(instrument, touch, buying)
                or (buying and qty != order_qty(instrument, qty))):
            raise AssertionError("unsafe order quantity or limit price")
        if buying:
            try:
                fresh = self.request(f"/v1/instruments/{quote(symbol, safe='')}")
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                if exc.fp is not None:
                    exc.close()
                return False
            if isinstance(fresh, dict):
                fresh = fresh.get("data", fresh)
            if isinstance(fresh, dict):
                fresh = fresh.get("instrument", fresh)
            if (not isinstance(fresh, dict) or fresh.get("symbol") != symbol
                    or not eligible_instrument(fresh)
                    or (fresh.get("event_id") is not None
                        and str(fresh["event_id"]) != str(instrument.get("event_id")))):
                return False
            try:
                if price != limit_price(fresh, touch, buying=True) or qty != order_qty(fresh, qty):
                    return False
            except (ValueError, DecimalException):
                return False
            now = max(now, self.clock())
            if not entries_allowed(self.state, now) or now >= contract.end:
                return False
            pending["submitted"] = now.isoformat()
        self.state["seq"] = next_seq
        self.state["pending"][client_id] = pending
        self.state["market_links"][symbol] = market_link(contract)
        self.save()
        try:
            response = self.request("/v1/orders", payload, method="POST")
            row = order_row(unwrap_order_accepted(response))
            if row.get("client_order_id", client_id) != client_id or row.get("symbol", symbol) != symbol:
                raise ValueError("order acknowledgement did not match")
            if str(row.get("status", "")).lower() == "rejected":
                raise ValueError("order response requires reconciliation")
        except HTTPError as exc:
            if exc.fp is not None:
                exc.close()
            if exc.code in EXPLICIT_REJECTIONS:
                del self.state["pending"][client_id]
                self.save()
                LOG.warning("Order %s rejected (%s)", client_id, describe_http_error(exc))
                return False
            LOG.warning("Order %s awaiting reconciliation (%s)", client_id, describe_http_error(exc))
            return True
        except REQUEST_ERRORS as exc:
            LOG.warning("Order %s awaiting reconciliation (%s)", client_id, describe_http_error(exc))
            return True
        if buying:
            for key in contract.event_keys:
                record_cooldown(self.state, key, reason, now)
        self.save()
        LOG.info("Order %s accepted for %s", client_id, symbol)
        return True

    def poll_orders(self):
        terminal = {}
        for client_id, pending in self.state["pending"].items():
            try:
                row = exact_order(self.request, client_id)
                if row is None:
                    LOG.warning("Order %s is still awaiting exact reconciliation", client_id)
                    continue
                if (row.get("symbol") != pending["symbol"]
                        or str(row.get("side", "")).lower() != pending["side"]):
                    raise ValueError("reconciled order did not match submitted symbol and side")
                for field, alias in (("qty", "quantity"), ("limit_price", "price")):
                    value = first(row, field, alias)
                    if value is not None and decimal(value) != D(pending[field]):
                        raise ValueError("reconciled order did not match submitted quantity or price")
                status = order_status(row)
                if status in TERMINAL:
                    terminal[client_id] = (row, status)
            except REQUEST_ERRORS as exc:
                if isinstance(exc, HTTPError) and exc.fp is not None:
                    exc.close()
                LOG.warning("Order %s reconciliation deferred (%s)", client_id, describe_http_error(exc))
        return terminal

    def cancel_working(self, working, now, contracts, instruments, attempted):
        for row in working:
            order_id = first(row, "order_id", "id")
            client_id = row.get("client_order_id")
            pending = self.state["pending"].get(client_id)
            symbol = row.get("symbol")
            contract = contracts.get(symbol)
            end = (contract.end.isoformat() if contract else
                   self.state["market_links"].get(symbol, {}).get("end"))
            end = (end or first(row, "endDate", "end_date", "end_at")
                   or first(instruments.get(symbol, {}), "endDate", "end_date", "end_at"))
            try:
                stale = pending and (now - timestamp(pending["submitted"])).total_seconds() >= ORDER_MAX_AGE
                cancel_buy = str(row.get("side", "")).lower() == "buy" and (
                    not entries_allowed(self.state, now) or (isinstance(end, str) and now >= timestamp(end))
                )
                if not (stale or cancel_buy):
                    continue
                if not isinstance(order_id, (str, int)) or not str(order_id):
                    raise ValueError("working order has no venue ID")
                if order_id in attempted:
                    continue
                attempted.add(order_id)
                self.request(f"/v1/orders/{quote(str(order_id), safe='')}", method="DELETE")
                LOG.info("Requested cancellation for working order %s", order_id)
            except REQUEST_ERRORS as exc:
                if isinstance(exc, HTTPError) and exc.fp is not None:
                    exc.close()
                LOG.warning("Working order cancellation deferred (%s)", describe_http_error(exc))

    def reconcile_positions(self, terminal, positions, now):
        for client_id, (row, status) in terminal.items():
            pending = self.state["pending"][client_id]
            requested = D(pending["qty"])
            filled_qty = first(row, "filled_qty", "filled_quantity", "executed_qty", "qty_filled")
            if status == "filled":
                filled = requested if filled_qty is None else decimal(filled_qty)
                if filled != requested:
                    continue
            elif status == "rejected":
                filled = D(0)
            elif filled_qty is not None:
                filled = decimal(filled_qty)
            else:
                # A canceled or expired order can have fills in flight.
                continue
            if not 0 <= filled <= requested:
                continue
            symbol = pending["symbol"]
            position = positions.get(symbol)
            actual = position.qty if position else D(0)
            buying = pending["side"] == "buy"
            previous = D(pending["previous_qty"])
            expected = previous + filled if buying else previous - filled
            # Keep the reservation if the position snapshot has yet to reflect a fill.
            if (buying and actual < expected) or (not buying and actual > expected):
                continue
            if filled > 0:
                for key in {pending["event_id"], pending.get("gamma_event_key")} - {"", None}:
                    record_cooldown(self.state, key, pending["reason"], now)
                if buying and position and position.entry is None:
                    average = first(row, "avg_fill_price", "average_fill_price", "filled_avg_price")
                    self.state["entry_prices"][symbol] = str(
                        decimal(average) if average is not None else D(pending["limit_price"])
                    )
            del self.state["pending"][client_id]

    def cycle(self):
        # Read terminal orders before positions so the position read can reflect their fills.
        now = self.clock()
        equity, cash = read_account(self.request)
        update_drawdown(self.state, equity, now)
        self.save()
        working = working_orders(self.request)
        attempted = set()
        self.cancel_working(working, self.clock(), {}, {}, attempted)
        terminal = self.poll_orders()
        positions = read_positions(self.request)
        self.reconcile_positions(terminal, positions, now)
        self.save()

        instruments = discover_instruments(self.request)
        if time.monotonic() >= self.refresh_at:
            started = time.monotonic()
            self.catalog = fetch_markets()
            self.refresh_at = started + CATALOG_SECONDS
        contracts = match_contracts(instruments, self.catalog)
        held = held_matches(instruments, self.catalog, self.state["market_links"], positions)
        quoted_contracts = {**held, **contracts}
        venue_symbols = {row.get("symbol") for row in working}
        for symbol in (positions.keys() | venue_symbols) & contracts.keys():
            self.state["market_links"][symbol] = market_link(contracts[symbol])
        self.cancel_working(working, self.clock(), contracts, instruments, attempted)
        for symbol, position in positions.items():
            if position.entry is not None:
                self.state["entry_prices"][symbol] = str(position.entry)
            if symbol in contracts:
                self.state["events"][symbol] = contracts[symbol].event_id
        pending_symbols = {order["symbol"] for order in self.state["pending"].values()}
        for key in ("entry_prices", "events", "market_links"):
            for symbol in self.state[key].keys() - positions.keys() - pending_symbols:
                if key != "market_links" or symbol not in venue_symbols:
                    del self.state[key][symbol]
        for event, expiry in list(self.state["cooldown"].items()):
            if timestamp(expiry) <= now:
                del self.state["cooldown"][event]
        self.save()
        books = fetch_books(quoted_contracts)
        working_sells = {row.get("symbol") for row in working if str(row.get("side", "")).lower() == "sell"}

        for symbol, position in positions.items():
            if (position.qty <= 0 or symbol in pending_symbols or symbol in working_sells
                    or symbol not in quoted_contracts or symbol not in books):
                continue
            stored_entry = self.state["entry_prices"].get(symbol)
            entry = decimal(stored_entry) if stored_entry else None
            reason = exit_reason(instruments[symbol], books[symbol], entry)
            if reason is None:
                continue
            try:
                price = limit_price(instruments[symbol], books[symbol].bid, buying=False)
            except (ValueError, DecimalException):
                continue
            qty = order_qty(instruments[symbol], position.qty, closing=True)
            self.submit(quoted_contracts[symbol], instruments, quoted_contracts, books, qty, price,
                        self.clock(), position=position, reason=reason)

        now = self.clock()
        if not entries_allowed(self.state, now):
            return
        gross, reserved, events, occupied, incomplete = portfolio_exposure(
            positions, quoted_contracts, instruments, books, self.state, working
        )
        if incomplete:
            LOG.warning("New entries paused because existing positions cannot be safely classified")
            return
        cash = max(D(0), cash - reserved)
        events.update(self.state["cooldown"])
        opened = 0
        for contract in ranked_entries(contracts, books, instruments, events, now):
            if opened >= MAX_OPENS_PER_CYCLE or len(occupied) >= MAX_POSITIONS:
                break
            if contract.event_keys & events or contract.symbol in occupied:
                continue
            order_time = self.clock()
            if not entries_allowed(self.state, order_time):
                break
            if order_time >= contract.end:
                continue
            try:
                sized = sized_entry(equity, cash, gross, instruments[contract.symbol],
                                    contract, books[contract.symbol], order_time)
            except (ValueError, DecimalException):
                continue
            if sized is None:
                continue
            qty, price = sized
            if self.submit(contract, instruments, contracts, books, qty, price, order_time):
                cash -= qty * price
                gross += qty * price
                events.update(contract.event_keys)
                occupied.add(contract.symbol)
                opened += 1


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        interval = int(os.environ.get("POLL_INTERVAL_SEC", "60"))
        if not 10 <= interval <= 300:
            raise ValueError("POLL_INTERVAL_SEC must be an integer in 10..300")
        commit = required_env("RACE_COMMIT8")
        if not COMMIT.fullmatch(commit):
            raise ValueError("RACE_COMMIT8 must contain 8 lowercase hexadecimal characters")
        key = required_env("PREDICTED_API_KEY", "CT_API_KEY")
        path = Path(os.environ.get("STATE_FILE", "bot-state.json")).resolve()
        once = os.environ.get("ONCE") == "1"
    except ValueError as exc:
        if "invalid literal" in str(exc):
            LOG.error("POLL_INTERVAL_SEC must be an integer in 10..300")
        else:
            LOG.error("%s", exc)
        return 1

    def request(endpoint, payload=None, method=None):
        return api_json(API_URL, key, endpoint, payload, method)

    try:
        with state_lock(path):
            trader = Trader(request, path, load_state(path), commit)
            while True:
                started = time.monotonic()
                try:
                    trader.cycle()
                except REQUEST_ERRORS as exc:
                    if isinstance(exc, HTTPError) and exc.fp is not None:
                        exc.close()
                    LOG.error("Cycle failed (%s)", describe_http_error(exc))
                    if once:
                        return 1
                if once:
                    return 0
                time.sleep(max(0, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError, ValueError) as exc:
        LOG.error("Trader stopped (%s)", describe_http_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
