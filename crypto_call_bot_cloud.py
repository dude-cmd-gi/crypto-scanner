import io
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from statistics import median
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import requests

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
EXTRA_CHAT_IDS = ["5708651140"]  # Постоянные получатели (можно дописывать ID друзей)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
FORCE_SUMMARY = os.environ.get("FORCE_SUMMARY", "false").lower() == "true"
IS_MORNING = os.environ.get("IS_MORNING", "false").lower() == "true"
STATE_FILE = "active_calls.json"
SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "ZEC_USDT", "XRP_USDT"]
GATE_URL = "https://api.gateio.ws/api/v4"
POLYMARKET_URL = "https://gamma-api.polymarket.com/markets"
NEWS_FEEDS = [
    "https://news.google.com/rss/search?q=(Trump+OR+tariffs+OR+%22trade+war%22+OR+China+OR+EU+OR+Fed+OR+Powell+OR+CPI+OR+PCE+OR+inflation)+when:3h&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=(Bitcoin+OR+crypto+OR+Ethereum+OR+Nvidia)+when:4h&hl=en-US&gl=US&ceid=US:en",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
]
GEMINI_ENDPOINTS = [
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash:generateContent",
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent",
]


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Не удалось сохранить state: {e}")


def req_with_retry(method, url, attempts=3, delay=3, **kwargs):
    last_err = None
    for i in range(attempts):
        try:
            r = requests.request(method, url, **kwargs)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    raise last_err


def call_gemini_json(prompt):
    """Универсальный вызов Gemini с перебором 5 моделей и повторами на 503/429."""
    if not GEMINI_API_KEY:
        return None, "NO_KEY"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    saw_overload = False
    last_status = "unknown"
    for ep in GEMINI_ENDPOINTS:
        for attempt in range(2):
            try:
                r = requests.post(ep, headers=headers, json=payload, timeout=22)
                if r.status_code in (429, 500, 503):
                    saw_overload = True
                    last_status = f"{r.status_code}"
                    if attempt == 0:
                        time.sleep(4)
                        continue
                    break
                if r.status_code != 200:
                    last_status = f"{r.status_code}"
                    break
                raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(raw), "OK"
            except Exception as e:
                last_status = f"{type(e).__name__}"
                break
    return None, ("OVERLOAD" if saw_overload else last_status)


def get_target_chat_ids():
    """Собирает все ID из TG_CHAT_ID (через запятую), EXTRA_CHAT_IDS и свежих /start."""
    ids = []
    for raw in TG_CHAT_ID.split(","):
        cid = raw.strip()
        if cid and cid not in ids:
            ids.append(cid)
    for cid in EXTRA_CHAT_IDS:
        cid = str(cid).strip()
        if cid and cid not in ids:
            ids.append(cid)
    if TG_BOT_TOKEN:
        try:
            r = requests.get(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates", timeout=10)
            if r.status_code == 200:
                for upd in r.json().get("result", []):
                    msg = upd.get("message") or upd.get("my_chat_member") or {}
                    chat = msg.get("chat") or {}
                    cid = str(chat.get("id", "")).strip()
                    if cid and cid not in ids:
                        ids.append(cid)
        except Exception:
            pass
    return ids


def fetch_polymarket_macro(max_items=5):
    """Читает публичный Gamma API Polymarket (без ключей) — топ макро и крипто рынков по объёму за 24ч."""
    keywords = ("fed", "rate", "tariff", "trump", "recession", "bitcoin", "btc", "ethereum", "crypto", "china", "cpi", "pce", "inflation", "sec")
    results = []
    try:
        r = requests.get(
            POLYMARKET_URL,
            params={"active": "true", "closed": "false", "limit": 60, "order": "volume24hr", "ascending": "false"},
            timeout=12,
        )
        r.raise_for_status()
        for m in r.json():
            q = (m.get("question") or "").strip()
            if not q or not any(k in q.lower() for k in keywords):
                continue
            outcomes = m.get("outcomes", "[]")
            prices = m.get("outcomePrices", "[]")
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
            if isinstance(prices, str):
                prices = json.loads(prices)
            if outcomes and prices:
                try:
                    yes_prob = float(prices[0]) * 100.0
                    short_q = q if len(q) <= 68 else q[:65] + "..."
                    results.append(f"{short_q} → {outcomes[0]} {yes_prob:.0f}%")
                except (ValueError, TypeError):
                    continue
            if len(results) >= max_items:
                break
    except Exception:
        pass
    return results


def fetch_recent_news(max_items=18):
    headlines = []
    headers = {"User-Agent": "CryptoNewsScanner/1.0"}
    for url in NEWS_FEEDS:
        try:
            r = requests.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:5]:
                title = (item.findtext("title") or "").strip()
                if title and title not in headlines:
                    headlines.append(title)
        except Exception:
            continue
    return headlines[:max_items]


