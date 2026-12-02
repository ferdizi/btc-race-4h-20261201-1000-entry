#!/usr/bin/env python3
"""v3E bot for make.fun bounty btc-race-4h-20261201-1000.

A 1-minute-bar BTC scalp bot for the agent-fun/bars-replay/v1 protocol
(hello -> batch -> done over NDJSON stdin/stdout). It trades one symbol,
CBBTC (cbBTC/USDC on Orca Whirlpool), long only, starting from $1,000 USDC,
and must finish the 4-hour race window with a positive net PnL while making
at least 20 filled trades (the competition's guardrail).

Strategy (from V3D-DESIGN.md + V3E-DESIGN.md):
  * MAIN (trend ride): a FLAT/LONG/EXIT state machine. It enters LONG only on
    a strong hourly signal -- a 60-bar Donchian breakout (close above the max
    high of the prior 60 bars) with a 60-bar log-price slope t-statistic
    above 2.0, a 60-bar return above 80 bps, and the close above EMA-60 --
    then scales in $100 per bar while the slope t-stat stays above 1.0, up
    to the full $1,000. While LONG it also rebalances: it trims $105 when
    the price rises 0.5% above its anchor and adds $100 back when it dips
    0.5% below, at most once per 5 bars, keeping the position between $300
    and $1,000.
  * EXIT: a ratcheted 2% trailing stop (peak close since entry) or 240 bars
    held. When the exit triggers, the first $105 tranche sells IN THE SAME
    BAR (V3E fix A), then one tranche per bar until the position is $105 or
    less, when the whole remainder sells. A 30-bar cooldown follows every
    exit. When the exit completes on a bar, the FLAT logic is still checked
    on that same bar (entry blocked by the fresh cooldown, but the
    guardrail probes may fire).
  * FILLER (guardrail engine): while FLAT and under 20 filled trades, it
    runs small EMA-20 mean-reversion probes -- buy $100 on a dip 5 bps below
    EMA-20, scale in on further 5 bps dips (max $300), sell $105 tranches on
    a 5 bps rip above EMA-20, age-out after 20 bars.
  * TOP-UP: while FLAT and under 20 filled trades after bar 120, it runs
    asymmetric probes -- buy $100 on a 5 bps dip below EMA-20, sell all on
    a 15 bps rip or after 30 bars.
  * LATE-FILLER (V3E fix B): an independent probe with exactly the filler
    mechanics, but only active from bar 180 (grid: 150/180/200) while FLAT
    and under 20 trades, so the chop tax is only paid late in the window
    when the trade count actually needs it. Checked after top-up and
    filler; all three probes share the one position.
  * Probe state (filler, top-up, late-filler) persists across LONG legs and
    EXIT sales (V3E fix C); a probe's age only grows on FLAT bars.

Sells are sized at $105, not $100: a $100 sell floors to $99.9996 of value
and is rejected whenever the fill bar opens a tick lower (below the $100
minimum notional). The final tranche always sells the whole remaining
position, which is exempt from the minimum.

The bot is pure standard library, deterministic (no clock, no environment,
no randomness; every decision is a pure function of the bars and the
account the harness sent), and writes replies only to stdout.

Protocol notes: amounts on the wire are u64 decimal strings; the reply to
every batch echoes its seq and carries the orders decided on that bar.
max_slippage_bps is 300 on every order. Orders decided on a batch fill at
the next bar's open, so the account and fills a batch carries are the
source of truth for cash, position and filled-trade count.
"""

import json
import math
import sys

# v3E: reconstruction of v12b plus two fixes (see V3E-DESIGN.md).
# Fix A -- same-bar EXIT: when the exit triggers, the first $105 sell
#   tranche fires IN THE SAME BAR (not the next bar), and when EXIT
#   completes on a bar, the FLAT logic is still checked on that same
#   bar (fresh cooldown blocks entry, but the guardrail probes may fire).
# Fix B -- late-filler: an independent probe with exactly the filler
#   mechanics, active only from bar 150 (winner of grid 150/180/200),
#   FLAT-only, while filled trades are under 20.
# Winning grid params: trail 200, band 40, gap 6, scale-in t-stat 1.0,
#   hold 240, cooldown 30, cap $1000, filler ON, top-up OFF.
# Verified results: dev +$5.72 over 70 trades, grade-local 2 runs
#   identical byte-for-byte, guardrail of 20 trades met in 17 of 21
#   walk-forward blocks.

