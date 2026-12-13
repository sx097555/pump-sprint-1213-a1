#!/usr/bin/env python3
"""Pump Sprint momentum bot for the agent-fun/replay/v2 protocol.

Self-contained (standard library only): reads hello/batch/done JSON lines on
stdin, writes one reply per batch echoing its seq, with buy/sell orders.

Strategy, in one breath: only touch curves that have survived their launch
(age gate), then follow accelerating net SOL inflow near the window high.
The first buy is small; size is added only into strength (pyramid), so a
false start costs little and a runner gets real size. Exits are a stop
loss, a trailing stop armed after a modest gain, a flow-fade exit and a
hard time limit, which also guarantees turnover. A pacing probe keeps the
20-distinct-coin round-trip guardrail reachable even in a quiet window:
when completed round trips lag the pace the 6h window implies, it buys a
tiny liquid curve and sells it as soon as the buy lands.

Deterministic: no clock, no randomness, no environment reads; every scan
is over insertion-ordered dicts or an explicitly sorted list, so two runs
on the same input produce byte-identical replies.
"""

import json
import sys

SOL = 1_000_000_000

# --- entry knobs -----------------------------------------------------------
WINDOW_SLOTS = 40          # tape lookback for the entry signal (~16s)
MIN_NET_SOL = 0.8          # net inflow over the window; fees are 1.25%/side,
                           # so demand flow well above round-trip cost
MIN_BUYS = 3               # buy trades in the window
MIN_BUYERS = 4             # distinct buyers: one wallet pumping is a trap
MIN_PRICE_UP = 0.04        # price vs window start: confirmed, not guessed
MAX_PRICE_UP = 1.20        # already doubled inside one window: too late
NEAR_HIGH = 0.93           # price must sit near the window high
ACCEL_RATIO = 0.8          # newer-half net >= 0.8 * older-half net
MAX_BUYER_SHARE = 0.60     # largest buyer share of window buy SOL
MIN_REAL_SOL = 3.0         # real reserve floor: cap (1%) then allows 0.03
MAX_REAL_SOL = 70.0        # past this the curve is late-stage, upside thin
MIN_AGE_SLOTS = 400        # fresh curves are mostly bundled launches

# --- sizing knobs ----------------------------------------------------------
INITIAL_SOL = 0.12         # first buy: cheap probe of the signal
ADD_SOL = 0.25             # each pyramid add, into strength only
STAKE_SOL = 1.5            # total per position; 5 slots x 1.5 < 10 SOL
MIN_BUY_SOL = 0.02         # below this tx fees (0.000105) still fine but
                           # the 0.01 round-trip bar needs headroom
ADD_GAP_SLOTS = 20         # minimum spacing between adds
BUY_SLIPPAGE_BPS = 1200    # latency is 2 slots; wider invites bad fills
SELL_SLIPPAGE_BPS = 10000  # exits must land, whatever the price

# --- exit knobs ------------------------------------------------------------
STOP_LOSS = 0.82           # sell whole when value < 82% of invested
TRAIL_ARM = 1.08           # trailing stop arms at +8% over invested
TRAIL_KEEP = 0.75          # then sell on a 25% give-back from the peak
FADE_SLOTS = 20            # flow-fade lookback
FADE_NET_SOL = -1.5        # net outflow this deep while underwater: leave
MAX_HOLD_SLOTS = 1500      # ~10 minutes; forces turnover for the 20-coin bar
COOLDOWN_SLOTS = 200       # rest a coin after exiting it
MAX_ENTRIES = 3            # entries per coin over the whole run

# --- guardrail pacing ------------------------------------------------------
TARGET_COINS = 26          # aim above the 20-coin minimum bar
ASSUMED_WINDOW_SLOTS = 54_000  # 6h at ~0.4s/slot
PROBE_SOL = 0.02           # probe size: >= 0.01 bar with fee headroom
PROBE_MIN_REAL_SOL = 3.0   # probe only liquid curves (cap >= 0.03)

