import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from python import bind
from python import main as bot


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)
YES = "EXAMPLE_YES.POLYMARKET"
NO = "EXAMPLE_NO.POLYMARKET"


def instrument(symbol=YES, **fields):
    return {
        "symbol": symbol, "asset_class": "prediction", "instrument_type": "binary",
        "status": "active", "resolution_status": "open", "tradable": True,
        "close_only": False, "event_id": "example", "qty_increment": ".25",
        "min_qty": "5", "price_increment": ".001", **fields,
    }


def contract(symbol=YES, event="example", days=2, volume="6000", liquidity="0", token="1"):
    return bot.Contract(symbol, token, event, NOW + timedelta(days=days), D(volume), D(liquidity), f"gamma:event:{event}", "example")


def book(bid=".90", ask=".91"):
    return bot.Book(D(bid), D(ask))


def fixture_directory(test):
    # The fixtures contain no credentials. Use ordinary directory permissions
    # so restricted Windows test runners can access them on Python 3.13.
    directory = Path(tempfile.gettempdir()) / f"harbor-bayes-test-{uuid4().hex}"
    directory.mkdir()
    test.addCleanup(shutil.rmtree, directory)
    return directory


class MarketTests(unittest.TestCase):
    def test_purity(self):
        for row in (
            instrument("BTC-USD"), instrument("BTC-PERP.HYPERLIQUID"),
            instrument(asset_class="crypto"), instrument(instrument_type="future"),
            instrument(resolution_status="resolved"), instrument(status="halted"),
            instrument(tradable="true"), instrument(close_only=True),
        ):
            with self.subTest(row=row):
                self.assertFalse(bot.eligible_instrument(row))
        self.assertTrue(bot.eligible_instrument(instrument()))
        self.assertTrue(bot.eligible_instrument(instrument(close_only=True), closing=True))
        self.assertFalse(bot.eligible_instrument(instrument(close_only=True, tradable=False), closing=True))

    def test_exact_symbols(self):
        self.assertEqual(bot.contract_symbol("my-market's slug!", "YES", "1"),
                         "MY_MARKET_S_SLUG_YES.POLYMARKET")
        slug = "a" * 90
        digest = hashlib.sha256(("A" * 90 + ":123").encode()).hexdigest()[:8].upper()
        suffix = "_NO.POLYMARKET"
        expected = "A" * (64 - len(suffix) - 9) + "_" + digest + suffix
        self.assertEqual(bot.contract_symbol(slug, "NO", "123"), expected)
        self.assertEqual(len(expected), 64)
        self.assertNotEqual(bot.contract_symbol(slug, "NO", "124"), expected)

    def test_instrument_pagination_and_duplicates(self):
        def request(path):
            self.assertIn("asset_class=prediction&resolution_status=open&limit=200", path)
            if "cursor=two" in path:
                return {"instruments": [instrument(NO), instrument("UNIQUE_NO.POLYMARKET")],
                        "has_more": False}
            return {"data": {"items": [instrument(), instrument(NO)]},
                    "pagination": {"has_more": True, "next_cursor": "two"}}

        self.assertEqual(set(bot.discover_instruments(request)), {YES, "UNIQUE_NO.POLYMARKET"})

    def test_market_pagination_and_book_batches(self):
        with patch.object(bot, "api_json", return_value=[{}] * 100) as get:
            self.assertEqual(len(bot.fetch_markets()), 1000)
        self.assertEqual(get.call_count, 10)
        self.assertTrue(get.call_args.args[2].endswith("offset=900"))

        contracts = {str(index): contract(token=str(index)) for index in range(51)}

        def batch(base, key, path, payload):
            self.assertEqual((base, key, path), (bot.CLOB_URL, None, "/books"))
            return [
                {"asset_id": item["token_id"], "bids": [{"price": ".89"}, {"price": ".90"}],
                 "asks": [{"price": ".94"}, {"price": ".91"}] if item["token_id"] != "1" else []}
                for item in payload
            ]

        with patch.object(bot, "api_json", side_effect=batch) as fetch:
            books = bot.fetch_books(contracts)
        self.assertEqual([len(call.args[3]) for call in fetch.call_args_list], [50, 1])
        self.assertEqual(books["2"], book())
        self.assertIsNone(books["1"].ask)
        self.assertIsNone(bot.entry_score(contract(), books["1"], NOW))

    def test_matching_rejects_ambiguous_disputed_and_wrong_token(self):
        catalog_row = {"slug": "example", "active": True, "closed": False,
                       "outcomes": '["No", "Yes"]', "positionIds": ["2", "1"],
                       "endDate": "2026-12-29T00:00:00Z", "volume24hr": "6000",
                       "umaResolutionStatus": "unresolved"}
        instruments = {YES: instrument(token_id="1"), NO: instrument(NO, token_id="2")}
        matches = bot.match_contracts(instruments, [catalog_row])
        self.assertEqual({symbol: item.token for symbol, item in matches.items()}, {YES: "1", NO: "2"})
        no_token_ids = {YES: instrument(event_id="venue-yes"), NO: instrument(NO, event_id="venue-no")}
        dual = dict(catalog_row, clobTokenIds='["2", "1"]', eventId="gamma-42")
        matches = bot.match_contracts(no_token_ids, [dual])
        self.assertEqual(set(matches), {YES, NO})
        self.assertEqual(matches[YES].gamma_event_key, matches[NO].gamma_event_key)
        for blocked in ({"venue-no"}, {matches[YES].gamma_event_key}):
            candidates = bot.ranked_entries(matches, {NO: book()}, no_token_ids, blocked, NOW)
            self.assertEqual(candidates, [])
        self.assertEqual(bot.match_contracts(no_token_ids, [dict(dual, clobTokenIds=["1", "2"])]), {})
        for rows in (
            [dict(catalog_row, umaResolutionStatus="disputed")],
            [catalog_row, dict(catalog_row)],
            [dict(catalog_row, positionIds=["1", "2"])],
            [dict(catalog_row, slug="other")],
        ):
            self.assertEqual(bot.match_contracts(instruments, rows), {})

    def test_entry_quality_boundaries(self):
        for bid, ask in ((".835", ".860"), (".963", ".988")):
            self.assertIsNotNone(bot.entry_score(contract(), book(bid, ask), NOW))
        for bid, ask in ((".850", ".859"), (".980", ".989"), (".900", ".926"), (".930", ".920")):
            self.assertIsNone(bot.entry_score(contract(), book(bid, ask), NOW))
        self.assertIsNone(bot.entry_score(contract(volume="4999", liquidity="9999"), book(), NOW))
        self.assertIsNotNone(bot.entry_score(contract(volume="5000"), book(), NOW))
        self.assertIsNotNone(bot.entry_score(contract(volume="0", liquidity="10000"), book(), NOW))
        self.assertIsNone(bot.entry_score(contract(days=0), book(), NOW))

    def test_horizon_prefers_near_then_january_then_beyond(self):
        contracts = {str(i): contract(str(i), str(i)) for i in range(10)}
        contracts.update({"jan": contract("jan", "jan", days=12),
                          "feb": contract("feb", "feb", days=60)})
        books = {symbol: book() for symbol in contracts}
        instruments = {symbol: instrument(symbol.upper() + "_YES.POLYMARKET") for symbol in contracts}

        def rank():
            return {item.symbol for item in bot.ranked_entries(contracts, books, instruments, set(), NOW)}

        self.assertEqual(rank(), {str(i) for i in range(10)})
        del contracts["0"]
        self.assertIn("jan", rank())
        self.assertNotIn("feb", rank())
        del contracts["1"]
        self.assertIn("feb", rank())
        self.assertGreater(bot.entry_score(contract(days=2), book(), NOW),
                           bot.entry_score(contract(days=12), book(), NOW))

    def test_price_and_qty_use_decimal_multiples(self):
        row = instrument(qty_increment=".3", price_increment=".005")
        self.assertEqual(bot.order_qty(row, D("5.6")), D("5.4"))
        self.assertIsNone(bot.order_qty(row, D("5.0")))
        self.assertIsNone(bot.order_qty(instrument(min_qty="6"), D("5.5")))
        self.assertEqual(bot.order_qty(row, D("1.07"), closing=True), D("1.07"))
        self.assertEqual(bot.limit_price(row, D(".951"), buying=True), D(".955"))
        self.assertEqual(bot.limit_price(row, D(".951"), buying=False), D(".950"))
        self.assertEqual(bot.limit_price(row, D("1"), buying=False), D(".995"))
        with self.assertRaises(ValueError):
            bot.limit_price(row, D(".999"), buying=True)

    def test_exit_thresholds_and_cooldown(self):
        self.assertEqual(bot.exit_reason(instrument(), book(".994", ".999"), D(".95")), "take_profit")
        self.assertIsNone(bot.exit_reason(instrument(), book(".993", ".999"), D(".95")))
        self.assertEqual(bot.exit_reason(instrument(), book(".85", ".87"), D(".94")), "stop_loss")
        self.assertIsNone(bot.exit_reason(instrument(), book(".851", ".87"), D(".94")))
        row = instrument(close_only=True)
        self.assertEqual(bot.exit_reason(row, book(".95", ".96"), D(".96")), "close_only")
        self.assertEqual(bot.exit_reason(row, book(".88", ".90"), D(".94")), "stop_loss")
        state = bot.fresh_state()
        bot.record_cooldown(state, "event", "entry", NOW)
        self.assertEqual(bot.timestamp(state["cooldown"]["event"]), NOW + timedelta(minutes=90))
        bot.record_cooldown(state, "event", "stop_loss", NOW)
        bot.record_cooldown(state, "event", "take_profit", NOW)
        self.assertEqual(bot.timestamp(state["cooldown"]["event"]), NOW + timedelta(hours=6))

    def test_daily_drawdown_is_latched_and_resets_at_utc_day(self):
        state = bot.fresh_state()
        self.assertFalse(bot.update_drawdown(state, D("1000"), NOW))
        self.assertFalse(bot.update_drawdown(state, D("974.99"), NOW + timedelta(days=1)))
        self.assertFalse(bot.update_drawdown(state, D("1000"), NOW + timedelta(days=1)))
        self.assertFalse(bot.update_drawdown(state, D("975.01"), NOW + timedelta(days=1)))
        self.assertTrue(bot.update_drawdown(state, D("975"), NOW + timedelta(days=1)))
        self.assertTrue(bot.update_drawdown(state, D("1010"), NOW + timedelta(days=1)))
        self.assertFalse(bot.entries_allowed(state, NOW + timedelta(days=1)))
        self.assertFalse(bot.update_drawdown(state, D("980"), NOW + timedelta(days=2)))
        self.assertTrue(bot.entries_allowed(state, bot.ENTRY_CUTOFF - timedelta(seconds=1)))
        self.assertFalse(bot.entries_allowed(state, bot.ENTRY_CUTOFF))

    def test_sizing_respects_event_gross_and_cash_caps(self):
        equity = D("1000")
        qty, price = bot.sized_entry(equity, D("1000"), D("0"),
                                     instrument(), contract(), book(), NOW)
        self.assertLessEqual(qty * price, equity * bot.EVENT_CAP)
        qty, price = bot.sized_entry(equity, D("1000"), D("544"),
                                     instrument(), contract(), book(), NOW)
        self.assertLessEqual(qty * price + D("544"), equity * bot.GROSS_CAP)
        qty, price = bot.sized_entry(equity, D("5"), D("0"),
                                     instrument(), contract(), book(), NOW)
        self.assertLessEqual(qty * price, D("5"))
        self.assertIsNone(bot.sized_entry(equity, D("4"), D("0"), instrument(), contract(), book(), NOW))

