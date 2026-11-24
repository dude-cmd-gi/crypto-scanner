"""
Бэктест стратегии бота v2.4 на реальных исторических свечах Gate.io.
При запуске в GitHub Actions также отправляет отчёт прямо в Telegram.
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
RISK_PER_TRADE = 0.02   # Риск 2% ($10) на одну сделку
RR_TARGET = 2.0         # Тейк-профит 1:2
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


def detect_4h_at(c4h, idx):
    last = c4h[idx]
    rng = max(last["high"] - last["low"], 1e-9)
    lower_wick = (min(last["open"], last["close"]) - last["low"]) / rng
    upper_wick = (last["high"] - max(last["open"], last["close"])) / rng
    bull_react = (last["close"] > last["open"]) or (lower_wick >= 0.40)
    bear_react = (last["close"] < last["open"]) or (upper_wick >= 0.40)

    w = c4h[idx - 20:idx]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_react:
        return "LONG", "SWEEP", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_react:
        return "SHORT", "SWEEP", last["high"] * 1.008

    for i in range(idx - 1, idx - 12, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_react:
            return "LONG", "FVG", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_react:
            return "SHORT", "FVG", max(last["high"], c1["low"]) * 1.012
    return None, None, None


def run_backtest():
    daily_map = {s: fetch_klines(s, "1d", 1000) for s in SYMBOLS}
    c4h_map = {s: fetch_klines(s, "4h", 1000) for s in SYMBOLS}

    btc_daily = daily_map["BTC_USDT"]
    balance = START_BALANCE
    peak = START_BALANCE
    max_dd = 0.0
    total_wins, total_losses = 0, 0
    gross_profit, gross_loss = 0.0, 0.0

    lines = [
        f"<b>📊 Бэктест стратегии v2.4 (~165 дней 4H)</b>",
        f"Старт: <code>${START_BALANCE:.0f}</code> | Риск: 2% | Тейк: 1:{RR_TARGET:.0f}\n",
    ]
    for s in SYMBOLS:
        c4h = c4h_map[s]
        daily = daily_map[s]
        d_ts = [c["ts"] for c in daily]
        btc_ts = [c["ts"] for c in btc_daily]
        wins, losses = 0, 0
        i = 25
        while i < len(c4h) - 2:
            ts = c4h[i]["ts"]
            d_idx = max((k for k, t in enumerate(d_ts) if t <= ts), default=0)
            b_idx = max((k for k, t in enumerate(btc_ts) if t <= ts), default=0)
            if d_idx < 60 or b_idx < 10:
                i += 1
                continue

            entry = c4h[i]["close"]
            ema20 = calc_ema([c["close"] for c in daily[d_idx - 59:d_idx + 1]], 20)
            trend_1d = "UP" if entry >= ema20 else "DOWN"
            sdir = calc_seasonality_at(daily, d_idx, 10)
            perf_7d = (daily[d_idx]["close"] - daily[d_idx - 7]["close"]) / daily[d_idx - 7]["close"] * 100
            btc_7d = (btc_daily[b_idx]["close"] - btc_daily[b_idx - 7]["close"]) / btc_daily[b_idx - 7]["close"] * 100
            rs = perf_7d - btc_7d

            tdir, tkind, stop = detect_4h_at(c4h, i)
            if not tdir or not stop:
                i += 1
                continue

            exhaustion_short = (tdir == "SHORT" and tkind == "SWEEP" and trend_1d == "DOWN" and s != "BTC_USDT" and rs >= 3.0)
            exhaustion_long = (tdir == "LONG" and tkind == "SWEEP" and trend_1d == "UP" and s != "BTC_USDT" and rs <= -3.0)

            sl = (2 if tdir == "LONG" else 0) + (1 if trend_1d == "UP" else 0) + (1 if sdir == "LONG" else 0) + (1 if s != "BTC_USDT" and (rs > 2.0 or exhaustion_long) else 0)
            ss = (2 if tdir == "SHORT" else 0) + (1 if trend_1d == "DOWN" else 0) + (1 if sdir == "SHORT" else 0) + (1 if s != "BTC_USDT" and (rs < -2.0 or exhaustion_short) else 0)

            allow_long = tdir == "LONG" and sl >= 4 and (trend_1d == "UP" or tkind == "SWEEP") and (s == "BTC_USDT" or rs >= 0.0 or (tkind == "SWEEP" and trend_1d == "UP"))
            allow_short = tdir == "SHORT" and ss >= 4 and (trend_1d == "DOWN" or tkind == "SWEEP") and (s == "BTC_USDT" or rs <= 0.0 or (tkind == "SWEEP" and trend_1d == "DOWN"))
            if not (allow_long or allow_short):
                i += 1
                continue

            risk_dist = abs(entry - stop)
            if risk_dist <= 0 or (risk_dist / entry) > 0.08:
                i += 1
                continue

            tp = entry + risk_dist * RR_TARGET if allow_long else entry - risk_dist * RR_TARGET
            risk_usd = balance * RISK_PER_TRADE
            pos_usd = risk_usd / (risk_dist / entry)
            fee_usd = pos_usd * FEE_ROUNDTRIP

            outcome = None
            j = i + 1
            while j < len(c4h) and j <= i + 42:
                bar = c4h[j]
                if allow_long:
                    if bar["low"] <= stop:
                        outcome = "LOSS"
                        break
                    if bar["high"] >= tp:
                        outcome = "WIN"
                        break
                else:
                    if bar["high"] >= stop:
                        outcome = "LOSS"
                        break
                    if bar["low"] <= tp:
                        outcome = "WIN"
                        break
                j += 1

            if outcome == "WIN":
                pnl = risk_usd * RR_TARGET - fee_usd
                balance += pnl
                wins += 1
                total_wins += 1
                gross_profit += pnl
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

        tot = wins + losses
        wr = (wins / tot * 100) if tot else 0.0
        lines.append(f"• <b>{s.replace('_', '')}</b>: сделок {tot} (✅ {wins} / ❌ {losses}) | WR {wr:.1f}%")

    total_trades = total_wins + total_losses
    total_wr = (total_wins / total_trades * 100) if total_trades else 0.0
    pf = (gross_profit / gross_loss) if gross_loss > 0 else 0.0
    lines.append(f"\n<b>ИТОГО:</b> сделок {total_trades} | WinRate: <b>{total_wr:.1f}%</b> | PF: <b>{pf:.2f}</b>")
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