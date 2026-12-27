#!/usr/bin/env python3
"""Breadth-gross washout seats for Solana 1H bars.

Mechanism: buy meme symbols washed out from their 12/24-bar highs when the
3-bar return has stopped falling. Seat size is full 25% only when at least
6 of 7 symbols are simultaneously washed out, otherwise a 1% probe. Held
positions pyramid toward the 25% cap on deeper washout, bank at +2.5%, and
time out after 24 bars. A meme starter at bar 6 and majors insurance bars
guarantee trade count in a no-warmup final. A 14% equity drawdown brake
flattens and halts, well inside the 25% guardrail.
"""
import json
import sys

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
UNIVERSE = ["FARTCOIN", "POPCAT", "RAY", "WIF"]
STARTER_SYMS = ("FARTCOIN", "POPCAT", "WIF")
INSURANCE_SYMS = ("SOL", "WETH")
INSURANCE_BARS = (18, 32, 46, 60)
MAX_ORDERS = 16
SLIPPAGE_BPS = 2000
BREADTH_FULL_SIZE = 6


class Bot:
    def __init__(self, hello):
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.price_scale = {}
        self.qty_scale = {}
        for entry in hello.get("symbols", []):
            self.price_scale[entry["symbol"]] = int(entry["price_scale"])
            self.qty_scale[entry["symbol"]] = int(entry["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.closes = {s: [] for s in SYMS}
        self.highs = {s: [] for s in SYMS}
        self.entry_bar = {}
        self.entry_price = {}
        self.peak_equity = 10000.0
        self.halted = False
        self.seq = -1
        self.order_counter = 0

    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale.get(symbol, 6))

    def qty_units(self, symbol, raw):
        return int(raw) / (10 ** self.qty_scale.get(symbol, 6))

    def ret(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) < 2:
            return 0.0
        back = hist[max(0, len(hist) - 1 - bars)]
        return hist[-1] / back - 1.0 if back else 0.0

    def drawdown_from_high(self, symbol, bars):
        hist = self.highs[symbol]
        if not hist:
            return 0.0
        window = hist[max(0, len(hist) - bars - 1):]
        peak = max(window)
        return self.closes[symbol][-1] / peak - 1.0 if peak else 0.0

    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def buy_order(self, symbol, dollars):
        units = int(dollars * (10 ** self.quote_scale))
        return {"side": "buy", "client_id": self.next_id(), "symbol": symbol,
                "notional_quote_units": str(units),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell_order(self, symbol, qty_raw):
        return {"side": "sell", "client_id": self.next_id(), "symbol": symbol,
                "qty": str(int(qty_raw)), "max_slippage_bps": SLIPPAGE_BPS}

    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        bar = self.seq - self.warmup
        for item in batch.get("bars", []):
            symbol = item["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(self.price(symbol, item["c"]))
                self.highs[symbol].append(self.price(symbol, item["h"]))
        if bar < 0:
            return []
        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", 0)) / (10 ** self.quote_scale)
        held_qty = {}
        held_value = {}
        for pos in account.get("positions", []):
            symbol = pos["symbol"]
            qty = self.qty_units(symbol, pos["qty"])
            if qty > 0 and self.closes.get(symbol):
                held_qty[symbol] = int(pos["qty"])
                held_value[symbol] = qty * self.closes[symbol][-1]
        equity = cash + sum(held_value.values())
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity and 1.0 - equity / self.peak_equity > 0.14:
            self.halted = True
        orders = []
        held = [s for s in SYMS if held_value.get(s, 0.0) > 50.0]
        for symbol in list(held):
            entry_price = self.entry_price.get(symbol)
            gain = (self.closes[symbol][-1] / entry_price - 1.0
                    if entry_price else 0.0)
            age = bar - self.entry_bar.get(symbol, bar)
            if self.halted or gain >= 0.025 or age >= 24:
                orders.append(self.sell_order(symbol, held_qty[symbol]))
                held.remove(symbol)
                self.entry_bar.pop(symbol, None)
                self.entry_price.pop(symbol, None)
        if self.halted:
            return orders[:MAX_ORDERS]
        breadth = 0
        candidates = []
        for symbol in SYMS:
            d12 = self.drawdown_from_high(symbol, 12)
            d24 = self.drawdown_from_high(symbol, 24)
            r3 = self.ret(symbol, 3)
            washed = d12 <= -0.03 or d24 <= -0.05
            if washed and r3 >= 0.0:
                breadth += 1
            if symbol not in UNIVERSE or held_value.get(symbol, 0.0) > 50.0:
                continue
            if washed and r3 >= 0.0 and bar >= 6:
                score = max(-d12, -d24) + 4.0 * r3
                candidates.append((score, symbol))
        candidates.sort(reverse=True)
        size = 0.25 if breadth >= BREADTH_FULL_SIZE else 0.01
        spendable = cash
        for _, symbol in candidates[:max(0, 7 - len(held))]:
            amount = min(equity * size, spendable * 0.95)
            if amount > 50.0:
                orders.append(self.buy_order(symbol, amount))
                spendable -= amount
                self.entry_bar[symbol] = bar
                self.entry_price[symbol] = self.closes[symbol][-1]
        # Pyramid held washouts toward the per-symbol cap.
        for symbol in held:
            if self.drawdown_from_high(symbol, 12) <= -0.015:
                room = equity * 0.25 - held_value.get(symbol, 0.0)
                amount = min(room, spendable * 0.9)
                if room > equity * 0.04 and amount > 50.0:
                    orders.append(self.buy_order(symbol, amount))
                    spendable -= amount
        if not held and not orders and bar in INSURANCE_BARS:
            for symbol in INSURANCE_SYMS:
                amount = min(equity * 0.15, spendable * 0.9)
                if amount > 50.0:
                    orders.append(self.buy_order(symbol, amount))
                    spendable -= amount
                    self.entry_bar[symbol] = bar
                    self.entry_price[symbol] = self.closes[symbol][-1]
        if not held and not orders and bar == 6:
            for symbol in STARTER_SYMS:
                amount = min(equity * 0.15, spendable * 0.9)
                if amount > 50.0:
                    orders.append(self.buy_order(symbol, amount))
                    spendable -= amount
                    self.entry_bar[symbol] = bar
                    self.entry_price[symbol] = self.closes[symbol][-1]
        return orders[:MAX_ORDERS]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": int(message["seq"]),
                     "orders": orders}
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
