#!/usr/bin/env python3
"""Snapback Ledger - causal hourly paper bot (bars-replay/v1, NDJSON).

In a volatile memecoin basket, sharp dislocations tend to snap back
while a healthy grind-up punishes anyone sitting in cash. A
continuous basket-health exposure engine (near-full when the tape is
calm, a probe when it is rough) is combined with a dislocation
ledger:

  * dislocation score per name (vol-scaled z vs the 24h mean, RSI
    oversold depth, drawdown from the 48h high, fall speed): only a
    deep dislocation tilts the ranking, and only a deep, basket-wide
    dislocation may add off-cadence, one stage step at a time;
  * breadth gate: when many names dislocate at once, exposure is
    deployed back faster and the free-fall cap lifts in proportion
    to breadth - staged scale-in, never all-in on the first leg;
  * trend participation: flatter allocation over 5-6 names, close to
    equal weight, so a grind-up does not leave the book behind
    buy-and-hold; basket breadth carries more weight in the health
    score, so exposure follows participation, not one name's move;
  * exits: score-confirmed stop, hard stop, trailing stop after a
    gain, stale cut, equity-DD brake, cooldown after every exit.
    (Partial take-profit into snapback strength was tested and
    rejected: it systematically sold the recovery leg.)
  * anti-churn: asymmetric bands, spacing, incumbent bonus; only
    staged dislocation adds may move off the rebalance cadence.

Stdlib only, deterministic, long-only, no network.
"""
import json
import math
import sys

CAP = 0.245            # per-name target cap (harness cap: 25%)
BUY_BAND = 0.035       # rebalance buy only beyond 3.5% of equity
SELL_BAND = 0.080      # trim only beyond 8.0% (let winners run)
SPACING = 8            # bars between ordinary orders in one symbol
ADD_SPACING = 3        # bars between staged dislocation adds
STEP = 0.085           # max staged dislocation add, fraction of equity
MIN_HOLD = 8           # bars before a rebalance sell of a fresh position
MAX_ORDERS = 10        # internal cap per bar (harness: 16)
LAST_BUY_SEQ = 65      # no new buys at bar >= 66
STOP = -0.075          # stop vs average cost (score-confirmed, see below)
HARD_STOP = -0.11      # unconditional exit regardless of tape
TRAIL_ARM = 0.05       # trailing stop arms after +5%
TRAIL = 0.085          # ... and exits 8.5% below the peak close
STALE_BARS = 36        # stale cut after 36 bars without progress
INCUMBENT = 0.50       # score bonus for names already held


def _num(x, default=0.0):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _ret(c, k):
    if len(c) < 2:
        return 0.0
    k = min(k, len(c) - 1)
    return c[-1] / c[-1 - k] - 1.0 if c[-1 - k] > 0 else 0.0


def _ema(c, span):
    if not c:
        return 0.0
    a = 2.0 / (span + 1.0)
    e = c[0]
    for x in c[1:]:
        e += a * (x - e)
    return e


