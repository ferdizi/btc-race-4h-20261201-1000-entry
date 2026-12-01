#!/usr/bin/env python3
"""BTC scalp bot for make.fun btc-race-4h-20261201-1000.

Trades cbBTC (CBBTC) against USDC on 1-minute bars, replayed through the
agent-fun/bars-replay/v1 protocol: the harness sends hello once, then one
batch per closed bar, then done. This bot answers every batch with exactly
one reply echoing its seq, carrying its orders. Orders decided on a batch
fill at the next bar's open. Pure standard library, no vendor code.

Strategy v12b:
- Main engine (FLAT/LONG state machine). Entry: 60-bar Donchian breakout
  (close above the max high of the prior 60 bars) + slope t-stat over the
  last 60 closes above 2.0 + 60-bar return above 80 bps + close above
  EMA-60. Scale in $100 per bar while the t-stat stays above 1.0, up to a
  $1,000 position. Exit on a ratcheted 2% trailing stop off the peak close
  since entry, or a 240-bar max hold. No new main entry for 30 bars after
  an exit (cooldown). Rebalance while LONG: trim a $105 tranche when the
  close is 0.5% above the anchor, add $100 when it is 0.5% below it, at
  least 5 bars apart, trimming only while the position is above $300 and
  adding only while it is below $1,000. The anchor is the entry close,
  then the close of the last rebalance action.
- Filler f4 (FLAT only, while fewer than 20 trades are filled, from bar
  30): EMA-20 +/-5 bps tranche probes. Buy $100 on a dip (close 5 bps
  below EMA-20), scale in on further -5 bps dips up to a $300 position,
  sell $105 tranches on +5 bps rips, age out after 20 bars (sell all).
- Top-up probes (FLAT only, while fewer than 20 trades are filled, from
  bar 120): buy $100 on -5 bps vs EMA-20, sell everything on +15 bps or
  after 30 bars. They only pay the guardrail tax when the trade count is
  actually short of 20.
- Sell sizing: sells are sized at $105 a tranche, because a $100 sell
  floors to $99.9996 and is rejected on any down-tick at the fill; the
  final tranche sells the whole remaining position (emptying, so no
  minimum-notional check applies). Buys are exactly $100, the minimum.
"""

import json
import math
import sys

SYMBOL = "CBBTC"

BUY_USD = 100            # every buy spends exactly $100 (the minimum)
SELL_USD = 105           # every sell tranche is sized at $105
MAX_POS_USD = 1000       # main scale-in / rebalance ceiling
MAX_SLIPPAGE_BPS = 100   # cap vs the latest close; 1-min sigma is ~6 bps

DONCHIAN_N = 60
TSTAT_N = 60
EMA_FAST = 20
EMA_SLOW = 60
ENTRY_TSTAT = 2.0
SCALE_TSTAT = 1.0
ENTRY_RET_BPS = 80
TRAIL_PCT = 0.02
MAX_HOLD = 240
COOLDOWN = 30
REBAL_PCT = 0.005
REBAL_GAP = 5
REBAL_MIN_POS_USD = 300
FILLER_START = 30
FILLER_DIP_BPS = 5
FILLER_RIP_BPS = 5
FILLER_MAX_POS_USD = 300
FILLER_AGE = 20
TOPUP_START = 120
TOPUP_EXIT_BPS = 15
TOPUP_AGE = 30
BUY_CASH_BUFFER_USD = 1  # keep $1 over the $100 buy for its 4 bps fee


def ema_update(prev, price, n):
    """One EMA step; seeds with the first price seen."""
    if prev is None:
        return price
    k = 2.0 / (n + 1)
    return prev + k * (price - prev)


def slope_tstat(vals):
    """t-statistic of the OLS slope of vals against 0..n-1.

    Scale-invariant, so raw integer prices work as well as floats.
    Returns 0.0 for a flat series and a large magnitude for a perfectly
    linear one (zero residual variance with a non-zero slope).
    """
    n = len(vals)
    if n < 3:
        return 0.0
    xbar = (n - 1) / 2.0
    ybar = sum(vals) / n
    sxx = 0.0
    sxy = 0.0
    for i, y in enumerate(vals):
        dx = i - xbar
        sxx += dx * dx
        sxy += dx * (y - ybar)
    if sxx == 0.0:
        return 0.0
    slope = sxy / sxx
    a = ybar - slope * xbar
    ss = 0.0
    for i, y in enumerate(vals):
        r = y - (a + slope * i)
        ss += r * r
    dof = n - 2
    if dof <= 0:
        return 0.0
    s2 = ss / dof
    if s2 <= 0.0:
        if slope == 0.0:
            return 0.0
        return 1e9 if slope > 0 else -1e9
    se = math.sqrt(s2 / sxx)
    if se == 0.0:
        return 0.0
    return slope / se


