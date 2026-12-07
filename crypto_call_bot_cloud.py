import email.utils
import io
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from statistics import mean, median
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

# v2.7: BTC_USDT (ориентир макро-тренда, сезонности и силы RS) + 9 рабочих ликвидных альтов (сетка 5x2)
SYMBOLS = [
    "BTC_USDT",
    "ETH_USDT",
    "SOL_USDT",
    "ZEC_USDT",
    "XRP_USDT",
    "SUI_USDT",
    "ADA_USDT",
    "ARB_USDT",
    "FIL_USDT",
    "BCH_USDT",
]
MAX_OPEN_RISK_PER_DIR = 3  # Максимум одновременно открытых сделок одного направления без БУ (<= 6% риска)
TP2_R_MULT = 2.5           # v2.7: TP1 = 1:1 (50% -> БУ), TP2 = 1:2.5 (остаток, итого +1.75R)
MIN_STOP_PCT = 0.010       # Минимальная дистанция стопа 1.0% (защита от шума и комиссий)
MAX_STOP_PCT = 0.055       # Максимальная дистанция стопа 5.5%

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
RETROSPECTIVE_MARKERS = (
    "year ago", "years ago", "months ago", "anniversary", "looking back",
    "lessons from", "how the 202", "in 2024", "in 2025", "february 2025", "recap:",
)


def fmt_px(px):
    """Адаптивное форматирование цены для дорогих монет (BTC/ETH) и монет < $10 / < $1 (ADA/ARB/XRP/SUI)."""
    if px is None:
        return "—"
    apx = abs(float(px))
    if apx >= 100.0:
        return f"{px:.2f}"
    if apx >= 1.0:
        return f"{px:.3f}"
    return f"{px:.4f}"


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


def record_trade_stat(state, name, direction, outcome, r_val):
    """Накапливает реальную статистику закрытых коллов в active_calls.json (_stats)."""
    stats = state.setdefault("_stats", {"wins": 0, "be_wins": 0, "losses": 0, "net_r": 0.0, "history": []})
    if outcome == "WIN":
        stats["wins"] = int(stats.get("wins", 0)) + 1
    elif outcome == "BE":
        stats["be_wins"] = int(stats.get("be_wins", 0)) + 1
    else:
        stats["losses"] = int(stats.get("losses", 0)) + 1
    stats["net_r"] = round(float(stats.get("net_r", 0.0)) + r_val, 2)
    hist = stats.setdefault("history", [])
    hist.append({
        "ts": int(time.time()),
        "sym": name,
        "dir": direction,
        "out": outcome,
        "r": r_val,
    })
    if len(hist) > 30:
        stats["history"] = hist[-30:]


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


def fetch_recent_news(max_items=18, max_age_hours=5.0):
    """
    v2.7: Проверяет <pubDate> у RSS-элементов и отбрасывает статьи старше max_age_hours,
    добавляя метку свежести [Xm ago] / [X.Xh ago] для защиты от реакции ИИ на старые новости.
    """
    headlines = []
    seen_titles = set()
    now_utc = datetime.now(timezone.utc)
    headers = {"User-Agent": "CryptoNewsScanner/2.7"}
    for url in NEWS_FEEDS:
        try:
            r = requests.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:7]:
                title = (item.findtext("title") or "").strip()
                if not title or title in seen_titles:
                    continue
                pub_raw = (item.findtext("pubDate") or "").strip()
                age_tag = ""
                if pub_raw:
                    try:
                        pub_dt = email.utils.parsedate_to_datetime(pub_raw)
                        if pub_dt.tzinfo is None:
                            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                        age_h = (now_utc - pub_dt).total_seconds() / 3600.0
                        if age_h > max_age_hours or age_h < -1.0:
                            continue
                        age_tag = f"[{int(max(1, age_h * 60))}m ago] " if age_h < 1.0 else f"[{age_h:.1f}h ago] "
                    except Exception:
                        pass
                seen_titles.add(title)
                headlines.append(f"{age_tag}{title}")
        except Exception:
            continue
    return headlines[:max_items]


