"""
A/B Бэктест: сравнение фильтра 1D EMA20 (v2.6) vs 4H EMA50 (v2.7)
на одних и тех же реальных исторических свечах Gate.io (~165 дней 4H).
"""
import os
from datetime import datetime, timezone
from statistics import median
import requests

SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "ZEC_USDT"]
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


def simulate(daily_map, c4h_map, trend_mode="1D_EMA20"):
    btc_daily = daily_map["BTC_USDT"]
    balance = START_BALANCE
    peak = START_BALANCE
    max_dd = 0.0
    total_wins, total_be, total_losses = 0, 0, 0
    gross_profit, gross_loss = 0.0, 0.0
    per_coin = []

    for s in SYMBOLS:
        c4h = c4h_map[s]
        daily = daily_map[s]
        d_ts = [c["ts"] for c in daily]
        btc_ts = [c["ts"] for c in btc_daily]
        wins, be_wins, losses = 0, 0, 0
        i = 60  # нужно >= 50 свечей для 4H EMA50
        while i < len(c4h) - 2:
            ts = c4h[i]["ts"]
            d_idx = max((k for k, t in enumerate(d_ts) if t <= ts), default=0)
            b_idx = max((k for k, t in enumerate(btc_ts) if t <= ts), default=0)
            if d_idx < 60 or b_idx < 10:
                i += 1
                continue

            entry = c4h[i]["close"]
            if trend_mode == "4H_EMA50":
                ema_val = calc_ema([c["close"] for c in c4h[i - 59:i + 1]], 50)
            else:
                ema_val = calc_ema([c["close"] for c in daily[d_idx - 59:d_idx + 1]], 20)
            trend = "UP" if entry >= ema_val else "DOWN"

            sdir = calc_seasonality_at(daily, d_idx, 10)
            perf_7d = (daily[d_idx]["close"] - daily[d_idx - 7]["close"]) / daily[d_idx - 7]["close"] * 100
            btc_7d = (btc_daily[b_idx]["close"] - btc_daily[b_idx - 7]["close"]) / btc_daily[b_idx - 7]["close"] * 100
            rs = perf_7d - btc_7d

            tdir, tkind, stop = detect_4h_at(c4h, i, trend, rs, s == "BTC_USDT")
            if not tdir or not stop:
                i += 1
                continue

            sl = (2 if tdir == "LONG" else 0) + (1 if trend == "UP" else 0) + (1 if sdir == "LONG" else 0) + (1 if s != "BTC_USDT" and rs > 2.0 else 0)
            ss = (2 if tdir == "SHORT" else 0) + (1 if trend == "DOWN" else 0) + (1 if sdir == "SHORT" else 0) + (1 if s != "BTC_USDT" and rs < -2.0 else 0)

            allow_long = tdir == "LONG" and sl >= 4 and (trend == "UP" or tkind == "SWEEP") and (s == "BTC_USDT" or rs >= 0.0)
            allow_short = tdir == "SHORT" and ss >= 4 and (trend == "DOWN" or tkind == "SWEEP") and (s == "BTC_USDT" or rs <= 0.0)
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
        per_coin.append(f"• {s.replace('_', '')}: {tot} (🎯{wins}/🛡️{be_wins}/❌{losses}) | {wr:.1f}%")

    trades = total_wins + total_be + total_losses
    wr_all = ((total_wins + total_be) / trades * 100) if trades else 0.0
    pf = (gross_profit / gross_loss) if gross_loss > 0 else 0.0
    return {
        "trades": trades,
        "wr": wr_all,
        "pf": pf,
        "dd": max_dd,
        "balance": balance,
        "per_coin": per_coin,
    }


def run_ab_test():
    daily_map = {s: fetch_klines(s, "1d", 1000) for s in SYMBOLS}
    c4h_map = {s: fetch_klines(s, "4h", 1000) for s in SYMBOLS}

    res_1d = simulate(daily_map, c4h_map, "1D_EMA20")
    res_4h = simulate(daily_map, c4h_map, "4H_EMA50")

    lines = [
        "<b>🔬 A/B Бэктест: 1D EMA20 vs 4H EMA50 (~160 дней)</b>\n",
        f"<b>A) Текущий (1D EMA20):</b>",
        f"Сделок: {res_1d['trades']} | В плюс: <b>{res_1d['wr']:.1f}%</b> | PF: <b>{res_1d['pf']:.2f}</b>",
        f"Просадка: <code>-{res_1d['dd']:.1f}%</code> | Баланс: <code>${res_1d['balance']:.2f}</code>",
        *res_1d["per_coin"],
        "",
        f"<b>B) Быстрый (4H EMA50):</b>",
        f"Сделок: {res_4h['trades']} | В плюс: <b>{res_4h['wr']:.1f}%</b> | PF: <b>{res_4h['pf']:.2f}</b>",
        f"Просадка: <code>-{res_4h['dd']:.1f}%</code> | Баланс: <code>${res_4h['balance']:.2f}</code>",
        *res_4h["per_coin"],
    ]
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
    run_ab_test()