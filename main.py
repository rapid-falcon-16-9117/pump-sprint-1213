"""Pump.fun 6h paper sprint bot: dip-rebound entries with pacing tiers.

Idea: most pump.fun coins spike then bleed. We only buy a coin after it has
already fallen hard from its own peak and started bouncing, with recent flow
tilted to buys, so the round-trip fee (~2.5%) is paid only when a rebound is
visibly under way. Exits are mechanical: tight stop, trailing take-profit,
time stop.

Guardrail pacing: the run needs round trips on >=20 distinct mints in 6h.
Strict filters alone can starve that in a quiet window, so entry thresholds
relax in tiers as elapsed time grows while the distinct-mint count is behind
the pace line (target ~= 20 * elapsed / 6h, plus a small buffer). Desperation
buys near the end are sized small so meeting the mint count costs little.

Deterministic: decisions use only batch slots and event timestamps.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL
WINDOW_SEC = 6 * 3600          # final window length
TARGET_MINTS = 24              # guardrail is 20; pace ahead for margin
FLOW_WINDOW_SEC = 600          # buy-share lookback
MAX_HOLD_SEC = 50 * 60
STALE_SEC = 15 * 60            # no trades on a held mint -> exit
COOLDOWN_SEC = 20 * 60         # per-mint re-entry cooldown
MAX_ENTRIES_PER_MINT = 2
STOP_LOSS = -0.09
TRAIL_ARM = 0.08              # trailing stop arms after +8%
TRAIL_GAP = 0.035             # exit on 3.5% retrace from post-entry peak
HARD_TP = 0.40
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 900

# tier: (min_drop_from_peak, min_bounce_off_trough, min_buy_share,
#        min_real_reserve_sol, min_trades, position_sol)
# Local replay of the dev dataset's first 6h (6 variants tried) favoured a
# stricter strict tier and smaller sizes on relaxed tiers: pacing buys exist
# to satisfy the mint count, so they should risk as little as possible.
TIERS = [
    (0.38, 0.040, 0.60, 15.0, 40, 0.15),   # 0 strict, on pace
    (0.24, 0.020, 0.50, 8.0, 24, 0.09),    # 1 slightly behind
    (0.16, 0.010, 0.45, 5.0, 18, 0.07),    # 2 behind
    (0.08, 0.005, 0.40, 3.0, 12, 0.05),    # 3 well behind / late
    (0.03, 0.000, 0.35, 2.0, 10, 0.03),    # 4 desperation, small size
]


class Mint:
    __slots__ = ("peak", "trough", "price", "flow", "buy_vol", "sell_vol",
                 "trades", "first_ts", "last_ts", "entries", "cooldown_until")

    def __init__(self, ts):
        self.peak = 0.0
        self.trough = 0.0
        self.price = 0.0
        self.flow = deque()       # (ts, sol_amount, is_buy)
        self.buy_vol = 0
        self.sell_vol = 0
        self.trades = 0
        self.first_ts = ts
        self.last_ts = ts
        self.entries = 0
        self.cooldown_until = 0


class Strategy:
    def __init__(self):
        self.mints = {}
        self.held = {}            # mint -> dict(entry_price, peak_price, entry_ts)
        self.bought = set()       # distinct mints ever bought (filled or sent)
        self.start_ts = None
        self.now_ts = 0
        self.batch_no = 0

    # -- helpers ---------------------------------------------------------
    def elapsed(self):
        if self.start_ts is None:
            return 0
        return max(0, self.now_ts - self.start_ts)

    def tier_index(self):
        """Pacing tier from how far distinct mints lag the pace line."""
        el = self.elapsed()
        target = TARGET_MINTS * (el + 1800) / WINDOW_SEC
        deficit = target - len(self.bought)
        if el > WINDOW_SEC - 2700 and len(self.bought) < 20:
            return 4
        if deficit <= 0:
            return 0
        if deficit <= 3:
            return 1
        if deficit <= 7:
            return 2
        if deficit <= 12:
            return 3
        return 4

    def _track(self, ev):
        mint = ev["mint"]
        ts = int(ev.get("timestamp") or 0)
        if ts:
            if self.start_ts is None:
                self.start_ts = ts
            self.now_ts = max(self.now_ts, ts)
        m = self.mints.get(mint)
        if m is None:
            m = Mint(ts)
            self.mints[mint] = m
        if ev["event"] != "TradeEvent":
            return m
        vt = int(ev["virtual_token_reserves"])
        vq = int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves") or 0)
        if vt > 0 and vq > 0:
            price = vq / vt
            m.price = price
            if price >= m.peak:
                m.peak = price
                m.trough = price
            elif m.trough == 0.0 or price < m.trough:
                m.trough = price
        m.trades += 1
        m.last_ts = ts or m.last_ts
        amount = int(ev.get("sol_amount") or ev.get("quote_amount") or 0)
        is_buy = bool(ev.get("is_buy"))
        m.flow.append((ts, amount, is_buy))
        if is_buy:
            m.buy_vol += amount
        else:
            m.sell_vol += amount
        cutoff = ts - FLOW_WINDOW_SEC
        while m.flow and m.flow[0][0] < cutoff:
            _, amt, was_buy = m.flow.popleft()
            if was_buy:
                m.buy_vol -= amt
            else:
                m.sell_vol -= amt
        return m

    def _buy_share(self, m):
        total = m.buy_vol + m.sell_vol
        if total <= 0:
            return 0.0
        return m.buy_vol / total

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        self.batch_no += 1
        orders = []
        touched = []
        for ev in batch["events"]:
            self._track(ev)
            if ev["event"] == "TradeEvent":
                touched.append(ev["mint"])

        # Reconcile held bookkeeping with reported positions.
        for mint in list(self.held):
            if mint not in state.positions and not any(
                    p.order["side"] == "buy" and p.order["mint"] == mint
                    for p in state.pending.values()):
                del self.held[mint]

        el = self.elapsed()
        flatten = el >= WINDOW_SEC - 600

        # Exits first: held mints that traded, plus a periodic sweep.
        check = set(touched)
        if self.batch_no % 200 == 0 or flatten:
            check.update(self.held)
        for mint in sorted(check):
            info = self.held.get(mint)
            pos = state.positions.get(mint)
            if info is None or pos is None:
                continue
            if any(p.order["side"] == "sell" and p.order["mint"] == mint
                   for p in state.pending.values()):
                continue
            m = self.mints.get(mint)
            price = m.price if m else 0.0
            sell = flatten
            if price > 0 and info["entry_price"] > 0:
                info["peak_price"] = max(info["peak_price"], price)
                ret = price / info["entry_price"] - 1.0
                peak_ret = info["peak_price"] / info["entry_price"] - 1.0
                if ret <= STOP_LOSS or ret >= HARD_TP:
                    sell = True
                elif peak_ret >= TRAIL_ARM and price <= info["peak_price"] * (1.0 - TRAIL_GAP):
                    sell = True
            if self.now_ts - info["entry_ts"] >= MAX_HOLD_SEC:
                sell = True
            if m is not None and self.now_ts - m.last_ts >= STALE_SEC:
                sell = True
            if sell:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                if m is not None:
                    m.cooldown_until = self.now_ts + COOLDOWN_SEC

        # Entries: only on mints that just traded, best drop first.
        if not flatten and el < WINDOW_SEC - 1500:
            tier = self.tier_index()
            slots_free = 5 - state.committed_position_count()
            candidates = []
            for mint in set(touched):
                if mint in self.held or mint in state.positions:
                    continue
                m = self.mints[mint]
                if m.entries >= MAX_ENTRIES_PER_MINT or self.now_ts < m.cooldown_until:
                    continue
                # A repeat mint does not help the distinct count: strict only.
                t = 0 if mint in self.bought else tier
                min_drop, min_bounce, min_share, min_real, min_trades, _ = TIERS[t]
                if m.trades < min_trades or m.peak <= 0 or m.price <= 0 or m.trough <= 0:
                    continue
                drop = 1.0 - m.price / m.peak
                bounce = m.price / m.trough - 1.0
                if drop < min_drop or bounce < min_bounce:
                    continue
                if self._buy_share(m) < min_share:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < min_real * SOL:
                    continue
                candidates.append((drop, mint, t))
            candidates.sort(reverse=True)
            for drop, mint, t in candidates:
                if slots_free <= 0 or len(orders) >= 16:
                    break
                size = int(TIERS[t][5] * SOL)
                cap = state.max_buy_lamports(mint)
                size = min(size, int(cap * 0.98))
                if size < 20_000_000:        # below 0.02 SOL: fees dominate
                    continue
                if size + state.tx_fee_lamports() > state.free_cash_lamports():
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": size,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                m = self.mints[mint]
                m.entries += 1
                self.bought.add(mint)
                self.held[mint] = {"entry_price": m.price,
                                   "peak_price": m.price,
                                   "entry_ts": self.now_ts}
                slots_free -= 1

        # Occasional pruning so a long window cannot grow memory unbounded.
        if self.batch_no % 5000 == 0:
            for mint in list(self.mints):
                m = self.mints[mint]
                if mint not in self.held and self.now_ts - m.last_ts > 3600:
                    del self.mints[mint]
        return orders


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
