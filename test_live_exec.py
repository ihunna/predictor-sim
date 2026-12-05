"""Unit tests for live_exec + preopen_dual live mode (mocked — no real API)."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from live_exec import LiveExecutor, PlaceResult, _signed_order_dict, _wei_price, _wei_qty
from sim import Order
from strategies.preopen_dual import PreopenDualSim


class FakeExecutor:
    """In-memory stand-in for LiveExecutor."""

    def __init__(self):
        self.placed = []
        self.removed = []
        self.redeemed = []
        self._n = 0
        # order_id → (price, filled_contracts, optional rebate)
        self.fills = {}
        self.fail_sides = set()  # sides that raise on place_buy

    def place_buy(self, market_id, side, price, contracts):
        if side in self.fail_sides:
            raise RuntimeError(f"place rejected {side}")
        self._n += 1
        oid = f"oid-{self._n}"
        oh = f"0xhash{self._n}"
        self.placed.append(dict(market_id=market_id, side=side, price=price,
                                contracts=contracts, order_id=oid))
        return PlaceResult(order_id=oid, order_hash=oh, price=price, side=side)

    def remove_orders(self, orders):
        ids = [o.exchange_order_id for o in orders]
        self.removed.append(ids)
        return {"removed": ids, "noop": [], "rejected": []}

    def replace_buy(self, market_id, order, new_price):
        self.remove_orders([order])
        return self.place_buy(market_id, order.side, new_price, order.contracts)

    def sync_fills(self, orders, remaining):
        newly = 0
        for o in orders:
            if not o.live:
                continue
            info = self.fills.get(o.exchange_order_id)
            if not info:
                continue
            if isinstance(info, tuple):
                price, qty = info[0], info[1]
                rebate = info[2] if len(info) > 2 else None
            else:
                price, qty, rebate = info, float(o.contracts), None
            if qty <= o.filled_contracts + 1e-12:
                continue
            first = o.fill_time_left is None and o.filled_contracts <= 0
            o.filled_contracts = float(qty)
            if o.fill_time_left is None:
                o.fill_time_left = float(remaining)
            o.fill_price = float(price)
            o.taker = False
            if rebate is not None:
                o.exchange_rebate_usd = float(rebate)
            if first:
                newly += 1
        return newly

    def settle_live(self, state, outcome):
        if getattr(state, "_live_settle_done", False):
            return []
        notes = []
        for o in state.orders:
            if o.filled and o.exchange_rebate_usd is None:
                # modeled path left alone
                pass
            elif o.filled and o.exchange_rebate_usd is not None:
                notes.append("live_rebates_applied")
        if outcome in ("Up", "Down"):
            held = sum(o.filled_size for o in state.orders if o.side == outcome and o.filled)
            if held > 0:
                self.redeemed.append((state.market_id, outcome, held))
                notes.append("live_redeemed")
        state._live_settle_done = True
        # dedupe note labels
        out = []
        for n in notes:
            if n not in out:
                out.append(n)
        return out

    def note_wallet_event(self, event):
        pass


def new_live_preopen(tmp, executor=None, **kwargs):
    path = os.path.join(tmp, "preopen-live-trades.csv")
    kwargs.setdefault("cancel_left_pct", 0.0)
    return PreopenDualSim(
        "btc", 5, 40, 8, None, path, 100.0, "test",
        executor=executor if executor is not None else FakeExecutor(),
        **kwargs,
    )


class TestWeiHelpers(unittest.TestCase):
    def test_wei_price_40c(self):
        self.assertEqual(_wei_price(0.40), 400000000000000000)
        self.assertEqual(_wei_price(0.45), 450000000000000000)

    def test_wei_qty(self):
        self.assertEqual(_wei_qty(8), 8 * 10**18)


class TestSignedOrderDict(unittest.TestCase):
    def test_maps_enums(self):
        class E:
            value = 0

        signed = MagicMock()
        signed.salt = "1"
        signed.maker = "0xabc"
        signed.signer = "0xabc"
        signed.taker = "0x0"
        signed.token_id = "99"
        signed.maker_amount = "1"
        signed.taker_amount = "2"
        signed.expiration = "3"
        signed.nonce = "0"
        signed.fee_rate_bps = "200"
        signed.side = E()
        signed.signature_type = E()
        signed.signature = "0xsig"
        signed.hash = "0xh"
        d = _signed_order_dict(signed)
        self.assertEqual(d["side"], 0)
        self.assertEqual(d["signatureType"], 0)
        self.assertEqual(d["tokenId"], "99")
        self.assertEqual(d["hash"], "0xh")


class TestLiveOrderAskTouch(unittest.TestCase):
    def test_live_order_ignores_ask_touch(self):
        o = Order("Up", "main", 0.40, 8, 200.0, fresh=False, live=True)
        o.check(150, 0.35)
        self.assertFalse(o.filled)

    def test_sim_order_still_fills(self):
        o = Order("Up", "main", 0.40, 8, 200.0, fresh=False, live=False)
        o.check(150, 0.35)
        self.assertTrue(o.filled)
        self.assertEqual(o.fill_price, 0.40)


class TestPreopenLivePlace(unittest.TestCase):
    def test_places_both_on_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300, market_id="m-next")
            sim.on_next_tick(0.55, 0.55, seconds_to_open=250, market_id="m-next")
            self.assertTrue(sim._probe_placed)
            self.assertEqual(len(ex.placed), 2)
            sides = {p["side"] for p in ex.placed}
            self.assertEqual(sides, {"Up", "Down"})
            for o in sim._probe_orders:
                self.assertTrue(o.live)
                self.assertTrue(o.exchange_order_id)
                # ask below limit must NOT fill live
                o.check(200, 0.30)
                self.assertFalse(o.filled)

    def test_waits_for_market_id_when_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300)  # no market_id
            sim.on_next_tick(0.55, 0.55, seconds_to_open=250)
            self.assertFalse(sim._probe_placed)
            self.assertEqual(ex.placed, [])

    def test_sync_fills_from_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300, market_id="m-next")
            sim.on_next_tick(0.55, 0.55, seconds_to_open=250, market_id="m-next")
            up = next(o for o in sim._probe_orders if o.side == "Up")
            ex.fills[up.exchange_order_id] = (0.40, 8.0)
            sim.on_next_tick(0.55, 0.55, seconds_to_open=200, market_id="m-next")
            self.assertTrue(up.filled)
            self.assertEqual(up.fill_price, 0.40)
            self.assertEqual(up.filled_size, 8.0)

    def test_partial_fill_sizes_pnl(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300, market_id="m-next")
            sim.on_next_tick(0.55, 0.55, 250, market_id="m-next")
            up = next(o for o in sim._probe_orders if o.side == "Up")
            ex.fills[up.exchange_order_id] = (0.40, 3.0, 0.01)  # 3 of 8 + rebate
            sim.on_next_tick(0.55, 0.55, 200, market_id="m-next")
            self.assertTrue(up.filled)
            self.assertEqual(up.filled_size, 3.0)
            self.assertEqual(up.exchange_rebate_usd, 0.01)
            state = sim.start_window(1000, 1300, "s", "m-next", now=1000)
            # only up filled 3 @ 40¢; Down empty → held Up=3
            self.assertAlmostEqual(state.contracts("Up"), 3.0)
            fee, pnl = sim.compute_result(state, "Up", 0, 200)
            # cost 1.20, payout 3.00, rebate credit 0.01 → pnl ≈ 1.81
            self.assertAlmostEqual(pnl, 3.0 - 1.2 - fee, places=4)
            self.assertLess(fee, 0)  # rebate credit

    def test_live_unknown_rebate_is_zero_not_modeled(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300, market_id="m1")
            sim.on_next_tick(0.55, 0.55, 250, market_id="m1")
            up = next(o for o in sim._probe_orders if o.side == "Up")
            ex.fills[up.exchange_order_id] = (0.40, 8.0)  # no rebate
            sim.on_next_tick(0.55, 0.55, 200, market_id="m1")
            self.assertIsNone(up.exchange_rebate_usd)
            state = sim.start_window(1000, 1300, "s", "m1", now=1000)
            fee, pnl = sim.compute_result(state, "Up", 0, 200)
            self.assertEqual(fee, 0.0)  # not −(25% of taker fee)
            self.assertAlmostEqual(pnl, 8.0 - 3.2, places=4)

    def test_one_leg_failure_cancels_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            ex.fail_sides = {"Down"}
            sim = new_live_preopen(tmp, executor=ex)
            sim.begin_next_probe(1000, 1300, market_id="m-next")
            sim.on_next_tick(0.55, 0.55, 250, market_id="m-next")
            self.assertFalse(sim._probe_placed)
            self.assertEqual(sim._probe_orders, [])
            self.assertTrue(ex.removed)  # Up was cancelled after Down failed
            self.assertEqual(len(ex.placed), 1)  # only Up attempted successfully before fail

    def test_ladder_replace_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            sim = new_live_preopen(tmp, executor=ex, ladder_step_seconds=10.0)
            sim.begin_next_probe(1000, 1300, market_id="m1")
            sim.on_next_tick(0.55, 0.55, 250, market_id="m1")
            up = next(o for o in sim._probe_orders if o.side == "Up")
            ex.fills[up.exchange_order_id] = (0.40, 8.0)
            # Fill up; then advance past one full ladder step (10s) with down still open.
            sim.on_next_tick(0.55, 0.55, 200, market_id="m1")
            self.assertTrue(up.filled)
            # elapsed = fill_time_left - remaining = 200 - 189 = 11 ≥ 10 → first rung 45¢
            before = len(ex.placed)
            sim.on_next_tick(0.55, 0.55, 189, market_id="m1")
            down = next(o for o in sim._probe_orders if o.side == "Down")
            self.assertAlmostEqual(down.price, 0.45)
            self.assertGreater(len(ex.placed), before)
            self.assertTrue(ex.removed)

    def test_cancel_no_fill_removes_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex = FakeExecutor()
            path = os.path.join(tmp, "t.csv")
            sim = PreopenDualSim(
                "btc", 5, 40, 8, None, path, 100.0, "test",
                executor=ex, cancel_left_pct=67.0,
            )
            # Place via open fallback
            state = sim.start_window(0, 300, "slug", "m-cur", now=1.0)
            self.assertTrue(state.trading)
            self.assertEqual(len(ex.placed), 2)
            # Tick at cancel boundary: 67% of 300 = 201s left
            sim.on_tick(now=300 - 201, up_ask=0.90, down_ask=0.90, btc=100.0, ptb=100.0)
            self.assertIsNotNone(state.cancelled_time_left)
            self.assertTrue(ex.removed)

    def test_sim_mode_unchanged_no_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.csv")
            sim = PreopenDualSim("btc", 5, 40, 8, None, path, 100.0, "test", cancel_left_pct=0.0)
            self.assertFalse(sim.live_mode)
            sim.begin_next_probe(1000, 1300)
            sim.on_next_tick(0.38, 0.40, 200)
            self.assertTrue(sim._probe_placed)
            self.assertTrue(all(o.filled for o in sim._probe_orders))


class TestLiveExecutorHttp(unittest.TestCase):
    def test_build_refuses_empty_key(self):
        from live_exec import LiveExecError, build_live_executor
        with self.assertRaises(LiveExecError):
            with patch.dict(os.environ, {"PREDICT_PRIVATE_KEY": ""}, clear=False):
                # force empty
                build_live_executor(private_key="")

    def test_place_buy_posts_post_only(self):
        """Mock HTTP + SDK so place_buy sends isPostOnly."""
        fake_amounts = MagicMock(
            maker_amount=3200000000000000000,
            taker_amount=8000000000000000000,
            price_per_share=400000000000000000,
        )
        fake_order = MagicMock()
        fake_signed = MagicMock(
            salt="1", maker="0x1", signer="0x1", taker="0x0", token_id="99",
            maker_amount="1", taker_amount="2", expiration="3", nonce="0",
            fee_rate_bps="200", side=0, signature_type=0, signature="0xsig", hash="0xh",
        )
        fake_builder = MagicMock()
        fake_builder.get_limit_order_amounts.return_value = fake_amounts
        fake_builder.build_order.return_value = fake_order
        fake_builder.build_typed_data.return_value = {}
        fake_builder.sign_typed_data_order.return_value = fake_signed
        fake_builder.build_typed_data_hash.return_value = "0xh"
        fake_builder.set_approvals.return_value = MagicMock(success=True)

        with patch.object(LiveExecutor, "login", return_value="jwt"), \
             patch.object(LiveExecutor, "_init_builder"), \
             patch.object(LiveExecutor, "ensure_approvals"), \
             patch.object(LiveExecutor, "market_info", return_value={
                 "fee_rate_bps": 200, "is_neg_risk": True, "is_yield_bearing": False,
                 "outcomes": {"Up": "111", "Down": "222"},
             }), \
             patch.object(LiveExecutor, "token_id", return_value="111"), \
             patch.object(LiveExecutor, "_request") as req:
            req.return_value = {"data": {"orderId": "42", "orderHash": "0xh"}}
            ex = LiveExecutor.__new__(LiveExecutor)
            ex._private_key = "0x" + "11" * 32
            ex._account = MagicMock(address="0x" + "11" * 20)
            ex.testnet = True
            ex._base = "https://api-testnet.predict.fun"
            ex._jwt = "jwt"
            ex._jwt_at = 1e12
            ex._lock = __import__("threading").RLock()
            ex._market_cache = {}
            ex._fill_events = {}
            ex._builder = fake_builder
            result = ex.place_buy("m1", "Up", 0.40, 8)
            self.assertEqual(result.order_id, "42")
            body = req.call_args.kwargs.get("json_body") or req.call_args[1].get("json_body")
            if body is None:
                # positional
                body = req.call_args[0][2] if False else req.call_args.kwargs["json_body"]
            self.assertTrue(body["data"]["isPostOnly"])
            self.assertEqual(body["data"]["strategy"], "LIMIT")
            self.assertEqual(body["data"]["selfTradePrevention"], "CANCEL_TAKER")


if __name__ == "__main__":
    unittest.main()