class Bot:
    def __init__(self):
        self.symbol = SYMBOL
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        self.warmup = 0
        self.closes = []      # float close per CBBTC bar, raw price units
        self.highs = []       # float high per CBBTC bar, raw price units
        self.ema20 = None
        self.ema60 = None
        self.bar_n = -1       # 0-based index of the latest bar
        self.mode = None      # None | "main" | "filler" | "topup"
        self.entry_bar = 0
        self.peak = 0.0       # peak close since the main entry
        self.anchor = 0.0     # rebalance anchor price
        self.last_rebal_bar = -10 ** 9
        self.last_exit_bar = -10 ** 9
        self.trades = 0       # filled orders reported by the harness
        self.order_n = 0
        self.probe_ref = 0.0  # price of the last probe action (buy/sell)
        self.probe_age = 0    # bars since the probe's first buy
        self.pos_qty = 0      # position qty, raw base units (from account)
        self.pos_value = 0    # position value at the latest close, quote units
        self.cash = 0         # cash, quote units

    @property
    def scale_div(self):
        # qty(raw) * price(raw) / 10**(price_scale + qty_scale - quote_scale)
        # is the value in quote units.
        return 10 ** (self.price_scale + self.qty_scale - self.quote_scale)

    def usd(self, dollars):
        return dollars * (10 ** self.quote_scale)

    def value_quote(self, qty, price):
        # Prices arrive as floats (closes are stored as floats); money math
        # stays in integers, so coerce back to raw integer price units.
        return qty * int(price) // self.scale_div

    def qty_for(self, notional_quote, price):
        price = int(price)
        if price <= 0:
            return 0
        return notional_quote * self.scale_div // price

    def next_id(self):
        self.order_n += 1
        return "o%d" % self.order_n

    def can_buy(self):
        return self.cash >= self.usd(BUY_USD + BUY_CASH_BUFFER_USD)

    def buy(self, orders, notional):
        orders.append({
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": self.symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })

    def sell(self, orders, qty):
        if qty <= 0:
            return
        orders.append({
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": self.symbol,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })

    def sell_tranche(self, orders, price, target_usd):
        """Sell about target_usd worth; sell everything when the position
        is at or below the target, or when the remainder after the tranche
        would fall under the $100 minimum notional (dust is not worth a
        trade of its own)."""
        if self.pos_qty <= 0:
            return
        target = self.usd(target_usd)
        if self.pos_value <= target:
            self.sell_all(orders)
            return
        qty = self.qty_for(target, price)
        if qty >= self.pos_qty:
            self.sell_all(orders)
            return
        remainder = self.pos_value - self.value_quote(qty, price)
        if remainder < self.usd(BUY_USD):
            self.sell_all(orders)
            return
        self.sell(orders, qty)

    def sell_all(self, orders):
        if self.pos_qty > 0:
            self.sell(orders, self.pos_qty)

    def on_hello(self, msg):
        symbols = msg.get("symbols") or []
        if symbols:
            first = symbols[0]
            self.symbol = first.get("symbol", SYMBOL)
            self.price_scale = int(first.get("price_scale", 5))
            self.qty_scale = int(first.get("qty_scale", 8))
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        warmup = msg.get("warmup_bars")
        if isinstance(warmup, int) and warmup > 0:
            self.warmup = warmup

    def on_batch(self, msg):
        seq = msg["seq"]
        # Fills of the previous batch's orders: count our filled orders.
        # The harness's own flatten closes (client ids starting with "_")
        # are not our trades.
        for f in msg.get("fills") or []:
            if f.get("status") == "filled":
                cid = str(f.get("client_id", ""))
                if not cid.startswith("_"):
                    self.trades += 1
        # Account is authoritative for cash and position.
        acct = msg.get("account") or {}
        self.cash = int(acct.get("cash_quote_units", "0"))
        self.pos_qty = 0
        for p in acct.get("positions") or []:
            if p.get("symbol") == self.symbol:
                self.pos_qty = int(p.get("qty", "0"))
                break
        orders = []
        bar = None
        for b in msg.get("bars") or []:
            if b.get("symbol") == self.symbol:
                bar = b
                break
        if bar is not None:
            close = float(int(bar["c"]))
            high = float(int(bar["h"]))
            self.closes.append(close)
            self.highs.append(high)
            self.bar_n = len(self.closes) - 1
            self.ema20 = ema_update(self.ema20, close, EMA_FAST)
            self.ema60 = ema_update(self.ema60, close, EMA_SLOW)
            self.pos_value = (
                self.value_quote(self.pos_qty, int(bar["c"]))
                if self.pos_qty > 0 else 0
            )
            # Reconcile: no position means flat, whatever the mode said
            # (an entry buy that was rejected, a probe that just sold out).
            if self.pos_qty <= 0:
                self.mode = None
                self.probe_age = 0
            elif self.mode in ("filler", "topup"):
                self.probe_age += 1
            orders = self.decide(close)
        return {"type": "reply", "seq": seq, "orders": orders}

    def decide(self, close):
        orders = []
        if self.bar_n < self.warmup:
            return orders
        n = len(self.closes)
        tstat = slope_tstat(self.closes[-TSTAT_N:]) if n >= TSTAT_N else 0.0

        if self.mode is None:
            # ---- FLAT: probes first, then the main entry ----
            dip = close <= self.ema20 * (1.0 - FILLER_DIP_BPS / 10000.0)
            if self.trades < 20 and dip:
                if self.bar_n >= TOPUP_START:
                    # Top-up probe from bar 120: bigger target, longer age.
                    if self.can_buy():
                        self.buy(orders, self.usd(BUY_USD))
                        self.mode = "topup"
                        self.probe_ref = close
                        self.probe_age = 0
                        self.entry_bar = self.bar_n
                    return orders
                if self.bar_n >= FILLER_START:
                    if self.can_buy():
                        self.buy(orders, self.usd(BUY_USD))
                        self.mode = "filler"
                        self.probe_ref = close
                        self.probe_age = 0
                        self.entry_bar = self.bar_n
                    return orders
            # Main entry: Donchian breakout + trend + return, after cooldown.
            if n >= DONCHIAN_N + 1 and self.bar_n - self.last_exit_bar >= COOLDOWN:
                donchian = max(self.highs[-(DONCHIAN_N + 1):-1])
                ret60 = close / self.closes[-(DONCHIAN_N + 1)] - 1.0
                if (close > donchian
                        and tstat > ENTRY_TSTAT
                        and ret60 > ENTRY_RET_BPS / 10000.0
                        and close > self.ema60):
                    if self.can_buy():
                        self.buy(orders, self.usd(BUY_USD))
                        self.mode = "main"
                        self.entry_bar = self.bar_n
                        self.peak = close
                        self.anchor = close
                        self.last_rebal_bar = self.bar_n
            return orders

        if self.mode == "main":
            if close > self.peak:
                self.peak = close
            # Exits: ratcheted trailing stop, or the max hold.
            if (close < self.peak * (1.0 - TRAIL_PCT)
                    or self.bar_n - self.entry_bar >= MAX_HOLD):
                self.sell_all(orders)
                self.mode = None
                self.last_exit_bar = self.bar_n
                return orders
            # Rebalance overlay: one rebalance action per bar at most. A
            # trim banks a +0.5% move; the trend scale-in below still runs
            # on a trim bar so the position is not bled down while the
            # trend holds. A rebalance add already buys $100, so no second
            # buy follows it on the same bar.
            added = False
            if self.bar_n - self.last_rebal_bar >= REBAL_GAP:
                if (close >= self.anchor * (1.0 + REBAL_PCT)
                        and self.pos_value > self.usd(REBAL_MIN_POS_USD)):
                    self.sell_tranche(orders, close, SELL_USD)
                    self.anchor = close
                    self.last_rebal_bar = self.bar_n
                elif (close <= self.anchor * (1.0 - REBAL_PCT)
                        and self.pos_value < self.usd(MAX_POS_USD)
                        and self.can_buy()):
                    self.buy(orders, self.usd(BUY_USD))
                    self.anchor = close
                    self.last_rebal_bar = self.bar_n
                    added = True
            # Scale in $100 a bar while the trend t-stat holds.
            if (not added and tstat > SCALE_TSTAT
                    and self.pos_value < self.usd(MAX_POS_USD)
                    and self.can_buy()):
                self.buy(orders, self.usd(BUY_USD))
            return orders

        if self.mode == "filler":
            if self.probe_age >= FILLER_AGE:
                self.sell_all(orders)
                self.mode = None
                return orders
            if (close <= self.probe_ref * (1.0 - FILLER_DIP_BPS / 10000.0)
                    and self.pos_value < self.usd(FILLER_MAX_POS_USD)
                    and self.can_buy()):
                self.buy(orders, self.usd(BUY_USD))
                self.probe_ref = close
                return orders
            if close >= self.probe_ref * (1.0 + FILLER_RIP_BPS / 10000.0):
                self.sell_tranche(orders, close, SELL_USD)
                self.probe_ref = close
                return orders
            return orders

        if self.mode == "topup":
            if (close >= self.probe_ref * (1.0 + TOPUP_EXIT_BPS / 10000.0)
                    or self.probe_age >= TOPUP_AGE):
                self.sell_all(orders)
                self.mode = None
                return orders
            return orders

        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            bot.on_hello(msg)
        elif mtype == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif mtype == "done":
            break
        # Any other message type is ignored: the harness only sends
        # hello, batch and done on this protocol.


if __name__ == "__main__":
    main()
