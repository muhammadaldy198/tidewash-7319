"""Regime-switch washout seats for Solana 1H bars (agent-fun/bars-replay/v1).

Down/flat regime: breadth-gross washout seats (memes, pyramid on pullbacks).
Uptrend regime: wider universe, continuous breadth sizing, deeper pyramid,
higher take-profit. The regime latch is causal: basket versus its window
anchor, sustained, with breadth confirmation, only while flat; it switches
back while flat if the basket falls under the anchor. Buy gross follows a
contrarian basket-drawdown curve (deadband 2% under the anchor) trimmed by
pool-depth liquidity. A flat-only alt engine (higher take, longer hold)
takes over in green-streak, range-expansion, gap, or upper-tail breadth
regimes. Stdlib only, deterministic, no clock, no network, no randomness.
"""
import json
import statistics
import sys

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
MEMES = ["FARTCOIN", "POPCAT", "RAY", "WIF"]
SLIPPAGE_BPS = 2000
MAX_ORDERS = 16
REGIME_LATCH_INDEX = 1.015
BASKET_DD_DEADBAND = 0.02
BASKET_DD_COEF = 3.0

DOWN = {
    "universe": MEMES, "take": 0.025, "pyramid": 0.015, "cont_size": False,
    "starter_syms": ("FARTCOIN", "POPCAT", "WIF"), "starter_size": 0.15,
    "maxhold": 24,
}
UP = {
    "universe": SYMS, "take": 0.03, "pyramid": 0.03, "cont_size": True,
    "starter_syms": tuple(MEMES), "starter_size": 0.11, "maxhold": 24,
}
ALT = {
    "universe": MEMES, "take": 0.04, "pyramid": 0.02, "cont_size": False,
    "starter_syms": ("FARTCOIN", "POPCAT", "WIF"), "starter_size": 0.15,
    "maxhold": 36,
}


