"""Earned Size, Harvest Before Graduation.

Deterministic pump.fun paper-trading bot for agent-fun/replay/v2.

Design (robustness first, because the final window does not exist yet):
the only lane trusted with large size is a dip-reload on a curve that
already proved demand (high peak reserve, a real retrace, still heavily
traded by many distinct buyers). Runner and late-graduation lanes exist
but with stricter gates than the dip lane, because loose momentum was
the toxic family in earlier sprints. Size is earned: a position grows
toward its equity-fraction target only while the curve's real reserve
makes fresh highs and the position is already winning. Every buy stays
at 70% of the harness 1%-of-reserve cap (a reserve dip during the
2-slot latency must not reject it), and 0.02 SOL of cash is always left
unspent so a sell can never fail for insufficient cash (the tx fee is
paid from cash). Exits are mechanical: harvest before graduation,
shock-sell bail, dip take-profit, trailing exit, hard stop, stale exit.
A paced 0.015 SOL probe round-trips liquid coins so the >=20-coin /
>=0.01 SOL guardrail is met with margin (target 32) without crowding
the main lanes' position slots.

No clock, no network, no randomness: identical input, identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- parameters (close to the proven Dec-14 family; small de-risk only) ---
CASH_RESERVE = 20_000_000            # 0.02 SOL always left unspent
DIP_PEAK_SOL = 35                    # peak real reserve required
DIP_RETRACE_BPS = 1200               # >=12% below peak reserve
DIP_VOL50_SOL = 60                   # gross volume, last 50 slots
DIP_BUYERS50 = 25                    # distinct buyers, last 50 slots
DIP_MIN_RES_SOL = 18
DIP_ALLOC_BPS = 6500                 # 65% of equity target (was 70%)
DIP_TP_BPS = 13800                   # take profit at +38% value/cost
RUNNER_RES_LO, RUNNER_RES_HI = 54, 74
RUNNER_MAX_AGE = 1400                # slots since creation
RUNNER_BUYERS50 = 22
RUNNER_NET25_SOL = 22                # net inflow, last 25 slots
LATE_RES_LO, LATE_RES_HI = 56, 77
LATE_NET25_SOL = 18
LATE_VOL50_SOL = 160
LATE_ALLOC_BPS = 5500
HARVEST_RES_SOL = 77                 # sell everything at/above this reserve
SHOCK_BPS = 550                      # one sell >=5.5% of reserve -> bail
TRAIL_ARM_BPS = 11800                # trailing arms once ratio >= 1.18
TRAIL_KEEP_BPS = 7200                # exit at 72% of peak value ratio
STOP_BPS = 5700                      # hard stop at 57% of cost
STALE_SLOTS = 800
COOLDOWN_SLOTS = 140
ADD_STEP_SOL = 7                     # reserve must make a +7 SOL fresh high
ADD_MIN_WIN_BPS = 11600              # and position winning >=16%
MIN_BUY = SOL // 20                  # 0.05 SOL smallest main-lane buy
PROBE_BUY = 15_000_000               # 0.015 SOL probe round trip
PROBE_TARGET = 32                    # coins to round-trip (guardrail: 20)
PROBE_MIN_RES_SOL = 11
PROBE_VOL50_SOL = 24
SLIPPAGE_BPS = 10000
# ---------------------------------------------------------------------------


class Coin:
    __slots__ = ("created", "peak_res", "trades", "cooldown_until",
                 "lane", "entry_slot", "peak_ratio", "last_add_res", "probe")

    def __init__(self, created):
        self.created = created
        self.peak_res = 0
        self.trades = deque()        # (slot, signed_lamports, user, is_buy)
        self.cooldown_until = -1
        self.lane = None
        self.entry_slot = -1
        self.peak_ratio = 0
        self.last_add_res = 0
        self.probe = 0               # 0 none, 1 buy sent, 2 held, 3 done


coins = {}
probes_done = 0


def get_coin(mint, created):
    c = coins.get(mint)
    if c is None:
        c = Coin(created)
        coins[mint] = c
    elif c.created is None and created is not None:
        c.created = created
    return c


def window_stats(c, slot):
    """(gross vol 50 slots, net inflow 25 slots, distinct buyers 50) in lamports."""
    while c.trades and c.trades[0][0] < slot - 50:
        c.trades.popleft()
    vol50 = net25 = 0
    buyers = set()
    for s, signed, user, is_buy in c.trades:
        vol50 += signed if signed >= 0 else -signed
        if s >= slot - 25:
            net25 += signed
        if is_buy:
            buyers.add(user)
    return vol50, net25, len(buyers)


def position_value(state, mint):
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return pos.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def equity(state):
    return state.cash + sum(position_value(state, m) for m in state.positions)


def alloc_band_bps(reserve_sol):
    """Deeper curves earn a bigger equity fraction."""
    if reserve_sol < 45:
        return 2000
    if reserve_sol < 60:
        return 3300
    if reserve_sol < 70:
        return 4800
    return 5800


def on_batch(state, batch):
    global probes_done
    slot = state.slot
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = []
    free = state.free_cash_lamports()
    touched = []
    shock = set()

    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            get_coin(mint, e["slot"])
            continue
        if e["event"] != "TradeEvent":
            continue
        c = get_coin(mint, None)
        amount = int(e["sol_amount"])
        c.trades.append((e["slot"], amount if e["is_buy"] else -amount,
                         e.get("user", ""), bool(e["is_buy"])))
        curve = state.curves.get(mint)
        if curve is not None:
            res = curve.real_quote_reserves
            if res > c.peak_res:
                c.peak_res = res
            if not e["is_buy"] and res > 0 and amount * 10000 >= res * SHOCK_BPS:
                shock.add(mint)
        if mint not in touched:
            touched.append(mint)

    def sell_all(mint):
        pos = state.positions.get(mint)
        if pos is None or len(orders) >= max_orders:
            return False
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        return True

    def pending_mints(side):
        return {p.order["mint"] for p in state.pending.values()
                if p.order["side"] == side}

    # --- exits first: they free slots and cash for entries ------------------
    for mint in sorted(state.positions):
        if mint in pending_mints("sell"):
            continue
        c = get_coin(mint, None)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if c.probe == 2:             # probe held: round-trip it straight back
            if sell_all(mint):
                c.probe = 3
                probes_done += 1
            continue
        if c.lane is None:
            continue
        pos = state.positions[mint]
        value = position_value(state, mint)
        ratio = value * 10000 // pos.cost_lamports if pos.cost_lamports > 0 else 0
        if ratio > c.peak_ratio:
            c.peak_ratio = ratio
        res_sol = curve.real_quote_reserves / SOL
        reason = (
            res_sol >= HARVEST_RES_SOL
            or mint in shock
            or (c.lane == "dip" and ratio >= DIP_TP_BPS)
            or (c.peak_ratio >= TRAIL_ARM_BPS
                and ratio * 10000 <= c.peak_ratio * TRAIL_KEEP_BPS)
            or (0 < ratio <= STOP_BPS)
            or (c.entry_slot >= 0 and slot - c.entry_slot > STALE_SLOTS)
        )
        if reason and sell_all(mint):
            c.lane = None
            c.peak_ratio = 0
            c.last_add_res = 0
            c.cooldown_until = slot + COOLDOWN_SLOTS

    eq = equity(state)
    committed = state.committed_position_count()
    max_pos = caps["max_open_positions"]

    def try_buy(mint, target_lamports):
        """Buy toward an equity-fraction target; returns lamports committed."""
        nonlocal free
        if len(orders) >= max_orders:
            return 0
        # 70% of the 1%-of-reserve cap: reserve can fall during latency.
        cap = state.max_buy_lamports(mint) * 70 // 100
        room = target_lamports - position_value(state, mint)
        amount = min(cap, room, free - CASH_RESERVE - tx)
        if amount < MIN_BUY:
            return 0
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        return amount

    # --- pyramid adds: fresh reserve highs only, never average down ---------
    for mint in sorted(state.positions):
        if mint in pending_mints("sell") or mint in pending_mints("buy"):
            continue
        c = get_coin(mint, None)
        curve = state.curves.get(mint)
        if c.lane is None or curve is None or curve.complete:
            continue
        res = curve.real_quote_reserves
        if res <= c.last_add_res + ADD_STEP_SOL * SOL:
            continue
        pos = state.positions[mint]
        if position_value(state, mint) * 10000 < pos.cost_lamports * ADD_MIN_WIN_BPS:
            continue
        if c.lane == "dip":
            alloc = DIP_ALLOC_BPS
        elif c.lane == "late":
            alloc = LATE_ALLOC_BPS
        else:
            alloc = alloc_band_bps(res / SOL)
        if try_buy(mint, eq * alloc // 10000):
            c.last_add_res = max(c.last_add_res, res)

    # --- fresh entries, deepest reserve first -------------------------------
    candidates = []
    for mint in touched:
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in state.positions:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        candidates.append((curve.real_quote_reserves, mint))
    candidates.sort(key=lambda t: (-t[0], t[1]))

    for res, mint in candidates:
        if committed >= max_pos or len(orders) >= max_orders:
            break
        c = get_coin(mint, None)
        if slot < c.cooldown_until or c.probe in (1, 2):
            continue
        res_sol = res / SOL
        vol50, net25, buyers50 = window_stats(c, slot)
        lane = alloc = None
        if (c.peak_res >= DIP_PEAK_SOL * SOL
                and res * 10000 <= c.peak_res * (10000 - DIP_RETRACE_BPS)
                and vol50 >= DIP_VOL50_SOL * SOL and buyers50 >= DIP_BUYERS50
                and res_sol >= DIP_MIN_RES_SOL):
            lane, alloc = "dip", DIP_ALLOC_BPS
        elif (LATE_RES_LO <= res_sol <= LATE_RES_HI
                and net25 >= LATE_NET25_SOL * SOL
                and vol50 >= LATE_VOL50_SOL * SOL):
            lane, alloc = "late", LATE_ALLOC_BPS
        elif (RUNNER_RES_LO <= res_sol <= RUNNER_RES_HI
                and c.created is not None and slot - c.created <= RUNNER_MAX_AGE
                and buyers50 >= RUNNER_BUYERS50
                and net25 >= RUNNER_NET25_SOL * SOL):
            lane, alloc = "runner", alloc_band_bps(res_sol)
        if lane is None:
            continue
        if try_buy(mint, eq * alloc // 10000):
            c.lane = lane
            c.entry_slot = slot
            c.peak_ratio = 0
            c.last_add_res = res
            committed += 1

    # --- guardrail probes: one in flight, never crowding the lanes ----------
    probe_in_flight = any(c.probe in (1, 2) for c in coins.values())
    if (probes_done < PROBE_TARGET and not probe_in_flight
            and committed <= max_pos - 2 and len(orders) < max_orders
            and free - CASH_RESERVE - tx >= PROBE_BUY):
        for res, mint in candidates:
            c = get_coin(mint, None)
            if c.probe != 0 or c.lane is not None or slot < c.cooldown_until:
                continue
            if res < PROBE_MIN_RES_SOL * SOL or state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            vol50, _, _ = window_stats(c, slot)
            if vol50 < PROBE_VOL50_SOL * SOL:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_BUY,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= PROBE_BUY + tx
            c.probe = 1
            break

    # Probe buy filled -> mark held so the exit pass round-trips it;
    # a probe buy that never landed frees the probe slot again.
    in_flight = {p.order["mint"] for p in state.pending.values()}
    in_flight.update(o["mint"] for o in orders)
    for mint, c in coins.items():
        if c.probe != 1:
            continue
        if mint in state.positions and c.lane is None:
            c.probe = 2
        elif mint not in in_flight and mint not in state.positions:
            c.probe = 0

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