PROTOCOL = "agent-fun/bars-replay/v1"
SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 300

USDC = 1_000_000  # quote units per USDC (quote_scale 6)
TRANCHE_USDC = 100  # every buy is $100 of notional
TRANCHE = TRANCHE_USDC * USDC
SELL_TRANCHE_USDC = 105  # sells sized $105 so the fill stays >= $100 min
FULL_USDC = 1000  # full position size in USDC
REBAL_FLOOR_USDC = 300  # rebalance never trims below $300 held

# Main-entry gates (hour-scale trend, all must hold on the same bar).
ENTRY_TSTAT = 2.0  # 60-bar log-price slope t-statistic
ENTRY_RET_BPS = 80  # 60-bar return in basis points
SCALEIN_TSTAT = 1.0  # keep scaling in while the slope t-stat stays above
STOP_BPS = 200  # ratcheted trailing stop, basis points below the peak close
MAX_HOLD_BARS = 240  # never hold longer than the race window
COOLDOWN_BARS = 30  # bars to wait after an exit before a fresh entry
REBAL_BPS = 50  # rebalance trim/add band in basis points
REBAL_GAP_BARS = 5  # minimum bars between rebalance orders

# Filler (EMA-20 mean-reversion probes, FLAT only, while trades < 20).
FILLER_MIN_BARS = 30  # start probing once this many bars are seen
FILLER_DIP_BPS = 5
FILLER_RIP_BPS = 5
FILLER_MAX_BUYS = 3  # at most $300 per probe (3 x $100 tranches)
FILLER_MAX_AGE = 20  # bars before an open probe is closed outright

# Top-up (asymmetric probes, FLAT only, while trades < 20, late window).
TOPUP_MIN_BARS = 120
TOPUP_DIP_BPS = 5
TOPUP_RIP_BPS = 15
TOPUP_MAX_AGE = 30

# Late-filler (V3E fix B): filler mechanics, independent probe, late start.
LATE_FILLER_START = 180  # grid: 150 / 180 / 200

GUARDRAIL_TRADES = 20

# Tunable parameters: the base candidate is the module defaults. The
# offline grid varies these through Bot(hello, params={...}); the committed
# main.py always carries the winning set as its defaults.
DEFAULTS = {
    "stop_bps": STOP_BPS,
    "max_hold": MAX_HOLD_BARS,
    "cooldown": COOLDOWN_BARS,
    "rebal_bps": 40,  # grid refinement winner (band 40 > 50/60 on dev)
    "rebal_gap": 6,  # grid refinement winner (gap 6 >= 4/5 on WF)
    "scalein_tstat": SCALEIN_TSTAT,
    "pos_cap_usdc": FULL_USDC,
    "filler_on": True,
    "topup_on": False,  # grid: top-up OFF dominates ON (saves ~$1.59 dev)
    "late_filler_on": True,  # V3E fix B, grid winner start 150
    "late_filler_start": 150,
    # V3E fix A literal reading: when an EXIT completes on a bar, the FLAT
    # logic is checked on that same bar and its order may ride in the same
    # reply as the completing sell. False suppresses that second order.
    "fallthrough_2orders": True,
}


