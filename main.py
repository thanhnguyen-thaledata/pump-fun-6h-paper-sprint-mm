# Pump.fun 6h paper sprint bot (agent-fun/replay/v2, stdin/stdout JSON lines).
#
# Strategy: early momentum scalps on freshly created bonding curves.
# A coin is bought only while its price and real SOL reserve are rising
# together with broad, buy-dominated flow; every position has a hard
# take-profit, stop-loss, trailing exit, inactivity exit and time stop,
# because most pump.fun curves end below where they started. A pacing
# rule watches the round-trip guardrail (20 distinct coins, >=0.01 SOL
# bought each) against a 6-hour slot horizon and, only if the bot is
# behind pace, adds small quick-exit trades on liquid active coins.
# Deterministic: no clock, no environment, no randomness; ties break
# on the mint address.
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- strategy parameters -------------------------------------------------
MAX_AGE_SLOTS = 2500          # only trade young curves
MIN_RQ_SOL = 2.0              # real reserve floor (also keeps the 1% cap usable)
MAX_RQ_SOL = 60.0             # avoid late, nearly-complete curves
MIN_TRADES = 20
MIN_RECENT_BUYERS = 4
MOM_SHORT_SLOTS = 300
MOM_SHORT_MIN = 0.12          # +12% over the short window
MOM_LONG_SLOTS = 1000
MOM_LONG_MIN = 0.18           # +18% over the long window (when history exists)
FLOW_SLOTS = 300
FLOW_RATIO_MIN = 4.0          # buy volume / sell volume in the flow window
FLOW_BUY_MIN_SOL = 0.5
MAX_EXTENSION = 2.2           # price / first price ceiling
BASE_SIZE_SOL = 0.30
MAX_SIZE_SOL = 0.45
BUY_SLIPPAGE_BPS = 1200
TAKE_PROFIT = 0.60
TRAIL_ARM = 0.30              # trailing exit arms after +30% peak gain
TRAIL_DROP = 0.15             # exit if price falls 15% from the peak
STOP_LOSS = -0.25
MAX_HOLD_SLOTS = 1200
INACTIVE_SLOTS = 700
REENTRY_COOLDOWN = 1000
MAX_TRIPS_PER_MINT = 2
# guardrail pacing: 27 counted round trips (20 required + buffer) inside
# roughly the first 90k slots of a 6-hour window
PACE_TARGET = 27
PACE_HORIZON_SLOTS = 90_000
GUARDRAIL_SIZE_SOL = 0.0125
GUARDRAIL_TP = 0.04
GUARDRAIL_SL = -0.06
GUARDRAIL_MAX_HOLD = 400