def fallback_keyword_news(headlines):
    fresh_only = [
        h for h in headlines
        if not any(m in h.lower() for m in RETROSPECTIVE_MARKERS)
    ]
    text = " ".join(fresh_only).lower()
    shock_bear = ["new tariff", "trade war", "sanction", "hacked", "exploit", "bankruptcy", "sec sues", "emergency rate", "market crash", "insolvent"]
    bear_words = ["rate hike", "outflow", "sell-off", "plunge", "lawsuit", "drop", "falls", "inflation rises"]
    bull_words = ["rate cut", "inflow", "etf approval", "rally", "surge", "all-time high", "rebound", "tariff pause"]
    matched_shock = [w for w in shock_bear if w in text]
    if matched_shock:
        return {
            "sentiment": "SHOCK",
            "pause_longs": True,
            "pause_shorts": False,
            "summary_ru": f"Резервный фильтр: риск-событие в свежих заголовках ({', '.join(matched_shock[:2])})",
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
        default["summary_ru"] = "Свежих заголовков за последние 5ч не получено"
        return default
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A)")
    poly_block = "\n".join(f"- {p}" for p in poly_odds) if poly_odds else "нет данных"
    prompt = (
        f"Сегодня {today_str}. Ты риск-аналитик крипторынка и макроэкономики. "
        f"Оцени ТОЛЬКО реально новые события за последние 3–5 часов, вероятности Polymarket и макро-календарь (инфляция США CPI/PCE, заседания ФРС, "
        f"праздничные/нерабочие дни США вроде Thanksgiving/Christmas, когда низкая ликвидность часто даёт резкие развороты/сквизы):\n\n"
        f"СВЕЖИЕ ЗАГОЛОВКИ:\n" + ("\n".join(f"- {h}" for h in headlines) if headlines else "нет заголовков")
        + "\n\nPOLYMARKET:\n" + poly_block
        + "\n\nВерни строго JSON с полями: "
        '{"sentiment": "BULLISH"|"BEARISH"|"SHOCK"|"NEUTRAL", '
        '"pause_longs": true|false, "pause_shorts": true|false, '
        '"summary_ru": "1 короткое предложение на русском до 120 символов о главном СВЕЖЕМ драйвере рынка", '
        '"calendar_note": "если сегодня/завтра праздник США или выход CPI/PCE/ФРС — короткое предупреждение на русском до 85 симв., иначе пустая строка"}. '
        "СТРОГОЕ ПРАВИЛО ПРОТИВ ЛОЖНЫХ ТРЕВОГ: Игнорируй обзорные статьи, ретроспективы, годовщины и упоминания прошлых событий "
        "(например, старые взломы прошлых месяцев/лет вроде Bybit февраля 2025, старые суды или уже введённые ранее пошлины), даже если статья вышла сегодня. "
        "Ставь sentiment=SHOCK ТОЛЬКО если само экстренное событие случилось прямо сейчас (за последние 3–4 часа): "
        "SHOCK + pause_longs=true при только что объявленных пошлинах/санкциях/крупном новом взломе/обвале; "
        "SHOCK + pause_shorts=true при внезапном позитивном шоке прямо сейчас (отмена пошлин, резкое снижение инфляции/ставки)."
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


def risk_manager_review(name, direction, price, stop, c4h, tdesc, trend_1d, ema50, btc_trend_1d, rsi14, rs, sdir, sval, fund, nsent, nsum, cal_note, poly_odds):
    """Идея из TradingAgents (Бык vs Медведь + Риск-менеджер) с паузой 6 сек против OVERLOAD."""
    time.sleep(6)  # Пауза перед вторым запросом к Gemini Free Tier
    recent_candles = [
        f"O:{fmt_px(c['open'])} H:{fmt_px(c['high'])} L:{fmt_px(c['low'])} C:{fmt_px(c['close'])}"
        for c in c4h[-7:-1]
    ]
    stop_pct = abs(price - stop) / price * 100 if stop else 0.0
    poly_text = " | ".join(poly_odds[:3]) if poly_odds else "нет данных"
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A)")
    prompt = (
        f"Сегодня {today_str}. Ты строгий риск-менеджер крипто-фонда (модель Бык vs Медведь, стратегия v2.7). "
        f"Оцени кандидата на сделку и реши: пропустить (APPROVE) или отклонить (REJECT).\n\n"
        f"Актив: {name} | Направление: {direction}\n"
        f"Цена: {fmt_px(price)} | Стоп: {fmt_px(stop)} (дистанция {stop_pct:.2f}%)\n"
        f"4H триггер: {tdesc} | 4H RSI(14): {rsi14:.1f}\n"
        f"Последние 6 закрытых 4H свечей: {' | '.join(recent_candles)}\n"
        f"1D тренд альта (EMA50 {fmt_px(ema50)}): {trend_1d} | 1D тренд BTC (EMA50): {btc_trend_1d} | Сила к BTC (7д): {rs:+.2f}%\n"
        f"Сезонка (10д): {sdir} ({sval:+.2f}%) | Funding: {fund:+.4f}%\n"
        f"Новости ({nsent}): {nsum}\n"
        f"Макро-календарь: {cal_note or 'обычный день'} | Polymarket: {poly_text}\n\n"
        f"Правила: отклоняй (REJECT), если вход похож на поздний вход в экстремум после вертикального импульса, "
        f"перед праздником США / выходом CPI/PCE/ФРС высокий риск сквиза против сделки, стоп >5.5% или новости прямо противоречат направлению.\n"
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
            "bull_case": "Прошёл жёсткие количественные фильтры v2.7 (BTC+Alt EMA50, RSI, RS)",
            "bear_case": f"ИИ риск-менеджер временно недоступен ({status}) — проверь график вручную",
            "verdict_ru": "Допуск по фильтрам v2.7 (проверь вручную)",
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


def calc_ema(values, period=50):
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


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
    fig, axes = plt.subplots(rows, cols, figsize=(6.2 * cols, 2.5 * rows), facecolor="#0f1722")
    flat_axes = list(axes.flat) if hasattr(axes, "flat") else [axes]
    for idx, ax in enumerate(flat_axes):
        if idx < len(active_syms):
            s = active_syms[idx]
            xs, ys = compute_seasonal_curve(daily_map[s])
            style_ax(ax, xs, ys, f"{s.replace('_', '')} — Сезонность (жёлтая = сегодня)")
        else:
            ax.axis("off")
    fig.tight_layout(pad=1.3)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=125, bbox_inches="tight", facecolor="#0f1722")
    plt.close(fig)
    buf.seek(0)
    return buf