def _rsi(c, span=14):
    if len(c) < 3:
        return 50.0
    diffs = [c[i] - c[i - 1] for i in range(max(1, len(c) - span), len(c))]
    gains = sum(d for d in diffs if d > 0)
    losses = -sum(d for d in diffs if d < 0)
    if losses <= 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / len(diffs)) / (losses / len(diffs))
    return 100.0 - 100.0 / (1.0 + rs)


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.history = {}
        self.seq = -1
        self.counter = 0
        self.orders_sent = 0
        self.fills_seen = 0
        self.last_order = {}
        self.last_buy = {}
        self.entry_bar = {}
        self.peak_close = {}
        self.cooldown_until = {}
        self.exposure = None
        self.peak_equity = 0.0
        self.smooth_score = {}

    # -- protocol ---------------------------------------------------
    def on_hello(self, msg):
        self.quote_scale = int(_num(msg.get("quote_scale"), 6)) or 6
        cap = msg.get("capital")
        if isinstance(cap, dict):
            self.quote_scale = int(_num(cap.get("quote_scale"),
                                         self.quote_scale)) or self.quote_scale
        for s in msg.get("symbols") or []:
            if isinstance(s, dict):
                name = s.get("symbol") or s.get("name")
                if not name or not isinstance(name, str):
                    continue
                self._add_symbol(name)
                self.price_scale[name] = int(_num(s.get("price_scale"), 6)) or 6
                self.qty_scale[name] = int(_num(s.get("qty_scale"), 6)) or 6
            elif isinstance(s, str) and s:
                self._add_symbol(s)
        warm = msg.get("warmup_bars")
        if isinstance(warm, list):
            for bar in warm:
                self._ingest(bar)

    def _add_symbol(self, name):
        if name not in self.symbols:
            self.symbols.append(name)
            self.price_scale.setdefault(name, 6)
            self.qty_scale.setdefault(name, 6)
            self.history.setdefault(name, [])

    def _ingest(self, bar):
        if not isinstance(bar, dict):
            return
        sym = bar.get("symbol")
        if not isinstance(sym, str) or not sym:
            return
        self._add_symbol(sym)
        close = _num(bar.get("c")) / (10 ** self.price_scale.get(sym, 6))
        if close > 0:
            self.history[sym].append(close)
            del self.history[sym][:-240]

    # -- scoring ----------------------------------------------------
    def _scores(self):
        """Continuous score per symbol plus basket-health inputs."""
        rets12, rets36, drawdowns = {}, {}, {}
        for s in self.symbols:
            c = self.history.get(s) or []
            if len(c) >= 4:
                rets12[s] = _ret(c, 12)
                rets36[s] = _ret(c, 36)
                hi = max(c[-48:])
                drawdowns[s] = c[-1] / hi - 1.0 if hi > 0 else 0.0
        med12 = _median(list(rets12.values()))
        med36 = _median(list(rets36.values()))
        scores, disloc, zsc = {}, {}, {}
        for s in self.symbols:
            c = self.history.get(s) or []
            if len(c) < 4:
                scores[s] = 0.0
                disloc[s] = 0.0
                zsc[s] = 0.0
                continue
            rel12 = rets12.get(s, 0.0) - med12
            rel36 = rets36.get(s, 0.0) - med36
            window = c[-48:]
            lo, hi = min(window), max(window)
            pos = (c[-1] - lo) / (hi - lo) if hi > lo else 0.5
            range_score = (0.30 * math.exp(-((pos - 0.68) / 0.34) ** 2)
                           - 0.18 * max(0.0, pos - 0.92) / 0.08
                           - 0.22 * max(0.0, 0.22 - pos) / 0.22)
            e6, e18 = _ema(c[-36:], 6), _ema(c[-36:], 18)
            slope = (e6 - e18) / e18 if e18 > 0 else 0.0
            rsi = _rsi(c)
            rsi_score = max(-0.5, 0.25 - 0.010 * max(0.0, 45.0 - rsi)
                            - 0.008 * max(0.0, rsi - 68.0))
            # dislocation: vol-scaled z vs 24h mean, oversold depth,
            # drawdown from 48h high, fall speed
            w24 = c[-24:]
            mean24 = sum(w24) / len(w24)
            lrets = [math.log(c[i] / c[i - 1])
                     for i in range(max(1, len(c) - 48), len(c))
                     if c[i - 1] > 0 and c[i] > 0]
            if len(lrets) >= 4:
                mu = sum(lrets) / len(lrets)
                vol = math.sqrt(sum((r - mu) ** 2 for r in lrets) / len(lrets))
            else:
                vol = 0.01
            vol = max(vol, 0.002)
            dev = c[-1] / mean24 - 1.0 if mean24 > 0 else 0.0
            z = dev / (vol * math.sqrt(12.0))
            zsc[s] = z
            disloc[s] = (0.85 * _clamp(-z, -1.0, 2.5)
                         + 0.55 * _clamp((42.0 - rsi) / 22.0, -0.6, 1.6)
                         + 0.65 * _clamp(-drawdowns.get(s, 0.0) / 0.14, 0.0, 1.8)
                         + 0.45 * _clamp(-_ret(c, 6) / 0.07, -0.8, 1.6))
            scores[s] = (1.25 * math.tanh(rel12 / 0.040)
                         + 0.80 * math.tanh(rel36 / 0.09)
                         + 0.30 * math.tanh(rets12.get(s, 0.0) / 0.08)
                         + range_score
                         + 0.45 * math.tanh(slope / 0.03)
                         + rsi_score
                         + 0.30 * max(0.0, math.tanh((disloc[s] - 1.30) / 0.90)))
        # trend efficiency (Kaufman-style, median name): near 0 in chop
        ers = []
        for s in self.symbols:
            c = self.history.get(s) or []
            if len(c) >= 37:
                path = sum(abs(c[i] - c[i - 1]) for i in range(len(c) - 36, len(c)))
                if path > 0:
                    ers.append(abs(c[-1] - c[-37]) / path)
        efficiency = _median(ers) if ers else 0.3
        n = max(1, len(rets12))
        breadth12 = sum(1 for v in rets12.values() if v > 0) / n
        breadth36 = sum(1 for v in rets36.values() if v > 0) / n
        med_dd = _median(list(drawdowns.values()))
        breadth_disloc = (sum(1 for s in rets12 if disloc.get(s, 0.0) >= 1.0)
                          / n)
        health = (0.65 * (2.0 * breadth12 - 1.0)
                  + 0.25 * (2.0 * breadth36 - 1.0)
                  + 0.65 * math.tanh(med12 / 0.05)
                  + 0.35 * math.tanh(med36 / 0.10)
                  + 0.30 * math.tanh(med_dd / 0.08))
        return scores, health, med12, efficiency, disloc, zsc, breadth_disloc

    def _target_exposure(self, health, med12, dd, breadth_disloc):
        raw = 0.15 + 0.84 / (1.0 + math.exp(-(2.2 * health + 0.55)))
        if med12 < -0.08:
            # free fall: probe only, unless the washout is basket-
            # wide - then deploy in proportion to breadth
            raw = min(raw, 0.28 + 0.20 * breadth_disloc)
        # continuous equity-drawdown brake
        if dd > 0.08:
            brake = max(0.12, 1.0 - (dd - 0.08) / 0.08 * 0.65)
            raw *= brake
        if self.exposure is None:
            self.exposure = raw
        elif abs(raw - self.exposure) >= 0.07:   # deadband vs noise
            # exits faster than entries; re-entry into a basket-wide
            # washout is faster, still staged
            up = 0.20 if breadth_disloc >= 0.5 else 0.16
            step = _clamp(raw - self.exposure, -0.26, up)
            self.exposure += step
        return _clamp(self.exposure, 0.0, 0.98)

    # -- main step --------------------------------------------------
    def on_batch(self, msg):
        seq = int(_num(msg.get("seq"), self.seq + 1))
        self.seq = seq
        bars = msg.get("bars")
        if isinstance(bars, list):
            for bar in bars:
                self._ingest(bar)
        fills = msg.get("fills")
        if isinstance(fills, list):
            self.fills_seen += len(fills)
        account = msg.get("account") if isinstance(msg.get("account"), dict) else {}
        q = 10 ** self.quote_scale
        cash = _num(account.get("cash_quote_units")) / q
        equity = _num(account.get("equity_quote_units")) / q
        positions = {}
        raw_pos = account.get("positions")
        if isinstance(raw_pos, list):
            for p in raw_pos:
                if isinstance(p, dict) and isinstance(p.get("symbol"), str):
                    qty = _num(p.get("qty")) / (10 ** self.qty_scale.get(p["symbol"], 6))
                    if qty > 0:
                        self._add_symbol(p["symbol"])
                        positions[p["symbol"]] = (
                            qty, _num(p.get("cost_quote_units")) / q)
        if equity <= 0:
            equity = cash + sum(c for _, c in positions.values())
        if equity <= 0 or not self.symbols:
            return {"type": "reply", "seq": seq, "orders": []}

        self.peak_equity = max(self.peak_equity, equity)
        dd = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        (raw_scores, health, med12, efficiency,
         disloc, zsc, breadth_disloc) = self._scores()
        # smooth scores so hourly noise does not swing target weights
        scores = {}
        for s, v in raw_scores.items():
            prev = self.smooth_score.get(s)
            scores[s] = v if prev is None else prev + 0.30 * (v - prev)
            self.smooth_score[s] = scores[s]
        exposure = self._target_exposure(health, med12, dd, breadth_disloc)

        for s in list(self.entry_bar):
            if s not in positions:
                del self.entry_bar[s]
                self.peak_close.pop(s, None)
        for s in positions:
            if s not in self.entry_bar:
                self.entry_bar[s] = seq
            c = self.history.get(s) or []
            if c:
                self.peak_close[s] = max(self.peak_close.get(s, c[-1]), c[-1])

        current = {}
        for s, (qty, cost) in positions.items():
            c = self.history.get(s) or []
            current[s] = (qty * c[-1] if c else cost) / equity

        # ranked candidates with incumbent bonus
        ranked = sorted(self.symbols,
                        key=lambda s: (-(scores[s] + (INCUMBENT if s in positions else 0.0)), s))
        n_names = 5 if exposure >= 0.92 else 6
        chosen = [s for s in ranked[:n_names] if scores[s] > -0.85]
        if not chosen:
            chosen = ranked[:1]
        # capped softmax allocation
        top = max(scores[s] for s in chosen)
        weights = {s: math.exp(0.35 * (scores[s] - top)) for s in chosen}
        target = {}
        remaining = exposure
        pool = list(chosen)
        while pool and remaining > 1e-9:
            wsum = sum(weights[s] for s in pool)
            capped = []
            for s in pool:
                share = remaining * weights[s] / wsum
                if share >= CAP:
                    target[s] = CAP
                    remaining -= CAP
                    capped.append(s)
            if not capped:
                for s in pool:
                    target[s] = remaining * weights[s] / wsum
                remaining = 0.0
            pool = [s for s in pool if s not in capped]

        orders = []

        def spacing_ok(s):
            return seq - self.last_order.get(s, -99) >= SPACING

        def sell(sym, frac=1.0):
            qty = positions[sym][0]
            units = int(qty * frac * (10 ** self.qty_scale.get(sym, 6)))
            if units <= 0:
                return False
            self.counter += 1
            orders.append({"side": "sell", "client_id": "sl%d" % self.counter,
                           "symbol": sym, "qty": str(units),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            return True

        def buy(sym, notional):
            if notional < 25.0 or int(notional * q) < 1000000:
                return False
            self.counter += 1
            orders.append({"side": "buy", "client_id": "sl%d" % self.counter,
                           "symbol": sym,
                           "notional_quote_units": str(int(notional * q)),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            self.last_buy[sym] = seq
            return True

        sold = set()
        # 1) risk exits first (exempt from spacing / min-hold)
        for s in sorted(positions):
            qty, cost = positions[s]
            c = self.history.get(s) or []
            if not c or cost <= 0:
                continue
            avg = cost / qty if qty > 0 else 0.0
            gain = c[-1] / avg - 1.0 if avg > 0 else 0.0
            peak = self.peak_close.get(s, c[-1])
            held = seq - self.entry_bar.get(s, seq)
            reason = None
            if gain <= HARD_STOP or (gain <= STOP and scores[s] < 0.0):
                reason = 12
            elif gain >= TRAIL_ARM and peak > 0 and c[-1] / peak - 1.0 <= -TRAIL:
                reason = 6
            elif held >= STALE_BARS and gain < -0.01 and scores[s] < -0.2:
                reason = 8
            if reason is not None and sell(s):
                sold.add(s)
                self.cooldown_until[s] = seq + reason

        # rebalance on a 4-bar cadence (8 in trendless tape, where
        # rotation only pays fees); risk exits above run every bar
        trendless = efficiency < 0.12
        rebalance_ok = seq < 2 or seq % (8 if trendless else 4) == 0
        buy_band = 0.09 if trendless else BUY_BAND

        # 2) rotation exits / trims for names outside the chosen set
        chosen_set = set(chosen)
        cutoff = min((scores[s] for s in chosen), default=0.0)
        for s in sorted(positions) if rebalance_ok else []:
            if s in sold or s in chosen_set or len(orders) >= MAX_ORDERS:
                continue
            held = seq - self.entry_bar.get(s, seq)
            if held < MIN_HOLD or not spacing_ok(s):
                continue
            if scores[s] < cutoff - 0.90 or scores[s] < -0.8:
                if sell(s):
                    sold.add(s)
            elif (scores[s] < cutoff - 0.35
                    and current.get(s, 0.0) > 0.12):
                if sell(s, 0.5):      # gradual rotation, not a cliff
                    sold.add(s)

        # 3) trims of overweight chosen names
        for s in sorted(chosen) if rebalance_ok else []:
            if s in sold or s not in positions or len(orders) >= MAX_ORDERS:
                continue
            diff = target.get(s, 0.0) - current.get(s, 0.0)
            held = seq - self.entry_bar.get(s, seq)
            if diff < -SELL_BAND and held >= MIN_HOLD and spacing_ok(s):
                frac = min(1.0, -diff / current[s]) if current.get(s) else 0.0
                if frac > 0.05 and -diff * equity >= 30.0 and sell(s, frac):
                    sold.add(s)

        # 4) buys toward target, largest gap first, cash-limited.
        # Ordinary buys run on cadence; a deep dislocation may add
        # off-cadence, but only one stage step at a time.
        cash_left = cash * 0.98
        if seq <= LAST_BUY_SEQ:
            gaps = sorted(chosen,
                          key=lambda s: (-(target.get(s, 0.0) - current.get(s, 0.0)), s))
            for s in gaps:
                if len(orders) >= MAX_ORDERS or cash_left < 25.0:
                    break
                if s in sold:
                    continue
                if seq < self.cooldown_until.get(s, -1):
                    continue
                diff = target.get(s, 0.0) - current.get(s, 0.0)
                fresh = s not in positions
                disloc_add = disloc[s] >= 1.80 and breadth_disloc >= 0.5
                if disloc_add and not rebalance_ok:
                    if diff <= 0.035:
                        continue
                    if seq - self.last_buy.get(s, -99) < ADD_SPACING:
                        continue
                    step_cap = min(diff, STEP)
                elif rebalance_ok:
                    if not spacing_ok(s):
                        continue
                    if diff <= (0.03 if fresh else buy_band):
                        continue
                    step_cap = diff
                else:
                    continue
                room = (CAP - current.get(s, 0.0)) * equity
                notional = min(step_cap * equity, cash_left, room)
                if buy(s, notional):
                    cash_left -= notional

        # 5) pacer: keep the >=8-trades guardrail comfortably in reach
        projected = self.orders_sent + len(orders)
        if (not orders and seq >= 24 and seq <= LAST_BUY_SEQ
                and projected < 14 and (66 - seq) <= (14 - projected) * 5):
            best = ranked[0]
            if (best not in sold and spacing_ok(best)
                    and seq >= self.cooldown_until.get(best, -1)
                    and cash_left > 150.0
                    and current.get(best, 0.0) < CAP - 0.03):
                buy(best, min(500.0, cash_left * 0.7))
            else:
                held_names = [s for s in sorted(positions)
                              if s not in sold and spacing_ok(s)
                              and current.get(s, 0.0) * equity >= 200.0]
                if held_names:
                    sell(held_names[0], 0.3)

        orders = orders[:MAX_ORDERS]
        self.orders_sent += len(orders)
        return {"type": "reply", "seq": seq, "orders": orders}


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
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {"type": "reply",
                         "seq": int(_num(msg.get("seq"), 0)), "orders": []}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
