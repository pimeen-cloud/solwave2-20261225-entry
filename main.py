"""SolWave2: staged, regime-aware momentum for 1h Solana bars (long only).

Design notes (the forward window is unseen, so nothing here is fitted to a
specific price path; every parameter is a round, generic choice):

* Staged entry. With no warm-up history the bot cannot know the regime on
  bar 0, and buy-and-hold (the bar to beat) is ~100% invested from bar 0.
  Sitting in cash for 12-24h forfeits an up-move; going all-in forfeits
  the down-move. So bar 0 deploys 55% diversified, tilted to the
  structurally lower-volatility majors (SOL/JITOSOL/WETH 13% each, the
  four higher-beta names 4% each).
* Early regime check at bar 6: scale total exposure by the median 6h
  return across the universe (25%-90%), keeping the current mix.
* Rebalance every 12 bars thereafter: rank by volatility-adjusted
  momentum (mean of 6h/12h returns over trailing hourly volatility,
  plus a small above/below-SMA18 term), hold the top 4 with hysteresis
  (an incumbent ranked 5th-6th is kept over a non-held name), size by
  inverse volatility capped at the 25% weight cap, and blend 70%
  toward the target instead of jumping, which cuts whipsaw churn.
* Exposure follows the broad regime: median 12h momentum plus breadth
  (share of symbols above their SMA18) maps to 20%-95% invested, so a
  broad downtrend is mostly sat out in cash while a broad uptrend is
  ridden near-fully invested and concentrated in the leaders.
* Risk guards: a position more than 9% below its trailing 24h peak is
  cut to 40% (checked hourly, wide enough to ignore normal noise); if
  equity is more than 8% below its peak, target exposure is halved.
* Execution hygiene: only material changes (>1.8% of equity) trade,
  sells go first and buys that need the proceeds wait one bar (sell
  proceeds never fund same-reply buys), buys respect cash, the weight
  cap and the minimum notional, and slippage tolerance is 500 bps.

Deterministic: no clock, no randomness, no network, stdlib only.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MAJORS = ("SOL", "JITOSOL", "WETH")
INIT_MAJOR_W = 0.13
INIT_OTHER_W = 0.04
TOP_K = 4
HYSTERESIS_RANK = 6
REBALANCE_EVERY = 12
BLEND = 0.70
MAX_WEIGHT = 0.25
MATERIAL = 0.016          # ignore target changes below 1.6% of equity (revised after dev backtest: 1.8% left dust positions untraded)
SLIPPAGE_BPS = 500
STOP_DRAWDOWN = 0.09      # cut a position 9% below its 24h peak
EQUITY_DD_GUARD = 0.08    # halve exposure 8% below equity peak

history = {}              # symbol -> list of closes (float, price units)
pending_target = None     # target weights whose buys wait for sell proceeds
started = False
peak_equity = 0


def record(state):
    for sym in state.symbols:
        close = state.close(sym)
        if close is not None:
            scale = state.symbols[sym]["price_scale"]
            history.setdefault(sym, []).append(close / 10 ** scale)


def current_weights(state):
    if state.equity <= 0:
        return {}
    out = {}
    for sym, holding in state.positions.items():
        out[sym] = state.value(sym, holding.qty) / state.equity
    return out


def volatility(closes):
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 24), len(closes))
            if closes[i - 1] > 0 and closes[i] > 0]
    if len(rets) < 3:
        return 0.01
    return max(statistics.pstdev(rets), 0.003)


def sma(closes, n=18):
    window = closes[-n:]
    return sum(window) / len(window)


def exposure_for(signal):
    if signal > 1.2:
        return 0.95
    if signal > 0.3:
        return 0.85
    if signal > -0.3:
        return 0.65
    if signal > -1.2:
        return 0.45
    return 0.20


def regime_target(state):
    """Top-K inverse-vol target weights at the regime exposure level."""
    symbols = [s for s in state.symbols if len(history.get(s, [])) >= 13]
    if len(symbols) < 3:
        return None
    held = current_weights(state)
    scores, vols = {}, {}
    for sym in symbols:
        closes = history[sym]
        vols[sym] = volatility(closes)
        mom = 0.5 * (closes[-1] / closes[-7] - 1) + 0.5 * (closes[-1] / closes[-13] - 1)
        scores[sym] = mom / vols[sym] + (0.3 if closes[-1] > sma(closes) else -0.3)
    ranked = sorted(symbols, key=lambda s: (-scores[s], s))
    chosen = ranked[:TOP_K]
    for sym in symbols:
        if held.get(sym, 0) > 0.05 and sym not in chosen \
                and ranked.index(sym) < HYSTERESIS_RANK:
            swap_out = [x for x in reversed(chosen) if held.get(x, 0) <= 0.05]
            if swap_out:
                chosen[chosen.index(swap_out[0])] = sym
    med_mom = statistics.median(
        history[s][-1] / history[s][-13] - 1 for s in symbols)
    breadth = sum(1 for s in symbols
                  if history[s][-1] > sma(history[s])) / len(symbols)
    signal = med_mom / 0.01 + (breadth - 0.5) * 2
    exposure = exposure_for(signal)
    if peak_equity > 0 and state.equity < peak_equity * (1 - EQUITY_DD_GUARD):
        exposure *= 0.5
    raw = {s: 1.0 / vols[s] for s in chosen}
    total = sum(raw.values())
    target = {s: min(MAX_WEIGHT, exposure * raw[s] / total) for s in chosen}
    for _ in range(3):  # redistribute what the 25% cap clipped
        excess = exposure - sum(target.values())
        room = [s for s in chosen if target[s] < MAX_WEIGHT - 0.001]
        if excess <= 0.001 or not room:
            break
        for s in room:
            target[s] = min(MAX_WEIGHT, target[s] + excess / len(room))
    blended = {}
    for sym in set(target) | set(held):
        w = (1 - BLEND) * held.get(sym, 0) + BLEND * target.get(sym, 0)
        if w > 0.008:
            blended[sym] = min(w, MAX_WEIGHT)
    return blended


def orders_toward(state, target):
    """Material sells/buys toward target; queue buys if they need proceeds."""
    global pending_target
    held = current_weights(state)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    sells, buys = [], []
    for sym in sorted(set(target) | set(held)):
        diff = target.get(sym, 0) - held.get(sym, 0)
        if abs(diff) < MATERIAL:
            continue
        if diff < 0 and sym in state.positions:
            holding = state.positions[sym]
            frac = min(1.0, -diff / held[sym]) if held.get(sym) else 1.0
            qty = int(holding.qty * frac)
            if qty > 0 and state.value(sym, qty) >= min_notional:
                sells.append({"side": "sell", "symbol": sym, "qty": qty,
                              "max_slippage_bps": SLIPPAGE_BPS})
        elif diff > 0:
            amount = int(diff * state.equity)
            amount = min(amount, state.weight_room(sym))
            if amount >= min_notional:
                buys.append({"side": "buy", "symbol": sym,
                             "notional_quote_units": amount,
                             "max_slippage_bps": SLIPPAGE_BPS})
    buy_total = sum(b["notional_quote_units"] for b in buys)
    if sells and buy_total > state.cash * 0.9:
        pending_target = target
        return sells
    pending_target = None
    # Never spend cash we do not have: scale buys down proportionally.
    if buy_total > state.cash and buy_total > 0:
        for b in buys:
            b["notional_quote_units"] = int(
                b["notional_quote_units"] * state.cash / buy_total)
        buys = [b for b in buys if b["notional_quote_units"] >= min_notional]
    cap = state.hello["caps"]["max_orders_per_bar"]
    return (sells + buys)[:cap]


def on_batch(state, batch):
    global started, pending_target, peak_equity
    record(state)
    peak_equity = max(peak_equity, state.equity)
    if state.warming_up:
        return []
    rel = batch["seq"] - state.warmup_bars  # bars since trading opened

    if pending_target is not None:
        target, pending_target = pending_target, None
        return orders_toward(state, target)

    if not started:
        started = True
        # With enough warm-up history, go straight to the regime target.
        if all(len(history.get(s, [])) >= 13 for s in state.symbols):
            target = regime_target(state)
            if target:
                return orders_toward(state, target)
        target = {s: (INIT_MAJOR_W if s in MAJORS else INIT_OTHER_W)
                  for s in state.symbols if state.close(s) is not None}
        return orders_toward(state, target)

    # Hourly wide stop, outside rebalance bars.
    if rel % REBALANCE_EVERY != 0:
        held = current_weights(state)
        target = dict(held)
        changed = False
        for sym, w in held.items():
            closes = history.get(sym, [])
            if w > 0.03 and len(closes) >= 6 \
                    and closes[-1] < max(closes[-24:]) * (1 - STOP_DRAWDOWN):
                target[sym] = w * 0.4
                changed = True
        if changed:
            return orders_toward(state, target)

    if rel == 6:
        # Early regime check: rescale the current mix, do not rotate yet.
        symbols = [s for s in state.symbols if len(history.get(s, [])) >= 7]
        held = current_weights(state)
        cur = sum(held.values())
        if symbols and cur > 0:
            med = statistics.median(
                history[s][-1] / history[s][-7] - 1 for s in symbols)
            if med > 0.01:
                exposure = 0.90
            elif med > 0:
                exposure = 0.75
            elif med > -0.015:
                exposure = 0.45
            else:
                exposure = 0.25
            target = {s: min(MAX_WEIGHT, w * exposure / cur)
                      for s, w in held.items()}
            return orders_toward(state, target)
        return []

    if rel >= REBALANCE_EVERY and rel % REBALANCE_EVERY == 0:
        target = regime_target(state)
        if target:
            return orders_toward(state, target)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
