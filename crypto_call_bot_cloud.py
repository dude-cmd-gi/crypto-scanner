import io
import os
from datetime import datetime, timezone
from statistics import median
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import requests

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
FORCE_SUMMARY = os.environ.get("FORCE_SUMMARY", "false").lower() == "true"
SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "ZEC_USDT"]
GATE_URL = "https://api.gateio.ws/api/v4"

def get_klines(contract, interval, limit=200):
    r = requests.get(f"{GATE_URL}/futures/usdt/candlesticks", params={"contract": contract, "interval": interval, "limit": limit}, timeout=15)
    r.raise_for_status()
    return [{"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])} for x in r.json()]

def get_funding(contract):
    r = requests.get(f"{GATE_URL}/futures/usdt/contracts/{contract}", timeout=10)
    r.raise_for_status()
    return float(r.json().get("funding_rate", 0.0)) * 100

def calc_seasonality(daily, horizon=10):
    today = datetime.now(timezone.utc)
    rets = []
    for i in range(len(daily) - horizon):
        dt = datetime.fromtimestamp(daily[i]["ts"], tz=timezone.utc)
        if dt.year < today.year:
            try:
                t = dt.replace(year=today.year)
            except ValueError:
                continue
            if abs((t - today).days) <= 3:
                rets.append((daily[i + horizon]["close"] - daily[i]["close"]) / daily[i]["close"] * 100)
    if not rets:
        return "NEUTRAL", 0.0
    m = median(rets)
    return ("LONG" if m >= 3.0 else "SHORT" if m <= -3.0 else "NEUTRAL"), round(m, 2)

def compute_seasonal_curve(daily):
    today = datetime.now(timezone.utc)
    by_year = {}
    for c in daily:
        dt = datetime.fromtimestamp(c["ts"], tz=timezone.utc)
        if dt.year < today.year:
            by_year.setdefault(dt.year, []).append((dt.timetuple().tm_yday, c["close"]))
    doy_vals = {d: [] for d in range(1, 366)}
    for pts in by_year.values():
        pts.sort()
        base = pts[0][1]
        if base <= 0:
            continue
        for doy, px in pts:
            if 1 <= doy <= 365:
                doy_vals[doy].append(px / base * 100.0)
    xs, ys = [], []
    for d in range(1, 366):
        if doy_vals[d]:
            xs.append(d)
            ys.append(median(doy_vals[d]))
    return xs, ys

def style_ax(ax, xs, ys, title):
    today_doy = datetime.now(timezone.utc).timetuple().tm_yday
    ax.set_facecolor("#0f1722")
    ax.plot(xs, ys, color="#2dd4bf", linewidth=1.6)
    if ys:
        ax.fill_between(xs, min(ys) * 0.98, ys, color="#2dd4bf", alpha=0.16)
    ax.axvline(today_doy, color="#facc15", linewidth=1.4)
    ax.set_title(title, color="#e2e8f0", fontsize=10, pad=6)
    ax.grid(color="#1e293b", linewidth=0.6)
    ax.set_xticks([1, 32, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335])
    ax.set_xticklabels(["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"], color="#94a3b8", fontsize=8)
    ax.tick_params(axis="y", colors="#94a3b8", labelsize=8)
    for sp in ax.spines.values():
        sp.set_color("#1e293b")

def make_single_chart(daily, name):
    xs, ys = compute_seasonal_curve(daily)
    fig, ax = plt.subplots(figsize=(8, 3.6), facecolor="#0f1722")
    style_ax(ax, xs, ys, f"{name} — Сезонность (жёлтая линия = сегодня)")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight", facecolor="#0f1722")
    plt.close(fig)
    buf.seek(0)
    return buf

def make_grid_chart(daily_map):
    fig, axes = plt.subplots(len(SYMBOLS), 1, figsize=(8, 2.7 * len(SYMBOLS)), facecolor="#0f1722")
    for ax, s in zip(axes, SYMBOLS):
        xs, ys = compute_seasonal_curve(daily_map[s])
        style_ax(ax, xs, ys, f"{s.replace('_', '')} — Сезонность (жёлтая линия = сегодня)")
    fig.tight_layout(pad=1.4)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight", facecolor="#0f1722")
    plt.close(fig)
    buf.seek(0)
    return buf

def detect_4h(c4h):
    last, price = c4h[-2], c4h[-1]["close"]
    w = c4h[-22:-2]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo:
        return "LONG", f"Пере'low {plo:.2f} с возвратом", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi:
        return "SHORT", f"Пере'high {phi:.2f} с возвратом", last["high"] * 1.008
    for i in range(len(c4h) - 3, len(c4h) - 14, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and c1["high"] <= price <= c3["low"] * 1.005:
            return "LONG", f"Ре-тест бычьего имбаланса ({c1['high']:.2f}-{c3['low']:.2f})", c1["high"] * 0.985
        if c3["high"] < c1["low"] and c3["high"] * 0.995 <= price <= c1["low"]:
            return "SHORT", f"Ре-тест медвежьего имбаланса ({c3['high']:.2f}-{c1['low']:.2f})", c1["low"] * 1.015
    return None, "Нет чистого триггера на 4H", None

def send_tg_photo(buf, caption):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print(caption)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
        data={"chat_id": TG_CHAT_ID, "caption": caption[:1020], "parse_mode": "HTML"},
        files={"photo": ("seasonality.png", buf.getvalue(), "image/png")},
        timeout=20,
    )
    r.raise_for_status()

def run_once():
    perf, daily_map = {}, {}
    for s in SYMBOLS:
        d = get_klines(s, "1d", 1000)
        daily_map[s] = d
        perf[s] = (d[-1]["close"] - d[-8]["close"]) / d[-8]["close"] * 100
    btc7 = perf["BTC_USDT"]
    summary = ["<b>Облачная сводка сканера</b>"]
    calls = 0
    for s in SYMBOLS:
        c4h = get_klines(s, "4h", 60)
        price, fund = c4h[-1]["close"], get_funding(s)
        sdir, sval = calc_seasonality(daily_map[s], 10)
        rs = perf[s] - btc7
        tdir, tdesc, stop = detect_4h(c4h)
        sl, ss = (2 if tdir == "LONG" else 0) + (1 if sdir == "LONG" else 0), (2 if tdir == "SHORT" else 0) + (1 if sdir == "SHORT" else 0)
        if s != "BTC_USDT":
            sl += 1 if rs > 2.0 else 0
            ss += 1 if rs < -2.0 else 0
        ss += 1 if fund > 0.03 else 0
        sl += 1 if fund < -0.02 else 0
        call = "🟢 LONG" if sl >= 3 and tdir == "LONG" else "🔴 SHORT" if ss >= 3 and tdir == "SHORT" else None
        name = s.replace("_", "")
        summary.append(f"• <b>{name}</b>: <code>{price:.2f}</code> | К BTC: {rs:+.1f}% | Сезонка: {sdir} ({sval:+.1f}%)")
        if call:
            calls += 1
            st = f"{stop:.2f}" if stop else "—"
            cap = f"<b>{call} | {name}</b>\nЦена: <code>{price:.2f}</code> | Стоп: <code>{st}</code>\n• 4H: {tdesc}\n• Сезонка (10д): {sdir} ({sval:+.2f}%)\n• Сила к BTC (7д): {rs:+.2f}%\n• Funding: {fund:+.4f}%"
            send_tg_photo(make_single_chart(daily_map[s], name), cap)
    if FORCE_SUMMARY:
        if calls == 0:
            summary.append("\nСильных коллов сейчас нет — проверка прошла успешно.")
        send_tg_photo(make_grid_chart(daily_map), "\n".join(summary))

if __name__ == "__main__":
    run_once()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
FORCE_SUMMARY = os.environ.get("FORCE_SUMMARY", "false").lower() == "true"
SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "ZEC_USDT"]
GATE_URL = "https://api.gateio.ws/api/v4"

def get_klines(contract, interval, limit=200):
    r = requests.get(f"{GATE_URL}/futures/usdt/candlesticks", params={"contract": contract, "interval": interval, "limit": limit}, timeout=15)
    r.raise_for_status()
    return [{"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])} for x in r.json()]

def get_funding(contract):
    r = requests.get(f"{GATE_URL}/futures/usdt/contracts/{contract}", timeout=10)
    r.raise_for_status()
    return float(r.json().get("funding_rate", 0.0)) * 100

def calc_seasonality(daily, horizon=10):
    today = datetime.now(timezone.utc)
    rets = []
    for i in range(len(daily) - horizon):
        dt = datetime.fromtimestamp(daily[i]["ts"], tz=timezone.utc)
        if dt.year < today.year:
            try:
                t = dt.replace(year=today.year)
            except ValueError:
                continue
            if abs((t - today).days) <= 3:
                rets.append((daily[i + horizon]["close"] - daily[i]["close"]) / daily[i]["close"] * 100)
    if not rets:
        return "NEUTRAL", 0.0
    m = median(rets)
    return ("LONG" if m >= 3.0 else "SHORT" if m <= -3.0 else "NEUTRAL"), round(m, 2)

def detect_4h(c4h):
    last, price = c4h[-2], c4h[-1]["close"]
    w = c4h[-22:-2]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo:
        return "LONG", f"Пере'low {plo:.2f} с возвратом", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi:
        return "SHORT", f"Пере'high {phi:.2f} с возвратом", last["high"] * 1.008
    for i in range(len(c4h) - 3, len(c4h) - 14, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and c1["high"] <= price <= c3["low"] * 1.005:
            return "LONG", f"Ре-тест бычьего имбаланса ({c1['high']:.2f}-{c3['low']:.2f})", c1["high"] * 0.985
        if c3["high"] < c1["low"] and c3["high"] * 0.995 <= price <= c1["low"]:
            return "SHORT", f"Ре-тест медвежьего имбаланса ({c3['high']:.2f}-{c1['low']:.2f})", c1["low"] * 1.015
    return None, "Нет чистого триггера на 4H", None

def send_tg(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print(text)
        return
    r = requests.post(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage", json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=10)
    r.raise_for_status()

def run_once():
    perf, daily_map = {}, {}
    for s in SYMBOLS:
        d = get_klines(s, "1d", 1000)
        daily_map[s] = d
        perf[s] = (d[-1]["close"] - d[-8]["close"]) / d[-8]["close"] * 100
    btc7 = perf["BTC_USDT"]
    summary = ["<b>Облачная сводка сканера</b>"]
    calls = 0
    for s in SYMBOLS:
        c4h = get_klines(s, "4h", 60)
        price, fund = c4h[-1]["close"], get_funding(s)
        sdir, sval = calc_seasonality(daily_map[s], 10)
        rs = perf[s] - btc7
        tdir, tdesc, stop = detect_4h(c4h)
        sl, ss = (2 if tdir == "LONG" else 0) + (1 if sdir == "LONG" else 0), (2 if tdir == "SHORT" else 0) + (1 if sdir == "SHORT" else 0)
        if s != "BTC_USDT":
            sl += 1 if rs > 2.0 else 0
            ss += 1 if rs < -2.0 else 0
        ss += 1 if fund > 0.03 else 0
        sl += 1 if fund < -0.02 else 0
        call = "🟢 LONG" if sl >= 3 and tdir == "LONG" else "🔴 SHORT" if ss >= 3 and tdir == "SHORT" else None
        name = s.replace("_", "")
        summary.append(f"• <b>{name}</b>: <code>{price:.2f}</code> | К BTC: {rs:+.1f}% | Сезонка: {sdir} ({sval:+.1f}%)")
        if call:
            calls += 1
            st = f"{stop:.2f}" if stop else "—"
            send_tg(f"<b>{call} | {name}</b>\nЦена: <code>{price:.2f}</code> | Стоп: <code>{st}</code>\n• 4H: {tdesc}\n• Сезонка (10д): {sdir} ({sval:+.2f}%)\n• Сила к BTC (7д): {rs:+.2f}%\n• Funding: {fund:+.4f}%")
    if FORCE_SUMMARY:
        if calls == 0:
            summary.append("\nСильных коллов сейчас нет — проверка прошла успешно.")
        send_tg("\n".join(summary))

if __name__ == "__main__":
    run_once()