class TraderTests(unittest.TestCase):
    def setUp(self):
        self.path = fixture_directory(self) / "state.json"
        self.state = bot.fresh_state()
        self.contract = contract()
        self.instruments = {YES: instrument()}
        self.contracts = {YES: self.contract}
        self.books = {YES: book()}

    def submit(self, trader):
        return trader.submit(self.contract, self.instruments, self.contracts, self.books,
                             D("5"), D(".91"), NOW)

    def test_tag_and_pending_are_persisted_before_post(self):
        self.state["seq"] = 8

        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instrument()
            self.assertEqual((path, method), ("/v1/orders", "POST"))
            self.assertEqual(payload["client_order_id"], "mf1.0123abcd.9")
            self.assertEqual((payload["type"], payload["time_in_force"]), ("limit", "gtc"))
            persisted = bot.load_state(self.path)
            self.assertEqual(persisted["seq"], 9)
            self.assertIn(payload["client_order_id"], persisted["pending"])
            return {"order_accepted": {"order": {"id": "order-1", **payload}}}

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.assertTrue(self.submit(trader))
        self.assertIn("example", bot.load_state(self.path)["cooldown"])

    def test_explicit_4xx_keeps_sequence(self):
        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instrument()
            raise HTTPError(path, 422, "rejected", {}, None)

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.assertFalse(self.submit(trader))
        self.assertFalse(self.submit(trader))
        self.assertEqual(bot.load_state(self.path)["seq"], 2)
        self.assertEqual(bot.load_state(self.path)["pending"], {})

    def test_timeout_restart_reconciles_exact_id_without_duplicate_post(self):
        calls = []
        row = {"client_order_id": "mf1.0123abcd.1", "symbol": YES,
               "side": "buy", "status": "filled", "avg_fill_price": ".905"}

        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instrument()
            calls.append((path, method))
            if method == "POST":
                raise TimeoutError()
            self.assertIn("client_order_id=mf1.0123abcd.1", path)
            return {"orders": [dict(row, client_order_id="mf1.0123abcd.10")] + exact}

        exact = []
        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.assertTrue(self.submit(trader))
        restarted = bot.Trader(request, self.path, bot.load_state(self.path), "0123abcd", clock=lambda: NOW)
        self.assertEqual(restarted.poll_orders(), {})
        with self.assertRaises(RuntimeError):
            self.submit(restarted)
        exact.append(row)
        terminal = restarted.poll_orders()
        restarted.reconcile_positions(terminal, {}, NOW)
        self.assertIn("mf1.0123abcd.1", restarted.state["pending"])
        restarted.reconcile_positions(terminal, {YES: bot.Position(D(5), None, None, "example")}, NOW)
        restarted.save()
        persisted = bot.load_state(self.path)
        self.assertEqual(persisted["pending"], {})
        self.assertEqual(persisted["seq"], 1)
        self.assertEqual(persisted["entry_prices"][YES], "0.905")
        self.assertEqual(sum(method == "POST" for _, method in calls), 1)

    def test_reconciliation_preserves_payload_and_waits_for_matching_terminal_order(self):
        row = {"client_order_id": "mf1.0123abcd.1", "symbol": YES, "side": "buy",
               "status": "working", "qty": "5", "limit_price": ".91"}

        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instrument()
            return {"order": row} if method == "POST" else {"orders": [row]}

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.assertTrue(self.submit(trader))
        saved = bot.load_state(self.path)["pending"][row["client_order_id"]]
        self.assertEqual((saved["qty"], saved["limit_price"]), ("5", "0.91"))
        self.assertEqual(trader.poll_orders(), {})
        row.update(status="filled", qty="6")
        self.assertEqual(trader.poll_orders(), {})
        row.update(qty="5", limit_price=".92")
        self.assertEqual(trader.poll_orders(), {})
        row.update(limit_price=".91")
        self.assertEqual(set(trader.poll_orders()), {row["client_order_id"]})

    def test_buy_rechecks_current_instrument_before_post(self):
        for changed in ({"close_only": True}, {"tradable": False}, {"resolution_status": "resolved"}):
            with self.subTest(changed=changed):
                calls = []

                def request(path, payload=None, method=None):
                    calls.append((path, method))
                    return {"instrument": instrument(**changed)}

                trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
                self.assertFalse(self.submit(trader))
                self.assertEqual(calls, [(f"/v1/instruments/{YES}", None)])
                self.assertEqual(self.state["seq"], 0)

    def test_venue_working_buys_count_and_cancel_without_local_state(self):
        row = {"id": "external", "symbol": YES, "status": "working", "side": "buy",
               "qty": "650", "limit_price": ".91"}
        calls = []

        def request(path, payload=None, method=None):
            calls.append((path, method))
            if method == "DELETE":
                return None
            if "cursor=next" in path:
                return {"orders": [row], "has_more": False}
            return {"orders": [dict(row, status="filled")], "has_more": True, "next_cursor": "next"}

        working = bot.working_orders(request)
        self.assertEqual(working, [row])
        gross, reserved, blocked, symbols, incomplete = bot.portfolio_exposure(
            {}, self.contracts, self.instruments, self.books, self.state, working
        )
        self.assertEqual((gross, reserved), (D("591.50"), D("591.50")))
        self.assertEqual(blocked, self.contract.event_keys)
        self.assertEqual(symbols, {YES})
        self.assertFalse(incomplete)
        self.assertIsNone(bot.sized_entry(D(1000), D(1000), gross, instrument(),
                                          self.contract, book(), NOW))
        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        sell = dict(row, id="sell", side="sell")
        delete = ("/v1/orders/external", "DELETE")
        trader.cancel_working([row, sell], NOW, self.contracts, {}, set())
        self.assertNotIn(delete, calls)
        trader.cancel_working([row, sell], self.contract.end, self.contracts, {}, set())
        trader.cancel_working([row, sell], bot.ENTRY_CUTOFF, {}, {}, set())
        self.state["daily"]["halted"] = True
        trader.cancel_working([row, sell], NOW, {}, {}, set())
        self.assertEqual([item for item in calls if item[1] == "DELETE"], [delete] * 3)

    def test_held_contract_survives_catalog_eviction_and_exits_on_bid_only(self):
        self.instruments[YES]["close_only"] = True
        self.state["market_links"][YES] = bot.market_link(self.contract)
        bot.write_json_atomic(self.path, self.state)
        persisted = bot.load_state(self.path)
        self.assertEqual(persisted["market_links"][YES]["token_id"], self.contract.token)
        self.assertEqual(persisted["market_links"][YES]["gamma_event_key"], self.contract.gamma_event_key)
        self.assertEqual(bot.held_matches(self.instruments, [{"slug": "example", "disputed": True}],
                                         persisted["market_links"], {YES}), {})
        for bid, reason in ((".995", "take_profit"), (".850", "stop_loss")):
            with self.subTest(bid=bid):
                orders = []

                def request(path, payload=None, method=None):
                    if method == "POST":
                        orders.append(payload)
                        return {"order": payload}
                    if path.startswith("/v1/orders?"):
                        return {"orders": []}
                    if path.startswith("/v1/positions?"):
                        return {"positions": [{"symbol": YES, "qty": "5.07", "avg_cost": ".94"}]}
                    if path == "/v1/account":
                        return {"equity": "1000", "available_cash": "1000"}
                    self.fail(f"unexpected request {path}")

                trader = bot.Trader(request, self.path, bot.load_state(self.path), "0123abcd", clock=lambda: NOW)
                with (
                    patch.object(bot, "discover_instruments", return_value=self.instruments),
                    patch.object(bot, "fetch_markets", return_value=[]),
                    patch.object(bot, "fetch_books", return_value={YES: bot.Book(D(bid), None)}) as quotes,
                ):
                    trader.cycle()
                self.assertEqual(quotes.call_args.args[0][YES].token, self.contract.token)
                self.assertEqual([(order["side"], order["qty"]) for order in orders], [("sell", "5.07")])
                self.assertEqual(next(iter(trader.state["pending"].values()))["reason"], reason)
                bot.write_json_atomic(self.path, persisted)

    def test_conflict_and_server_error_remain_pending(self):
        for status in (408, 409, 503):
            with self.subTest(status=status):
                def request(path, payload=None, method=None):
                    if path.startswith("/v1/instruments/"):
                        return instrument()
                    raise HTTPError(path, status, "uncertain", {}, None)
                trader = bot.Trader(request, self.path, bot.fresh_state(), "0123abcd", clock=lambda: NOW)
                self.assertTrue(self.submit(trader))
                self.assertIn("mf1.0123abcd.1", bot.load_state(self.path)["pending"])

    def test_stale_working_order_cancel_and_partial_fill(self):
        calls = []
        row = {"client_order_id": "mf1.0123abcd.1", "id": "venue/1",
               "symbol": YES, "side": "buy", "status": "working"}

        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instrument()
            calls.append((path, method))
            if method == "POST":
                return {"order": row}
            if method == "DELETE":
                return None
            return {"orders": [row]}

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.assertTrue(self.submit(trader))
        trader.cancel_working([row], NOW + timedelta(seconds=179), {}, {}, set())
        self.assertNotIn(("/v1/orders/venue%2F1", "DELETE"), calls)
        trader.cancel_working([row], NOW + timedelta(seconds=180), {}, {}, set())
        self.assertIn(("/v1/orders/venue%2F1", "DELETE"), calls)
        row.update(status="canceled", filled_qty="1.25")
        terminal = trader.poll_orders()
        trader.reconcile_positions(terminal, {}, NOW)
        self.assertTrue(self.state["pending"])
        trader.reconcile_positions(terminal, {YES: bot.Position(D("1.25"), None, None, "example")}, NOW)
        self.assertFalse(self.state["pending"])

    def test_stop_sell_uses_exact_held_qty_and_persists_six_hour_cooldown(self):
        row = {"client_order_id": "mf1.0123abcd.1", "symbol": YES,
               "side": "sell", "status": "filled"}
        self.instruments[YES]["close_only"] = True
        self.books[YES] = book(".850", ".870")
        position = bot.Position(D("5.07"), D(".94"), D(".86"), "example")

        def request(path, payload=None, method=None):
            if method == "POST":
                self.assertEqual(payload["qty"], "5.07")
                self.assertEqual(payload["limit_price"], "0.850")
                return {"order": row}
            return {"orders": [row]}

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        reason = bot.exit_reason(self.instruments[YES], self.books[YES], position.entry)
        self.assertTrue(trader.submit(self.contract, self.instruments, self.contracts, self.books,
                                      position.qty, D(".850"), NOW, position=position, reason=reason))
        trader.reconcile_positions(trader.poll_orders(), {}, NOW)
        trader.save()
        self.assertEqual(bot.timestamp(bot.load_state(self.path)["cooldown"]["example"]),
                         NOW + timedelta(hours=6))

    def test_submit_guard_refuses_unmatched_or_ineligible_before_post(self):
        def unexpected(*args, **kwargs):
            self.fail("guard allowed a POST")

        trader = bot.Trader(unexpected, self.path, self.state, "0123abcd", clock=lambda: NOW)
        self.instruments[YES]["asset_class"] = "crypto"
        with self.assertRaises(AssertionError):
            self.submit(trader)
        self.instruments[YES]["asset_class"] = "prediction"
        self.books.clear()
        with self.assertRaises(AssertionError):
            self.submit(trader)
        self.assertFalse(self.path.exists())

    def test_duplicate_daemon_lock_and_reacquire(self):
        with bot.state_lock(self.path):
            with self.assertRaises(RuntimeError), bot.state_lock(self.path):
                self.fail("second daemon acquired the lock")
        with bot.state_lock(self.path):
            self.assertTrue(self.path.with_name("state.json.lock").exists())

    def test_cycle_paces_entries_and_enforces_all_portfolio_limits(self):
        contracts, instruments, books = {}, {}, {}
        for event in range(18):
            for side in ("YES", "NO"):
                symbol = f"EVENT_{event:02}_{side}.POLYMARKET"
                contracts[symbol] = contract(symbol, str(event), token=f"{event}-{side}")
                instruments[symbol] = instrument(symbol, event_id=str(event))
                books[symbol] = book(".867", ".87")
        orders = []
        external_orders = []
        positions = {}

        def request(path, payload=None, method=None):
            if path.startswith("/v1/instruments/"):
                return instruments[path.rsplit("/", 1)[-1]]
            if method == "POST":
                order_id = payload["client_order_id"]
                orders.append(dict(payload, status="filled"))
                positions[payload["symbol"]] = {"symbol": payload["symbol"], "qty": payload["qty"],
                                                "avg_cost": payload["limit_price"]}
                return {"order": dict(payload, id=order_id)}
            if path == "/v1/account":
                return {"account": {"equity": "1000", "available_cash": "1000"}}
            if path.startswith("/v1/orders?"):
                return {"orders": orders + external_orders}
            if path.startswith("/v1/positions?"):
                return {"positions": list(positions.values())}
            self.fail(f"unexpected request {path}")

        trader = bot.Trader(request, self.path, self.state, "0123abcd", clock=lambda: NOW)
        with patch.object(bot, "discover_instruments", return_value=instruments), \
             patch.object(bot, "fetch_markets", return_value=[]) as refresh, \
             patch.object(bot, "match_contracts", return_value=contracts), \
             patch.object(bot, "fetch_books", return_value=books) as quotes:
            trader.cycle()
            self.assertEqual(len(orders), 4)
            for _ in range(4):
                trader.cycle()
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(quotes.call_count, 5)
        self.assertEqual(len(orders), 13)
        opened_events = [contracts[order["symbol"]].event_id for order in orders]
        self.assertEqual(len(opened_events), len(set(opened_events)))
        total = sum(D(order["qty"]) * D(order["limit_price"]) for order in orders)
        self.assertLessEqual(total, D("550"))
        for order in orders:
            self.assertLessEqual(D(order["qty"]) * D(order["limit_price"]), D("50"))

        # At unused gross capacity, 14 small inherited positions still prevent new entries.
        orders.clear()
        positions.clear()
        trader.state = bot.fresh_state()
        for symbol in list(contracts)[::2][:14]:
            positions[symbol] = {"symbol": symbol, "qty": "5", "avg_cost": ".87"}
        with patch.object(bot, "discover_instruments", return_value=instruments), \
             patch.object(bot, "match_contracts", return_value=contracts), \
             patch.object(bot, "fetch_books", return_value=books):
            trader.cycle()
        self.assertEqual(orders, [])

        positions.clear()
        yes = "EVENT_00_YES.POLYMARKET"
        no = "EVENT_00_NO.POLYMARKET"
        contracts[yes] = replace(contracts[yes], event_id="other-venue-event")
        instruments[yes]["event_id"] = "other-venue-event"
        external_orders.append({"id": "external", "symbol": yes, "status": "working",
                                "side": "buy", "qty": "5", "limit_price": ".87"})
        with (
            patch.object(bot, "discover_instruments", return_value=instruments),
            patch.object(bot, "match_contracts", return_value=contracts),
            patch.object(bot, "fetch_books", return_value=books),
        ):
            trader.cycle()
        self.assertEqual(len(orders), 4)
        self.assertFalse({yes, no} & {order["symbol"] for order in orders})

