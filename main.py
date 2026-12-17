"""Pump.fun 6h paper sprint bot: dip buys, rare momentum, guardrail churn.

Backtesting on the kit's dev window: chasing pumps and buying every
young coin that attracts money are both strongly negative after the
~1.25% a-side fees and 2-slot latency (hundreds of round trips, most
coins die). Two sleeves survived: (1) dip buys -- a coin with 5-40 SOL
of real reserves that has fallen 20-45% over ~2.5 minutes while buyers
are still stepping in (buy volume at least sell volume) -- sold at
+40% / -20% / ~10-minute time stop; (2) rare, very selective momentum
entries (10+ buys from 8+ wallets in ~1 minute, buy volume 5x sell
volume, at most one entry per ~20 minutes) given room to run to +80%.
Separately, small 0.012 SOL churn round trips on liquid, stable coins
satisfy the 20-coin round-trip guardrail. Deterministic, max 5 open.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
coins = {}
done_coins = set()
tried = set()
first_slot = None
last_churn = -10**9
last_momentum = -10**9


def coin(mint, slot):
    c = coins.get(mint)
    if c is None:
        c = coins[mint] = {
            "created": slot, "trades": deque(), "kind": None,
            "entered": None, "peak": 0.0,
        }
    return c


def sell_value(curve, tokens):
    vt = curve.virtual_token_reserves
    if vt <= 0 or tokens <= 0:
        return 0
    return curve.virtual_quote_reserves * tokens // (vt + tokens)


def on_batch(state, batch):
    global first_slot, last_churn, last_momentum
    slot = state.slot
    if first_slot is None:
        first_slot = slot
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        c = coin(mint, e["slot"])
        if e["event"] == "CreateEvent":
            c["created"] = e["slot"]
        elif e["event"] == "TradeEvent":
            c["trades"].append(
                (e["slot"], e["is_buy"], int(e["quote_amount"]), e["user"],
                 int(e["virtual_quote_reserves"]) / max(1, int(e["virtual_token_reserves"])))
            )
            touched.append(mint)
        while c["trades"] and c["trades"][0][0] < slot - 750:
            c["trades"].popleft()

    orders = []
    selling = set()
    for mint, held in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        c = coin(mint, slot)
        if c["entered"] is None:
            c["entered"] = slot
            c["kind"] = c["kind"] or "momentum"
        value = sell_value(curve, held.token_amount) * 9875 // 10000
        pnl = value / held.cost_lamports - 1 if held.cost_lamports else 0.0
        c["peak"] = max(c["peak"], pnl)
        age = slot - c["entered"]
        if c["kind"] == "churn":
            reason = age >= 150 or pnl >= 0.06 or pnl <= -0.06
        elif c["kind"] == "dip":
            reason = pnl >= 0.40 or pnl <= -0.20 or (age >= 1500 and pnl < 0.05) or age >= 4500
        else:
            reason = (
                pnl >= 0.80 or pnl <= -0.35
                or (c["peak"] >= 0.50 and pnl <= c["peak"] - 0.30)
                or (age >= 3000 and pnl < 0.10) or age >= 9000
            )
        if reason and len(orders) < 16:
            orders.append(
                {"side": "sell", "mint": mint, "token_amount": held.token_amount,
                 "max_slippage_bps": 5000}
            )
            selling.add(mint)
            if held.cost_lamports >= 10_000_000:
                done_coins.add(mint)
            c["entered"] = None
            c["kind"] = None
            c["peak"] = 0.0

    slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    seen = set()
    for mint in touched:
        if slots_free <= 0 or len(orders) >= 16:
            break
        if mint in seen or mint in state.positions or mint in selling or mint in tried:
            continue
        seen.add(mint)
        c = coins[mint]
        if c["kind"] is not None:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real = curve.real_quote_reserves
        kind = None
        # Dip sleeve.
        if 5 * SOL <= real <= 40 * SOL:
            recent = [t for t in c["trades"] if t[0] >= slot - 375]
            buys = [t for t in recent if t[1]]
            sells = [t for t in recent if not t[1]]
            bv = sum(t[2] for t in buys)
            sv = sum(t[2] for t in sells)
            if (
                len(recent) >= 6 and recent[0][4] > 0
                and -0.45 <= recent[-1][4] / recent[0][4] - 1 <= -0.20
                and len(buys) >= 5 and bv >= 500_000_000 and bv >= sv
                and len({t[3] for t in buys}) >= 4
            ):
                kind = "dip"
        # Selective momentum sleeve, at most one entry per ~20 minutes.
        if kind is None and slot - last_momentum >= 6000:
            if 2 * SOL <= real <= 6 * SOL and slot - c["created"] <= 750:
                recent = [t for t in c["trades"] if t[0] >= slot - 150]
                buys = [t for t in recent if t[1]]
                sells = [t for t in recent if not t[1]]
                bv = sum(t[2] for t in buys)
                sv = sum(t[2] for t in sells)
                if (
                    len(recent) >= 10 and recent[0][4] > 0
                    and 0.05 <= recent[-1][4] / recent[0][4] - 1 <= 0.50
                    and len(buys) >= 10 and bv >= 1_500_000_000
                    and (sv == 0 or bv >= 5 * sv)
                    and len({t[3] for t in buys}) >= 8
                ):
                    kind = "momentum"
        if kind is None:
            continue
        amount = min(state.max_buy_lamports(mint) * 95 // 100, 100_000_000)
        if amount < 12_000_000 or free < amount + tx:
            continue
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": amount,
             "max_slippage_bps": 2000}
        )
        tried.add(mint)
        if kind == "momentum":
            last_momentum = slot
        c["kind"] = kind
        c["entered"] = slot
        c["peak"] = 0.0
        slots_free -= 1
        free -= amount + tx

    # Guardrail churn: pace toward 24 distinct round trips over ~6h.
    elapsed = slot - first_slot
    pace_target = 24 * elapsed // 54000
    if (
        len(done_coins) < 24
        and len(done_coins) + state.committed_position_count() <= pace_target + 2
        and slot - last_churn >= 600
        and slots_free > 1
        and len(orders) < 16
    ):
        for mint in touched:
            if mint in state.positions or mint in selling or mint in done_coins:
                continue
            c = coins[mint]
            if c["kind"] is not None:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            real = curve.real_quote_reserves
            if real < 5 * SOL or real > 60 * SOL:
                continue
            recent = [t for t in c["trades"] if t[0] >= slot - 75]
            if len(recent) < 8 or recent[0][4] <= 0:
                continue
            if abs(recent[-1][4] / recent[0][4] - 1) > 0.05:
                continue
            amount = 12_000_000
            if free < amount + tx:
                break
            orders.append(
                {"side": "buy", "mint": mint, "quote_lamports": amount,
                 "max_slippage_bps": 1500}
            )
            c["kind"] = "churn"
            c["entered"] = slot
            c["peak"] = 0.0
            last_churn = slot
            break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