# --- drawdown guard --------------------------------------------------------
# The guardrail caps maximum drawdown at 50%; entries that miss it rank
# below every entry that meets it, so protecting the peak outranks PnL.
# Equity (cash + liquidation value) is marked every batch against its
# running peak: past a 25% drawdown new stakes halve, past 38% only
# guardrail probes may open, and in the last stretch of the assumed
# window everything is flattened by us rather than left to the harness.
DD_HALVE = 0.75            # equity/peak below this: stake and adds halve
DD_PROBE_ONLY = 0.62       # below this: no new momentum entries at all
END_FLATTEN_SLOTS = 2_000  # flatten inside the final ~13 assumed minutes


class Curve:
    __slots__ = ("mint", "created", "vq", "vt", "rq", "complete", "tape",
                 "entries", "last_exit")

    def __init__(self, mint, created):
        self.mint = mint
        self.created = created      # slot of CreateEvent, or None
        self.vq = 0                 # virtual quote reserves (lamports)
        self.vt = 0                 # virtual token reserves
        self.rq = 0                 # real quote reserves (lamports)
        self.complete = False
        self.tape = []              # (slot, is_buy, sol_lamports, user, price)
        self.entries = 0
        self.last_exit = -10**12

    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


class Held:
    __slots__ = ("opened", "invested", "peak", "exiting", "filled",
                 "last_buy_price", "last_buy_slot", "probe")

    def __init__(self, slot, probe):
        self.opened = slot
        self.invested = 0           # lamports sent in buys, fees included
        self.peak = 0               # best liquidation value seen
        self.exiting = False
        self.filled = False
        self.last_buy_price = 0.0
        self.last_buy_slot = slot
        self.probe = probe


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(
            fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}         # mint -> token_amount (from account)
        self.curves = {}            # mint -> Curve, first-seen order
        self.held = {}              # mint -> Held, our own bookkeeping
        self.pending = {}           # client_id -> order dict
        self.counter = 0
        self.first_slot = None
        self.slot = 0
        self.round_trips = set()    # mints with a filled buy and filled sell
        self.bought = set()         # mints with a filled buy
        self.probe_mints = set()
        self.equity_peak = self.cash  # running peak of marked equity

    # -- wire helpers --------------------------------------------------------
    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def max_buy(self, curve):
        if curve.complete:
            return 0
        bps = self.caps["max_order_bps_of_real_reserve"]
        return curve.rq * bps // 10_000

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def liquidation(self, curve, tokens):
        """What selling `tokens` pays now, curve fee deducted (lamports)."""
        if tokens <= 0 or curve.vt <= 0:
            return 0
        quote = tokens * curve.vq // (curve.vt + tokens)
        if quote > curve.rq:
            quote = curve.rq
        return quote - quote * 125 // 10_000  # 95 + 30 bps fallback fees

    # -- state folding -------------------------------------------------------
    def curve_of(self, mint, created=None):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, created)
            self.curves[mint] = curve
        elif curve.created is None and created is not None:
            curve.created = created
        return curve

    def apply(self, batch):
        self.slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
            if fill["status"] != "filled":
                continue
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.bought.add(mint)
                held = self.held.get(mint)
                if held is not None:
                    held.filled = True
                    held.invested += (int(fill["quote_lamports"])
                                      + int(fill["fee_lamports"])
                                      + int(fill["tx_fee_lamports"]))
            else:
                if mint in self.bought:
                    self.round_trips.add(mint)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = tokens
        for mark in batch["marks"]:
            curve = self.curve_of(mark["mint"])
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                curve = self.curve_of(mint, event["slot"])
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = 0
            elif kind == "TradeEvent":
                curve = self.curve_of(mint)
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.tape.append((event["slot"], event["is_buy"],
                                   int(event["sol_amount"]), event["user"],
                                   curve.price()))
                # keep the tape bounded; signals only read recent slots
                if len(curve.tape) > 400:
                    del curve.tape[:200]
            else:  # CompleteEvent: the replay closes the position itself
                self.curve_of(mint).complete = True
        # drop bookkeeping for positions that are gone and not pending
        pending_mints = {o["mint"] for o in self.pending.values()}
        for mint in list(self.held):
            if mint not in self.positions and mint not in pending_mints:
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.last_exit = self.slot
                del self.held[mint]

    # -- signal --------------------------------------------------------------
    def window_stats(self, curve, slots):
        """Net flow, buys, buyers, price path over the last `slots`."""
        since = self.slot - slots
        net = 0
        buys = 0
        buy_sol = 0
        buyers = {}
        first_price = None
        high = 0.0
        older_net = 0
        newer_net = 0
        mid = self.slot - slots // 2
        for slot, is_buy, sol, user, price in curve.tape:
            if slot < since:
                continue
            if first_price is None:
                first_price = price
            if price > high:
                high = price
            signed = sol if is_buy else -sol
            net += signed
            if slot < mid:
                older_net += signed
            else:
                newer_net += signed
            if is_buy:
                buys += 1
                buy_sol += sol
                buyers[user] = buyers.get(user, 0) + sol
        return net, buys, buyers, buy_sol, first_price, high, older_net, newer_net

    def entry_ok(self, curve):
        rq_sol = curve.rq / SOL
        if rq_sol < MIN_REAL_SOL or rq_sol > MAX_REAL_SOL:
            return False
        if curve.created is None or self.slot - curve.created < MIN_AGE_SLOTS:
            return False
        if curve.entries >= MAX_ENTRIES:
            return False
        if self.slot - curve.last_exit < COOLDOWN_SLOTS:
            return False
        (net, buys, buyers, buy_sol, first_price, high,
         older, newer) = self.window_stats(curve, WINDOW_SLOTS)
        if net < MIN_NET_SOL * SOL or buys < MIN_BUYS:
            return False
        if len(buyers) < MIN_BUYERS or buy_sol <= 0:
            return False
        if max(buyers.values()) > MAX_BUYER_SHARE * buy_sol:
            return False
        price = curve.price()
        if first_price is None or first_price <= 0 or high <= 0:
            return False
        up = price / first_price - 1.0
        if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
            return False
        if price < NEAR_HIGH * high:
            return False
        if older > 0 and newer < ACCEL_RATIO * older:
            return False
        return True

    # -- decisions -----------------------------------------------------------
    def equity_ratio(self):
        """Marked equity over its running peak (1.0 at a fresh peak)."""
        equity = self.cash
        for mint, tokens in self.positions.items():
            curve = self.curves.get(mint)
            if curve is not None:
                equity += self.liquidation(curve, tokens)
        if equity > self.equity_peak:
            self.equity_peak = equity
        if self.equity_peak <= 0:
            return 1.0
        return equity / self.equity_peak

    def decide(self, batch):
        self.apply(batch)
        ratio = self.equity_ratio()
        elapsed = self.slot - (self.first_slot or self.slot)
        flattening = elapsed >= ASSUMED_WINDOW_SLOTS - END_FLATTEN_SLOTS
        stake_scale = 0.5 if ratio < DD_HALVE else 1.0
        orders = []
        order_cap = self.caps["max_orders_per_batch"]
        free = self.free_cash()

        def send(order):
            nonlocal free
            if len(orders) >= order_cap:
                return False
            order["client_id"] = self.next_id()
            orders.append(order)
            self.pending[order["client_id"]] = order
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
            return True

        # 1) exits first: freeing a slot matters more than a new entry
        for mint in sorted(self.held):
            held = self.held[mint]
            tokens = self.positions.get(mint, 0)
            if held.exiting or tokens <= 0:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            value = self.liquidation(curve, tokens)
            if value > held.peak:
                held.peak = value
            invested = held.invested
            reason = False
            if flattening and held.filled:
                reason = True  # end of window: close on our own terms
            elif held.probe and held.filled:
                reason = True  # probe: sell as soon as the buy lands
            elif invested > 0 and value < STOP_LOSS * invested:
                reason = True
            elif (invested > 0 and held.peak >= TRAIL_ARM * invested
                    and value < TRAIL_KEEP * held.peak):
                reason = True
            elif self.slot - held.opened >= MAX_HOLD_SLOTS:
                reason = True
            elif invested > 0 and value < invested:
                net = self.window_stats(curve, FADE_SLOTS)[0]
                if net < FADE_NET_SOL * SOL:
                    reason = True
            if reason and send({"side": "sell", "mint": mint,
                                "token_amount": str(tokens),
                                "max_slippage_bps": SELL_SLIPPAGE_BPS}):
                held.exiting = True

        # 2) pyramid adds into strength
        for mint in sorted(self.held):
            held = self.held[mint]
            if held.probe or held.exiting or not held.filled:
                continue
            if held.invested >= STAKE_SOL * SOL:
                continue
            if self.slot - held.last_buy_slot < ADD_GAP_SLOTS:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.price() < 0.99 * held.last_buy_price:
                continue
            if self.window_stats(curve, FADE_SLOTS)[0] < 0:
                continue
            amount = min(int(ADD_SOL * stake_scale * SOL),
                         self.max_buy(curve),
                         int(STAKE_SOL * stake_scale * SOL) - held.invested)
            if amount < MIN_BUY_SOL * SOL or free < amount + self.tx_fee:
                continue
            if send({"side": "buy", "mint": mint,
                     "quote_lamports": str(amount),
                     "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                held.last_buy_price = curve.price()
                held.last_buy_slot = self.slot

        # 3) new momentum entries, strongest net flow first; the drawdown
        # guard and the end-of-window flatten can veto them entirely
        slots_left = self.caps["max_open_positions"] - self.committed()
        if flattening or ratio < DD_PROBE_ONLY:
            slots_left = 0
        if slots_left > 0:
            scored = []
            for mint, curve in self.curves.items():
                if mint in self.held or curve.complete:
                    continue
                if self.entry_ok(curve):
                    net = self.window_stats(curve, WINDOW_SLOTS)[0]
                    scored.append((-net, mint))
            scored.sort()
            for _neg_net, mint in scored:
                if slots_left <= 0:
                    break
                curve = self.curves[mint]
                amount = min(int(INITIAL_SOL * SOL), self.max_buy(curve))
                if amount < MIN_BUY_SOL * SOL or free < amount + self.tx_fee:
                    continue
                if send({"side": "buy", "mint": mint,
                         "quote_lamports": str(amount),
                         "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                    held = Held(self.slot, probe=False)
                    held.last_buy_price = curve.price()
                    self.held[mint] = held
                    curve.entries += 1
                    slots_left -= 1

        # 4) guardrail probe: keep the 20-coin pace reachable; late in the
        # window a shortfall against the hard 20 bar overrides the pace
        pace_need = TARGET_COINS * elapsed / ASSUMED_WINDOW_SLOTS
        done_or_open = len(self.round_trips) + len(self.held)
        urgent = (elapsed > 0.7 * ASSUMED_WINDOW_SLOTS
                  and done_or_open < 20)
        if ((done_or_open < pace_need or urgent)
                and not flattening
                and self.committed() < self.caps["max_open_positions"]):
            for mint in sorted(self.curves):
                curve = self.curves[mint]
                if mint in self.held or curve.complete:
                    continue
                if mint in self.round_trips:
                    continue
                if curve.rq < PROBE_MIN_REAL_SOL * SOL:
                    continue
                amount = min(int(PROBE_SOL * SOL), self.max_buy(curve))
                if amount < int(0.011 * SOL) or free < amount + self.tx_fee:
                    continue
                if send({"side": "buy", "mint": mint,
                         "quote_lamports": str(amount),
                         "max_slippage_bps": BUY_SLIPPAGE_BPS}):
                    self.held[mint] = Held(self.slot, probe=True)
                    self.probe_mints.add(mint)
                break

        return orders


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
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
