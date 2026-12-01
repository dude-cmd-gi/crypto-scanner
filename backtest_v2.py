"""
Бэктест стратегии бота v2.6 (1D EMA20 + TP1 1:1 -> БУ + слом 4H-структуры)
на 6 монетах: BTC, ETH, SOL, ZEC, XRP, HYPE (~160 дней 4H на Gate.io).
"""
import os
from datetime import datetime, timezone
from statistics import median
import requests

SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "ZEC_USDT", "XRP_USDT"]
GATE_URL = "https://api.gateio.ws/api/v4"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
START_BALANCE = 500.0   # Стартовый депозит ($500)
RISK_PER_TRADE = 0.02   # Риск 2% на сделку
FEE_ROUNDTRIP = 0.0012  # Комиссия вход+выход (~0.12%)


def fetch_klines(contract, interval, limit=1000):
    r = requests.get(
        f"{GATE_URL}/futures/usdt/candlesticks",
        params={"contract": contract, "interval": interval, "limit": limit},
        timeout=20,
    )
    r.raise_for_status()
    return [
        {"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])}
        for x in r.json()
    ]


def calc_ema(values, period=20):
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def calc_seasonality_at(daily, idx, horizon=10):
    target = datetime.fromtimestamp(daily[idx]["ts"], tz=timezone.utc)
    rets = []
    for i in range(idx - horizon):
        dt = datetime.fromtimestamp(daily[i]["ts"], tz=timezone.utc)
        if dt.year < target.year:
            try:
                t = dt.replace(year=target.year)
            except ValueError:
                continue
            if abs((t - target).days) <= 3:
                rets.append((daily[i + horizon]["close"] - daily[i]["close"]) / daily[i]["close"] * 100)
    if not rets:
        return "NEUTRAL"
    m = median(rets)
    return "LONG" if m >= 3.0 else "SHORT" if m <= -3.0 else "NEUTRAL"


def detect_4h_at(c4h, idx, trend="DOWN", rs=0.0, is_btc=False):
    last = c4h[idx]
    price = last["close"]
    rng = max(last["high"] - last["low"], 1e-9)
    lower_wick = (min(last["open"], last["close"]) - last["low"]) / rng
    upper_wick = (last["high"] - max(last["open"], last["close"])) / rng
    bull_react = (last["close"] > last["open"]) or (lower_wick >= 0.40)
    bear_react = (last["close"] < last["open"]) or (upper_wick >= 0.40)

    w = c4h[idx - 20:idx]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_react and price <= plo * 1.018:
        return "LONG", "SWEEP", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_react and price >= phi * 0.982:
        return "SHORT", "SWEEP", last["high"] * 1.008

    for i in range(idx - 1, idx - 12, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_react:
            if c1["high"] * 0.995 <= price <= c3["low"] * 1.010:
                return "LONG", "FVG", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_react:
            if c3["high"] * 0.990 <= price <= c1["low"] * 1.005:
                return "SHORT", "FVG", max(last["high"], c1["low"]) * 1.012

    if not is_btc:
        prev4 = c4h[idx - 4:idx]
        local_low = min(c["low"] for c in prev4)
        local_high = max(c["high"] for c in prev4)
        if trend == "DOWN" and rs <= -5.0 and last["close"] < last["open"] and last["close"] < local_low:
            stop_px = max(c["high"] for c in c4h[idx - 2:idx + 1]) * 1.005
            if ((stop_px - price) / price) <= 0.06:
                return "SHORT", "BREAK", stop_px
        if trend == "UP" and rs >= 5.0 and last["close"] > last["open"] and last["close"] > local_high:
            stop_px = min(c["low"] for c in c4h[idx - 2:idx + 1]) * 0.995
            if ((price - stop_px) / price) <= 0.06:
                return "LONG", "BREAK", stop_px
    return None, None, None


def run_backtest():
    daily_map, c4h_map = {}, {}
    skipped = []
    for s in SYMBOLS:
        try:
            daily_map[s] = fetch_klines(s, "1d", 1000)
            c4h_map[s] = fetch_klines(s, "4h", 1000)
        except Exception as e:
            skipped.append(f"{s} ({type(e).__name__})")

    btc_daily = daily_map["BTC_USDT"]
    balance = START_BALANCE
    peak = START_BALANCE
    max_dd = 0.0
    total_wins, total_be, total_losses = 0, 0, 0
    gross_profit, gross_loss = 0.0, 0.0

    lines = [
        "<b>📊 Бэктест v2.6 (4 альта: ETH/SOL/ZEC/XRP, BTC=ориентир)</b>",
        f"Старт: <code>${START_BALANCE:.0f}</code> | 1D EMA20 | TP1 1:1 → БУ\n",
    ]
    for s in SYMBOLS:
        if s == "BTC_USDT":
            continue  # BTC только как ориентир для силы альтов
        if s not in c4h_map:
            lines.append(f"• <b>{s.replace('_', '')}</b>: нет данных на Gate.io")
            continue
        c4h = c4h_map[s]
        daily = daily_map[s]
        d_ts = [c["ts"] for c in daily]
        btc_ts = [c["ts"] for c in btc_daily]
        wins, be_wins, losses = 0, 0, 0
        i = 25
        while i < len(c4h) - 2:
            ts = c4h[i]["ts"]
            d_idx = max((k for k, t in enumerate(d_ts) if t <= ts), default=0)
            b_idx = max((k for k, t in enumerate(btc_ts) if t <= ts), default=0)
            if d_idx < 30 or b_idx < 10:
                i += 1
                continue

            entry = c4h[i]["close"]
            ema_slice = [c["close"] for c in daily[max(0, d_idx - 59):d_idx + 1]]
            ema20 = calc_ema(ema_slice, 20)
            trend_1d = "UP" if entry >= ema20 else "DOWN"
            sdir = calc_seasonality_at(daily, d_idx, 10)
            perf_7d = (daily[d_idx]["close"] - daily[d_idx - 7]["close"]) / daily[d_idx - 7]["close"] * 100
            btc_7d = (btc_daily[b_idx]["close"] - btc_daily[b_idx - 7]["close"]) / btc_daily[b_idx - 7]["close"] * 100
            rs = perf_7d - btc_7d

            tdir, tkind, stop = detect_4h_at(c4h, i, trend_1d, rs, s == "BTC_USDT")
            if not tdir or not stop:
                i += 1
                continue

            sl = (2 if tdir == "LONG" else 0) + (1 if trend_1d == "UP" else 0) + (1 if sdir == "LONG" else 0) + (1 if s != "BTC_USDT" and rs > 2.0 else 0)
            ss = (2 if tdir == "SHORT" else 0) + (1 if trend_1d == "DOWN" else 0) + (1 if sdir == "SHORT" else 0) + (1 if s != "BTC_USDT" and rs < -2.0 else 0)

            allow_long = tdir == "LONG" and sl >= 4 and (trend_1d == "UP" or tkind == "SWEEP") and (s == "BTC_USDT" or rs >= 0.0)
            allow_short = tdir == "SHORT" and ss >= 4 and (trend_1d == "DOWN" or tkind == "SWEEP") and (s == "BTC_USDT" or rs <= 0.0)
            if not (allow_long or allow_short):
                i += 1
                continue

            risk_dist = abs(entry - stop)
            if risk_dist <= 0 or (risk_dist / entry) > 0.08:
                i += 1
                continue

            tp1 = entry + risk_dist if allow_long else entry - risk_dist
            tp2 = entry + risk_dist * 2.0 if allow_long else entry - risk_dist * 2.0
            risk_usd = balance * RISK_PER_TRADE
            pos_usd = risk_usd / (risk_dist / entry)
            fee_usd = pos_usd * FEE_ROUNDTRIP

            tp1_hit = False
            cur_stop = stop
            outcome = None
            j = i + 1
            while j < len(c4h) and j <= i + 42:
                bar = c4h[j]
                if allow_long:
                    if bar["low"] <= cur_stop:
                        outcome = "BE_WIN" if tp1_hit else "LOSS"
                        break
                    if not tp1_hit and bar["high"] >= tp1:
                        tp1_hit = True
                        cur_stop = entry
                    if bar["high"] >= tp2:
                        outcome = "WIN"
                        break
                else:
                    if bar["high"] >= cur_stop:
                        outcome = "BE_WIN" if tp1_hit else "LOSS"
                        break
                    if not tp1_hit and bar["low"] <= tp1:
                        tp1_hit = True
                        cur_stop = entry
                    if bar["low"] <= tp2:
                        outcome = "WIN"
                        break
                j += 1

            if outcome == "WIN":
                pnl = risk_usd * 1.5 - fee_usd
                balance += pnl
                wins += 1
                total_wins += 1
                gross_profit += pnl
            elif outcome == "BE_WIN":
                pnl = risk_usd * 0.5 - fee_usd
                balance += pnl
                be_wins += 1
                total_be += 1
                gross_profit += max(pnl, 0)
            elif outcome == "LOSS":
                pnl = -risk_usd - fee_usd
                balance += pnl
                losses += 1
                total_losses += 1
                gross_loss += abs(pnl)
            else:
                i += 1
                continue

            peak = max(peak, balance)
            dd = (peak - balance) / peak * 100
            max_dd = max(max_dd, dd)
            i = j + 1

        tot = wins + be_wins + losses
        wr = ((wins + be_wins) / tot * 100) if tot else 0.0
        lines.append(f"• <b>{s.replace('_', '')}</b>: {tot} (🎯{wins}/🛡️{be_wins}/❌{losses}) | Плюс: {wr:.1f}%")

    total_trades = total_wins + total_be + total_losses
    total_wr = ((total_wins + total_be) / total_trades * 100) if total_trades else 0.0
    pf = (gross_profit / gross_loss) if gross_loss > 0 else 0.0
    lines.append(f"\n<b>ИТОГО:</b> сделок {total_trades} | В плюс: <b>{total_wr:.1f}%</b> | PF: <b>{pf:.2f}</b>")
    lines.append(f"Макс. просадка: <code>-{max_dd:.1f}%</code> | Баланс: <code>${balance:.2f}</code> (из ${START_BALANCE:.0f})")

    report = "\n".join(lines)
    print(report)
    if TG_BOT_TOKEN and TG_CHAT_ID:
        cid = TG_CHAT_ID.split(",")[0].strip()
        requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": cid, "text": report, "parse_mode": "HTML"},
            timeout=15,
        )


if __name__ == "__main__":
    run_backtest()