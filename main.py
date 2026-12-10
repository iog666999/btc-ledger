#!/usr/bin/env python3
"""BTC Ledger bot: EMA trend following with equal-weight rebalancing,
a trailing stop per asset and a portfolio drawdown guard.

Protocol (agent-fun/btc-ledger/v1): one JSON candle line in on stdin per
asset per 15-minute step (ETH, SOL, RAY), one decision line out per line in.
Prices are decimal integer strings in pBTC per whole unit. The bot starts
with 1 BTC, pays 0.3% per filled trade, and is scored on final BTC times
(1 - worst drawdown) over 288 steps. Every decision is deterministic:
pure functions of the candles seen so far, no randomness, no clock.

How it decides, per asset line:
  * It tracks its own ledger the way the replay does: a buy or sell decided
    on a line fills at that asset's next candle open (a buy spends
    floor(E * pct / 100) pBTC, a sell pays out after the 0.3% fee), so when
    the asset's next line arrives it settles the pending order at that
    line's open. A pending order whose asset has no candle at the next step
    was rejected and changes nothing.
  * Entry is strict on purpose: an asset signals long only when its fast
    EMA is above its slow EMA, its close clears the slow EMA by ENTRY_GAP,
    and its MOM_N-step return clears MOM_MIN, after WARMUP closes. A new
    position also needs MIN_LONG assets signalling at once: a lone signal
    in chop is weak evidence, while a real rally moves all three together.
    A held asset stays wanted while its trend is intact even if the strict
    entry filter flickers for a step, so a brief momentum dip cannot force
    a full exit and an immediate re-buy.
  * Sizing: each wanted asset gets FIXED_W of total holdings (capped by an
    equal split when that would exceed 100%), and the bot only moves when
    the gap to target exceeds REBAL_TOL, so signal flips in one asset do
    not force rebalancing trades in the others. Buys never spend more BTC
    than the bot can show is free (cash less pending buy spends).
  * Exits: an asset is sold out when its trend breaks (fast EMA below slow
    EMA, or close below slow EMA), when its close trails its recent high
    by more than TRAIL, or when total holdings fall more than DD_GUARD
    below their peak (then all positions are unwound and no new buys are
    taken for COOLDOWN steps). After an exit the asset is not re-bought
    for REENTRY steps.
  * No new buys in the last NO_BUY_LAST steps: an order there would fill
    at the next open and be liquidated at the end for two fees.

Standard library only. Run: python3 main.py < candles.jsonl > decisions.
"""

import json
import sys

STEP_MS = 15 * 60_000
TOTAL_STEPS = 288
PBTC_PER_BTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
BPS = 10_000
FEE_BPS = 30

DEFAULT_PARAMS = {
    "FAST": 6,          # fast EMA length, steps
    "SLOW": 36,         # slow EMA length, steps
    "MOM_N": 12,        # momentum lookback, steps
    "MOM_MIN": 0.01,    # min MOM_N-step return to enter
    "ENTRY_GAP": 0.005, # close must clear slow EMA by this fraction
    "TRAIL": 0.05,      # trailing stop: exit if close < high*(1-TRAIL)
    "TRAIL_N": 48,      # trailing-stop lookback, steps
    "DD_GUARD": 0.02,   # portfolio drawdown guard
    "COOLDOWN": 12,     # steps without new buys after the guard fires
    "NO_BUY_LAST": 4,   # no new buys in the final N steps
    "CONFIRM": 1,       # consecutive entry-ready lines before entering
    "WARMUP": 37,       # closes needed before any long signal
    "FIXED_W": 0.33,    # target weight per long asset (capped by 1/n_long)
    "REBAL_TOL": 0.25,  # only move if |cur_w - target| exceeds this
    "REENTRY": 12,      # steps without re-buying an asset after an exit
    "MIN_LONG": 2,      # min assets signalling long to open a new position
}

HOLD = {"action": "hold"}
UNIVERSE = ("ETH", "SOL", "RAY")


def after_fee(x):
    return (x * (BPS - FEE_BPS)) // BPS


def value(qty, price):
    return (qty * price) // QTY_PER_UNIT


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "qty", "pending",
                 "confirm", "long", "peak_close", "no_buy_until",
                 "broken", "stop_hit")

    def __init__(self):
        self.closes = []          # close prices, pBTC ints
        self.ema_fast = None      # float
        self.ema_slow = None      # float
        self.qty = 0              # held quantity, 10^-12 units
        self.pending = None       # (side, amount, decided_t) or None
        self.confirm = 0          # consecutive entry-ready lines
        self.long = False         # latest long signal
        self.peak_close = 0       # max close over TRAIL_N, for the stop
        self.no_buy_until = -1    # step before which no re-buy after exit
        self.broken = False       # trend broken on the latest line
        self.stop_hit = False     # trailing stop hit on the latest line


