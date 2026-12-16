"""Solana hourly rotation bot for agent-fun/bars-replay/v1 (Python 3.13, stdlib only).

Idea, in one paragraph: over a 72-hour scored window the equal-weight
buy-and-hold baseline is beaten not by predicting direction but by
(1) concentrating in the strongest few of the seven symbols instead of
holding all seven, (2) cutting exposure when breadth collapses so a
market-wide slide is mostly sat out in cash, and (3) exiting a position
quickly when its own trend breaks, instead of riding it to the end.
Round-trip cost is only ~30 bps (10 bps fee + 5 bps slippage each way,
pool impact negligible at this size), so a handful of well-chosen
rotations is cheap; churn for its own sake is still avoided with a
minimum holding period and hysteresis on the ranking.

Mechanics:
  * Per symbol, from hourly closes (warm-up bars included): 6h/12h/24h
    returns, EMA(5)/EMA(13)/EMA(26), RSI(14), 12h realised volatility.
  * Score = volatility-normalised blended momentum, with a trend bonus
    when price > EMA(13) > EMA(26) and a penalty for an overbought
    RSI spike (chasing a vertical hour rarely pays next hour).
  * Breadth = share of symbols with positive 12h return above EMA(13).
    Target gross exposure scales with breadth: ~100% in a broad advance,
    ~25-50% (strongest names only) in a broad decline.
  * Hold the top names at up to the 25% weight cap each. Sell on:
    rank collapse, negative score, close below EMA(13) with weak
    momentum, a -6% hard stop from cost, or a -5% trailing stop
    from the position's peak close. Rotation decisions every 12 bars,
    minimum hold 12 bars and a 12-bar re-entry cooldown except stops:
    backtests showed hourly rotation churn cost more in fees and
    whipsaws than it earned.
  * With no warm-up history, start equal-weight like the baseline on
    the first tradable bar (never sit out the opening move blind),
    then rotate as soon as 12h of history exists.
  * Deterministic: no clock, no randomness, ties broken by symbol name.
    Sells are sent before buys; a sell's proceeds never fund a buy in
    the same reply, so buys are sized against current cash only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MAX_SLIPPAGE_BPS = 150          # refuse a fill >1.5% past the decision close
TOP_N = 4                       # concentrated, but not single-name
MIN_HOLD_BARS = 12
REBALANCE_EVERY = 12      # rotation decisions only every 6 bars; stops anytime
SELL_COOLDOWN = 12        # bars before re-buying a name just sold               # anti-churn; stops ignore this
HARD_STOP = -0.06               # -4% from cost
TRAIL_STOP = -0.05             # -3.5% from peak close since entry
KEEP_RANK = 5                   # hysteresis: keep a holding ranked <= 5
HISTORY = 96                    # closes kept per symbol

closes = {}        # symbol -> [close as float, oldest first]
entry_seq = {}     # symbol -> seq when its buy was decided
peak = {}          # symbol -> highest close since entry (float)
started = False    # equal-weight opening allocation sent
last_sell = {}     # symbol -> seq of last sell decision


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def ret(values, bars):
    if len(values) <= bars or values[-1 - bars] <= 0:
        return None
    return values[-1] / values[-1 - bars] - 1.0


def rsi(values, span=14):
    if len(values) <= span:
        return 50.0
    gains = losses = 0.0
    for i in range(len(values) - span, len(values)):
        d = values[i] - values[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + (gains / span) / (losses / span))


def volatility(values, span=12):
    """Stdev of hourly log returns over the last `span` hours."""
    if len(values) < 4:
        return 0.01
    rets = []
    for i in range(max(1, len(values) - span), len(values)):
        if values[i - 1] > 0 and values[i] > 0:
            rets.append(math.log(values[i] / values[i - 1]))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def analyse(symbol):
    """Return (score, bullish_breadth_vote) or None without enough history."""
    v = closes.get(symbol) or []
    if len(v) < 13 or v[-1] <= 0:
        return None
    r6 = ret(v, 6) or 0.0
    r12 = ret(v, 12) or 0.0
    r24 = ret(v, 24)
    if r24 is None:
        r24 = r12
    vol = volatility(v)
    # Momentum per unit of hourly noise; sqrt-horizon scaling keeps the
    # three horizons comparable.
    score = (0.45 * r6 / math.sqrt(6) + 0.35 * r12 / math.sqrt(12)
             + 0.20 * r24 / math.sqrt(24)) / vol
    e5, e13, e26 = ema(v[-40:], 5), ema(v[-40:], 13), ema(v[-60:], 26)
    price = v[-1]
    if price > e13 > e26:
        score += 0.35
    elif price < e13:
        score -= 0.35
    if e5 > e13:
        score += 0.15
    rs = rsi(v)
    if rs > 78:            # vertical move: fade the chase, not the trend
        score -= (rs - 78) * 0.03
    elif rs < 30 and r6 > 0:   # washed out and turning up
        score += 0.20
    breadth_vote = 1 if (r12 > 0 and price > e13) else 0
    return score, breadth_vote, price, e13


def on_batch(state, batch):
    global started
    fresh = set()
    for bar in batch["bars"]:
        try:
            c = float(bar["c"])
        except (TypeError, ValueError):
            continue
        if c <= 0 or math.isnan(c) or math.isinf(c):
            continue
        hist = closes.setdefault(bar["symbol"], [])
        hist.append(c)
        if len(hist) > HISTORY:
            del hist[: len(hist) - HISTORY]
        fresh.add(bar["symbol"])
        if bar["symbol"] in state.positions:
            peak[bar["symbol"]] = max(peak.get(bar["symbol"], c), c)

    if state.warming_up:
        return []

    symbols = [s["symbol"] for s in state.hello["symbols"]]
    caps = state.hello["caps"]
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    max_orders = caps["max_orders_per_bar"]
    weight_cap = caps["max_weight_bps"] / 10000.0

    info = {}
    for sym in symbols:
        a = analyse(sym)
        if a is not None:
            info[sym] = a

    orders = []

    # --- Opening allocation when we have no usable history yet ---------
    # Mirror the baseline (equal weight, fully invested) rather than sit
    # in cash blind; rotation takes over once 12h of closes exist.
    if not started and len(info) < max(3, len(symbols) // 2):
        priced = [s for s in symbols if state.close(s) is not None]
        if priced and not state.positions:
            started = True
            n = min(len(priced), caps["max_open_positions"], max_orders)
            slice_ = min(state.cash // n, int(weight_cap * state.equity))
            if slice_ >= min_notional:
                for sym in priced[:n]:
                    entry_seq[sym] = state.seq
                    peak[sym] = closes[sym][-1] if closes.get(sym) else 0.0
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": slice_,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                return orders
        return []

    started = True
    if not info:
        return []

    ranked = sorted(info, key=lambda s: (-info[s][0], s))
    rank = {sym: i + 1 for i, sym in enumerate(ranked)}
    breadth = sum(info[s][1] for s in info) / len(info)

    # Target gross exposure from breadth: full in a broad advance,
    # defensive (strongest name(s) only) in a broad decline.
    if breadth >= 0.55:
        target_gross, top_n = 1.00, TOP_N
    elif breadth >= 0.35:
        target_gross, top_n = 0.75, 3
    elif breadth >= 0.15:
        target_gross, top_n = 0.50, 2
    else:
        target_gross, top_n = 0.25, 1
    # Only names with a genuinely positive score earn a slot; in a crash
    # the least-bad name may still be held small via the top_n=1 branch
    # if its score is merely flat, but never a falling knife.
    targets = [s for s in ranked[:top_n] if info[s][0] > -0.15]
    per_name = min(weight_cap, target_gross / max(len(targets), 1)) if targets else 0.0

    # --- Sells ----------------------------------------------------------
    sells = []
    for sym in sorted(state.positions):
        if sym not in fresh and sym not in info:
            continue
        held = state.positions[sym]
        value = state.value(sym, held.qty)
        pnl = (value / held.cost - 1.0) if held.cost > 0 else 0.0
        price = closes[sym][-1] if closes.get(sym) else None
        trail = (price / peak[sym] - 1.0) if price and peak.get(sym) else 0.0
        held_bars = state.seq - entry_seq.get(sym, state.seq)
        a = info.get(sym)
        stop = pnl <= HARD_STOP or trail <= TRAIL_STOP
        breakdown = a is not None and a[2] < a[3] and a[0] < 0
        unwanted = sym not in targets and (rank.get(sym, 99) > KEEP_RANK
                                           or (a is not None and a[0] < -0.50))
        rotation_bar = (state.seq - state.warmup_bars) % REBALANCE_EVERY == 0
        if stop or (rotation_bar and (breakdown or (unwanted and held_bars >= MIN_HOLD_BARS))):
            sells.append(sym)
    for sym in sells[:max_orders]:
        orders.append({"side": "sell", "symbol": sym,
                       "qty": state.positions[sym].qty,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        peak.pop(sym, None)
        entry_seq.pop(sym, None)
        last_sell[sym] = state.seq

    # --- Buys / top-ups --------------------------------------------------
    cash = state.cash
    slots = caps["max_open_positions"] - len(state.positions)
    rotation_bar = (state.seq - state.warmup_bars) % REBALANCE_EVERY == 0
    # Idle-cash catch-up: if a defensive stance left >30% in cash and
    # breadth has recovered, allow buys (never sells) on a 6-bar cadence
    # so a rally is not watched from the sidelines for 12 hours.
    catch_up = ((state.seq - state.warmup_bars) % 6 == 0
                and state.equity > 0 and state.cash > 0.30 * state.equity
                and breadth >= 0.35)
    if not rotation_bar and not catch_up and state.positions:
        return orders
    for sym in targets:
        if state.seq - last_sell.get(sym, -999) < SELL_COOLDOWN:
            continue
        if len(orders) >= max_orders:
            break
        held = state.positions.get(sym)
        if held is None and slots <= 0:
            continue
        if sym in sells:
            continue
        want = int(per_name * state.equity)
        have = state.value(sym, held.qty) if held else 0
        need = want - have
        # Top up only a material gap; a fresh entry needs the full slice.
        if held is not None and need < 0.60 * want:
            continue
        amount = min(need, cash, state.weight_room(sym))
        if amount < min_notional or amount < 0.25 * want:
            continue
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= amount
        if held is None:
            slots -= 1
            entry_seq[sym] = state.seq
            peak[sym] = closes[sym][-1] if closes.get(sym) else 0.0
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
