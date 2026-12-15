"""
Честный хронологический бэктест стратегии бота v3.0 (No-Lookahead):
- BTC_USDT (эталон) + 12 проверенных двухрежимных альтов:
  ETH, APT, ETC, XRP, SUI, ADA, ARB, FIL, BCH, DOT, ATOM, LINK (~323 дня 4H на Gate.io).
- Unbroken FVG + защита от разворотных теней (opp_wick <= 45%) + адаптивный стоп >= 1.1x ATR.
- TP1 1:1 (50% -> БУ) + TP2 1:2.5 (50%) + анти-серийный тормоз риска (0.5x после 2 стопов подряд).
"""
import bisect
import json
import os
import time
from datetime import datetime, timezone
from statistics import mean, median
import urllib.parse
import urllib.request
try:
    import requests
except ImportError:
    requests = None

SYMBOLS = [
    "BTC_USDT",
    "ETH_USDT",
    "APT_USDT",
    "ETC_USDT",
    "XRP_USDT",
    "SUI_USDT",
    "ADA_USDT",
    "ARB_USDT",
    "FIL_USDT",
    "BCH_USDT",
    "DOT_USDT",
    "ATOM_USDT",
    "LINK_USDT",
]
GATE_URL = "https://api.gateio.ws/api/v4"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
GATE_CACHE_DIR = os.environ.get("GATE_CACHE_DIR", "").strip()

START_BALANCE = 500.0
RISK_PER_TRADE = 0.02
FEE_ROUNDTRIP = 0.0012
TP2_R_MULT = 2.5
MIN_STOP_PCT = 0.010
MAX_STOP_PCT = 0.055
WIDEN_STOP_ATR = 1.1
MAX_OPP_WICK = 0.45
MAX_OPEN_RISK_PER_DIR = 3