def detect_4h(c4h, trend_1d="DOWN", rs=0.0, is_btc=False):
    """
    v2.7: 3 триггера на закрытой 4H-свече со СТРОГИМ подтверждением телом свечи (close > open для LONG, close < open для SHORT):
    1) SWEEP (снятие 20-свечного пере'low / пере'high с закрытием тела по тренду)
    2) FVG (ре-тест свежего 4H-имбаланса с закрытием тела по направлению и защитой от позднего входа <= 1%)
    3) BREAK (слом 4-свечной локальной структуры для лидеров/аутсайдеров |К BTC| >= 5% строго по 1D EMA50)
    """
    last = c4h[-2]
    price = c4h[-1]["close"]
    bull_body = last["close"] > last["open"]
    bear_body = last["close"] < last["open"]

    w = c4h[-22:-2]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_body and price <= plo * 1.018:
        return "LONG", "SWEEP", f"Снятие пере'low {fmt_px(plo)} с зелёным выкупом", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_body and price >= phi * 0.982:
        return "SHORT", "SWEEP", f"Снятие пере'high {fmt_px(phi)} с красным продавливанием", last["high"] * 1.008

    for i in range(len(c4h) - 3, len(c4h) - 14, -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_body:
            if c1["high"] * 0.995 <= price <= c3["low"] * 1.010:
                return "LONG", "FVG", f"Отскок от бычьего FVG ({fmt_px(c1['high'])}-{fmt_px(c3['low'])})", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_body:
            if c3["high"] * 0.990 <= price <= c1["low"] * 1.005:
                return "SHORT", "FVG", f"Отбой от медвежьего FVG ({fmt_px(c3['high'])}-{fmt_px(c1['low'])})", max(last["high"], c1["low"]) * 1.012

    if not is_btc:
        prev4 = c4h[-6:-2]
        local_low = min(c["low"] for c in prev4)
        local_high = max(c["high"] for c in prev4)
        if trend_1d == "DOWN" and rs <= -5.0 and bear_body and last["close"] < local_low:
            stop_px = max(c["high"] for c in c4h[-4:-1]) * 1.005
            if price >= last["close"] * 0.985 and ((stop_px - price) / price) <= MAX_STOP_PCT:
                return "SHORT", "BREAK", f"Слом 4H-структуры вниз (< {fmt_px(local_low)}, аутсайдер к BTC)", stop_px
        if trend_1d == "UP" and rs >= 5.0 and bull_body and last["close"] > local_high:
            stop_px = min(c["low"] for c in c4h[-4:-1]) * 0.995
            if price <= last["close"] * 1.015 and ((price - stop_px) / price) <= MAX_STOP_PCT:
                return "LONG", "BREAK", f"Пробой 4H-структуры вверх (> {fmt_px(local_high)}, лидер к BTC)", stop_px

    return None, None, "Нет подтверждённого триггера на 4H", None


def split_caption_safe(caption, max_len=1000):
    """Безопасно отделяет подпись к фото по границам строк, не разрывая HTML-теги."""
    if len(caption) <= max_len:
        return caption, ""
    lines = caption.split("\n")
    kept, extra = [], []
    cur_len = 0
    overflow = False
    for ln in lines:
        add_len = len(ln) + (1 if kept else 0)
        if not overflow and (cur_len + add_len) <= max_len:
            kept.append(ln)
            cur_len += add_len
        else:
            overflow = True
            extra.append(ln)
    return "\n".join(kept), "\n".join(extra).strip()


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
    cap_main, cap_extra = split_caption_safe(caption, max_len=1000)
    if not TG_BOT_TOKEN or not chat_ids:
        print(cap_main)
        if cap_extra:
            print(cap_extra)
        return sent_ids
    photo_bytes = buf.getvalue()
    for cid in chat_ids:
        try:
            r = req_with_retry(
                "POST",
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                data={"chat_id": cid, "caption": cap_main, "parse_mode": "HTML"},
                files={"photo": ("seasonality.png", photo_bytes, "image/png")},
                timeout=25,
            )
            msg_id = r.json().get("result", {}).get("message_id")
            if msg_id:
                sent_ids[str(cid)] = msg_id
        except Exception as e:
            print(f"Не удалось отправить фото пользователю {cid}: {e}")
    if cap_extra:
        send_tg_text(cap_extra, chat_ids, sent_ids)
    return sent_ids


def count_open_risk_dir(state, direction):
    """Считает активные позиции данного направления, которые ещё НЕ переведены в безубыток."""
    cnt = 0
    for k, v in state.items():
        if k.startswith("_") or not isinstance(v, dict):
            continue
        if v.get("dir") == direction and not v.get("tp1_hit", False):
            cnt += 1
    return cnt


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
            if len(d) >= 65:
                daily_map[s] = d
                perf[s] = (d[-1]["close"] - d[-8]["close"]) / d[-8]["close"] * 100
        except Exception as e:
            print(f"Пропуск {s} при загрузке 1D: {e}")

    if "BTC_USDT" not in daily_map:
        print("Критическая ошибка: нет данных BTC_USDT")
        return

    btc7 = perf["BTC_USDT"]
    btc_price = daily_map["BTC_USDT"][-1]["close"]
    btc_ema50 = calc_ema([c["close"] for c in daily_map["BTC_USDT"][-65:]], 50)
    btc_trend_1d = "UP" if btc_price >= btc_ema50 else "DOWN"

    # Анти-спам макро-алертов: только свежий SHOCK, не чаще раза в 6 часов, не дублировать со сводкой
    if nsent == "SHOCK" and not (FORCE_SUMMARY or IS_MORNING):
        alert_key = f"{int(news['pause_longs'])}_{int(news['pause_shorts'])}"
        last_alert = state.get("_last_macro_alert", {})
        cooldown_passed = (now_ts - last_alert.get("ts", 0)) >= 6 * 3600
        if cooldown_passed or last_alert.get("key") != alert_key:
            risk_parts = []
            if news["pause_longs"]:
                if btc_trend_1d == "DOWN":
                    risk_parts.append("опасно держать LONG без стопа (лонги на паузе); BTC 1D EMA50: DOWN — можно искать ранний SHORT при сломе на 15m/1H")
                else:
                    risk_parts.append("опасно держать открытые LONG без стопа (новые лонги на паузе)")
            if news["pause_shorts"]:
                if btc_trend_1d == "UP":
                    risk_parts.append("опасно держать SHORT без стопа (шорты на паузе); BTC 1D EMA50: UP — можно искать ранний LONG при подтверждении на 15m/1H")
                else:
                    risk_parts.append("опасно держать открытые SHORT без стопа (новые шорты на паузе)")
            risk_line = "; ".join(risk_parts) or "повышенная волатильность, проверь открытые позиции"
            cal_line = f"\n📅 <b>Календарь:</b> {cal_note}" if cal_note else ""
            alert_msg = (
                f"🚨 <b>МАКРО-АЛЕРТ ({nsent})</b>\n"
                f"📰 {nsum}{cal_line}\n"
                f"⚠️ <b>Действие:</b> {risk_line}\n"
                f"• BTC: <code>{fmt_px(btc_price)}</code> (1D EMA50: {btc_trend_1d})"
            )
            send_tg_text(alert_msg, chat_ids)
            state["_last_macro_alert"] = {"ts": now_ts, "key": alert_key}

    header = "<b>☀️ Утренняя сводка v2.7</b>" if IS_MORNING else "<b>Облачная сводка сканера v2.7</b>"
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
        ema50 = calc_ema([c["close"] for c in daily_map[s][-65:]], 50)
        trend_1d = "UP" if price >= ema50 else "DOWN"
        rsi14 = calc_rsi([c["close"] for c in c4h[:-1]], 14)
        sdir, sval = calc_seasonality(daily_map[s], 10)
        rs = perf[s] - btc7
        tdir, tkind, tdesc, stop = detect_4h(c4h, trend_1d, rs, s == "BTC_USDT")
        name = s.replace("_", "")
        short_sym = s.split("_")[0]

        # Сопровождение открытого колла v2.7 с проверкой High/Low по 1H свечам внутри часа
        active = state.get(name)
        if active:
            a_dir = active["dir"]
            a_entry, a_stop = active["entry"], active["stop"]
            a_tp2 = active.get("tp2", active.get("tp", a_entry))
            a_tp1 = active.get("tp1", (a_entry + a_tp2) / 2.0)
            tp1_hit = bool(active.get("tp1_hit", False))
            reply_map = active.get("msg_ids", {})
            opened_ts = active.get("ts", now_ts)

            period_high, period_low = price, price
            try:
                c1h = get_klines(s, "1h", 3)
                recent_1h = [b for b in c1h if (b["ts"] + 3300) > opened_ts]
                if recent_1h:
                    period_high = max([price] + [b["high"] for b in recent_1h])
                    period_low = min([price] + [b["low"] for b in recent_1h])
            except Exception:
                pass

            hit_sl = (a_dir == "LONG" and period_low <= a_stop) or (a_dir == "SHORT" and period_high >= a_stop)
            hit_tp2 = (a_dir == "LONG" and period_high >= a_tp2) or (a_dir == "SHORT" and period_low <= a_tp2)
            hit_tp1 = (not tp1_hit) and ((a_dir == "LONG" and period_high >= a_tp1) or (a_dir == "SHORT" and period_low <= a_tp1))
            expired = (now_ts - opened_ts) > 168 * 3600  # 7 суток (42 свечи 4H — синхронно с бэктестом v2.7)

            if hit_sl:
                if tp1_hit:
                    record_trade_stat(state, name, a_dir, "BE", 0.5)
                    send_tg_text(
                        f"🛡️ <b>{a_dir} | {name} — остаток закрыт в безубыток ({fmt_px(a_entry)})</b>\n"
                        f"Сделка закрыта в плюс (+0.5R с учётом TP1).",
                        chat_ids,
                        reply_map,
                    )
                else:
                    record_trade_stat(state, name, a_dir, "LOSS", -1.0)
                    send_tg_text(
                        f"🛑 <b>{a_dir} | {name} — стоп задет ({fmt_px(a_stop)})</b>\n"
                        f"Текущая цена: <code>{fmt_px(price)}</code> (-1.0R)",
                        chat_ids,
                        reply_map,
                    )
                state.pop(name, None)
                active = None
            elif hit_tp2:
                record_trade_stat(state, name, a_dir, "WIN", round(0.5 + 0.5 * TP2_R_MULT, 2))
                send_tg_text(
                    f"🎯 <b>{a_dir} | {name} — тейк TP2 (1:{TP2_R_MULT:.1f}) достигнут!</b>\n"
                    f"Пик: <code>{fmt_px(period_high if a_dir == 'LONG' else period_low)}</code> (вход {fmt_px(a_entry)}, +1.75R)",
                    chat_ids,
                    reply_map,
                )
                state.pop(name, None)
                active = None
            elif hit_tp1:
                active["tp1_hit"] = True
                active["stop"] = a_entry
                send_tg_text(
                    f"💰 <b>TP1 (1:1) по {name} достигнут!</b>\n"
                    f"Цена касалась <code>{fmt_px(a_tp1)}</code> — зафиксируй 50% прибыли и переведи стоп в безубыток (<code>{fmt_px(a_entry)}</code>). "
                    f"Остаток тянем до TP2 <code>{fmt_px(a_tp2)}</code>.",
                    chat_ids,
                    reply_map,
                )
            elif expired:
                state.pop(name, None)
                active = None
            else:
                last_c, prev_c = c4h[-2], c4h[-3]
                bull_pivot = (a_dir == "SHORT" and last_c["close"] > last_c["open"] and last_c["close"] > prev_c["high"])
                bear_pivot = (a_dir == "LONG" and last_c["close"] < last_c["open"] and last_c["close"] < prev_c["low"])
                if (bull_pivot or bear_pivot) and active.get("last_pivot_ts") != last_c["ts"]:
                    active["last_pivot_ts"] = last_c["ts"]
                    send_tg_text(
                        f"⚠️ <b>Признаки разворота (Pivot) против {a_dir} | {name}</b>\n"
                        f"Закрылась сильная 4H-свеча против позиции (<code>{fmt_px(last_c['close'])}</code>) — рассмотри подтяжку стопа или частичную фиксацию.",
                        chat_ids,
                        reply_map,
                    )

        # Скоринг v2.7 (вход от 4 баллов)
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

        stop_pct = (abs(price - stop) / price) if (stop and price > 0) else 0.0
        stop_ok = MIN_STOP_PCT <= stop_pct <= MAX_STOP_PCT
        rsi_long_ok = (tkind == "SWEEP") or (rsi14 >= 52.0)
        rsi_short_ok = (tkind == "SWEEP") or (rsi14 <= 48.0)

        allow_long = (
            s != "BTC_USDT"
            and tdir == "LONG"
            and sl >= 4
            and not news["pause_longs"]
            and trend_1d == "UP"
            and btc_trend_1d == "UP"
            and (0.0 <= rs <= 10.0)
            and sdir != "SHORT"
            and rsi_long_ok
            and stop_ok
        )
        allow_short = (
            s != "BTC_USDT"
            and tdir == "SHORT"
            and ss >= 4
            and not news["pause_shorts"]
            and trend_1d == "DOWN"
            and btc_trend_1d == "DOWN"
            and (-10.0 <= rs <= 0.0)
            and sdir != "LONG"
            and rsi_short_ok
            and stop_ok
        )
        candidate = "LONG" if allow_long else "SHORT" if allow_short else None

        rs_str = "эталон" if s == "BTC_USDT" else f"{rs:+.1f}%"
        summary.append(
            f"• <b>{short_sym}</b>: <code>{fmt_px(price)}</code> | 1D:{trend_1d} | RS:{rs_str} | Сез:{sdir}({sval:+.1f}%)"
        )

        if active and candidate == active["dir"]:
            if (now_ts - active.get("last_remind_ts", 0)) >= 4 * 3600:
                active["last_remind_ts"] = now_ts
                label_ru = "Лонг" if candidate == "LONG" else "Шорт"
                pnl_pct = ((price - active["entry"]) / active["entry"] * 100) * (1 if candidate == "LONG" else -1)
                stop_tag = "БУ" if active.get("tp1_hit") else "Стоп"
                send_tg_text(
                    f"✅ <b>{label_ru} по {name} всё ещё актуален</b>\n"
                    f"Сейчас: <code>{fmt_px(price)}</code> ({pnl_pct:+.2f}% от входа) | {stop_tag}: <code>{fmt_px(active['stop'])}</code> | TP2: <code>{fmt_px(active.get('tp2', active.get('tp', 0)))}</code>",
                    chat_ids,
                    active.get("msg_ids", {}),
                )
            calls += 1
            continue

        if candidate:
            if count_open_risk_dir(state, candidate) >= MAX_OPEN_RISK_PER_DIR:
                rejected_notes.append(f"🛡️ {name} {candidate} пропущен: уже открыто {MAX_OPEN_RISK_PER_DIR} риск-позиции {candidate}")
                continue

            review = risk_manager_review(
                name, candidate, price, stop, c4h, tdesc, trend_1d, ema50, btc_trend_1d, rsi14, rs, sdir, sval, fund, nsent, nsum, cal_note, poly_odds
            )
            if not review["approved"]:
                print(f"REJECTED {name} {candidate} ({review['confidence']}/10): {review['verdict_ru']}")
                rejected_notes.append(f"⛔ {name} {candidate} отсеян ({review['confidence']}/10): {review['verdict_ru']}")
                continue

            calls += 1
            call_label = "🟢 LONG" if candidate == "LONG" else "🔴 SHORT"
            risk_dist = abs(price - stop)
            tp1 = (price + risk_dist) if candidate == "LONG" else (price - risk_dist)
            tp2 = (price + risk_dist * TP2_R_MULT) if candidate == "LONG" else (price - risk_dist * TP2_R_MULT)
            cal_line = f"\n• Календарь: {cal_note}" if cal_note else ""
            cap = (
                f"<b>{call_label} | {name} (v2.7)</b>\n"
                f"Цена: <code>{fmt_px(price)}</code> | Стоп: <code>{fmt_px(stop)}</code> ({stop_pct * 100:.2f}%)\n"
                f"TP1 (1:1 → БУ): <code>{fmt_px(tp1)}</code> | TP2 (1:{TP2_R_MULT:.1f}): <code>{fmt_px(tp2)}</code>\n"
                f"• 4H: {tdesc} | RSI: {rsi14:.1f}\n"
                f"• 1D EMA50 ({fmt_px(ema50)}): {trend_1d} (BTC: {btc_trend_1d}) | RS 7д: {rs:+.1f}%\n"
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
                    "entry": round(price, 6),
                    "stop": round(stop, 6),
                    "tp1": round(tp1, 6),
                    "tp2": round(tp2, 6),
                    "tp1_hit": False,
                    "ts": now_ts,
                    "msg_ids": sent_ids,
                }

    stats = state.get("_stats", {})
    tot_closed = int(stats.get("wins", 0)) + int(stats.get("be_wins", 0)) + int(stats.get("losses", 0))
    if tot_closed > 0:
        wr_live = (int(stats.get("wins", 0)) + int(stats.get("be_wins", 0))) / tot_closed * 100.0
        summary.append(
            f"📊 <b>Трекер коллов:</b> {tot_closed} (🎯{stats.get('wins', 0)}/🛡️{stats.get('be_wins', 0)}/🛑{stats.get('losses', 0)}) | WR {wr_live:.0f}% | <code>{stats.get('net_r', 0.0):+.2f}R</code>"
        )

    save_state(state)
    if FORCE_SUMMARY:
        if rejected_notes:
            summary.append("\n" + "\n".join(rejected_notes))
        elif calls == 0:
            summary.append("\nСильных коллов по фильтрам v2.7 сейчас нет — сканер следит 24/7.")
        send_tg_photo(make_grid_chart(daily_map), "\n".join(summary), chat_ids)


if __name__ == "__main__":
    run_once()