class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.directory = fixture_directory(self)
        self.source = self.directory / "PREDICTED.json"
        self.doc = {"handle": "harbor", "order": {"client_order_id": "mf1:" + "a" * 40},
                    "receipt": {"signature": "fixture-signature", "agent_id": "fixture-agent"}}
        self.env = {"MAKEFUN_BOT_DIR": str(self.directory),
                    "MAKEFUN_OUTPUT_DIR": str(self.directory / "default")}
        if os.name == "nt":
            self.env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    def run_entrypoint(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "main.py"), *args],
                              env=self.env, cwd=self.directory, capture_output=True, check=False)

    def test_byte_identical_default_output_and_explicit_path(self):
        raw = (json.dumps(self.doc, indent=4) + "\r\n\r\n").encode("utf-8")
        self.source.write_bytes(raw)
        first = self.directory / "default" / "PREDICTED.json"
        second = self.directory / "second" / "PREDICTED.json"
        self.assertEqual(self.run_entrypoint().returncode, 0)
        self.assertEqual(self.run_entrypoint("--output", str(second)).returncode, 0)
        self.assertEqual(raw, first.read_bytes())
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_fallback_and_agent_id(self):
        self.env["MAKEFUN_BOT_DIR"] = str(self.directory / "missing")
        del self.doc["handle"]
        self.source.write_text(json.dumps(self.doc), encoding="utf-8")
        self.assertEqual(self.run_entrypoint().returncode, 0)

    def test_rejects_oversized_malformed_and_missing_signature(self):
        normal = json.dumps(self.doc).encode()
        no_sig = json.dumps(dict(self.doc, receipt={"agent_id": "fixture-agent"})).encode()
        invalid_nonce = json.dumps(dict(self.doc, order={"client_order_id": "mf1:123"})).encode()
        for raw in (normal.ljust(16385), b"{broken", b"\xff", no_sig, invalid_nonce,
                    normal[:-1] + b', "extra": NaN}'):
            with self.subTest(size=len(raw)):
                self.source.write_bytes(raw)
                self.assertNotEqual(self.run_entrypoint().returncode, 0)
                self.assertFalse((self.directory / "default").exists())


class HttpHelpersTests(unittest.TestCase):
    def test_redirect_handler_never_builds_a_redirected_request(self):
        self.assertIsNone(bind.NoRedirect().redirect_request(
            None, None, 307, "", {}, "https://elsewhere.invalid"
        ))

    def test_bind_nonce_format_and_fixed_vector(self):
        self.assertEqual(
            bind.compute_bind_nonce("predicted-predictions-week-01", "account", "agent"),
            "mf1:byjaiwhaxkfzepbej34oxzvco5dsjknwjaylanzu",
        )


if __name__ == "__main__":
    unittest.main()
