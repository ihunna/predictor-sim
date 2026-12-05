"""Predict.fun live order execution for preopen_dual.

Auth (JWT) + EIP-712 post-only LIMIT buys via ``predict-sdk``, remove/replace,
and fill sync from REST (and optional wallet-event hooks).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import requests
from eth_account import Account
from eth_account.messages import encode_defunct

from predict_feed import (
    API_BASE_MAINNET,
    API_BASE_TESTNET,
    USER_AGENT,
    _api_key,
    _api_rate_wait,
    api_base_url,
    api_get,
)

WEI = 10**18
JWT_REFRESH_SECONDS = 20 * 3600  # refresh before 24h expiry


@dataclass
class PlaceResult:
    order_id: str
    order_hash: str
    price: float
    side: str


class LiveExecError(RuntimeError):
    pass


def _wei_price(price: float) -> int:
    """Dollar price → wei integer (18 decimals), rounded to 0.01 USDT."""
    cents = int(round(float(price) * 100))
    return cents * (WEI // 100)


def _wei_qty(contracts: int) -> int:
    return int(contracts) * WEI


def _enum_int(value) -> int:
    return int(value.value) if hasattr(value, "value") else int(value)


def _signed_order_dict(signed) -> dict:
    """Snake SDK order → API camelCase body fields."""
    return {
        "salt": str(signed.salt),
        "maker": str(signed.maker),
        "signer": str(signed.signer),
        "taker": str(signed.taker),
        "tokenId": str(signed.token_id),
        "makerAmount": str(signed.maker_amount),
        "takerAmount": str(signed.taker_amount),
        "expiration": str(signed.expiration),
        "nonce": str(signed.nonce),
        "feeRateBps": str(signed.fee_rate_bps),
        "side": _enum_int(signed.side),
        "signatureType": _enum_int(signed.signature_type),
        "signature": str(signed.signature),
        "hash": str(signed.hash) if signed.hash else None,
    }


class LiveExecutor:
    """Place/cancel post-only maker buys; sync fills onto ``sim.Order`` objects."""

    def __init__(self, private_key: str, *, testnet: bool = False, set_approvals: bool = True):
        key = (private_key or "").strip().strip('"').strip("'")
        if not key:
            raise LiveExecError("PREDICT_PRIVATE_KEY required for --mode live")
        if not key.startswith("0x"):
            key = "0x" + key
        hex_body = key[2:]
        if len(hex_body) == 40:
            raise LiveExecError(
                "PREDICT_PRIVATE_KEY looks like a wallet address (0x + 40 hex). "
                "Use the private key (0x + 64 hex) from MetaMask Export / Predict Settings → Export — "
                "not the portfolio address."
            )
        if len(hex_body) != 64 or any(c not in "0123456789abcdefABCDEF" for c in hex_body):
            raise LiveExecError(
                "PREDICT_PRIVATE_KEY must be a 32-byte hex private key (0x + 64 hex chars), "
                f"got {len(hex_body)} hex chars"
            )
        self._private_key = key
        self._account = Account.from_key(key)
        self.address = self._account.address
        self.testnet = bool(testnet)
        self._base = API_BASE_TESTNET if self.testnet else API_BASE_MAINNET
        self._jwt: str | None = None
        self._jwt_at = 0.0
        self._lock = threading.RLock()
        self._market_cache: dict[str, dict] = {}
        self._fill_events: dict[str, dict] = {}  # order_hash or order_id → event
        self._builder = None
        self._init_builder()
        self.login()
        if set_approvals:
            self.ensure_approvals()

    def _init_builder(self):
        from predict_sdk import ChainId, OrderBuilder

        chain = ChainId.BNB_TESTNET if self.testnet else ChainId.BNB_MAINNET
        self._builder = OrderBuilder.make(chain, self._private_key)

    # --- HTTP ---

    def _headers(self, *, auth: bool = False) -> dict:
        headers = {
            "accept": "application/json",
            "content-type": "application/json; charset=utf-8",
            "user-agent": USER_AGENT,
        }
        key = _api_key
        if key:
            headers["x-api-key"] = key
        if auth:
            self.ensure_jwt()
            headers["Authorization"] = f"Bearer {self._jwt}"
        return headers

    def _request(self, method: str, path: str, *, auth: bool = False, json_body=None, timeout=20):
        _api_rate_wait()
        url = self._base.rstrip("/") + path
        resp = requests.request(
            method, url, headers=self._headers(auth=auth), json=json_body, timeout=timeout,
        )
        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text}
        if resp.status_code >= 400:
            err = body.get("error") if isinstance(body, dict) else None
            msg = body.get("message") if isinstance(body, dict) else None
            raise LiveExecError(f"{method} {path} HTTP {resp.status_code}: {err or msg or body}")
        return body

    # --- auth ---

    def login(self) -> str:
        """EIP-191 sign auth message → JWT (valid ~24h)."""
        data = api_get("/v1/auth/message")
        if not data or not data.get("message"):
            # api_get uses global base; for testnet without key it still works
            raw = self._request("GET", "/v1/auth/message", auth=False)
            data = raw.get("data") if isinstance(raw, dict) else None
        if not data or not data.get("message"):
            raise LiveExecError("auth/message failed — check PREDICT_API_KEY / network")
        message = data["message"]
        signed = self._account.sign_message(encode_defunct(text=message))
        signature = signed.signature.hex()
        if not signature.startswith("0x"):
            signature = "0x" + signature
        body = self._request(
            "POST",
            "/v1/auth",
            auth=False,
            json_body={
                "signer": self.address,
                "message": message,
                "signature": signature,
            },
        )
        token = (body.get("data") or {}).get("token")
        if not token:
            raise LiveExecError(f"auth failed: {body}")
        self._jwt = token
        self._jwt_at = time.time()
        return token

    def ensure_jwt(self):
        if not self._jwt or (time.time() - self._jwt_at) > JWT_REFRESH_SECONDS:
            self.login()

    @property
    def jwt(self) -> str:
        self.ensure_jwt()
        return self._jwt or ""

    def ensure_approvals(self):
        """One-shot on-chain approvals for trading (idempotent)."""
        result = self._builder.set_approvals()
        if not getattr(result, "success", False):
            failed = [
                str(getattr(tx, "cause", tx))
                for tx in (getattr(result, "transactions", None) or [])
                if not getattr(tx, "success", True)
            ]
            blob = " ".join(failed).lower()
            if "insufficient funds" in blob or "balance 0" in blob:
                raise LiveExecError(
                    f"Insufficient funds, fund BNB (gas) + USDT on BSC to {self.address}"
                )
            raise LiveExecError(
                f"set_approvals failed for wallet {self.address}: {failed or result}"
            )

    # --- market ---

    def market_info(self, market_id: str) -> dict:
        mid = str(market_id)
        with self._lock:
            if mid in self._market_cache:
                return self._market_cache[mid]
        data = api_get(f"/v1/markets/{mid}")
        if not data:
            raw = self._request("GET", f"/v1/markets/{mid}", auth=False)
            data = raw.get("data") if isinstance(raw, dict) else None
        if not data:
            raise LiveExecError(f"market {mid} not found")
        outcomes = {}
        for o in data.get("outcomes") or []:
            idx = o.get("indexSet")
            name = (o.get("name") or "").strip().lower()
            token = o.get("onChainId") or o.get("on_chain_id")
            if idx == 1 or name in ("up", "yes"):
                outcomes["Up"] = str(token)
            elif idx == 2 or name in ("down", "no"):
                outcomes["Down"] = str(token)
        if "Up" not in outcomes or "Down" not in outcomes:
            raise LiveExecError(f"market {mid} missing Up/Down onChainId: {data.get('outcomes')}")
        info = {
            "market_id": mid,
            "condition_id": str(
                data.get("conditionId") or data.get("condition_id") or ""
            ),
            "question": data.get("question") or data.get("title") or "",
            "fee_rate_bps": int(data.get("feeRateBps") or data.get("fee_rate_bps") or 0),
            "is_neg_risk": bool(data.get("isNegRisk") or data.get("is_neg_risk")),
            "is_yield_bearing": bool(data.get("isYieldBearing") or data.get("is_yield_bearing")),
            "decimal_precision": int(data.get("decimalPrecision") or data.get("decimal_precision") or 2),
            "trading_status": data.get("tradingStatus") or data.get("trading_status") or "",
            "status": data.get("status") or "",
            "outcomes": outcomes,
            "outcome_index": {"Up": 1, "Down": 2},
        }
        with self._lock:
            self._market_cache[mid] = info
        return info

    def token_id(self, market_id: str, side: str) -> str:
        info = self.market_info(market_id)
        side = "Up" if side.lower() == "up" else "Down" if side.lower() == "down" else side
        return info["outcomes"][side]

    # --- place / remove ---

    def place_buy(self, market_id: str, side: str, price: float, contracts: int) -> PlaceResult:
        """Post-only LIMIT buy. ``side`` is Up/Down; ``price`` in dollars (e.g. 0.40)."""
        from predict_sdk import BuildOrderInput, LimitHelperInput, Side

        info = self.market_info(market_id)
        token = self.token_id(market_id, side)
        price_wei = _wei_price(price)
        qty_wei = _wei_qty(contracts)
        amounts = self._builder.get_limit_order_amounts(
            LimitHelperInput(
                side=Side.BUY,
                price_per_share_wei=price_wei,
                quantity_wei=qty_wei,
            )
        )
        order = self._builder.build_order(
            "LIMIT",
            BuildOrderInput(
                side=Side.BUY,
                token_id=token,
                maker_amount=str(amounts.maker_amount),
                taker_amount=str(amounts.taker_amount),
                fee_rate_bps=info["fee_rate_bps"],
            ),
        )
        typed = self._builder.build_typed_data(
            order,
            is_neg_risk=info["is_neg_risk"],
            is_yield_bearing=info["is_yield_bearing"],
        )
        signed = self._builder.sign_typed_data_order(typed)
        if not signed.hash:
            signed.hash = self._builder.build_typed_data_hash(typed)
        payload = {
            "data": {
                "order": _signed_order_dict(signed),
                "pricePerShare": str(amounts.price_per_share),
                "strategy": "LIMIT",
                "isPostOnly": True,
                "selfTradePrevention": "CANCEL_TAKER",
            }
        }
        body = self._request("POST", "/v1/orders", auth=True, json_body=payload)
        data = body.get("data") or {}
        order_id = str(data.get("orderId") or data.get("order_id") or "")
        order_hash = str(data.get("orderHash") or data.get("order_hash") or signed.hash or "")
        if not order_id and not order_hash:
            raise LiveExecError(f"create order missing ids: {body}")
        return PlaceResult(
            order_id=order_id,
            order_hash=order_hash,
            price=float(price),
            side="Up" if side.lower() == "up" else "Down",
        )

    def remove_ids(self, order_ids: list[str]) -> dict:
        ids = [str(i) for i in order_ids if i]
        if not ids:
            return {"removed": [], "noop": [], "rejected": []}
        body = self._request(
            "POST",
            "/v1/orders/remove",
            auth=True,
            json_body={"data": {"ids": ids}},
        )
        return {
            "removed": body.get("removed") or [],
            "noop": body.get("noop") or [],
            "rejected": body.get("rejected") or [],
        }

    def remove_hashes(self, hashes: list[str]) -> dict:
        hs = [str(h) for h in hashes if h]
        if not hs:
            return {"removed": [], "noop": [], "rejected": []}
        body = self._request(
            "POST",
            "/v1/orders/remove-by-hash",
            auth=True,
            json_body={"data": {"hashes": hs}},
        )
        return {
            "removed": body.get("removed") or [],
            "noop": body.get("noop") or [],
            "rejected": body.get("rejected") or [],
        }

    def remove_orders(self, orders) -> dict:
        """Remove by exchange_order_id, falling back to order_hash."""
        ids = [o.exchange_order_id for o in orders if getattr(o, "exchange_order_id", None)]
        if ids:
            return self.remove_ids(ids)
        hashes = [o.order_hash for o in orders if getattr(o, "order_hash", None)]
        return self.remove_hashes(hashes)

    def replace_buy(self, market_id: str, order, new_price: float) -> PlaceResult:
        """Cancel ``order`` and place a new post-only buy at ``new_price``."""
        try:
            self.remove_orders([order])
        except LiveExecError:
            pass  # may already be filled; place still attempted only if needed
        return self.place_buy(market_id, order.side, new_price, order.contracts)

    # --- fills ---

    def note_wallet_event(self, event: dict):
        """Hook for ``predictWalletEvents`` WS messages."""
        if not isinstance(event, dict):
            return
        kind = event.get("kind") or event.get("type") or event.get("event")
        details = event.get("details") or event
        oid = str(event.get("orderId") or details.get("orderId") or "")
        oh = str(event.get("orderHash") or details.get("orderHash") or "")
        if kind in ("orderTransactionSuccess", "orderFilled", "orderPartialFill") or (
            kind == "orderTransactionSubmitted" and details.get("quantityFilled")
        ):
            qty_raw = details.get("quantityFilled") or details.get("quantity") or 0
            try:
                qty = float(qty_raw)
                if qty > 1e6:  # wei
                    qty /= WEI
            except (TypeError, ValueError):
                qty = 0.0
            rebate = None
            fee_obj = details.get("fee") or details.get("makerRebate") or details.get("rebate")
            if isinstance(fee_obj, dict) and fee_obj.get("amount") is not None:
                try:
                    # Maker rebate credited in collateral → positive USDT credit.
                    rebate = float(fee_obj["amount"]) / WEI
                except (TypeError, ValueError):
                    rebate = None
            elif details.get("rebateAmount") is not None:
                try:
                    rebate = float(details["rebateAmount"]) / WEI
                except (TypeError, ValueError):
                    rebate = None
            with self._lock:
                prev = self._fill_events.get(oid) or self._fill_events.get(oh) or {}
                prev_qty = float(prev.get("quantity") or 0)
                rec = {
                    "kind": kind,
                    "order_id": oid,
                    "order_hash": oh,
                    "price": details.get("price") or prev.get("price"),
                    "quantity": max(prev_qty, qty) if qty else prev_qty,
                    "rebate": (prev.get("rebate") or 0) + (rebate or 0) if rebate else prev.get("rebate"),
                    "ts": event.get("timestamp") or time.time(),
                }
                if oid:
                    self._fill_events[oid] = rec
                if oh:
                    self._fill_events[oh] = rec

    def _fetch_order_status(self, order) -> dict | None:
        oid = getattr(order, "exchange_order_id", None)
        oh = getattr(order, "order_hash", None)
        path = None
        if oh:
            path = f"/v1/orders/{oh}"
        elif oid:
            path = f"/v1/orders?ids={oid}"
        else:
            return None
        try:
            body = self._request("GET", path, auth=True)
        except LiveExecError:
            return None
        data = body.get("data")
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def _amount_filled(self, data: dict) -> float:
        raw = data.get("amountFilled") or data.get("amount_filled") or 0
        try:
            return float(raw) / WEI
        except (TypeError, ValueError):
            return 0.0

    def _parse_price(self, raw, default: float) -> float:
        if raw is None:
            return default
        try:
            p = float(raw)
            return p / WEI if p > 1.5 else p
        except (TypeError, ValueError):
            return default

    def sync_fills(self, orders, remaining: float) -> int:
        """Update live ``Order`` fill sizes from REST / wallet events. Supports partials.

        Returns how many orders newly gained a first fill this call.
        """
        newly = 0
        for order in orders:
            if not getattr(order, "live", False):
                continue
            target = float(order.contracts)
            if order.filled_contracts + 1e-9 >= target and order.fill_time_left is not None:
                continue
            oid = getattr(order, "exchange_order_id", None) or ""
            oh = getattr(order, "order_hash", None) or ""
            with self._lock:
                ev = dict(self._fill_events.get(oid) or self._fill_events.get(oh) or {})
            data = self._fetch_order_status(order)
            amt = 0.0
            fill_price = order.fill_price or order.price
            if data:
                amt = self._amount_filled(data)
                status = (data.get("status") or "").upper()
                if status == "FILLED" and amt <= 0:
                    amt = target
                fill_price = self._parse_price(
                    data.get("price") or data.get("pricePerShare") or data.get("averagePrice"),
                    fill_price,
                )
            if ev:
                try:
                    eq = float(ev.get("quantity") or 0)
                except (TypeError, ValueError):
                    eq = 0.0
                amt = max(amt, eq)
                fill_price = self._parse_price(ev.get("price"), fill_price)
                if ev.get("rebate") is not None:
                    try:
                        order.exchange_rebate_usd = float(ev["rebate"])
                    except (TypeError, ValueError):
                        pass
            if amt <= order.filled_contracts + 1e-12:
                continue
            first = order.fill_time_left is None and order.filled_contracts <= 0
            order.filled_contracts = min(amt, target) if amt > 0 else amt
            if order.filled_contracts > target:
                order.filled_contracts = target
            if order.fill_time_left is None:
                order.fill_time_left = float(remaining)
            order.fill_price = float(fill_price)
            order.taker = False
            if first:
                newly += 1
        return newly

    # --- rebates / redeem / settle ---

    def apply_maker_rebates(self, orders, window_start: int, window_end: int, market_id: str | None = None):
        """Pull ``GET /v1/maker-rebates`` for the window and attach credits onto live orders."""
        live = [o for o in orders if getattr(o, "live", False) and o.filled]
        if not live:
            return
        # Already have rebates from wallet events?
        if all(o.exchange_rebate_usd is not None for o in live):
            return
        after_ms = max(0, int(window_start) - 120) * 1000
        before_ms = (int(window_end) + 300) * 1000
        question = ""
        if market_id:
            try:
                question = (self.market_info(market_id).get("question") or "").lower()
            except LiveExecError:
                question = ""
        rows = []
        cursor = None
        for _ in range(5):
            path = (
                f"/v1/maker-rebates?fee_in_collateral=true&first=150"
                f"&occurred_after={after_ms}&occurred_before={before_ms}"
            )
            if cursor:
                path += f"&after={cursor}"
            try:
                body = self._request("GET", path, auth=True)
            except LiveExecError:
                break
            chunk = body.get("data") or []
            if isinstance(chunk, list):
                rows.extend(chunk)
            cursor = body.get("cursor")
            if not cursor or not chunk:
                break
        # Bucket by outcome name.
        by_side = {"Up": [], "Down": []}
        for row in rows:
            name = (row.get("marketOutcomeName") or row.get("outcome") or "").strip().lower()
            mq = (row.get("marketQuestion") or "").lower()
            if question and mq and question not in mq and mq not in question:
                continue
            side = None
            if name in ("up", "yes"):
                side = "Up"
            elif name in ("down", "no"):
                side = "Down"
            if not side:
                continue
            try:
                amt = float(row.get("amount") or 0) / WEI
            except (TypeError, ValueError):
                continue
            if amt > 0:
                by_side[side].append(amt)
        for side, amts in by_side.items():
            if not amts:
                continue
            side_orders = [o for o in live if o.side == side and o.exchange_rebate_usd is None]
            if not side_orders:
                continue
            total = sum(amts)
            size_sum = sum(o.filled_size for o in side_orders) or 1.0
            for o in side_orders:
                o.exchange_rebate_usd = total * (o.filled_size / size_sum)

    def redeem_outcome(self, market_id: str, side: str, shares: float) -> bool:
        """Redeem winning outcome tokens after resolution. Returns True on success."""
        if shares <= 0:
            return False
        info = self.market_info(market_id)
        condition_id = info.get("condition_id") or ""
        if not condition_id:
            raise LiveExecError(f"market {market_id} missing conditionId")
        index_set = 1 if side == "Up" else 2
        amount = None
        if info["is_neg_risk"]:
            amount = int(round(shares * WEI))
        result = self._builder.redeem_positions(
            condition_id,
            index_set,
            amount,
            is_neg_risk=info["is_neg_risk"],
            is_yield_bearing=info["is_yield_bearing"],
        )
        return bool(getattr(result, "success", False))

    def settle_live(self, state, outcome: str) -> list[str]:
        """Apply exchange rebates and redeem the winning side. Idempotent per window."""
        if getattr(state, "_live_settle_done", False):
            return []
        notes = []
        orders = list(getattr(state, "orders", None) or [])
        try:
            self.apply_maker_rebates(
                orders,
                int(state.window_start),
                int(state.window_end),
                market_id=str(state.market_id) if state.market_id else None,
            )
            if any(o.exchange_rebate_usd is not None for o in orders if o.filled):
                notes.append("live_rebates_applied")
        except Exception as e:
            notes.append(f"live_rebates_failed_{type(e).__name__}")
        if outcome in ("Up", "Down"):
            held = sum(o.filled_size for o in orders if o.side == outcome and o.filled)
            if held > 0:
                try:
                    ok = self.redeem_outcome(str(state.market_id), outcome, held)
                    notes.append("live_redeemed" if ok else "live_redeem_failed")
                except Exception as e:
                    notes.append(f"live_redeem_failed_{type(e).__name__}")
        state._live_settle_done = True
        return notes


def build_live_executor(private_key: str | None = None, *, testnet: bool = False,
                        set_approvals: bool = True) -> LiveExecutor:
    """Factory: private key from arg or ``PREDICT_PRIVATE_KEY`` env."""
    import os

    key = (private_key or os.environ.get("PREDICT_PRIVATE_KEY") or "").strip()
    return LiveExecutor(key, testnet=testnet, set_approvals=set_approvals)