class Engine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.entry_k = {}
        self.entry_px = {}
        self.peak = 10000.0
        self.halted = False


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.sym_info = {s["symbol"]: s for s in hello["symbols"]}
        self.history = {s: [] for s in SYMS}
        self.anchor = {}
        self.down = Engine(DOWN)
        self.up = Engine(UP)
        self.alt = Engine(ALT)
        self.alt_on = False
        self.green_streak = 0
        self.idx_history = []
        self.range_history = []
        self.regime_up = False
        self.streak = 0
        self.order_seq = 0
        self.depth_now = 0.0
        self.depth_base = 0.0

    def close(self, sym):
        return self.history[sym][-1][3]

    def ret(self, sym, n):
        hist = self.history[sym]
        j = max(0, len(hist) - 1 - n)
        return hist[-1][3] / hist[j][3] - 1.0

    def ddhigh(self, sym, n):
        hist = self.history[sym]
        window = hist[max(0, len(hist) - 1 - n):]
        hi = max(bar[1] for bar in window)
        return hist[-1][3] / hi - 1.0

    def value_dollars(self, sym, qty):
        info = self.sym_info[sym]
        price = int(self.history[sym][-1][3])
        units = qty * price * 10 ** self.quote_scale // 10 ** (
            int(info["qty_scale"]) + int(info["price_scale"]))
        return units / 10 ** self.quote_scale

    def buy_order(self, sym, dollars):
        self.order_seq += 1
        return {
            "side": "buy",
            "client_id": "o%d" % self.order_seq,
            "symbol": sym,
            "notional_quote_units": str(int(dollars * 10 ** self.quote_scale)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def sell_order(self, sym, qty):
        self.order_seq += 1
        return {
            "side": "sell",
            "client_id": "o%d" % self.order_seq,
            "symbol": sym,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def basket_index(self):
        return statistics.mean(
            self.close(s) / self.anchor[s] for s in SYMS if s in self.anchor)

    def gross_factor(self):
        idx = self.basket_index()
        curve = 1.0 + BASKET_DD_COEF * max(0.0, 1.0 - BASKET_DD_DEADBAND - idx)
        curve = max(0.7, min(1.5, curve))
        if self.depth_base > 0:
            liq = max(0.5, min(1.25, self.depth_now / self.depth_base))
        else:
            liq = 1.0
        return curve * (1.0 + 0.5 * (liq - 1.0))

    def update_alt(self, vals):
        flat = all(vals[s] <= 50 for s in SYMS)
        idx = self.basket_index()
        if self.idx_history and idx > self.idx_history[-1]:
            self.green_streak += 1
        else:
            self.green_streak = 0
        self.idx_history.append(idx)
        rng = statistics.mean(
            (self.history[s][-1][1] - self.history[s][-1][2])
            / self.history[s][-1][3] for s in SYMS)
        self.range_history.append(rng)
        gap = 0.0
        if all(len(self.history[s]) >= 2 for s in SYMS):
            gap = statistics.mean(
                abs(self.history[s][-1][0] / self.history[s][-2][3] - 1.0)
                for s in SYMS)
        range_on = False
        if len(self.range_history) >= 48:
            recent = statistics.mean(self.range_history[-6:])
            base = statistics.mean(self.range_history[-48:])
            range_on = base > 0 and recent >= 1.5 * base
        tail_on = False
        if all(len(self.history[s]) > 24 for s in SYMS):
            tail_on = sum(1 for s in SYMS if self.ret(s, 24) > 0.01) >= 5
        if flat:
            self.alt_on = (self.green_streak >= 4 or range_on
                           or gap >= 0.003 or tail_on)

    def update_regime(self, k, vals):
        flat = all(vals[s] <= 50 for s in SYMS)
        idx = self.basket_index()
        above = sum(1 for s in SYMS if self.close(s) / self.anchor[s] >= 1.0)
        med6 = statistics.median([self.ret(s, 6) for s in SYMS])
        if idx >= REGIME_LATCH_INDEX and med6 > 0 and above >= 6:
            self.streak += 1
        else:
            self.streak = 0
        if not self.regime_up and 3 <= k <= 24 and flat and self.streak >= 3:
            self.regime_up = True
        elif self.regime_up and flat and idx < 1.0:
            self.regime_up = False
            self.streak = 0

    def run_engine(self, eng, k, cash, equity, vals, qtys):
        cfg = eng.cfg
        eng.peak = max(eng.peak, equity)
        if 1.0 - equity / eng.peak > 0.14:
            eng.halted = True
        orders = []
        held = [s for s in SYMS if vals[s] > 50]
        for sym in list(held):
            ep = eng.entry_px.get(sym)
            gain = self.close(sym) / ep - 1.0 if ep else 0.0
            age = k - eng.entry_k.get(sym, k)
            if eng.halted or gain >= cfg["take"] or age >= cfg["maxhold"]:
                orders.append(self.sell_order(sym, qtys[sym]))
                held.remove(sym)
                eng.entry_k.pop(sym, None)
                eng.entry_px.pop(sym, None)
        if eng.halted:
            return orders
        cand = []
        breadth = 0
        for sym in SYMS:
            d12 = self.ddhigh(sym, 12)
            d24 = self.ddhigh(sym, 24)
            r3 = self.ret(sym, 3)
            sig = d12 <= -0.03 or d24 <= -0.05
            if sig and r3 >= 0:
                breadth += 1
            if vals[sym] > 50 or sym not in cfg["universe"]:
                continue
            if sig and r3 >= 0 and k >= 6:
                cand.append((max(-d12, -d24) + 4.0 * r3, sym))
        cand.sort(reverse=True)
        if cfg["cont_size"]:
            size = 0.01 + 0.24 * min(1.0, breadth / 7.0)
        else:
            size = 0.25 if breadth >= 6 else 0.01
        spendable = cash
        for _score, sym in cand[:max(0, 7 - len(held))]:
            amt = min(equity * size, spendable * 0.95)
            if amt > 50:
                orders.append(self.buy_order(sym, amt))
                spendable -= amt
                eng.entry_k[sym] = k
                eng.entry_px[sym] = self.close(sym)
        for sym in list(held):
            room = equity * 0.25 - vals[sym]
            if room > equity * 0.04 and spendable > equity * 0.05:
                if self.ddhigh(sym, 12) <= -cfg["pyramid"]:
                    amt = min(room, spendable * 0.9)
                    if amt > 50:
                        orders.append(self.buy_order(sym, amt))
                        spendable -= amt
        if not held and not orders and k in (18, 32, 46, 60):
            for sym in ("SOL", "WETH"):
                amt = min(equity * 0.15, spendable * 0.9)
                if amt > 50:
                    orders.append(self.buy_order(sym, amt))
                    spendable -= amt
                    eng.entry_k[sym] = k
                    eng.entry_px[sym] = self.close(sym)
        if not held and not orders and k == 6:
            for sym in cfg["starter_syms"]:
                amt = min(equity * cfg["starter_size"], spendable * 0.9)
                if amt > 50:
                    orders.append(self.buy_order(sym, amt))
                    spendable -= amt
                    eng.entry_k[sym] = k
                    eng.entry_px[sym] = self.close(sym)
        return orders

    def on_batch(self, batch):
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        k = seq - self.warmup
        self.depth_now = 0.0
        for bar in batch["bars"]:
            self.depth_now += sum(float(int(d)) for d in bar["c_depth"])
            sym = bar["symbol"]
            if sym not in self.history:
                continue
            row = (float(int(bar["o"])), float(int(bar["h"])),
                   float(int(bar["l"])), float(int(bar["c"])))
            if sym not in self.anchor:
                self.anchor[sym] = row[0]
            self.history[sym].append(row)
        if any(not self.history[s] for s in SYMS):
            return []
        if not self.depth_base:
            self.depth_base = self.depth_now
        account = batch["account"]
        cash = int(account["cash_quote_units"]) / 10 ** self.quote_scale
        equity = int(account["equity_quote_units"]) / 10 ** self.quote_scale
        qtys = {s: 0 for s in SYMS}
        for pos in account["positions"]:
            if pos["symbol"] in qtys:
                qtys[pos["symbol"]] = int(pos["qty"])
        vals = {s: self.value_dollars(s, qtys[s]) if qtys[s] else 0.0
                for s in SYMS}
        self.update_regime(k, vals)
        self.update_alt(vals)
        if self.alt_on:
            eng = self.alt
        else:
            eng = self.up if self.regime_up else self.down
        orders = self.run_engine(eng, k, cash, equity, vals, qtys)
        factor = self.gross_factor()
        if factor != 1.0:
            for order in orders:
                if order["side"] == "buy":
                    scaled = int(order["notional_quote_units"]) * factor
                    room = max(0.0, equity * 0.25 - vals[order["symbol"]])
                    capped = min(scaled, room * 10 ** self.quote_scale)
                    order["notional_quote_units"] = str(int(capped))
        return orders[:MAX_ORDERS]


def main():
    bot = None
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
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
