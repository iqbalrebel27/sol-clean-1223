#!/usr/bin/env python3
"""Local harness replica for Harbor Rotation (main.py).

Drives the bot as a subprocess over the real NDJSON protocol:
hello (72 warmup bars) + 72 live batches + done. Orders fill at the
next bar's open (approximated by the close the order was placed
after) with 5bps slippage and 10bps fee; buys that would push a
name over the 25% weight cap are rejected; the book is flattened at
the final close with costs. Compared against equal-weight
buy-and-hold over the same window. Multi-regime, multi-seed,
byte-identical determinism, reject-first, and protocol edge cases.
"""
import json
import math
import random
import subprocess
import sys
import zlib

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
BETA = {"FARTCOIN": 1.45, "JITOSOL": 0.95, "POPCAT": 1.35, "RAY": 1.15,
        "SOL": 1.0, "WETH": 0.7, "WIF": 1.5}
START = {"FARTCOIN": 0.9, "JITOSOL": 210.0, "POPCAT": 0.35, "RAY": 2.4,
         "SOL": 185.0, "WETH": 3400.0, "WIF": 1.6}
CAPITAL = 10000.0
FEE = 0.0010
SLIP = 0.0005
REGIMES = ["up", "down", "chop", "flat", "crash-recovery", "v-shape",
           "melt-dump", "grind-up"]


def drift(regime, t, live):
    """Common-factor hourly drift; t is bar index within the phase."""
    if not live:  # warmup prelude
        return {"up": 0.0015, "down": -0.0010, "chop": 0.004 * math.sin(t / 4.0),
                "flat": 0.0, "crash-recovery": -0.0012, "v-shape": 0.0,
                "melt-dump": 0.0020, "grind-up": 0.0008}[regime]
    if regime == "up":
        return 0.0045
    if regime == "down":
        return -0.0040
    if regime == "chop":
        return 0.0060 * math.sin(t / 3.8)
    if regime == "flat":
        return 0.0
    if regime == "crash-recovery":
        return -0.0120 if t < 18 else 0.0070
    if regime == "v-shape":
        return -0.0080 if t < 24 else 0.0060
    if regime == "melt-dump":
        return 0.0050 if t < 36 else -0.0090
    if regime == "grind-up":
        return 0.0018 + 0.0035 * math.sin(t / 5.0)
    raise ValueError(regime)


def gen_prices(regime, seed):
    rng = random.Random(zlib.crc32(("%s/%d" % (regime, seed)).encode()))
    prices = {s: [START[s]] for s in SYMS}
    for phase, count in ((False, 71), (True, 72)):
        for t in range(count):
            m = drift(regime, t, phase) + rng.gauss(0, 0.0075)
            for s in SYMS:
                r = BETA[s] * m + rng.gauss(0, 0.0065)
                prices[s].append(prices[s][-1] * math.exp(r))
    return prices  # 144 closes; live window = last 72


def bar(sym, close):
    v = int(round(close * 1_000_000))
    return {"symbol": sym, "o": v, "h": v, "l": v, "c": v}


def run_bot(prices, reject_first=False):
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    hello = {"type": "hello", "quote_scale": 6,
             "capital": {"quote_scale": 6,
                         "quote_units": str(int(CAPITAL * 1_000_000))},
             "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                         for s in SYMS],
             "warmup_bars": [bar(s, prices[s][i])
                             for i in range(72) for s in SYMS]}
    proc.stdin.write(json.dumps(hello) + "\n")
    cash, pos, cost = CAPITAL, {}, {}
    pending, raw = [], []
    equity_curve, trades, rejects = [], 0, 0
    rejected = False
    for seq in range(72):
        idx = 72 + seq
        fills = []
        for o in pending:
            s = o["symbol"]
            px = prices[s][idx - 1]  # next open ~= close order placed after
            if reject_first and not rejected:
                rejected = True
                rejects += 1
                fills.append({"symbol": s, "status": "rejected"})
                continue
            if o["side"] == "buy":
                notional = int(o["notional_quote_units"]) / 1_000_000
                assert notional >= 1.0, "below min notional"
                equity_now = cash + sum(q * prices[x][idx - 1]
                                        for x, q in pos.items())
                held_val = pos.get(s, 0.0) * px
                if held_val + notional > 0.25 * equity_now + 1e-6:
                    rejects += 1
                    fills.append({"symbol": s, "status": "rejected"})
                    continue
                notional = min(notional, cash)
                if notional < 1.0:
                    rejects += 1
                    continue
                qty = notional * (1 - FEE) / (px * (1 + SLIP))
                cash -= notional
                pos[s] = pos.get(s, 0.0) + qty
                cost[s] = cost.get(s, 0.0) + notional
                trades += 1
                fills.append({"symbol": s, "side": "buy"})
            else:
                qty = min(int(o["qty"]) / 1_000_000, pos.get(s, 0.0))
                if qty <= 0:
                    rejects += 1
                    continue
                proceeds = qty * px * (1 - SLIP) * (1 - FEE)
                frac = qty / pos[s] if pos[s] > 0 else 0.0
                cost[s] = cost.get(s, 0.0) * (1 - frac)
                pos[s] -= qty
                if pos[s] < 1e-12:
                    pos.pop(s, None)
                    cost.pop(s, None)
                cash += proceeds
                trades += 1
                fills.append({"symbol": s, "side": "sell"})
        equity = cash + sum(q * prices[s][idx] for s, q in pos.items())
        equity_curve.append(equity)
        msg = {"type": "batch", "seq": seq,
               "bars": [bar(s, prices[s][idx]) for s in SYMS],
               "fills": fills,
               "account": {
                   "cash_quote_units": str(int(cash * 1_000_000)),
                   "equity_quote_units": str(int(equity * 1_000_000)),
                   "positions": [
                       {"symbol": s, "qty": str(int(q * 1_000_000)),
                        "cost_quote_units": str(int(cost.get(s, 0) * 1_000_000))}
                       for s, q in sorted(pos.items())]}}
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, "bot closed stdout early at seq %d" % seq
        raw.append(line)
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        assert len(reply["orders"]) <= 10, "internal order cap"
        for o in reply["orders"]:
            assert o["symbol"] in SYMS and o["side"] in ("buy", "sell")
        pending = reply["orders"]
    proc.stdin.write(json.dumps({"type": "done"}) + "\n")
    proc.stdin.close()
    rc = proc.wait(timeout=30)
    assert rc == 0, rc
    final = cash + sum(q * prices[s][-1] * (1 - SLIP) * (1 - FEE)
                       for s, q in pos.items())
    equity_curve.append(final)
    peak, max_dd = CAPITAL, 0.0
    for e in equity_curve:
        peak = max(peak, e)
        max_dd = max(max_dd, 1.0 - e / peak)
    return {"raw": "".join(raw), "pnl": final - CAPITAL, "trades": trades,
            "dd": max_dd, "rejects": rejects}