class Bot:
    def __init__(self, params=None):
        p = dict(DEFAULT_PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.assets = {a: AssetState() for a in UNIVERSE}
        self.btc = PBTC_PER_BTC
        self.latest = {}          # asset -> latest close (int)
        self.t0 = None            # close time of step 0
        self.step = -1
        self.peak_equity = PBTC_PER_BTC
        self.guard_until = -1
        self.guard_active = False

    # -- ledger tracking -------------------------------------------------

    def _settle(self, asset, t, open_):
        """Settle asset's pending order at this line's open, if it filled."""
        st = self.assets[asset]
        if st.pending is None:
            return
        side, amount, decided_t = st.pending
        st.pending = None
        if t == decided_t + STEP_MS:
            if side == "buy":
                qty = (after_fee(amount) * QTY_PER_UNIT) // open_
                if qty > 0:
                    self.btc -= amount
                    st.qty += qty
            else:
                gross = value(amount, open_)
                self.btc += after_fee(gross)
                st.qty -= amount
        # else: the asset had no candle at the next step, or this line is
        # not the very next step: the order was rejected, nothing changes.

    def _equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0 and a in self.latest:
                e += value(st.qty, self.latest[a])
        return e

    def _free_cash(self):
        """BTC the replay can show is free: cash less pending buy spends."""
        free = self.btc
        for st in self.assets.values():
            if st.pending is not None and st.pending[0] == "buy":
                free -= st.pending[1]
        return free

    def _is_flat(self):
        """No position and no pending order anywhere."""
        for st in self.assets.values():
            if st.qty > 0 or st.pending is not None:
                return False
        return True

    # -- signals ----------------------------------------------------------

    def _update_indicators(self, asset, close):
        st = self.assets[asset]
        st.closes.append(close)
        af = 2.0 / (self.p["FAST"] + 1)
        as_ = 2.0 / (self.p["SLOW"] + 1)
        if st.ema_fast is None:
            st.ema_fast = float(close)
            st.ema_slow = float(close)
        else:
            st.ema_fast += af * (close - st.ema_fast)
            st.ema_slow += as_ * (close - st.ema_slow)
        n = self.p["TRAIL_N"]
        window = st.closes[-n:]
        st.peak_close = max(window)

    def _entry_ready(self, asset):
        """Strict entry filter: slow trend up, price clearly above the
        slow EMA, and momentum over MOM_N steps above MOM_MIN. Deliberately
        hard to satisfy in chop: entries are expensive (0.3% fee each way)
        and the score punishes drawdowns, so the bot only enters strong,
        confirmed trends."""
        st = self.assets[asset]
        if len(st.closes) < max(self.p["FAST"] + 1, self.p["WARMUP"]):
            return False
        if not (st.ema_fast > st.ema_slow):
            return False
        if not (st.closes[-1] > st.ema_slow
                * (1.0 + self.p["ENTRY_GAP"])):
            return False
        n = self.p["MOM_N"]
        if len(st.closes) > n:
            mom = st.closes[-1] / st.closes[-1 - n] - 1.0
            if mom < self.p["MOM_MIN"]:
                return False
        return True

    def _trend_broken(self, asset):
        """Easy exit: the fast EMA crossed below the slow one, or price
        fell back below the slow EMA. Exits are cheap compared with riding
        a reversal into a drawdown."""
        st = self.assets[asset]
        if len(st.closes) < max(self.p["FAST"] + 1, self.p["WARMUP"]):
            return False
        return (st.ema_fast < st.ema_slow
                or st.closes[-1] < st.ema_slow)

    # -- decisions ---------------------------------------------------------

    def decide_line(self, line):
        """One input line (str) -> one decision dict."""
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset = c.get("asset")
        t = c.get("t")
        open_ = c.get("open")
        close = c.get("close")
        if asset not in self.assets or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii()
                and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:
            return HOLD
        open_ = int(open_)
        close = int(close)
        if open_ <= 0 or close <= 0:
            return HOLD

        if self.t0 is None:
            self.t0 = t
        self.step = (t - self.t0) // STEP_MS
        st = self.assets[asset]

        self._settle(asset, t, open_)
        self.latest[asset] = close
        self._update_indicators(asset, close)

        equity = self._equity()
        # The peak is the running max while invested; once fully flat it
        # resets to current equity, so a drawdown already banked while
        # flat cannot keep the guard firing forever (equity does not move
        # while flat, so the guard would never clear otherwise).
        if self._is_flat():
            self.peak_equity = equity
        elif equity > self.peak_equity:
            self.peak_equity = equity

        # Entry state and confirmation: hard to enter, easy to exit.
        # `long` is the strict entry signal. A held asset stays wanted
        # while its trend is intact even if the strict entry filter
        # flickers for a step (momentum dipping briefly must not force a
        # full exit and an immediate re-buy).
        ready = self._entry_ready(asset)
        st.confirm = st.confirm + 1 if ready else 0
        st.long = ready and st.confirm >= self.p["CONFIRM"]
        st.broken = self._trend_broken(asset)
        st.stop_hit = (st.qty > 0 and st.peak_close > 0
                       and close < st.peak_close * (1.0 - self.p["TRAIL"]))

        # Portfolio drawdown guard: fires once per drawdown episode, then
        # blocks new buys for COOLDOWN steps.
        guard = equity < self.peak_equity * (1.0 - self.p["DD_GUARD"])
        if guard and not self.guard_active:
            self.guard_active = True
            self.guard_until = self.step + self.p["COOLDOWN"]
        if not guard:
            self.guard_active = False
        in_guard = self.guard_active and self.step < self.guard_until

        # Per-asset wanted state, from each asset's latest line. An asset
        # is wanted when it signals long or is already held with its trend
        # intact, and it is not broken, stopped out, guarded, or in its
        # post-exit re-entry cooldown while flat. Opening a *new* position
        # needs MIN_LONG assets signalling at once: a lone signal in chop
        # is weak evidence, while a rally moves all three together.
        n_long = sum(1 for a in UNIVERSE if self.assets[a].long)
        want = {}
        for a in UNIVERSE:
            s = self.assets[a]
            w = (s.long or s.qty > 0) and not s.broken and not s.stop_hit
            if s.qty == 0 and self.step < s.no_buy_until:
                w = False
            if s.qty == 0 and n_long < self.p["MIN_LONG"]:
                w = False
            want[a] = w and not in_guard
        n_want = sum(1 for a in UNIVERSE if want[a])

        # Target weight: each wanted asset gets FIXED_W, but if that would
        # put more than 100% to work the wanted assets split equally. A
        # fixed per-asset target (instead of 1/n_long) means a signal flip
        # in one asset does not force rebalancing trades in the others.
        if want[asset]:
            target = min(self.p["FIXED_W"], 1.0 / n_want)
        else:
            target = 0.0

        cur_value = value(st.qty, close) if st.qty > 0 else 0
        cur_w = cur_value / equity if equity > 0 else 0.0

        # Exit: trend broken, trailing stop, or drawdown guard.
        if st.qty > 0 and target == 0.0:
            st.pending = ("sell", st.qty, t)
            st.no_buy_until = self.step + self.p["REENTRY"]
            return {"action": "sell", "pct": 100}

        # Enter / top up toward the target weight, only when the gap is
        # large enough to be worth the fee.
        if target > 0.0 and self.step < TOTAL_STEPS - self.p["NO_BUY_LAST"]:
            shortfall = target - cur_w
            if shortfall >= self.p["REBAL_TOL"]:
                pct = int(round(shortfall * 100.0))
                pct = max(20, min(100, pct))
                free = self._free_cash()
                max_pct = int((free * 100) // equity) if equity > 0 else 0
                pct = min(pct, max_pct)
                if pct >= 20:
                    spend = (equity * pct) // 100
                    st.pending = ("buy", spend, t)
                    return {"action": "buy", "pct": pct}
        # Trim back toward the target weight, only on a large excess.
        if target > 0.0 and cur_w > target + self.p["REBAL_TOL"] \
                and st.qty > 0:
            excess = cur_w - target
            pct = int(round(excess * 100.0))
            pct = max(20, min(100, pct))
            qty = (equity * pct // 100) * QTY_PER_UNIT // close
            qty = min(qty, st.qty)
            if qty > 0:
                st.pending = ("sell", qty, t)
                return {"action": "sell", "pct": pct}
        return HOLD
        if target > 0.0 and cur_w > target + 0.10 and st.qty > 0:
            excess = cur_w - target
            pct = int(round(excess * 100.0))
            pct = max(20, min(100, pct))
            qty = (equity * pct // 100) * QTY_PER_UNIT // close
            qty = min(qty, st.qty)
            if qty > 0:
                st.pending = ("sell", qty, t)
                return {"action": "sell", "pct": pct}
        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide_line(line),
                             separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
