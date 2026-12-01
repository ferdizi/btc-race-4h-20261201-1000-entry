#!/usr/bin/env python3
"""Slow-trend scalp bot for make.fun bounty btc-race-4h-20261201-1000.

A 1-minute-bar BTC scalp bot for the agent-fun/bars-replay/v1 protocol
(hello -> batch -> done over NDJSON stdin/stdout). It trades one symbol,
CBBTC (cbBTC/USDC on Orca Whirlpool), long only, starting from $1,000 USDC,
and must finish the 4-hour race window with a positive net PnL while making
at least 20 filled trades (the competition's guardrail).

Strategy (designed and tuned on the frozen 24h dev window with an offline
replay simulator, then walk-forward tested on 21 overlapping 4-hour blocks):
  * MAIN (trend ride): a FLAT/LONG state machine. It enters LONG only on a
    strong hourly signal -- a 60-bar Donchian breakout (close above the max
    high of the prior 60 bars) with a 60-bar log-price slope t-statistic
    above 2.0, a 60-bar return above 80 bps, and the close above EMA-60 --
    then scales in $100 per bar while the slope t-stat stays above 1.0, up
    to the full $1,000. It exits on a ratcheted 2% trailing stop (peak close
    since entry) or after 240 bars held, scaling out $105 per bar. A 30-bar
    cooldown follows every exit. While LONG it also rebalances: it trims
    $105 when the price rises 0.5% above its anchor and adds $100 back when
    it dips 0.5% below, at most once per 5 bars, keeping the position
    between $300 and $1,000.
  * FILLER (guardrail engine): while FLAT and under 20 filled trades, it
    runs small EMA-20 mean-reversion probes -- buy $100 on a dip 5 bps below
    EMA-20, scale in on further 5 bps dips (max $300), sell $105 tranches on
    a 5 bps rip above EMA-20, age-out after 20 bars. These are the trades
    that carry the 20-trade guardrail in quiet windows.
  * TOP-UP: while FLAT and under 20 filled trades after bar 120, it runs
    asymmetric probes -- buy $100 on a 5 bps dip below EMA-20, sell all on
    a 15 bps rip or after 30 bars. It only pays the guardrail tax when the
    trade count is actually short late in the window.

Sells are sized at $105, not $100: a $100 sell floors to $99.9996 of value
and is rejected whenever the fill bar opens a tick lower (below the $100
minimum notional). The final tranche always sells the whole remaining
position, which is exempt from the minimum.

The bot is pure standard library, deterministic (no clock, no environment,
no randomness; every decision is a pure function of the bars and the
account the harness sent), and writes replies only to stdout.

Protocol notes: amounts on the wire are u64 decimal strings; the reply to
every batch echoes its seq and carries at most one order here (the caps
allow 16). max_slippage_bps is 300 on every order. Orders decided on a
batch fill at the next bar's open, so the account and fills a batch carries
are the source of truth for cash, position and filled-trade count.
"""

import json
import math
import sys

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

GUARDRAIL_TRADES = 20


class Bot:
    """One run of the strategy: protocol state plus the trading state machine."""

    def __init__(self, hello):
        self.hello = hello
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

    def _ema(self, closes, span):
        k = 2.0 / (span + 1)
        e = closes[0]
        for c in closes:
            e = e + k * (c - e)
        return e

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
        ema60 = self._ema(self.closes, 60)
        ema20 = self._ema(self.closes, 20)
        hi = max(self.highs[-61:-1])
        ret60 = (price / self.closes[-61] - 1.0) * 10000.0
        if self.cool > 0:
            self.cool -= 1

        if self.mode == "LONG":
            self.held += 1
            if price > self.peak:
                self.peak = price
            stop_px = self.peak * (10000 - STOP_BPS) // 10000
            if price < stop_px or self.held >= MAX_HOLD_BARS:
                self.mode = "EXIT"
            else:
                have_usd = self.value(self.qty, price) // USDC
                if (
                    have_usd < FULL_USDC
                    and self.cash >= TRANCHE
                    and t is not None
                    and t > SCALEIN_TSTAT
                ):
                    self.anchor = price
                    return [self._buy(TRANCHE)]
                if self.seq - self.last_reb >= REBAL_GAP_BARS:
                    if (
                        price > self.anchor * (10000 + REBAL_BPS) // 10000
                        and have_usd > REBAL_FLOOR_USDC
                    ):
                        o = self._sell_tranche(price)
                        if o is not None:
                            self.anchor = price
                            self.last_reb = self.seq
                            return [o]
                    if (
                        price < self.anchor * (10000 - REBAL_BPS) // 10000
                        and have_usd < FULL_USDC
                        and self.cash >= TRANCHE
                    ):
                        self.anchor = price
                        self.last_reb = self.seq
                        return [self._buy(TRANCHE)]
                return []

        if self.mode == "EXIT":
            if self.qty > 0:
                have_usd = self.value(self.qty, price) // USDC
                o = self._sell_tranche(price)
                if have_usd <= SELL_TRANCHE_USDC:
                    self.mode = "FLAT"
                    self.cool = COOLDOWN_BARS
                    self.held = 0
                    self.peak = 0
                    self.entry_px = 0
                return [o] if o is not None else []
            self.mode = "FLAT"
            self.cool = COOLDOWN_BARS
            self.held = 0
            self.peak = 0
            self.entry_px = 0
            # fall through to the FLAT logic below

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
            # cash short: fall through to the filler below

        # FLAT: guardrail trades while under 20 filled orders.
        if self.trades < GUARDRAIL_TRADES and n >= FILLER_MIN_BARS:
            # Top-up: asymmetric probes, only late in the window.
            if n > TOPUP_MIN_BARS:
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
            if not self.f_open and price < ema20 * (1 - FILLER_DIP_BPS / 10000.0):
                if self.cash >= TRANCHE:
                    self.f_open = True
                    self.f_age = 0
                    self.f_base = price
                    self.f_buys = 1
                    return [self._buy(TRANCHE)]
            elif self.f_open:
                self.f_age += 1
                have_usd = self.value(self.qty, price) // USDC
                if (
                    self.f_buys < FILLER_MAX_BUYS
                    and price < self.f_base * (1 - FILLER_DIP_BPS / 10000.0)
                    and self.cash >= TRANCHE
                ):
                    self.f_base = price
                    self.f_buys += 1
                    return [self._buy(TRANCHE)]
                elif price > ema20 * (1 + FILLER_RIP_BPS / 10000.0) and self.qty > 0:
                    o = self._sell_tranche(price)
                    if have_usd <= SELL_TRANCHE_USDC:
                        self.f_open = False
                    return [o] if o is not None else []
                elif self.f_age >= FILLER_MAX_AGE:
                    self.f_open = False
                    o = self._sell_all()
                    return [o] if o is not None else []
        return []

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
