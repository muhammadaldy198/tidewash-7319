"""Dual-horizon washout-reclaim seats for hourly Solana bars.

Mechanism: buy only after a capitulation drawdown from the trailing
12-bar (-3%) or 24-bar (-5%) high once the last 3 bars have stopped
falling (reclaim confirm), up to five 25% seats ranked by depth of
washout. Exit on +2.5% take-profit or 24-bar max hold. A 14% equity
drawdown brake flattens everything. Starter and insurance sleeves in
SOL/WETH/JITOSOL guarantee trade count and uptrend coverage when no
washout fires. Deterministic, standard library only, no clock, no
randomness, no network: the same bar batch always yields the same
orders.
"""

import json
import sys

TAKE = 0.025
MAX_HOLD = 24
BRAKE = 0.14
SEATS = 5
SIZE = 0.25
DD12 = -0.03
DD24 = -0.05
PYRAMID_DD = -0.04
INSURANCE_BARS = (18, 32, 46, 60)
STARTER_BAR = 10
SLIPPAGE_BPS = 2000
MAX_ORDERS = 16


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.closes = {s: [] for s in self.symbols}
        self.highs = {s: [] for s in self.symbols}
        self.entry_bar = {}
        self.entry_px = {}
        self.peak_equity = None
        self.halted = False
        self.counter = 0
        self.warmup = hello.get("warmup_bars", 0)

    def price(self, symbol):
        hist = self.closes[symbol]
        return hist[-1] if hist else None

    def ret(self, symbol, n):
        hist = self.closes[symbol]
        if len(hist) < 2:
            return 0.0
        j = max(0, len(hist) - 1 - n)
        if hist[j] <= 0:
            return 0.0
        return hist[-1] / hist[j] - 1.0

    def drawdown_from_high(self, symbol, n):
        hist = self.highs[symbol]
        px = self.price(symbol)
        if not hist or px is None:
            return 0.0
        hi = max(hist[-(n + 1):])
        if hi <= 0:
            return 0.0
        return px / hi - 1.0

    def position_value(self, symbol, qty):
        px = self.price(symbol)
        if px is None or qty <= 0:
            return 0.0
        meta = self.meta[symbol]
        units = qty * px * (10 ** self.quote_scale) / (10 ** (meta["qty_scale"] + meta["price_scale"]))
        return units / (10 ** self.quote_scale)

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy_order(self, symbol, dollars):
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(dollars * (10 ** self.quote_scale))),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(float(bar["c"]))
                self.highs[symbol].append(float(bar["h"]))
        account = batch["account"]
        cash = int(account["cash_quote_units"]) / (10 ** self.quote_scale)
        equity = int(account["equity_quote_units"]) / (10 ** self.quote_scale)
        positions = {}
        for pos in account["positions"]:
            positions[pos["symbol"]] = int(pos["qty"])
        values = {s: self.position_value(s, positions.get(s, 0)) for s in self.symbols}
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity and 1.0 - equity / self.peak_equity > BRAKE:
            self.halted = True
        k = seq - self.warmup
        orders = []
        if k < 0:
            return orders
        held = [s for s in self.symbols if values[s] > 50.0]
        for symbol in list(held):
            exit_now = self.halted
            entry_px = self.entry_px.get(symbol)
            px = self.price(symbol)
            if entry_px and px:
                if px / entry_px - 1.0 >= TAKE:
                    exit_now = True
            if k - self.entry_bar.get(symbol, k) >= MAX_HOLD:
                exit_now = True
            if exit_now:
                orders.append(self.sell_order(symbol, positions[symbol]))
                self.entry_bar.pop(symbol, None)
                self.entry_px.pop(symbol, None)
                held.remove(symbol)
        if self.halted:
            return orders
        spendable = cash
        candidates = []
        if k >= 6:
            for symbol in self.symbols:
                if values[symbol] > 50.0:
                    continue
                dd12 = self.drawdown_from_high(symbol, 12)
                dd24 = self.drawdown_from_high(symbol, 24)
                reclaim = self.ret(symbol, 3)
                if (dd12 <= DD12 or dd24 <= DD24) and reclaim >= 0.0:
                    score = max(-dd12, -dd24) + 2.0 * reclaim
                    candidates.append((score, symbol))
        candidates.sort(reverse=True)
        open_seats = max(0, SEATS - len(held))
        for _score, symbol in candidates[:open_seats]:
            amount = min(equity * SIZE, spendable * 0.95)
            if amount > 50.0:
                orders.append(self.buy_order(symbol, amount))
                spendable -= amount
                self.entry_bar[symbol] = k
                self.entry_px[symbol] = self.price(symbol)
        for symbol in list(held):
            room = equity * 0.25 - values[symbol]
            if room > equity * 0.04 and spendable > equity * 0.05:
                if self.drawdown_from_high(symbol, 12) <= PYRAMID_DD:
                    amount = min(room, spendable * 0.9)
                    if amount > 50.0:
                        orders.append(self.buy_order(symbol, amount))
                        spendable -= amount
        if not held and not orders and k in INSURANCE_BARS:
            for symbol in ("SOL", "WETH"):
                if symbol in self.symbols:
                    amount = min(equity * 0.15, spendable * 0.9)
                    if amount > 50.0:
                        orders.append(self.buy_order(symbol, amount))
                        spendable -= amount
                        self.entry_bar[symbol] = k
                        self.entry_px[symbol] = self.price(symbol)
            return orders
        if not held and not orders and k == STARTER_BAR:
            for symbol in ("SOL", "WETH", "JITOSOL"):
                if symbol in self.symbols:
                    amount = min(equity * 0.15, spendable * 0.9)
                    if amount > 50.0:
                        orders.append(self.buy_order(symbol, amount))
                        spendable -= amount
                        self.entry_bar[symbol] = k
                        self.entry_px[symbol] = self.price(symbol)
        return orders[:MAX_ORDERS]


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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
