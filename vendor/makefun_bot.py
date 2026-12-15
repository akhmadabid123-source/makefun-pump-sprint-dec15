"""Minimal agent-fun/replay/v2 wire shim (own implementation, stdlib only).

Reads one JSON line at a time from stdin (hello, then batches, then done),
keeps account / positions / curve reserves / pending orders current, calls
on_batch(state, batch) per batch and writes exactly one reply line per
batch echoing its seq. u64 values arrive as decimal strings; amounts
returned may be ints and are written back as decimal strings. Client ids
are assigned o1, o2, ... when the bot leaves them out.

stdout carries replies only. No clock, no randomness, no environment reads:
identical input produces byte-identical replies.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000


class Curve:
    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class PendingOrder:
    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class BotState:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"],
                        "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._used = set()
        self._next = 1

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return (curve.real_quote_reserves
                * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS)

    def committed_position_count(self):
        mints = set(self.positions)
        for p in self.pending.values():
            if p.order["side"] == "buy":
                mints.add(p.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for p in self.pending.values():
            free -= tx
            if p.order["side"] == "buy":
                free -= int(p.order["quote_lamports"])
        return free

    def _curve(self, mint, created_slot, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, created_slot, slot)
            self.curves[mint] = curve
        return curve

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = Holding(
                    tokens, int(p["cost_lamports"]))

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
        self._set_account(batch["account"])
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is not None and m["slot"] < curve.reserves_slot:
                continue
            curve = self._curve(m["mint"], None, m["slot"])
            curve.virtual_token_reserves = int(m["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(m["virtual_quote_reserves"])
            curve.real_token_reserves = int(m["real_token_reserves"])
            curve.real_quote_reserves = int(m["real_quote_reserves"])
            curve.reserves_slot = m["slot"]
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self._curve(e["mint"], e["slot"], e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self._curve(e["mint"], None, e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = int(e["real_quote_reserves"])
                curve.reserves_slot = e["slot"]
                curve.trades += 1
            else:
                self._curve(e["mint"], None, e["slot"]).complete = True

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def to_orders(self, result):
        if result is None:
            return []
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(result) > cap:
            raise ValueError(
                f"batch {self.seq}: {len(result)} orders over cap {cap}")
        taken = {o["client_id"] for o in result if o.get("client_id")}
        orders = []
        for o in result:
            cid = o.get("client_id")
            if cid is None:
                while True:
                    cid = f"o{self._next}"
                    self._next += 1
                    if cid not in self._used and cid not in taken:
                        break
            taken.add(cid)
            amount_key = "quote_lamports" if o["side"] == "buy" else "token_amount"
            orders.append({
                "side": o["side"],
                "client_id": cid,
                "mint": o["mint"],
                amount_key: str(int(o[amount_key])),
                "max_slippage_bps": int(o["max_slippage_bps"]),
            })
        return orders

    def record_orders(self, orders):
        for order in orders:
            self._used.add(order["client_id"])
            self.pending[order["client_id"]] = PendingOrder(
                order, self.seq, self.slot)


def run(on_batch, on_hello=None, on_done=None, *, input=None, output=None):
    """Speak agent-fun/replay/v2 on stdin/stdout until done."""
    src = input if input is not None else sys.stdin.buffer
    out = output if output is not None else sys.stdout
    state = None
    batches = 0
    for raw in src:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ValueError("second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ValueError(f"protocol {msg.get('protocol')!r} != {PROTOCOL}")
            state = BotState(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind == "batch":
            if state is None:
                raise ValueError("batch before hello")
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            text = json.dumps({"type": "reply", "seq": msg["seq"],
                               "orders": orders},
                              separators=(",", ":"), ensure_ascii=False)
            if len(text.encode("utf-8")) > 65_536:
                raise ValueError(f"batch {msg['seq']}: reply over 64 KiB")
            state.record_orders(orders)
            out.write(text + "\n")
            out.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ValueError("done before hello")
            state.apply_done(msg)
            if on_done is not None:
                on_done(state, msg)
            return state, msg, batches
        else:
            raise ValueError(f"unknown message type {kind!r}")
    raise ValueError("input ended before done")