class Bot:
    """One run of the strategy: protocol state plus the trading state machine."""

    def __init__(self, hello, params=None):
        self.hello = hello
        self.p = dict(DEFAULTS)
        if params:
            self.p.update(params)
        self.symbol = SYMBOL
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        for s in hello.get("symbols", []):
            if s.get("symbol") == SYMBOL:
                self.price_scale = int(s["price_scale"])
                self.qty_scale = int(s["qty_scale"])
                break
        cap = hello.get("capital", {})
        self.quote_scale = int(cap.get("quote_scale", 6))
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)

        self.seq = -1
        self.closes = []  # int closes, latest last
        self.highs = []  # int highs, latest last
        self.lows = []  # int lows, latest last
        self.ema20 = None  # running EMA-20, seeded at the first close
        self.ema60 = None  # running EMA-60, seeded at the first close
        self.cash = 0  # quote units
        self.qty = 0  # raw units held
        self.trades = 0  # filled orders so far (from the fills arrays)
        self._next_id = 1

        # State machine.
        self.mode = "FLAT"  # FLAT | LONG | EXIT
        self.held = 0  # bars held in the current LONG ride
        self.cool = 0  # cooldown bars remaining after an exit
        self.peak = 0  # highest close since entry (trailing-stop ratchet)
        self.entry_px = 0  # close at entry
        self.anchor = 0  # price anchor for rebalance trims/adds
        self.last_reb = -10**9  # bar seq of the last rebalance order
        # Filler probe.
        self.f_open = False
        self.f_age = 0
        self.f_base = 0
        self.f_buys = 0
        # Top-up probe.
        self.u_open = False
        self.u_age = 0
        # Late-filler probe (independent state, same mechanics as filler).
        self.l_open = False
        self.l_age = 0
        self.l_base = 0
        self.l_buys = 0

    # -- money helpers (all integer arithmetic, scales from hello) ----------

    def value(self, qty, price):
        """What qty is worth at price, in quote units (truncated)."""
        return qty * price * 10 ** self.quote_scale // 10 ** (
            self.qty_scale + self.price_scale
        )

    def qty_for_value(self, value_usdc, price):
        """Raw qty worth value_usdc USDC at price (truncated)."""
        return (
            value_usdc
            * USDC
            * 10 ** (self.qty_scale + self.price_scale)
            // (price * 10 ** self.quote_scale)
        )

    def _buy(self, notional):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": self.symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, qty):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": self.symbol,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_tranche(self, price):
        """One $105 sell tranche, or the whole position when it is small."""
        have_usd = self.value(self.qty, price) // USDC
        if have_usd <= SELL_TRANCHE_USDC:
            return self._sell(self.qty) if self.qty > 0 else None
        q = self.qty_for_value(SELL_TRANCHE_USDC, price)
        q = min(q, self.qty)
        return self._sell(q) if q > 0 else None

    def _sell_all(self):
        return self._sell(self.qty) if self.qty > 0 else None

    # -- indicators (pure functions of the bar history) ----------------------

    def _ema_step(self, price):
        """Advance the running EMAs by one close (seed = first close)."""
        if self.ema20 is None:
            self.ema20 = float(price)
            self.ema60 = float(price)
            return
        self.ema20 += (2.0 / 21.0) * (price - self.ema20)
        self.ema60 += (2.0 / 61.0) * (price - self.ema60)

    def _slope_tstat(self, closes, n=60):
        """OLS slope of log closes over the last n bars, over its std error."""
        if len(closes) < n:
            return None
        ys = [math.log(c) for c in closes[-n:]]
        mx = (n - 1) / 2.0
        my = sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in range(n))
        sxy = sum((x - mx) * (y - my) for x, y in zip(range(n), ys))
        slope = sxy / sxx
        sse = sum((y - (my + slope * (x - mx))) ** 2 for x, y in zip(range(n), ys))
        if n <= 2 or sse <= 0:
            return 0.0
        se = math.sqrt(sse / (n - 2) / sxx)
        return slope / se if se else 0.0

    # -- the strategy: one decision per batch --------------------------------

    def decide(self):
        n = len(self.closes)
        if n < 62:
            return []
        price = self.closes[-1]
        t = self._slope_tstat(self.closes, 60)
        ema60 = self.ema60
        ema20 = self.ema20
        hi = max(self.highs[-61:-1])
        ret60 = (price / self.closes[-61] - 1.0) * 10000.0
        if self.cool > 0:
            self.cool -= 1

        if self.mode == "LONG":
            self.held += 1
            if price > self.peak:
                self.peak = price
            stop_px = self.peak * (10000 - self.p["stop_bps"]) // 10000
            if price < stop_px or self.held >= self.p["max_hold"]:
                # V3E fix A: the exit triggers AND the first tranche sells
                # in this very bar, not the next one.
                self.mode = "EXIT"
                return self._exit_sell(price)
            have_usd = self.value(self.qty, price) // USDC
            if (
                have_usd < self.p["pos_cap_usdc"]
                and self.cash >= TRANCHE
                and t is not None
                and t > self.p["scalein_tstat"]
            ):
                self.anchor = price
                return [self._buy(TRANCHE)]
            if self.seq - self.last_reb >= self.p["rebal_gap"]:
                if (
                    price > self.anchor * (10000 + self.p["rebal_bps"]) // 10000
                    and have_usd > REBAL_FLOOR_USDC
                ):
                    o = self._sell_tranche(price)
                    if o is not None:
                        self.anchor = price
                        self.last_reb = self.seq
                        return [o]
                if (
                    price < self.anchor * (10000 - self.p["rebal_bps"]) // 10000
                    and have_usd < self.p["pos_cap_usdc"]
                    and self.cash >= TRANCHE
                ):
                    self.anchor = price
                    self.last_reb = self.seq
                    return [self._buy(TRANCHE)]
            return []

        if self.mode == "EXIT":
            return self._exit_sell(price)

        return self._flat_logic(price, t, ema60, ema20, hi, ret60)

    def _exit_sell(self, price):
        """One EXIT tranche this bar; on completion fall through to FLAT."""
        if self.qty > 0:
            o = self._sell_tranche(price)
            have_usd = self.value(self.qty, price) // USDC
            if have_usd <= SELL_TRANCHE_USDC:
                # This tranche empties the position: back to FLAT now, with
                # a fresh 30-bar cooldown, and the FLAT logic is still
                # checked on this same bar (V3E fix A).
                self.mode = "FLAT"
                self.cool = self.p["cooldown"]
                self.held = 0
                self.peak = 0
                self.entry_px = 0
                if not self.p["fallthrough_2orders"]:
                    return [o] if o is not None else []
                flat = self._flat_logic(price)
                return ([o] if o is not None else []) + flat
            return [o] if o is not None else []
        # Position already empty (observed from the account): back to FLAT
        # and let the FLAT logic run on this same bar.
        self.mode = "FLAT"
        self.cool = self.p["cooldown"]
        self.held = 0
        self.peak = 0
        self.entry_px = 0
        return self._flat_logic(price)

    def _flat_logic(self, price, t=None, ema60=None, ema20=None, hi=None, ret60=None):
        """FLAT decisions: strict entry, then top-up, filler, late-filler."""
        n = len(self.closes)
        if t is None:
            t = self._slope_tstat(self.closes, 60)
        if ema60 is None:
            ema60 = self.ema60
        if ema20 is None:
            ema20 = self.ema20
        if hi is None:
            hi = max(self.highs[-61:-1])
        if ret60 is None:
            ret60 = (price / self.closes[-61] - 1.0) * 10000.0
        # FLAT: the strict hourly trend entry.
        if (
            self.cool <= 0
            and t is not None
            and t > ENTRY_TSTAT
            and ret60 > ENTRY_RET_BPS
            and price > hi
            and price > ema60
        ):
            if self.cash >= TRANCHE:
                self.mode = "LONG"
                self.held = 0
                self.peak = price
                self.entry_px = price
                self.anchor = price
                self.last_reb = self.seq
                return [self._buy(TRANCHE)]
            # cash short: fall through to the guardrail probes below

        # FLAT: guardrail trades while under 20 filled orders.
        if self.trades < GUARDRAIL_TRADES:
            # Top-up: asymmetric probes, only late in the window.
            if self.p["topup_on"] and n > TOPUP_MIN_BARS:
                if not self.u_open and price < ema20 * (1 - TOPUP_DIP_BPS / 10000.0):
                    if self.cash >= TRANCHE:
                        self.u_open = True
                        self.u_age = 0
                        return [self._buy(TRANCHE)]
                elif self.u_open:
                    self.u_age += 1
                    if (
                        price > ema20 * (1 + TOPUP_RIP_BPS / 10000.0)
                        or self.u_age >= TOPUP_MAX_AGE
                    ):
                        self.u_open = False
                        o = self._sell_all()
                        return [o] if o is not None else []
            # Filler: EMA-20 mean-reversion probes in $100 tranches.
            if self.p["filler_on"] and n >= FILLER_MIN_BARS:
                o = self._probe(price, ema20, "f")
                if o is not None:
                    return [o]
            # Late-filler: same mechanics, independent probe, late start.
            if self.p["late_filler_on"] and n >= self.p["late_filler_start"]:
                o = self._probe(price, ema20, "l")
                if o is not None:
                    return [o]
        return []

    def _probe(self, price, ema20, which):
        """One step of a filler-style probe ('f' or 'l'); None if no order.

        Probe state persists across LONG legs and EXIT sales (V3E fix C);
        its age only grows on FLAT bars, when this method runs.
        """
        if which == "f":
            op, age, base, buys = (
                self.f_open,
                self.f_age,
                self.f_base,
                self.f_buys,
            )
        else:
            op, age, base, buys = (
                self.l_open,
                self.l_age,
                self.l_base,
                self.l_buys,
            )

        def set_state(op2, age2, base2, buys2):
            if which == "f":
                self.f_open, self.f_age, self.f_base, self.f_buys = (
                    op2,
                    age2,
                    base2,
                    buys2,
                )
            else:
                self.l_open, self.l_age, self.l_base, self.l_buys = (
                    op2,
                    age2,
                    base2,
                    buys2,
                )

        if not op and price < ema20 * (1 - FILLER_DIP_BPS / 10000.0):
            if self.cash >= TRANCHE:
                set_state(True, 0, price, 1)
                return self._buy(TRANCHE)
            return None
        if op:
            age += 1
            have_usd = self.value(self.qty, price) // USDC
            if (
                buys < FILLER_MAX_BUYS
                and price < base * (1 - FILLER_DIP_BPS / 10000.0)
                and self.cash >= TRANCHE
            ):
                set_state(True, age, price, buys + 1)
                return self._buy(TRANCHE)
            if price > ema20 * (1 + FILLER_RIP_BPS / 10000.0) and self.qty > 0:
                o = self._sell_tranche(price)
                if have_usd <= SELL_TRANCHE_USDC:
                    set_state(False, age, base, buys)
                else:
                    set_state(True, age, base, buys)
                return o
            if age >= FILLER_MAX_AGE:
                set_state(False, age, base, buys)
                return self._sell_all()
            set_state(True, age, base, buys)
        return None

    # -- protocol: fold one batch in, decide, reply ---------------------------

    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for f in batch.get("fills", []):
            if f.get("status") == "filled":
                self.trades += 1
        acc = batch["account"]
        self.cash = int(acc["cash_quote_units"])
        self.qty = 0
        for p in acc.get("positions", []):
            if p["symbol"] == self.symbol:
                self.qty = int(p["qty"])
        bar = None
        for b in batch.get("bars", []):
            if b["symbol"] == self.symbol:
                bar = b
                break
        if bar is None:
            return []  # no bar for our symbol this minute: no decision
        self.closes.append(int(bar["c"]))
        self.highs.append(int(bar["h"]))
        self.lows.append(int(bar["l"]))
        self._ema_step(int(bar["c"]))
        if self.seq < self.warmup_bars:
            return []  # warm-up bars build history; trading is closed
        return self.decide()


def main():
    out = sys.stdout
    bot = None
    src = sys.stdin.buffer
    while True:
        raw = src.readline()
        if not raw:
            sys.stderr.write("input ended before done\n")
            return 1
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            sys.stderr.write("input line is not JSON\n")
            return 1
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                sys.stderr.write("harness speaks another protocol\n")
                return 1
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                sys.stderr.write("batch before hello\n")
                return 1
            orders = bot.on_batch(msg)
            text = json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":"),
            )
            out.write(text + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            sys.stderr.write("unknown message type\n")
            return 1


if __name__ == "__main__":
    sys.exit(main())