def http_get_json(url, params):
    if requests is not None:
        r = requests.get(url, params=params, timeout=20)
        r.raise_for_status()
        return r.json()
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "CryptoScannerBacktest/3.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_klines_extended(contract, interval, step_sec):
    if GATE_CACHE_DIR:
        cache_path = os.path.join(GATE_CACHE_DIR, f"{contract}.json")
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                obj = json.load(f)
                key = "1d_ext" if interval == "1d" else "4h_ext"
                return obj[key]

    raw_recent = http_get_json(f"{GATE_URL}/futures/usdt/candlesticks", {"contract": contract, "interval": interval, "limit": 1000})
    recent = [
        {"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])}
        for x in raw_recent
    ]
    recent.sort(key=lambda c: c["ts"])
    if not recent:
        return recent

    first_ts = recent[0]["ts"]
    to_ts = first_ts - step_sec
    from_ts = to_ts - 995 * step_sec
    try:
        raw_old = http_get_json(f"{GATE_URL}/futures/usdt/candlesticks", {"contract": contract, "interval": interval, "from": from_ts, "to": to_ts})
        older = [
            {"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])}
            for x in raw_old
        ]
        older.sort(key=lambda c: c["ts"])
        seen = {c["ts"] for c in recent}
        older = [c for c in older if c["ts"] not in seen and c["ts"] < first_ts]
        return older + recent
    except Exception:
        return recent


def calc_ema(values, period=50):
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def calc_atr_4h(bars, period=14):
    if len(bars) < 2:
        return 0.0
    trs = []
    for k in range(1, len(bars)):
        hi, lo, pc = bars[k]["high"], bars[k]["low"], bars[k - 1]["close"]
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
    return mean(trs[-period:]) if trs else 0.0


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for k in range(1, len(closes)):
        diff = closes[k] - closes[k - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g = mean(gains[:period])
    avg_l = mean(losses[:period])
    for k in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[k]) / period
        avg_l = (avg_l * (period - 1) + losses[k]) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def precompute_seasonality(daily, horizon=10):
    n = len(daily)
    dts = [datetime.fromtimestamp(c["ts"], tz=timezone.utc) for c in daily]
    out = ["NEUTRAL"] * n
    for idx in range(n):
        target = dts[idx]
        rets = []
        for i in range(max(0, idx - horizon)):
            dt = dts[i]
            if dt.year < target.year:
                try:
                    t = dt.replace(year=target.year)
                except ValueError:
                    continue
                if abs((t - target).days) <= 3:
                    rets.append((daily[i + horizon]["close"] - daily[i]["close"]) / daily[i]["close"] * 100.0)
        if rets:
            m = median(rets)
            out[idx] = "LONG" if m >= 3.0 else "SHORT" if m <= -3.0 else "NEUTRAL"
    return out


def detect_4h_at(c4h, idx, trend="DOWN", rs=0.0):
    last = c4h[idx]
    price = last["close"]
    rng = max(last["high"] - last["low"], 1e-9)
    u_wick = (last["high"] - max(last["open"], last["close"])) / rng
    l_wick = (min(last["open"], last["close"]) - last["low"]) / rng
    bull_body = (last["close"] > last["open"]) and (u_wick <= MAX_OPP_WICK)
    bear_body = (last["close"] < last["open"]) and (l_wick <= MAX_OPP_WICK)

    w = c4h[idx - 20:idx]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_body and price <= plo * 1.018:
        return "LONG", "SWEEP", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_body and price >= phi * 0.982:
        return "SHORT", "SWEEP", last["high"] * 1.008

    for i in range(idx - 1, max(2, idx - 12), -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_body:
            if c1["high"] * 0.995 <= price <= c3["low"] * 1.010:
                if not any(c4h[m]["close"] < c1["high"] for m in range(i + 1, idx)):
                    return "LONG", "FVG", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_body:
            if c3["high"] * 0.990 <= price <= c1["low"] * 1.005:
                if not any(c4h[m]["close"] > c1["low"] for m in range(i + 1, idx)):
                    return "SHORT", "FVG", max(last["high"], c1["low"]) * 1.012

    prev4 = c4h[idx - 4:idx]
    local_low = min(c["low"] for c in prev4)
    local_high = max(c["high"] for c in prev4)
    if trend == "DOWN" and rs <= -5.0 and bear_body and last["close"] < local_low:
        stop_px = max(c["high"] for c in c4h[idx - 2:idx + 1]) * 1.005
        if ((stop_px - price) / price) <= MAX_STOP_PCT:
            return "SHORT", "BREAK", stop_px
    if trend == "UP" and rs >= 5.0 and bull_body and last["close"] > local_high:
        stop_px = min(c["low"] for c in c4h[idx - 2:idx + 1]) * 0.995
        if ((price - stop_px) / price) <= MAX_STOP_PCT:
            return "LONG", "BREAK", stop_px
    return None, None, None


def simulate_symbol(sym, daily, c4h, btc_daily, btc_c4h):
    d_ts = [c["ts"] for c in daily]
    btc_d_ts = [c["ts"] for c in btc_daily]
    btc_4h_idx = {c["ts"]: idx for idx, c in enumerate(btc_c4h)}
    seas = precompute_seasonality(daily, 10)

    trades = []
    i = 55
    while i < len(c4h) - 2:
        ts = c4h[i]["ts"]
        if ts not in btc_4h_idx:
            i += 1
            continue
        bi4 = btc_4h_idx[ts]
        if bi4 < 55:
            i += 1
            continue

        d_cur = bisect.bisect_right(d_ts, ts) - 1
        b_cur = bisect.bisect_right(btc_d_ts, ts) - 1
        if d_cur < 65 or b_cur < 65:
            i += 1
            continue

        entry = c4h[i]["close"]
        btc_now = btc_c4h[bi4]["close"]

        ema50 = calc_ema([c["close"] for c in daily[d_cur - 64:d_cur]] + [entry], 50)
        trend_1d = "UP" if entry >= ema50 else "DOWN"
        btc_ema50 = calc_ema([c["close"] for c in btc_daily[b_cur - 64:b_cur]] + [btc_now], 50)
        btc_trend_1d = "UP" if btc_now >= btc_ema50 else "DOWN"

        rsi14 = calc_rsi([c["close"] for c in c4h[i - 28:i + 1]], 14)
        sdir = seas[d_cur]
        perf_7d = (entry - daily[d_cur - 7]["close"]) / daily[d_cur - 7]["close"] * 100.0
        btc_7d = (btc_now - btc_daily[b_cur - 7]["close"]) / btc_daily[b_cur - 7]["close"] * 100.0
        rs = perf_7d - btc_7d

        tdir, tkind, stop = detect_4h_at(c4h, i, trend_1d, rs)
        if not tdir or not stop:
            i += 1
            continue

        sl = (2 if tdir == "LONG" else 0) + (1 if trend_1d == "UP" else 0) + (1 if sdir == "LONG" else 0) + (1 if rs > 2.0 else 0)
        ss = (2 if tdir == "SHORT" else 0) + (1 if trend_1d == "DOWN" else 0) + (1 if sdir == "SHORT" else 0) + (1 if rs < -2.0 else 0)

        rsi_long_ok = (tkind == "SWEEP") or (rsi14 >= 52.0)
        rsi_short_ok = (tkind == "SWEEP") or (rsi14 <= 48.0)

        allow_long = (
            tdir == "LONG"
            and sl >= 4
            and trend_1d == "UP"
            and btc_trend_1d == "UP"
            and (0.0 <= rs <= 10.0)
            and sdir != "SHORT"
            and rsi_long_ok
        )
        allow_short = (
            tdir == "SHORT"
            and ss >= 4
            and trend_1d == "DOWN"
            and btc_trend_1d == "DOWN"
            and (-10.0 <= rs <= 0.0)
            and sdir != "LONG"
            and rsi_short_ok
        )
        if not (allow_long or allow_short):
            i += 1
            continue

        atr14 = calc_atr_4h(c4h[max(0, i - 15):i + 1], 14)
        risk_dist = abs(entry - stop)
        if atr14 > 0 and risk_dist < WIDEN_STOP_ATR * atr14:
            risk_dist = WIDEN_STOP_ATR * atr14
            stop = (entry - risk_dist) if allow_long else (entry + risk_dist)

        stop_pct = risk_dist / entry
        stop_atr = (risk_dist / atr14) if atr14 > 0 else 1.0
        if risk_dist <= 0 or stop_pct < MIN_STOP_PCT or stop_pct > MAX_STOP_PCT or stop_atr < 1.0:
            i += 1
            continue

        tp1 = entry + risk_dist if allow_long else entry - risk_dist
        tp2 = entry + risk_dist * TP2_R_MULT if allow_long else entry - risk_dist * TP2_R_MULT

        tp1_hit = False
        risk_free_ts = None
        cur_stop = stop
        outcome = None
        r_mult = 0.0
        j = i + 1
        last_j = min(len(c4h) - 1, i + 42)

        while j <= last_j:
            bar = c4h[j]
            if allow_long:
                if bar["low"] <= cur_stop:
                    outcome = "BE_WIN" if tp1_hit else "LOSS"
                    r_mult = 0.5 if tp1_hit else -1.0
                    break
                if not tp1_hit and bar["high"] >= tp1:
                    tp1_hit = True
                    cur_stop = entry
                    risk_free_ts = bar["ts"]
                if bar["high"] >= tp2:
                    outcome = "WIN"
                    r_mult = 0.5 + 0.5 * TP2_R_MULT
                    break
            else:
                if bar["high"] >= cur_stop:
                    outcome = "BE_WIN" if tp1_hit else "LOSS"
                    r_mult = 0.5 if tp1_hit else -1.0
                    break
                if not tp1_hit and bar["low"] <= tp1:
                    tp1_hit = True
                    cur_stop = entry
                    risk_free_ts = bar["ts"]
                if bar["low"] <= tp2:
                    outcome = "WIN"
                    r_mult = 0.5 + 0.5 * TP2_R_MULT
                    break
            j += 1

        if outcome is None:
            end_bar = c4h[last_j]
            rem_r = ((end_bar["close"] - entry) / risk_dist) if allow_long else ((entry - end_bar["close"]) / risk_dist)
            r_mult = (0.5 + 0.5 * rem_r) if tp1_hit else rem_r
            outcome = "BE_WIN" if r_mult >= 0 else "LOSS"
            j = last_j

        exit_ts = c4h[min(j, len(c4h) - 1)]["ts"]
        trades.append({
            "sym": sym,
            "dir": "LONG" if allow_long else "SHORT",
            "kind": tkind,
            "entry_ts": ts,
            "exit_ts": exit_ts,
            "risk_end_ts": risk_free_ts if risk_free_ts is not None else exit_ts,
            "stop_pct": stop_pct,
            "outcome": outcome,
            "r_mult": r_mult,
        })
        i = j + 1
    return trades


def run_backtest():
    daily_map, c4h_map = {}, {}
    skipped = []
    for s in SYMBOLS:
        try:
            daily_map[s] = fetch_klines_extended(s, "1d", 86400)
            c4h_map[s] = fetch_klines_extended(s, "4h", 14400)
            if not GATE_CACHE_DIR:
                time.sleep(0.12)
        except Exception as e:
            skipped.append(f"{s} ({type(e).__name__})")

    if "BTC_USDT" not in daily_map or "BTC_USDT" not in c4h_map:
        print("Ошибка: не удалось загрузить эталон BTC_USDT")
        return

    btc_daily, btc_c4h = daily_map["BTC_USDT"], c4h_map["BTC_USDT"]
    days_span = int((btc_c4h[-1]["ts"] - btc_c4h[55]["ts"]) / 86400)

    all_candidates = []
    for s in SYMBOLS:
        if s == "BTC_USDT" or s not in c4h_map:
            continue
        all_candidates.extend(simulate_symbol(s, daily_map[s], c4h_map[s], btc_daily, btc_c4h))

    all_candidates.sort(key=lambda t: (t["entry_ts"], t["sym"]))

    balance = START_BALANCE
    peak = START_BALANCE
    max_dd = 0.0
    gross_profit, gross_loss = 0.0, 0.0
    net_r_total = 0.0
    loss_streak = 0
    active_risk = {"LONG": [], "SHORT": []}
    per_coin = {s: {"w": 0, "be": 0, "l": 0, "r": 0.0} for s in SYMBOLS if s != "BTC_USDT"}

    for t in all_candidates:
        d = t["dir"]
        active_risk[d] = [end_ts for end_ts in active_risk[d] if end_ts > t["entry_ts"]]
        if len(active_risk[d]) >= MAX_OPEN_RISK_PER_DIR:
            continue
        active_risk[d].append(t["risk_end_ts"])

        risk_scale = 0.5 if loss_streak >= 2 else 1.0
        risk_usd = balance * (RISK_PER_TRADE * risk_scale)
        pos_usd = risk_usd / t["stop_pct"]
        fee_usd = pos_usd * FEE_ROUNDTRIP
        pnl = risk_usd * t["r_mult"] - fee_usd
        trade_net_r = (t["r_mult"] - (FEE_ROUNDTRIP / t["stop_pct"])) * risk_scale
        net_r_total += trade_net_r
        balance += pnl

        st = per_coin[t["sym"]]
        st["r"] += trade_net_r
        if t["outcome"] == "WIN" and pnl > 0:
            st["w"] += 1
            loss_streak = 0
        elif pnl > 0:
            st["be"] += 1
            loss_streak = 0
        else:
            st["l"] += 1
            loss_streak += 1

        if pnl > 0:
            gross_profit += pnl
        else:
            gross_loss += abs(pnl)

        peak = max(peak, balance)
        dd = (peak - balance) / peak * 100.0
        max_dd = max(max_dd, dd)

    alt_count = sum(1 for s in SYMBOLS if s != "BTC_USDT")
    lines = [
        f"<b>📊 Честный Бэктест v3.0 (No-Lookahead, ~{days_span} дн., {alt_count} альтов)</b>",
        f"Старт: <code>${START_BALANCE:.0f}</code> | Unbroken FVG + OppWick + Stop≥1.1xATR | 0.5x после 2 SL\n",
    ]

    total_w, total_be, total_l = 0, 0, 0
    for s in SYMBOLS:
        if s == "BTC_USDT":
            continue
        if s not in c4h_map:
            lines.append(f"• <b>{s.replace('_', '')}</b>: нет данных")
            continue
        st = per_coin[s]
        tot = st["w"] + st["be"] + st["l"]
        wr = ((st["w"] + st["be"]) / tot * 100.0) if tot else 0.0
        total_w += st["w"]
        total_be += st["be"]
        total_l += st["l"]
        lines.append(
            f"• <b>{s.replace('_', '')}</b>: {tot} (🎯{st['w']}/🛡️{st['be']}/❌{st['l']}) | WR {wr:.1f}% | <code>{st['r']:+.1f}R</code>"
        )

    total_trades = total_w + total_be + total_l
    total_wr = ((total_w + total_be) / total_trades * 100.0) if total_trades else 0.0
    pf = (gross_profit / gross_loss) if gross_loss > 0 else 0.0
    roi_pct = (balance - START_BALANCE) / START_BALANCE * 100.0
    lines.append(f"\n<b>ИТОГО:</b> сделок {total_trades} | В плюс: <b>{total_wr:.1f}%</b> | PF: <b>{pf:.2f}</b> | <code>{net_r_total:+.1f}R</code>")
    lines.append(f"Макс. просадка: <code>-{max_dd:.1f}%</code> | Баланс: <code>${balance:.2f}</code> ({roi_pct:+.1f}%)")
    if skipped:
        lines.append(f"Пропущены: {', '.join(skipped)}")

    report = "\n".join(lines)
    print(report)
    if TG_BOT_TOKEN and TG_CHAT_ID:
        cid = TG_CHAT_ID.split(",")[0].strip()
        tg_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": cid, "text": report, "parse_mode": "HTML"}
        if requests is not None:
            requests.post(tg_url, json=payload, timeout=15)
        else:
            req = urllib.request.Request(
                tg_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=15).read()


if __name__ == "__main__":
    run_backtest()
