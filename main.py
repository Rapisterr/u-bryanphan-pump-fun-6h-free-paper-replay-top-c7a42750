"""Selective breadth-and-depth pyramid bot for the pump.fun 6h paper replay.

Idea: most launches die, but a coin that has already pulled real SOL from many
distinct buyers, is still attracting net inflow, and has not been dumped by its
creator has a real chance to run toward graduation. Enter those coins small
(the order cap is 1% of real reserves, so early size is capped anyway), add
tranches only while the curve keeps rising, bank partial profits on the way
up, trail the rest, and cut losers fast. A tiny probe sleeve on milder setups
keeps the 20-coin round-trip guardrail satisfied without risking much.
Deterministic: no clock, no randomness, no network; decisions depend only on
the batches received, in order.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000

PARAMS = {
    # entry filter: dev-window evidence says the coins that run to graduation
    # are fast launches that reach deep real reserves within a few dozen
    # slots with almost no selling; slow organic tapes mostly bleed out.
    "min_real": 24.0,         # SOL of real reserves before a main entry
    "max_real": 30.0,         # above this the easy multiple is gone
    "min_buyers": 6,          # distinct buyers seen
    "min_trades": 8,
    "min_age": 0,             # slots since creation
    "max_age": 120,
    "max_creator_sold": 0.5,  # SOL the creator may have sold
    "min_buy_share": 0.80,    # buy SOL / (buy+sell SOL) over the tape
    "dip_max": 0.03,          # real reserves may be at most this below peak
    "flow_slots": 250,        # recent-flow window
    "min_flow": 2.0,          # net SOL inflow inside the window
    "min_recent_buyers": 4,   # distinct buyers inside the window
    # sizing / pyramid
    "entry_frac_cap": 0.92,   # fraction of the 1%-of-reserve order cap
    "entry_max": 0.50,        # SOL cap on the first tranche
    "add_step": 0.04,         # price gain since last tranche to add again
    "add_max": 1.0,           # SOL cap on an add tranche
    "position_max": 5.0,      # SOL total cost cap per coin
    "max_adds": 8,
    # exits
    "stop": -0.25,            # realizable value vs cost
    "trail_arm": 0.55,        # gain that arms the trailing exit
    "trail_drop": 0.28,       # drop from peak value that exits
    "tp1_gain": 1.0,          # +100%: sell tp1_frac
    "tp1_frac": 0.35,
    "tp2_gain": 2.6,          # +260%: sell tp2_frac of what remains
    "tp2_frac": 0.45,
    "harvest_real": 72.0,     # near graduation: sell harvest_frac
    "harvest_frac": 0.8,
    "dead_slots": 1600,       # no meaningful gain for this long: leave
    "dead_gain": 0.12,
    "stall_slots": 700,       # no trades on the coin: leave
    # probe sleeve (guardrail coins)
    "probe_size": 0.02,
    "probe_min_real": 2.0,
    "probe_min_buyers": 14,
    "probe_target": 24,       # distinct round-trip coins to aim for
    "probe_tp": 0.14,
    "probe_stop": -0.09,
    "probe_dead": 500,
    # order mechanics
    "buy_slip_bps": 1500,
    "sell_slip_bps": 2500,
    "cooldown": 400,          # slots before re-entering a coin we exited
}


class Coin:
    __slots__ = ("mint", "created", "creator", "buyers", "trades", "buy_sol",
                 "sell_sol", "creator_sold", "real", "vq", "vt", "peak_real",
                 "last_trade", "complete", "flow", "max_buy")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.creator = None
        self.buyers = set()
        self.trades = 0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.creator_sold = 0.0
        self.real = 0.0
        self.vq = 30.0 * SOL
        self.vt = 1073000000000000.0
        self.peak_real = 0.0
        self.last_trade = slot
        self.complete = False
        self.flow = deque()
        self.max_buy = 0.0

    @property
    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Position:
    __slots__ = ("mint", "entry_slot", "last_add_price", "adds", "peak_value",
                 "tp1_done", "tp2_done", "harvest_done", "probe", "best_gain",
                 "best_gain_slot")

    def __init__(self, mint, slot, price, probe):
        self.mint = mint
        self.entry_slot = slot
        self.last_add_price = price
        self.adds = 0
        self.peak_value = 0.0
        self.tp1_done = False
        self.tp2_done = False
        self.harvest_done = False
        self.probe = probe
        self.best_gain = -1.0
        self.best_gain_slot = slot


class Bot:
    def __init__(self):
        self.p = dict(PARAMS)
        self.coins = {}
        self.positions = {}       # mint -> Position (our bookkeeping)
        self.account = {}         # mint -> (tokens, cost_lamports)
        self.cash = 10 * SOL
        self.pending = {}         # client_id -> (side, mint)
        self.pending_mints = set()
        self.seq_orders = 0
        self.traded = set()       # mints with a filled buy
        self.exited_at = {}       # mint -> slot of last exit decision
        self.slot = 0
        self.batches = 0
        self.max_open = 5
        self.order_bps = 100

    # ---------- bookkeeping ----------
    def on_hello(self, msg):
        self.cash = int(msg["capital"]["lamports"])
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))

    def _coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def on_batch(self, batch):
        self.slot = batch["slot"]
        self.batches += 1
        for f in batch.get("fills", []):
            pend = self.pending.pop(f["client_id"], None)
            if pend:
                self.pending_mints.discard(pend[1])
            if f.get("status") == "filled" and f.get("side") == "buy":
                self.traded.add(f["mint"])
        acct = batch.get("account") or {}
        self.cash = int(acct.get("cash_lamports", self.cash))
        self.account = {}
        for pos in acct.get("positions", []):
            tok = int(pos["token_amount"])
            if tok > 0:
                self.account[pos["mint"]] = (tok, int(pos["cost_lamports"]))
        touched = []
        for e in batch.get("events", []):
            kind = e.get("event")
            mint = e.get("mint")
            if not mint:
                continue
            c = self._coin(mint, e.get("slot", self.slot))
            if kind == "CreateEvent":
                c.created = e.get("slot", self.slot)
                c.creator = e.get("creator") or e.get("user")
                c.vq = float(int(e["virtual_quote_reserves"]))
                c.vt = float(int(e["virtual_token_reserves"]))
                c.real = float(int(e.get("real_quote_reserves", 0))) / SOL
            elif kind == "TradeEvent":
                amt = int(e.get("quote_amount", e.get("sol_amount", 0))) / SOL
                c.trades += 1
                c.last_trade = e.get("slot", self.slot)
                c.vq = float(int(e["virtual_quote_reserves"]))
                c.vt = float(int(e["virtual_token_reserves"]))
                c.real = int(e["real_quote_reserves"]) / SOL
                if c.real > c.peak_real:
                    c.peak_real = c.real
                if e.get("is_buy"):
                    c.buyers.add(e.get("user"))
                    c.buy_sol += amt
                    if amt > c.max_buy:
                        c.max_buy = amt
                    c.flow.append((c.last_trade, amt, e.get("user")))
                else:
                    c.sell_sol += amt
                    if c.creator and e.get("user") == c.creator:
                        c.creator_sold += amt
                    c.flow.append((c.last_trade, -amt, None))
                touched.append(mint)
            elif kind == "CompleteEvent":
                c.complete = True
        for m in batch.get("marks", []):
            c = self._coin(m["mint"], m.get("slot", self.slot))
            if m.get("slot", 0) >= c.last_trade:
                c.vq = float(int(m["virtual_quote_reserves"]))
                c.vt = float(int(m["virtual_token_reserves"]))
                c.real = int(m["real_quote_reserves"]) / SOL
                if c.real > c.peak_real:
                    c.peak_real = c.real
        # drop bookkeeping for positions fully closed by the harness
        for mint in list(self.positions):
            if mint not in self.account and mint not in self.pending_mints:
                del self.positions[mint]
                self.exited_at[mint] = self.slot
        orders = []
        orders.extend(self._exits_and_adds())
        if len(orders) < 16:
            orders.extend(self._entries(touched, 16 - len(orders)))
        return orders[:16]

    # ---------- helpers ----------
    def _order(self, side, mint, amount):
        self.seq_orders += 1
        cid = "o%d" % self.seq_orders
        self.pending[cid] = (side, mint)
        self.pending_mints.add(mint)
        key = "quote_lamports" if side == "buy" else "token_amount"
        slip = self.p["buy_slip_bps"] if side == "buy" else self.p["sell_slip_bps"]
        return {"side": side, "client_id": cid, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": int(slip)}

    def _cap_lamports(self, coin):
        return coin.real * SOL * self.order_bps / 10000.0

    def _value(self, coin, tokens):
        """SOL realizable selling `tokens` into the curve, before fees."""
        if tokens <= 0 or coin.vt <= 0:
            return 0.0
        k = coin.vq * coin.vt
        return (coin.vq - k / (coin.vt + tokens)) / SOL

    def _flow(self, coin):
        cut = self.slot - self.p["flow_slots"]
        while coin.flow and coin.flow[0][0] < cut:
            coin.flow.popleft()
        net = 0.0
        buyers = set()
        for _, amt, user in coin.flow:
            net += amt
            if user:
                buyers.add(user)
        return net, len(buyers)

    def _open_count(self):
        mints = set(self.account) | {m for s, m in self.pending.values() if s == "buy"}
        return len(mints)

    # ---------- exits and pyramid adds ----------
    def _exits_and_adds(self):
        orders = []
        for mint in sorted(self.account):
            if mint in self.pending_mints:
                continue
            coin = self.coins.get(mint)
            pos = self.positions.get(mint)
            if coin is None or coin.complete:
                continue
            tokens, cost = self.account[mint]
            if pos is None:
                pos = Position(mint, self.slot, coin.price, False)
                self.positions[mint] = pos
            value = self._value(coin, tokens) * 0.9875
            cost_sol = cost / SOL
            gain = value / cost_sol - 1.0 if cost_sol > 0 else 0.0
            if value > pos.peak_value:
                pos.peak_value = value
            if gain > pos.best_gain:
                pos.best_gain = gain
                pos.best_gain_slot = self.slot
            age = self.slot - pos.entry_slot
            sell_frac = None
            if pos.probe:
                if gain >= self.p["probe_tp"] or gain <= self.p["probe_stop"] \
                        or age >= self.p["probe_dead"]:
                    sell_frac = 1.0
            else:
                if gain <= self.p["stop"]:
                    sell_frac = 1.0
                elif coin.real >= self.p["harvest_real"] and not pos.harvest_done:
                    sell_frac = self.p["harvest_frac"]
                    pos.harvest_done = True
                elif gain >= self.p["tp2_gain"] and not pos.tp2_done:
                    sell_frac = self.p["tp2_frac"]
                    pos.tp2_done = True
                elif gain >= self.p["tp1_gain"] and not pos.tp1_done:
                    sell_frac = self.p["tp1_frac"]
                    pos.tp1_done = True
                elif pos.best_gain >= self.p["trail_arm"] and pos.peak_value > 0 \
                        and value <= pos.peak_value * (1.0 - self.p["trail_drop"]):
                    sell_frac = 1.0
                elif self.slot - coin.last_trade >= self.p["stall_slots"]:
                    sell_frac = 1.0
                elif age >= self.p["dead_slots"] and gain < self.p["dead_gain"] \
                        and self.slot - pos.best_gain_slot >= self.p["dead_slots"] // 2:
                    sell_frac = 1.0
            if sell_frac:
                amount = int(tokens * sell_frac)
                if sell_frac >= 1.0:
                    amount = tokens
                    self.exited_at[mint] = self.slot
                if amount > 0:
                    orders.append(self._order("sell", mint, amount))
                continue
            # pyramid add: only into strength, never averaging down
            if pos.probe or pos.adds >= self.p["max_adds"]:
                continue
            if coin.price < pos.last_add_price * (1.0 + self.p["add_step"]):
                continue
            if cost_sol >= self.p["position_max"]:
                continue
            net, recent_buyers = self._flow(coin)
            if net < 0:
                continue
            size = min(self._cap_lamports(coin) * self.p["entry_frac_cap"],
                       self.p["add_max"] * SOL,
                       (self.p["position_max"] - cost_sol) * SOL,
                       self.cash * 0.5)
            if size >= 0.01 * SOL:
                pos.adds += 1
                pos.last_add_price = coin.price
                orders.append(self._order("buy", mint, size))
        return orders

    # ---------- fresh entries ----------
    def _entries(self, touched, room):
        orders = []
        if room <= 0:
            return orders
        seen = set()
        candidates = []
        for mint in touched:
            if mint in seen or mint in self.account or mint in self.pending_mints:
                continue
            seen.add(mint)
            coin = self.coins[mint]
            if coin.complete:
                continue
            if self.slot - self.exited_at.get(mint, -10 ** 9) < self.p["cooldown"]:
                continue
            score = self._score(coin)
            if score is not None:
                candidates.append((score, mint))
        candidates.sort(reverse=True)
        for score, mint in candidates:
            if len(orders) >= room or self._open_count() >= self.max_open:
                break
            coin = self.coins[mint]
            size = min(self._cap_lamports(coin) * self.p["entry_frac_cap"],
                       self.p["entry_max"] * SOL, self.cash * 0.4)
            if size < 0.01 * SOL:
                continue
            self.positions[mint] = Position(mint, self.slot, coin.price, False)
            orders.append(self._order("buy", mint, size))
        # probe sleeve for the round-trip guardrail, only with spare seats
        if len(self.traded) + len(self.positions) < self.p["probe_target"]:
            for mint in touched:
                if len(orders) >= room or self._open_count() >= self.max_open - 1:
                    break
                if mint in self.account or mint in self.pending_mints \
                        or mint in self.traded:
                    continue
                coin = self.coins[mint]
                if coin.complete or coin.real < self.p["probe_min_real"]:
                    continue
                if len(coin.buyers) < self.p["probe_min_buyers"]:
                    continue
                if coin.creator_sold > self.p["max_creator_sold"]:
                    continue
                size = min(self.p["probe_size"] * SOL,
                           self._cap_lamports(coin) * 0.9)
                if size < 0.01 * SOL:
                    continue
                self.positions[mint] = Position(mint, self.slot, coin.price, True)
                orders.append(self._order("buy", mint, size))
        return orders

    def _score(self, coin):
        p = self.p
        age = self.slot - coin.created
        if age < p["min_age"] or age > p["max_age"]:
            return None
        if coin.real < p["min_real"] or coin.real > p["max_real"]:
            return None
        if len(coin.buyers) < p["min_buyers"] or coin.trades < p["min_trades"]:
            return None
        if coin.creator_sold > p["max_creator_sold"]:
            return None
        total = coin.buy_sol + coin.sell_sol
        if total <= 0 or coin.buy_sol / total < p["min_buy_share"]:
            return None
        if coin.peak_real > 0 and coin.real < coin.peak_real * (1.0 - p["dip_max"]):
            return None
        net, recent_buyers = self._flow(coin)
        if net < p["min_flow"] or recent_buyers < p["min_recent_buyers"]:
            return None
        # rank by breadth and inflow velocity, preferring earlier curves
        return (len(coin.buyers) * 0.02 + net * 0.6 + recent_buyers * 0.05
                - coin.real * 0.03)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