def buy_and_hold(prices):
    final = 0.0
    for s in SYMS:
        notional = CAPITAL / len(SYMS)
        qty = notional * (1 - FEE) / (prices[s][71] * (1 + SLIP))
        final += qty * prices[s][-1] * (1 - SLIP) * (1 - FEE)
    return final - CAPITAL


def edge_tests():
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    lines = [
        "not json at all",
        "",
        json.dumps({"type": "batch", "seq": 0, "bars": [], "fills": [],
                    "account": {"cash_quote_units": "10000000000",
                                "equity_quote_units": "10000000000",
                                "positions": []}}),          # no hello
        json.dumps({"type": "batch", "seq": 1,
                    "bars": [{"symbol": "SOL", "c": "garbage"},
                             {"symbol": 42, "c": 5}, "junk", None,
                             {"symbol": "SOL", "c": 185000000}],
                    "fills": "weird",
                    "account": {"cash_quote_units": None,
                                "equity_quote_units": "0",
                                "positions": [{"symbol": "SOL", "qty": "x"}]}}),
        json.dumps({"type": "mystery", "seq": 2}),
        json.dumps({"type": "hello", "symbols": ["SOL", {"symbol": "WIF"}],
                    "warmup_bars": [{"symbol": "SOL", "c": 180000000}]}),
        json.dumps({"type": "batch", "seq": 3,
                    "bars": [{"symbol": "SOL", "c": 186000000},
                             {"symbol": "WIF", "c": 1600000}],
                    "account": {"cash_quote_units": "5000000000",
                                "equity_quote_units": "10000000000",
                                "positions": []}}),
        json.dumps({"type": "done"}),
    ]
    out, _ = proc.communicate("\n".join(lines) + "\n", timeout=30)
    assert proc.returncode == 0, proc.returncode
    replies = [json.loads(x) for x in out.strip().splitlines() if x.strip()]
    assert len(replies) == 3, replies
    assert all(r["type"] == "reply" and isinstance(r["orders"], list)
               for r in replies)
    return "edge ok (%d replies, exit 0)" % len(replies)


def main():
    seeds = range(6)
    total = beat = 0
    min_trades, worst_dd = 10 ** 9, 0.0
    print("%-16s %6s %10s %10s %8s %7s" %
          ("regime", "beat", "avg pnl", "avg B&H", "trades", "worstDD"))
    for regime in REGIMES:
        pnls, bhs, trades_l, dds, wins = [], [], [], [], 0
        for seed in seeds:
            prices = gen_prices(regime, seed)
            r1 = run_bot(prices)
            r2 = run_bot(prices)
            assert r1["raw"] == r2["raw"], "non-deterministic %s/%d" % (regime, seed)
            bh = buy_and_hold(prices)
            pnls.append(r1["pnl"]); bhs.append(bh)
            trades_l.append(r1["trades"]); dds.append(r1["dd"])
            wins += 1 if r1["pnl"] > bh else 0
            total += 1
            beat += 1 if r1["pnl"] > bh else 0
            min_trades = min(min_trades, r1["trades"])
            worst_dd = max(worst_dd, r1["dd"])
            assert r1["trades"] >= 8, (regime, seed, r1["trades"])
            assert r1["dd"] <= 0.25, (regime, seed, r1["dd"])
        print("%-16s %4d/6 %10.0f %10.0f %5d-%-3d %6.1f%%" %
              (regime, wins, sum(pnls) / 6, sum(bhs) / 6,
               min(trades_l), max(trades_l), 100 * max(dds)))
    prices = gen_prices("chop", 99)
    a = run_bot(prices, reject_first=True)
    b = run_bot(prices, reject_first=True)
    assert a["raw"] == b["raw"]
    print("reject-first: deterministic, trades=%d dd=%.1f%% pnl=%.0f"
          % (a["trades"], 100 * a["dd"], a["pnl"]))
    print(edge_tests())
    print("TOTAL beat B&H %d/%d | min trades %d | worst DD %.1f%% | "
          "determinism byte-identical %d/%d + reject-first"
          % (beat, total, min_trades, 100 * worst_dd, total, total))


if __name__ == "__main__":
    main()