class Coin:
    __slots__ = ("mint", "created_slot", "first_price", "price", "rq", "trades",
                 "last_trade_slot", "complete", "history", "flow")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.first_price = None
        self.price = None
        self.rq = 0
        self.trades = 0
        self.last_trade_slot = slot
        self.complete = False
        self.history = deque()   # (slot, price, rq_lamports)
        self.flow = deque()      # (slot, signed_sol_lamports, user, is_buy)


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price", "guardrail")

    def __init__(self, mint, slot, guardrail):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = None
        self.peak_price = None
        self.guardrail = guardrail


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}       # mint -> Position (strategy view)
        self.holdings = {}        # mint -> (tokens, cost) from account
        self.pending_buy = {}     # mint -> decided slot
        self.pending_sell = set()
        self.bought_open = {}     # mint -> lamports bought in the open trip
        self.counted = set()      # mints with a counted round trip
        self.trips = {}           # mint -> completed trips
        self.last_exit_slot = {}
        self.first_slot = None
        self.seq = -1
        self.slot = -1
        self.order_no = 0

    # -- state updates ----------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply_event(self, e):
        kind = e["event"]
        slot = e["slot"]
        c = self.coin(e["mint"], slot)
        if kind == "CreateEvent":
            c.created_slot = slot
            c.rq = 0
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt > 0:
                c.price = vq / vt
                c.first_price = c.price
                c.history.append((slot, c.price, 0))
        elif kind == "TradeEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt <= 0:
                return
            c.price = vq / vt
            if c.first_price is None:
                c.first_price = c.price
            c.rq = int(e["real_quote_reserves"])
            c.trades += 1
            c.last_trade_slot = slot
            c.history.append((slot, c.price, c.rq))
            amount = int(e["quote_amount"])
            c.flow.append((slot, amount if e["is_buy"] else -amount,
                           e["user"], bool(e["is_buy"])))
            while c.history and c.history[0][0] < slot - 4000:
                c.history.popleft()
            while c.flow and c.flow[0][0] < slot - 1200:
                c.flow.popleft()
        else:  # CompleteEvent
            c.complete = True

    def apply_fill(self, f):
        mint = f["mint"]
        if f["side"] == "buy":
            self.pending_buy.pop(mint, None)
            if f["status"] == "filled":
                self.bought_open[mint] = self.bought_open.get(mint, 0) + int(f["quote_lamports"])
                pos = self.positions.get(mint)
                tokens = int(f["token_amount"])
                if pos is not None and tokens > 0:
                    pos.entry_price = int(f["quote_lamports"]) / tokens
                    pos.peak_price = pos.entry_price
            else:
                # rejected/failed buy: drop the planned position
                if mint not in self.holdings:
                    self.positions.pop(mint, None)
        else:
            self.pending_sell.discard(mint)
            if f["status"] == "filled" and mint not in self.holdings:
                if self.bought_open.get(mint, 0) >= 10_000_000:
                    self.counted.add(mint)
                self.bought_open.pop(mint, None)
                self.trips[mint] = self.trips.get(mint, 0) + 1
                self.last_exit_slot[mint] = f["slot"]
                self.positions.pop(mint, None)

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = self.slot
        # account first so fill handling knows what is still held
        self.cash = int(batch["account"]["cash_lamports"])
        self.holdings = {}
        for p in batch["account"]["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.holdings[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for f in batch["fills"]:
            self.apply_fill(f)
        traded = []
        for e in batch["events"]:
            self.apply_event(e)
            if e["event"] == "TradeEvent":
                traded.append(e["mint"])
        for m in batch["marks"]:
            c = self.coins.get(m["mint"])
            if c is not None and not c.complete:
                vt = int(m["virtual_token_reserves"])
                if vt > 0:
                    c.price = int(m["virtual_quote_reserves"]) / vt
                    c.rq = int(m["real_quote_reserves"])
        return traded

    # -- signal helpers ---------------------------------------------------
    def price_ago(self, c, slots_ago):
        target = self.slot - slots_ago
        best = None
        for slot, price, _rq in c.history:
            if slot <= target:
                best = price
            else:
                break
        return best

    def flow_stats(self, c, slots):
        buy = sell = 0
        buyers = set()
        for slot, signed, user, is_buy in c.flow:
            if slot < self.slot - slots:
                continue
            if is_buy:
                buy += signed
                buyers.add(user)
            else:
                sell -= signed
        return buy, sell, len(buyers)

    def momentum(self, c, slots):
        old = self.price_ago(c, slots)
        if old is None or old <= 0 or c.price is None:
            return None
        return c.price / old - 1.0

    def entry_signal(self, c):
        """Return a score if the coin passes every entry filter, else None."""
        if c.complete or c.price is None or c.first_price is None:
            return None
        if self.slot - c.created_slot > MAX_AGE_SLOTS:
            return None
        rq_sol = c.rq / LAMPORTS
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return None
        if c.trades < MIN_TRADES:
            return None
        if c.price / c.first_price > MAX_EXTENSION:
            return None
        mom_short = self.momentum(c, MOM_SHORT_SLOTS)
        if mom_short is None or mom_short < MOM_SHORT_MIN:
            return None
        mom_long = self.momentum(c, MOM_LONG_SLOTS)
        if mom_long is not None and mom_long < MOM_LONG_MIN:
            return None
        buy, sell, buyers = self.flow_stats(c, FLOW_SLOTS)
        if buyers < MIN_RECENT_BUYERS:
            return None
        if buy < FLOW_BUY_MIN_SOL * LAMPORTS:
            return None
        if buy < FLOW_RATIO_MIN * max(sell, 1):
            return None
        score = mom_short + 0.5 * (mom_long or 0.0) + 0.05 * min(buyers, 20)
        score += 0.10 * min(buy / max(sell, 1), 5.0)
        return score

    def guardrail_candidate(self, c):
        if c.complete or c.price is None:
            return None
        if c.rq < 3 * LAMPORTS or c.trades < 15:
            return None
        if self.slot - c.last_trade_slot > 50:
            return None
        mom = self.momentum(c, MOM_SHORT_SLOTS)
        if mom is None or mom < -0.05:
            return None
        buy, sell, _buyers = self.flow_stats(c, FLOW_SLOTS)
        if buy < sell:
            return None
        return mom + 0.001 * c.trades

    def behind_pace(self):
        elapsed = self.slot - (self.first_slot or self.slot)
        if elapsed > PACE_HORIZON_SLOTS:
            return len(self.counted) < 20
        expected = PACE_TARGET * elapsed / PACE_HORIZON_SLOTS
        have = len(self.counted | set(self.positions))
        return have < expected - 2

    # -- orders -----------------------------------------------------------
    def next_id(self):
        self.order_no += 1
        return "o%d" % self.order_no

    def buy_order(self, c, size_lamports):
        cap = c.rq * self.caps["max_order_bps_of_real_reserve"] // 10_000
        size = min(size_lamports, cap * 9 // 10)
        if size < 12_000_000 or size > self.cash - 50_000_000:
            return None
        self.cash -= size + 105_000
        return {"side": "buy", "client_id": self.next_id(), "mint": c.mint,
                "quote_lamports": str(size), "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def exits(self):
        orders = []
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            held = self.holdings.get(mint)
            if held is None or mint in self.pending_sell:
                continue
            c = self.coins.get(mint)
            if c is None or c.price is None or pos.entry_price is None:
                continue
            if pos.peak_price is None or c.price > pos.peak_price:
                pos.peak_price = c.price
            gain = c.price / pos.entry_price - 1.0
            hold = self.slot - pos.entry_slot
            reason = None
            if pos.guardrail:
                if gain >= GUARDRAIL_TP or gain <= GUARDRAIL_SL or hold >= GUARDRAIL_MAX_HOLD:
                    reason = "guardrail"
            else:
                if gain >= TAKE_PROFIT:
                    reason = "take-profit"
                elif gain <= STOP_LOSS:
                    reason = "stop-loss"
                elif (pos.peak_price / pos.entry_price - 1.0 >= TRAIL_ARM
                      and c.price <= pos.peak_price * (1.0 - TRAIL_DROP)):
                    reason = "trailing"
                elif hold >= MAX_HOLD_SLOTS:
                    reason = "time-stop"
                elif hold > 200 and self.slot - c.last_trade_slot > INACTIVE_SLOTS:
                    reason = "inactive"
                elif hold > 150:
                    buy, sell, _b = self.flow_stats(c, 200)
                    if sell > 2 * max(buy, 1) and gain < 0.10:
                        reason = "flow-flip"
            if reason is None:
                continue
            urgent = reason in ("stop-loss", "time-stop", "inactive", "guardrail")
            orders.append({"side": "sell", "client_id": self.next_id(),
                           "mint": mint, "token_amount": str(held[0]),
                           "max_slippage_bps": 3000 if urgent else 1200})
            self.pending_sell.add(mint)
        return orders

    def entries(self, traded):
        orders = []
        committed = len(set(self.holdings) | set(self.pending_buy)
                        | set(self.positions))
        free = self.caps["max_open_positions"] - committed
        if free <= 0:
            return orders
        seen = set()
        scored = []
        for mint in traded:
            if mint in seen or mint in self.positions or mint in self.pending_buy:
                continue
            seen.add(mint)
            if self.trips.get(mint, 0) >= MAX_TRIPS_PER_MINT:
                continue
            if self.slot - self.last_exit_slot.get(mint, -10 ** 9) < REENTRY_COOLDOWN:
                continue
            c = self.coins.get(mint)
            if c is None:
                continue
            score = self.entry_signal(c)
            if score is not None:
                scored.append((-score, mint, False))
        scored.sort()
        for _neg, mint, _g in scored[:free]:
            c = self.coins[mint]
            rq_sol = c.rq / LAMPORTS
            size_sol = min(MAX_SIZE_SOL, max(0.08, 0.012 * rq_sol))
            size_sol = max(size_sol, BASE_SIZE_SOL * 0.5)
            order = self.buy_order(c, int(size_sol * LAMPORTS))
            if order is None:
                continue
            orders.append(order)
            self.pending_buy[mint] = self.slot
            self.positions[mint] = Position(mint, self.slot, False)
            free -= 1
            if free <= 0:
                break
        if free > 0 and self.behind_pace():
            cands = []
            for mint in seen:
                if mint in self.positions or mint in self.pending_buy:
                    continue
                if mint in self.counted or self.trips.get(mint, 0) >= 1:
                    continue
                c = self.coins.get(mint)
                if c is None:
                    continue
                score = self.guardrail_candidate(c)
                if score is not None:
                    cands.append((-score, mint))
            cands.sort()
            for _neg, mint in cands[:free]:
                order = self.buy_order(self.coins[mint],
                                       int(GUARDRAIL_SIZE_SOL * LAMPORTS))
                if order is None:
                    continue
                orders.append(order)
                self.pending_buy[mint] = self.slot
                self.positions[mint] = Position(mint, self.slot, True)
                free -= 1
                if free <= 0:
                    break
        return orders

    def on_batch(self, batch):
        traded = self.apply_batch(batch)
        orders = self.exits()
        orders.extend(self.entries(traded))
        return orders[: self.caps["max_orders_per_batch"]]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