def fallback_keyword_news(headlines):
    text = " ".join(headlines).lower()
    shock_bear = ["tariff", "trade war", "sanction", "hack", "exploit", "bankruptcy", "sec sues", "emergency rate", "crash", "insolvent"]
    bear_words = ["rate hike", "outflow", "sell-off", "plunge", "lawsuit", "drop", "falls", "inflation rises"]
    bull_words = ["rate cut", "inflow", "etf approval", "rally", "surge", "all-time high", "rebound", "tariff pause"]
    matched_shock = [w for w in shock_bear if w in text]
    if matched_shock:
        return {
            "sentiment": "SHOCK",
            "pause_longs": True,
            "pause_shorts": False,
            "summary_ru": f"Резервный фильтр: риск-событие в заголовках ({', '.join(matched_shock[:2])})",
            "calendar_note": "",
        }
    b_hits = sum(1 for w in bear_words if w in text)
    u_hits = sum(1 for w in bull_words if w in text)
    if b_hits >= u_hits + 2:
        return {"sentiment": "BEARISH", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: преобладает негатив (Gemini 503)", "calendar_note": ""}
    if u_hits >= b_hits + 2:
        return {"sentiment": "BULLISH", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: преобладает позитив (Gemini 503)", "calendar_note": ""}
    return {"sentiment": "NEUTRAL", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: спокойный фон (Gemini временно 503)", "calendar_note": ""}


def analyze_news_with_gemini(poly_odds):
    default = {"sentiment": "NEUTRAL", "pause_longs": False, "pause_shorts": False, "summary_ru": "Обычный фон", "calendar_note": ""}
    if not GEMINI_API_KEY:
        default["summary_ru"] = "Добавь GEMINI_API_KEY в GitHub Secrets для ИИ-анализа новостей"
        return default
    headlines = fetch_recent_news()
    if not headlines and not poly_odds:
        default["summary_ru"] = "Свежих заголовков не получено"
        return default
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A)")
    poly_block = "\n".join(f"- {p}" for p in poly_odds) if poly_odds else "нет данных"
    prompt = (
        f"Сегодня {today_str}. Ты риск-аналитик крипторынка и макроэкономики. "
        f"Оцени свежие заголовки за последние 3–4 часа, вероятности Polymarket и макро-календарь (инфляция США CPI/PCE, заседания ФРС, "
        f"праздничные/нерабочие дни США вроде Thanksgiving/Christmas, когда низкая ликвидность часто даёт резкие развороты/сквизы):\n\n"
        f"ЗАГОЛОВКИ:\n" + "\n".join(f"- {h}" for h in headlines)
        + "\n\nPOLYMARKET:\n" + poly_block
        + "\n\nВерни строго JSON с полями: "
        '{"sentiment": "BULLISH"|"BEARISH"|"SHOCK"|"NEUTRAL", '
        '"pause_longs": true|false, "pause_shorts": true|false, '
        '"summary_ru": "1 короткое предложение на русском до 120 символов о главном драйвере рынка", '
        '"calendar_note": "если сегодня/завтра праздник США или выход CPI/PCE/ФРС — короткое предупреждение на русском до 85 симв., иначе пустая строка"}. '
        "ОБЯЗАТЕЛЬНО ставь sentiment=SHOCK и pause_longs=true при новых пошлинах, санкциях, крупных взломах или обвале рынков; "
        "ставь SHOCK и pause_shorts=true при резком позитивном шоке (отмена пошлин, позитивная инфляция/сквиз, снижение ставки)."
    )
    data, status = call_gemini_json(prompt)
    if data:
        return {
            "sentiment": str(data.get("sentiment", "NEUTRAL")).upper(),
            "pause_longs": bool(data.get("pause_longs", False)),
            "pause_shorts": bool(data.get("pause_shorts", False)),
            "summary_ru": str(data.get("summary_ru", "Без выраженного драйвера"))[:140],
            "calendar_note": str(data.get("calendar_note", "")).strip()[:95],
        }
    if status == "OVERLOAD":
        return fallback_keyword_news(headlines)
    default["summary_ru"] = f"Ошибка ИИ-новостей: {status}"
    return default


def risk_manager_review(name, direction, price, stop, c4h, tdesc, trend_1d, ema20, rs, sdir, sval, fund, nsent, nsum, cal_note, poly_odds):
    """Идея из TradingAgents (Бык vs Медведь + Риск-менеджер) с паузой 6 сек против OVERLOAD."""
    time.sleep(6)  # Пауза перед вторым запросом к Gemini Free Tier
    recent_candles = [
        f"O:{c['open']:.2f} H:{c['high']:.2f} L:{c['low']:.2f} C:{c['close']:.2f}"
        for c in c4h[-7:-1]
    ]
    stop_pct = abs(price - stop) / price * 100 if stop else 0.0
    poly_text = " | ".join(poly_odds[:3]) if poly_odds else "нет данных"
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A)")
    prompt = (
        f"Сегодня {today_str}. Ты строгий риск-менеджер крипто-фонда (модель Бык vs Медведь). "
        f"Оцени кандидата на сделку и реши: пропустить (APPROVE) или отклонить (REJECT).\n\n"
        f"Актив: {name} | Направление: {direction}\n"
        f"Цена: {price:.2f} | Стоп: {stop:.2f} (дистанция {stop_pct:.2f}%)\n"
        f"4H триггер: {tdesc}\n"
        f"Последние 6 закрытых 4H свечей: {' | '.join(recent_candles)}\n"
        f"1D тренд (EMA20 {ema20:.2f}): {trend_1d} | Сила к BTC (7д): {rs:+.2f}%\n"
        f"Сезонка (10д): {sdir} ({sval:+.2f}%) | Funding: {fund:+.4f}%\n"
        f"Новости ({nsent}): {nsum}\n"
        f"Макро-календарь: {cal_note or 'обычный день'} | Polymarket: {poly_text}\n\n"
        f"Правила: отклоняй (REJECT), если вход похож на ловлю падающего ножа или поздний вход в дно/потолок, "
        f"перед праздником США / инфляцией высокий риск сквиза против сделки, стоп >5% или новости противоречат направлению.\n"
        f'Верни строго JSON: {{"decision": "APPROVE"|"REJECT", "confidence": 1-10, '
        f'"bull_case": "главный аргумент ЗА (до 90 симв., на русском)", '
        f'"bear_case": "главный риск ПРОТИВ (до 90 симв., на русском)", '
        f'"verdict_ru": "короткий итог (до 95 симв., на русском)"}}'
    )
    data, status = call_gemini_json(prompt)
    if not data:
        return {
            "approved": True,
            "confidence": 6,
            "bull_case": "Прошёл жёсткие количественные фильтры v2.6",
            "bear_case": f"ИИ риск-менеджер временно недоступен ({status}) — проверь график вручную",
            "verdict_ru": "Допуск по базовым фильтрам (проверь вручную)",
        }
    decision = str(data.get("decision", "REJECT")).upper()
    try:
        conf = int(data.get("confidence", 5))
    except (TypeError, ValueError):
        conf = 5
    return {
        "approved": (decision == "APPROVE" and conf >= 6),
        "confidence": conf,
        "bull_case": str(data.get("bull_case", "—"))[:95],
        "bear_case": str(data.get("bear_case", "—"))[:95],
        "verdict_ru": str(data.get("verdict_ru", decision))[:100],
    }


def get_klines(contract, interval, limit=200):
    r = req_with_retry("GET", f"{GATE_URL}/futures/usdt/candlesticks", params={"contract": contract, "interval": interval, "limit": limit}, timeout=15)
    return [{"ts": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"])} for x in r.json()]


def get_funding(contract):
    r = req_with_retry("GET", f"{GATE_URL}/futures/usdt/contracts/{contract}", timeout=10)
    return float(r.json().get("funding_rate", 0.0)) * 100


def calc_ema(values, period=20):
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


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
    ax.set_xticklabels(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], color="#94a3b8", fontsize=8)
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
    active_syms = [s for s in SYMBOLS if s in daily_map]
    cols = 2 if len(active_syms) >= 4 else 1
    rows = (len(active_syms) + cols - 1) // cols
    fig, axes = plt.subplots(rows, cols, figsize=(6.2 * cols, 2.8 * rows), facecolor="#0f1722")
    flat_axes = list(axes.flat) if hasattr(axes, "flat") else [axes]
    for idx, ax in enumerate(flat_axes):
        if idx < len(active_syms):
            s = active_syms[idx]
            xs, ys = compute_seasonal_curve(daily_map[s])
            style_ax(ax, xs, ys, f"{s.replace('_', '')} — Сезонность (жёлтая = сегодня)")
        else:
            ax.axis("off")
    fig.tight_layout(pad=1.4)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight", facecolor="#0f1722")
    plt.close(fig)
    buf.seek(0)
    return buf


def detect_4h(c4h, trend_1d="DOWN", rs=0.0, is_btc=False):
    """
    v2.6: 3 триггера на закрытой 4H-свече:
    1) SWEEP (пере'low / пере'high) с выкупом/продавливанием
    2) FVG (ре-тест имбаланса с реакцией и защитой от позднего входа <= 1%)
    3) BREAKDOWN / BREAKOUT (слом локальной 4H-структуры для явных аутсайдеров/лидеров |К BTC| >= 5% по 1D-тренду)
    """
    last = c4h[-2]
    price = c4h[-1]["close"]
    rng = max(last["high"] - last["low"], 1e-9)
    lower_wick_ratio = (min(last["open"], last["close"]) - last["low"]) / rng
    upper_wick_ratio = (last["high"] - max(last["open"], last["close"])) / rng
    bull_react = (last["close"] > last["open"]) or (lower_wick_ratio >= 0.40)
    bear_react = (last["close"] < last["open"]) or (upper_wick_ratio >= 0.40)

    w = c4h[-22:-2]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_react and price <= plo * 1.018:
        return "LONG", "SWEEP", f"Снятие пере'low {plo:.2f} с выкупом", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_react and price >= phi * 0.982:
        return "SHORT", "SWEEP", f"Снятие пере'high {phi:.2f} с продавливанием", last["high"] * 1.008

    for i in range(len(c4h) - 3, len(c4h) - 14, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_react:
            if c1["high"] * 0.995 <= price <= c3["low"] * 1.010:
                return "LONG", "FVG", f"Отскок от бычьего имбаланса ({c1['high']:.2f}-{c3['low']:.2f})", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_react:
            if c3["high"] * 0.990 <= price <= c1["low"] * 1.005:
                return "SHORT", "FVG", f"Отбой от медвежьего имбаланса ({c3['high']:.2f}-{c1['low']:.2f})", max(last["high"], c1["low"]) * 1.012

    # 3-й триггер v2.6: слом локальной 4H-структуры для явных аутсайдеров/лидеров (|К BTC| >= 5%)
    if not is_btc:
        prev4 = c4h[-6:-2]
        local_low = min(c["low"] for c in prev4)
        local_high = max(c["high"] for c in prev4)
        if trend_1d == "DOWN" and rs <= -5.0 and last["close"] < last["open"] and last["close"] < local_low:
            stop_px = max(c["high"] for c in c4h[-4:-1]) * 1.005
            if price >= last["close"] * 0.985 and ((stop_px - price) / price) <= 0.06:
                return "SHORT", "BREAK", f"Слом 4H-структуры вниз (< {local_low:.2f}, аутсайдер к BTC)", stop_px
        if trend_1d == "UP" and rs >= 5.0 and last["close"] > last["open"] and last["close"] > local_high:
            stop_px = min(c["low"] for c in c4h[-4:-1]) * 0.995
            if price <= last["close"] * 1.015 and ((price - stop_px) / price) <= 0.06:
                return "LONG", "BREAK", f"Пробой 4H-структуры вверх (> {local_high:.2f}, лидер к BTC)", stop_px

    return None, None, "Нет подтверждённого триггера на 4H", None


def send_tg_text(text, chat_ids, reply_map=None):
    if not TG_BOT_TOKEN or not chat_ids:
        print(text)
        return
    for cid in chat_ids:
        payload = {"chat_id": cid, "text": text, "parse_mode": "HTML"}
        if reply_map and reply_map.get(str(cid)):
            payload["reply_to_message_id"] = reply_map[str(cid)]
        try:
            req_with_retry(
                "POST",
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                json=payload,
                timeout=15,
            )
        except Exception as e:
            print(f"Не удалось отправить текст пользователю {cid}: {e}")


def send_tg_photo(buf, caption, chat_ids):
    sent_ids = {}
    if not TG_BOT_TOKEN or not chat_ids:
        print(caption)
        return sent_ids
    photo_bytes = buf.getvalue()
    for cid in chat_ids:
        try:
            r = req_with_retry(
                "POST",
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                data={"chat_id": cid, "caption": caption[:1020], "parse_mode": "HTML"},
                files={"photo": ("seasonality.png", photo_bytes, "image/png")},
                timeout=25,
            )
            msg_id = r.json().get("result", {}).get("message_id")
            if msg_id:
                sent_ids[str(cid)] = msg_id
        except Exception as e:
            print(f"Не удалось отправить фото пользователю {cid}: {e}")
    return sent_ids


def run_once():
    chat_ids = get_target_chat_ids()
    state = load_state()
    now_ts = int(time.time())
    poly_odds = fetch_polymarket_macro(max_items=5)
    news = analyze_news_with_gemini(poly_odds)
    nsent, nsum, cal_note = news["sentiment"], news["summary_ru"], news.get("calendar_note", "")
    perf, daily_map = {}, {}
    for s in SYMBOLS:
        try:
            d = get_klines(s, "1d", 1000)
            if len(d) >= 10:
                daily_map[s] = d
                perf[s] = (d[-1]["close"] - d[-8]["close"]) / d[-8]["close"] * 100
        except Exception as e:
            print(f"Пропуск {s} при загрузке 1D: {e}")
    btc7 = perf["BTC_USDT"]
    btc_price = daily_map["BTC_USDT"][-1]["close"]
    btc_ema20 = calc_ema([c["close"] for c in daily_map["BTC_USDT"][-60:]], 20)
    btc_trend_1d = "UP" if btc_price >= btc_ema20 else "DOWN"

    # Анти-спам макро-алертов: только SHOCK, не чаще раза в 6 часов, не дублировать со сводкой
    if nsent == "SHOCK" and not (FORCE_SUMMARY or IS_MORNING):
        alert_key = f"{int(news['pause_longs'])}_{int(news['pause_shorts'])}"
        last_alert = state.get("_last_macro_alert", {})
        cooldown_passed = (now_ts - last_alert.get("ts", 0)) >= 6 * 3600
        if cooldown_passed or last_alert.get("key") != alert_key:
            risk_parts = []
            if news["pause_longs"]:
                if btc_trend_1d == "DOWN":
                    risk_parts.append("опасно держать LONG без стопа (лонги на паузе); т.к. 1D: DOWN — можно искать ранний SHORT при сломе на 15m/1H")
                else:
                    risk_parts.append("опасно держать открытые LONG без стопа (новые лонги на паузе)")
            if news["pause_shorts"]:
                if btc_trend_1d == "UP":
                    risk_parts.append("опасно держать SHORT без стопа (шорты на паузе); т.к. 1D: UP — можно искать ранний LONG при подтверждении на 15m/1H")
                else:
                    risk_parts.append("опасно держать открытые SHORT без стопа (новые шорты на паузе)")
            risk_line = "; ".join(risk_parts) or "повышенная волатильность, проверь открытые позиции"
            cal_line = f"\n📅 <b>Календарь:</b> {cal_note}" if cal_note else ""
            alert_msg = (
                f"🚨 <b>МАКРО-АЛЕРТ ({nsent})</b>\n"
                f"📰 {nsum}{cal_line}\n"
                f"⚠️ <b>Действие:</b> {risk_line}\n"
                f"• BTC сейчас: <code>{btc_price:.2f}</code>"
            )
            send_tg_text(alert_msg, chat_ids)
            state["_last_macro_alert"] = {"ts": now_ts, "key": alert_key}

    header = "<b>☀️ Утренняя сводка v2.6 (09:00 МСК)</b>" if IS_MORNING else "<b>Облачная сводка сканера v2.6</b>"
    summary = [header, f"📰 <b>Новости ({nsent}):</b> {nsum}"]
    if cal_note:
        summary.append(f"📅 <b>Календарь:</b> {cal_note}")
    if poly_odds:
        summary.append(f"🎯 <b>Polymarket:</b> {poly_odds[0]}")
    calls = 0
    rejected_notes = []
    for s in SYMBOLS:
        if s not in daily_map:
            continue
        c4h = get_klines(s, "4h", 60)
        price, fund = c4h[-1]["close"], get_funding(s)
        ema20 = calc_ema([c["close"] for c in daily_map[s][-60:]], 20)
        trend_1d = "UP" if price >= ema20 else "DOWN"
        sdir, sval = calc_seasonality(daily_map[s], 10)
        rs = perf[s] - btc7
        tdir, tkind, tdesc, stop = detect_4h(c4h, trend_1d, rs, s == 'BTC_USDT')
        name = s.replace("_", "")

        # Сопровождение открытого колла v2.6: TP1 (1:1) -> БУ, TP2 (1:2), SL/БУ и алерт разворота (Pivot)
        active = state.get(name)
        if active:
            a_dir = active["dir"]
            a_entry, a_stop = active["entry"], active["stop"]
            a_tp2 = active.get("tp2", active.get("tp", a_entry))
            a_tp1 = active.get("tp1", (a_entry + a_tp2) / 2.0)
            tp1_hit = bool(active.get("tp1_hit", False))
            reply_map = active.get("msg_ids", {})

            hit_tp2 = (a_dir == "LONG" and price >= a_tp2) or (a_dir == "SHORT" and price <= a_tp2)
            hit_tp1 = (not tp1_hit) and ((a_dir == "LONG" and price >= a_tp1) or (a_dir == "SHORT" and price <= a_tp1))
            hit_sl = (a_dir == "LONG" and price <= a_stop) or (a_dir == "SHORT" and price >= a_stop)
            expired = (now_ts - active.get("ts", now_ts)) > 72 * 3600

            if hit_tp2:
                send_tg_text(f"🎯 <b>{a_dir} | {name} — тейк 1:2 достигнут!</b>\nЦена: <code>{price:.2f}</code> (вход {a_entry:.2f})", chat_ids, reply_map)
                state.pop(name, None)
                active = None
            elif hit_tp1:
                active["tp1_hit"] = True
                active["stop"] = a_entry  # Автоперевод стопа в безубыток
                send_tg_text(
                    f"💰 <b>TP1 (1:1) по {name} достигнут!</b>\n"
                    f"Цена: <code>{price:.2f}</code> — зафиксируй 50% прибыли и переведи стоп в безубыток (<code>{a_entry:.2f}</code>). Остаток тянем до TP2 <code>{a_tp2:.2f}</code>.",
                    chat_ids,
                    reply_map,
                )
            elif hit_sl:
                if tp1_hit:
                    send_tg_text(f"🛡️ <b>{a_dir} | {name} — остаток закрыт в безубыток ({a_entry:.2f})</b>\nСделка в плюсе (+0.5R с TP1).", chat_ids, reply_map)
                else:
                    send_tg_text(f"🛑 <b>{a_dir} | {name} — стоп задет ({a_stop:.2f})</b>\nТекущая цена: <code>{price:.2f}</code>", chat_ids, reply_map)
                state.pop(name, None)
                active = None
            elif expired:
                state.pop(name, None)
                active = None
            else:
                # Проверка признаков разворота (Pivot) на последней закрытой 4H-свече
                last_c, prev_c = c4h[-2], c4h[-3]
                bull_pivot = (a_dir == "SHORT" and last_c["close"] > last_c["open"] and last_c["close"] > prev_c["high"])
                bear_pivot = (a_dir == "LONG" and last_c["close"] < last_c["open"] and last_c["close"] < prev_c["low"])
                if (bull_pivot or bear_pivot) and active.get("last_pivot_ts") != last_c["ts"]:
                    active["last_pivot_ts"] = last_c["ts"]
                    send_tg_text(
                        f"⚠️ <b>Признаки разворота (Pivot) против {a_dir} | {name}</b>\n"
                        f"Закрылась сильная 4H-свеча против позиции (<code>{last_c['close']:.2f}</code>) — рассмотри подтяжку стопа или частичную фиксацию.",
                        chat_ids,
                        reply_map,
                    )

        sl = (2 if tdir == "LONG" else 0) + (1 if trend_1d == "UP" else 0) + (1 if sdir == "LONG" else 0)
        ss = (2 if tdir == "SHORT" else 0) + (1 if trend_1d == "DOWN" else 0) + (1 if sdir == "SHORT" else 0)
        if s != "BTC_USDT":
            sl += 1 if rs > 2.0 else 0
            ss += 1 if rs < -2.0 else 0
        ss += 1 if fund > 0.03 else 0
        sl += 1 if fund < -0.02 else 0
        if nsent == "BULLISH" or (nsent == "SHOCK" and news["pause_shorts"] and not news["pause_longs"]):
            sl += 1
        elif nsent == "BEARISH" or (nsent == "SHOCK" and news["pause_longs"] and not news["pause_shorts"]):
            ss += 1

        allow_long = (
            s != "BTC_USDT"
            and tdir == "LONG"
            and sl >= 4
            and not news["pause_longs"]
            and (trend_1d == "UP" or tkind == "SWEEP")
            and rs >= 0.0
        )
        allow_short = (
            s != "BTC_USDT"
            and tdir == "SHORT"
            and ss >= 4
            and not news["pause_shorts"]
            and (trend_1d == "DOWN" or tkind == "SWEEP")
            and rs <= 0.0
        )
        candidate = "LONG" if allow_long else "SHORT" if allow_short else None
        summary.append(
            f"• <b>{name}</b>: <code>{price:.2f}</code> | 1D: {trend_1d} | К BTC: {rs:+.1f}% | Сезонка: {sdir} ({sval:+.1f}%)"
        )

        if active and candidate == active["dir"]:
            if (now_ts - active.get("last_remind_ts", 0)) >= 4 * 3600:
                active["last_remind_ts"] = now_ts
                label_ru = "Лонг" if candidate == "LONG" else "Шорт"
                pnl_pct = ((price - active["entry"]) / active["entry"] * 100) * (1 if candidate == "LONG" else -1)
                stop_tag = "БУ" if active.get("tp1_hit") else "Стоп"
                send_tg_text(
                    f"✅ <b>{label_ru} по {name} всё ещё актуален</b>\n"
                    f"Сейчас: <code>{price:.2f}</code> ({pnl_pct:+.2f}% от входа) | {stop_tag}: <code>{active['stop']:.2f}</code> | TP2: <code>{active.get('tp2', active.get('tp', 0)):.2f}</code>",
                    chat_ids,
                    active.get("msg_ids", {}),
                )
            calls += 1
            continue

        if candidate:
            review = risk_manager_review(
                name, candidate, price, stop, c4h, tdesc, trend_1d, ema20, rs, sdir, sval, fund, nsent, nsum, cal_note, poly_odds
            )
            if not review["approved"]:
                print(f"REJECTED {name} {candidate} ({review['confidence']}/10): {review['verdict_ru']}")
                rejected_notes.append(f"⛔ {name} {candidate} отсеян ({review['confidence']}/10): {review['verdict_ru']}")
                continue

            calls += 1
            call_label = "🟢 LONG" if candidate == "LONG" else "🔴 SHORT"
            risk_dist = abs(price - stop) if stop else price * 0.02
            tp1 = (price + risk_dist) if candidate == "LONG" else (price - risk_dist)
            tp2 = (price + risk_dist * 2.0) if candidate == "LONG" else (price - risk_dist * 2.0)
            st = f"{stop:.2f}" if stop else "—"
            cal_line = f"\n• Календарь: {cal_note}" if cal_note else ""
            cap = (
                f"<b>{call_label} | {name}</b>\n"
                f"Цена: <code>{price:.2f}</code> | Стоп: <code>{st}</code>\n"
                f"TP1 (1:1 → БУ): <code>{tp1:.2f}</code> | TP2 (1:2): <code>{tp2:.2f}</code>\n"
                f"• 4H: {tdesc}\n"
                f"• 1D тренд (EMA20 {ema20:.2f}): {trend_1d} | К BTC: {rs:+.1f}%\n"
                f"• Сезонка (10д): {sdir} ({sval:+.1f}%) | Fund: {fund:+.4f}%\n"
                f"• Новости ({nsent}): {nsum}{cal_line}\n"
                f"🧠 <b>Риск-менеджер ({review['confidence']}/10):</b> {review['verdict_ru']}\n"
                f"✅ ЗА: {review['bull_case']}\n"
                f"⚠️ Риск: {review['bear_case']}"
            )
            sent_ids = send_tg_photo(make_single_chart(daily_map[s], name), cap, chat_ids)
            if stop:
                state[name] = {
                    "dir": candidate,
                    "entry": round(price, 4),
                    "stop": round(stop, 4),
                    "tp1": round(tp1, 4),
                    "tp2": round(tp2, 4),
                    "tp1_hit": False,
                    "ts": now_ts,
                    "msg_ids": sent_ids,
                }
    save_state(state)
    if FORCE_SUMMARY:
        if rejected_notes:
            summary.append("\n" + "\n".join(rejected_notes))
        elif calls == 0:
            summary.append("\nСильных коллов по фильтрам v2.6 сейчас нет — сканер следит 24/7.")
        send_tg_photo(make_grid_chart(daily_map), "\n".join(summary), chat_ids)


if __name__ == "__main__":
    run_once()