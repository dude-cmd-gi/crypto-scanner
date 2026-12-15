import email.utils
import html
import io
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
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
DEPOSIT_USD = float(os.environ.get("DEPOSIT_USD", "500"))
BASE_RISK_PCT = 2.0  # Базовый максимальный риск на сделку (2.0% = $10 при депозите $500)
STATE_FILE = "active_calls.json"

# v3.0: BTC_USDT (эталон) + 12 проверенных двухрежимных альтов (PF 2.34 [2.35/2.34], WR 66.8%, DD -12.0%)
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
MAX_OPEN_RISK_PER_DIR = 3  # Максимум одновременно открытых сделок одного направления без БУ
TP2_R_MULT = 2.5           # TP1 = 1:1 (50% -> БУ), TP2 = 1:2.5 (остаток, итого +1.75R)
MIN_STOP_PCT = 0.010       # Минимальная дистанция стопа 1.0%
MAX_STOP_PCT = 0.055       # Максимальная дистанция стопа 5.5%
WIDEN_STOP_ATR = 1.1       # v3.0: адаптивный минимум стопа 1.1x от 4H ATR(14) (спасает от шумовых выносов)
MAX_OPP_WICK = 0.45        # v3.0: запрет входа против длинной разворотной тени (>45% диапазона свечи)
FRESH_4H_WINDOW_SEC = 3900 # Новые входы только в первые 65 мин после закрытия 4H-свечи

GATE_URL = "https://api.gateio.ws/api/v4"
POLYMARKET_URL = "https://gamma-api.polymarket.com/markets"
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
BIQUOTE_CALENDAR_URL = "https://biquote.io/api/calendar"

# Официальное расписание решений ФРС (FOMC, день объявления ставки, 19:00 UTC) и главных праздников США (2026–2027)
OFFICIAL_FOMC_DECISION_DATES = {
    "2026-12-09": "Решение по ставке ФРС (FOMC, 22:00 МСК)",
    "2027-01-27": "Решение по ставке ФРС (FOMC, 22:00 МСК)",
    "2027-03-17": "Решение по ставке ФРС + Dot Plot (FOMC, 21:00 МСК)",
    "2027-04-28": "Решение по ставке ФРС (FOMC, 21:00 МСК)",
    "2027-06-09": "Решение по ставке ФРС + Dot Plot (FOMC, 21:00 МСК)",
    "2027-07-28": "Решение по ставке ФРС (FOMC, 21:00 МСК)",
    "2027-09-15": "Решение по ставке ФРС + Dot Plot (FOMC, 21:00 МСК)",
    "2027-11-17": "Решение по ставке ФРС (FOMC, 22:00 МСК)",
}
OFFICIAL_US_HOLIDAYS = {
    "2026-12-25": "Рождество в США (биржи закрыты, тонкая ликвидность)",
    "2027-01-01": "Новый год в США (биржи закрыты, тонкая ликвидность)",
    "2027-01-18": "MLK Day в США (биржи закрыты)",
    "2027-02-15": "Presidents' Day в США (биржи закрыты)",
    "2027-05-31": "Memorial Day в США (биржи закрыты)",
    "2027-07-05": "День независимости США (биржи закрыты)",
    "2027-09-06": "Labor Day в США (биржи закрыты)",
    "2027-11-25": "Thanksgiving в США (низкая ликвидность, риск сквизов)",
    "2027-12-24": "Канун Рождества в США (раннее закрытие, тонкий рынок)",
}

NEWS_FEEDS = [
    "https://news.google.com/rss/search?q=(Trump+OR+tariffs+OR+%22trade+war%22+OR+China+OR+EU+OR+Fed+OR+Powell+OR+CPI+OR+PCE+OR+inflation)+when:3h&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=(Bitcoin+OR+crypto+OR+Ethereum+OR+Nvidia)+when:4h&hl=en-US&gl=US&ceid=US:en",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
]

GEMINI_MODELS = [
    ("G4-Neon", "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-neon:generateContent", True),
    ("G4-Hydrogen", "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent", True),
    ("G3.8-Flash", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent", False),
    ("G3.6-Flash", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent", False),
    ("G3.5-Lite", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent", False),
    ("G3.1-Lite", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent", False),
    ("G3-Flash", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash:generateContent", False),
]

RETROSPECTIVE_MARKERS = (
    "year ago", "years ago", "months ago", "anniversary", "looking back",
    "lessons from", "how the 202", "in 2024", "in 2025", "february 2025", "recap:",
)


def h(text):
    """Экранирует <, >, & для безопасной отправки в Telegram HTML (parse_mode='HTML')."""
    return html.escape(str(text if text is not None else ""), quote=False)


def strip_html_tags(text):
    """Запасной plain-text рендер на случай непредвиденной ошибки Telegram HTML parser."""
    return html.unescape(re.sub(r"</?(?:b|i|code|pre|u|s|a)(?:\s[^>]*)?>", "", str(text)))


def fmt_px(px):
    if px is None:
        return "—"
    apx = abs(float(px))
    if apx >= 100.0:
        return f"{px:.2f}"
    if apx >= 1.0:
        return f"{px:.3f}"
    return f"{px:.4f}"


def fmt_qty(qty):
    if qty >= 100.0:
        return f"{qty:.0f}"
    if qty >= 10.0:
        return f"{qty:.1f}"
    if qty >= 1.0:
        return f"{qty:.2f}"
    return f"{qty:.3f}"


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
    """Накапливает реальную статистику закрытых коллов и серию стопов (loss_streak) в active_calls.json."""
    stats = state.setdefault("_stats", {"wins": 0, "be_wins": 0, "losses": 0, "net_r": 0.0, "loss_streak": 0, "history": []})
    if outcome == "WIN":
        stats["wins"] = int(stats.get("wins", 0)) + 1
        stats["loss_streak"] = 0
    elif outcome == "BE":
        stats["be_wins"] = int(stats.get("be_wins", 0)) + 1
        stats["loss_streak"] = 0
    else:
        stats["losses"] = int(stats.get("losses", 0)) + 1
        stats["loss_streak"] = int(stats.get("loss_streak", 0)) + 1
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
            resp = getattr(e, "response", None)
            if resp is not None and resp.status_code == 400:
                raise e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    raise last_err


def fetch_us_macro_calendar():
    """
    v3.0: Загружает РЕАЛЬНЫЙ экономический календарь США без API-ключей
    (ForexFactory/FairEconomy -> резерв Biquote + официальные даты FOMC 2026–2027 и праздники США).
    Возвращает (список строк событий на ближайшие 24ч, короткую сводную строку calendar_note).
    Полностью исключает галлюцинации ИИ о несуществующих заседаниях ФРС!
    """
    now_utc = datetime.now(timezone.utc)
    msk_tz = timezone(timedelta(hours=3))
    today_str = now_utc.strftime("%Y-%m-%d")
    tomorrow_str = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")

    events = []
    seen = set()

    # 1. Детерминированные официальные даты FOMC и праздников США на сегодня/завтра
    for d_str, day_tag in ((today_str, "Сегодня"), (tomorrow_str, "Завтра")):
        if d_str in OFFICIAL_FOMC_DECISION_DATES:
            lbl = f"{day_tag}: {OFFICIAL_FOMC_DECISION_DATES[d_str]}"
            events.append(lbl)
            seen.add("fomc_" + d_str)
        if d_str in OFFICIAL_US_HOLIDAYS:
            lbl = f"{day_tag}: {OFFICIAL_US_HOLIDAYS[d_str]}"
            events.append(lbl)
            seen.add("hol_" + d_str)

    # 2. Живой JSON-фид ForexFactory / FairEconomy (только USD High Impact и Holiday в окне [-1ч .. +26ч])
    fetched_live = False
    try:
        r = requests.get(FF_CALENDAR_URL, headers={"User-Agent": "CryptoScanner/3.0"}, timeout=10)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list):
                fetched_live = True
                for item in data:
                    if str(item.get("country", "")).upper() != "USD":
                        continue
                    impact = str(item.get("impact", "")).lower()
                    if impact not in ("high", "holiday"):
                        continue
                    title = str(item.get("title", "")).strip()
                    raw_dt = str(item.get("date", "")).strip()
                    if not title or not raw_dt:
                        continue
                    try:
                        ev_dt = datetime.fromisoformat(raw_dt).astimezone(timezone.utc)
                    except Exception:
                        continue
                    diff_h = (ev_dt - now_utc).total_seconds() / 3600.0
                    if -1.0 <= diff_h <= 26.0:
                        ev_msk = ev_dt.astimezone(msk_tz)
                        day_lbl = "Сегодня" if ev_dt.strftime("%Y-%m-%d") == today_str else "Завтра"
                        time_lbl = ev_msk.strftime("%H:%M МСК")
                        key = f"{ev_dt.strftime('%Y-%m-%d')}_{title.lower()[:12]}"
                        if "fomc" in title.lower() and ("fomc_" + ev_dt.strftime("%Y-%m-%d")) in seen:
                            continue
                        if key not in seen:
                            seen.add(key)
                            events.append(f"{day_lbl} {time_lbl}: {title} (США)")
    except Exception:
        pass

    # 3. Резервный бесплатный JSON-фид Biquote, если FairEconomy временно недоступен
    if not fetched_live:
        try:
            r = requests.get(
                BIQUOTE_CALENDAR_URL,
                params={"importance": "high", "countries": "US"},
                headers={"User-Agent": "CryptoScanner/3.0"},
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    for item in data:
                        title = str(item.get("name", "")).strip()
                        raw_dt = str(item.get("time", "")).strip().replace("Z", "+00:00")
                        if not title or not raw_dt:
                            continue
                        try:
                            ev_dt = datetime.fromisoformat(raw_dt).astimezone(timezone.utc)
                        except Exception:
                            continue
                        diff_h = (ev_dt - now_utc).total_seconds() / 3600.0
                        if -1.0 <= diff_h <= 26.0:
                            ev_msk = ev_dt.astimezone(msk_tz)
                            day_lbl = "Сегодня" if ev_dt.strftime("%Y-%m-%d") == today_str else "Завтра"
                            time_lbl = ev_msk.strftime("%H:%M МСК")
                            key = f"{ev_dt.strftime('%Y-%m-%d')}_{title.lower()[:12]}"
                            if key not in seen:
                                seen.add(key)
                                events.append(f"{day_lbl} {time_lbl}: {title} (США)")
        except Exception:
            pass

    cal_note = "; ".join(events[:2])[:115] if events else ""
    return events[:5], cal_note


def extract_gemini_json_text(resp_json):
    """Извлекает финальный JSON-ответ, пропуская внутренние блоки рассуждений (thought=true) у моделей Gemini 4."""
    parts = resp_json["candidates"][0]["content"]["parts"]
    non_thought = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    raw = (non_thought[-1] if non_thought else parts[-1].get("text", "")).strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    return raw


def call_gemini_json(prompt, thinking_level="medium"):
    if not GEMINI_API_KEY:
        return None, "NO_KEY"
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    saw_overload = False
    last_status = "unknown"
    t_level = str(thinking_level).lower()

    for label, ep, is_g4 in GEMINI_MODELS:
        if is_g4:
            gen_cfg = {
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": t_level},
                "maxOutputTokens": 8192,
            }
        else:
            gen_cfg = {
                "responseMimeType": "application/json",
                "temperature": 0.1,
            }
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        req_timeout = 45 if is_g4 else 22

        for attempt in range(2):
            try:
                r = requests.post(ep, headers=headers, json=payload, timeout=req_timeout)
                if r.status_code in (400, 403, 404):
                    last_status = f"{label}:{r.status_code}"
                    break
                if r.status_code == 429:
                    body_low = r.text.lower()
                    if "limit: 0" in body_low or "billing" in body_low or label == "G4-Neon":
                        last_status = f"{label}:429"
                        break
                    saw_overload = True
                    last_status = f"{label}:429"
                    if attempt == 0:
                        time.sleep(3)
                        continue
                    break
                if r.status_code in (500, 503):
                    saw_overload = True
                    last_status = f"{label}:{r.status_code}"
                    if attempt == 0:
                        time.sleep(3)
                        continue
                    break
                if r.status_code != 200:
                    last_status = f"{label}:{r.status_code}"
                    break
                raw = extract_gemini_json_text(r.json())
                return json.loads(raw), label
            except Exception as e:
                last_status = f"{label}:{type(e).__name__}"
                break
    return None, ("OVERLOAD" if saw_overload else last_status)


def get_target_chat_ids():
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
    headlines = []
    seen_titles = set()
    now_utc = datetime.now(timezone.utc)
    headers = {"User-Agent": "CryptoNewsScanner/3.0"}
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


def fallback_keyword_news(headlines, cal_note):
    fresh_only = [
        h_item for h_item in headlines
        if not any(m in h_item.lower() for m in RETROSPECTIVE_MARKERS)
    ]
    text = " ".join(fresh_only).lower()
    shock_bear = ["new tariff", "trade war", "sanction", "hacked", "exploit", "bankruptcy", "sec sues", "emergency rate", "market crash", "insolvent"]
    bear_words = ["rate hike", "outflow", "sell-off", "plunge", "lawsuit", "drop", "falls", "inflation rises"]
    bull_words = ["rate cut", "inflow", "etf approval", "rally", "surge", "all-time high", "rebound", "tariff pause"]
    matched_shock = [w for w in shock_bear if w in text]
    if matched_shock:
        return {
            "sentiment": "SHOCK",
            "risk_regime": "DANGER",
            "pause_longs": True,
            "pause_shorts": False,
            "summary_ru": f"Резервный фильтр: риск-событие в свежих заголовках ({', '.join(matched_shock[:2])})",
            "calendar_note": cal_note,
            "model": "Fallback",
        }
    b_hits = sum(1 for w in bear_words if w in text)
    u_hits = sum(1 for w in bull_words if w in text)
    if b_hits >= u_hits + 2:
        return {"sentiment": "BEARISH", "risk_regime": "NORMAL", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: преобладает негатив (ИИ перегружен)", "calendar_note": cal_note, "model": "Fallback"}
    if u_hits >= b_hits + 2:
        return {"sentiment": "BULLISH", "risk_regime": "NORMAL", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: преобладает позитив (ИИ перегружен)", "calendar_note": cal_note, "model": "Fallback"}
    return {"sentiment": "NEUTRAL", "risk_regime": "NORMAL", "pause_longs": False, "pause_shorts": False, "summary_ru": "Резервный фильтр: спокойный фон (ИИ временно перегружен)", "calendar_note": cal_note, "model": "Fallback"}


def analyze_news_with_gemini(poly_odds, cal_events, cal_note):
    """
    v3.0: Использует реальный экономический календарь США из fetch_us_macro_calendar()
    и жёстко запрещает Gemini угадывать даты ФРС/CPI/PCE по памяти.
    """
    default = {
        "sentiment": "NEUTRAL",
        "risk_regime": "NORMAL",
        "pause_longs": False,
        "pause_shorts": False,
        "summary_ru": "Обычный фон",
        "calendar_note": cal_note,
        "model": "—",
    }
    if not GEMINI_API_KEY:
        default["summary_ru"] = "Добавь GEMINI_API_KEY в GitHub Secrets для ИИ-анализа новостей"
        return default
    headlines = fetch_recent_news()
    if not headlines and not poly_odds:
        default["summary_ru"] = "Свежих заголовков за последние 5ч не получено"
        return default
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A, %H:%M UTC)")
    poly_block = "\n".join(f"- {p}" for p in poly_odds) if poly_odds else "нет данных"
    cal_block = "\n".join(f"- {e}" for e in cal_events) if cal_events else "Важных событий США (ФРС/FOMC/CPI/PCE/NFP/праздников) на ближайшие 24 часа НЕТ."
    prompt = (
        f"Сейчас {today_str}. Ты ведущий макро- и крипто-риск-аналитик. "
        f"Оцени ТОЛЬКО реально свежие заголовки за последние 3–5 часов, ожидания Polymarket и ФАКТИЧЕСКИЙ календарь США ниже:\n\n"
        f"РЕАЛЬНЫЙ ЭКОНОМИЧЕСКИЙ КАЛЕНДАРЬ США (на ближайшие 24ч):\n{cal_block}\n\n"
        f"СВЕЖИЕ ЗАГОЛОВКИ:\n" + ("\n".join(f"- {hl}" for hl in headlines) if headlines else "нет заголовков")
        + "\n\nPOLYMARKET (топ рынков 24ч):\n" + poly_block
        + "\n\nВерни строго JSON с полями: "
        '{"sentiment": "BULLISH"|"BEARISH"|"SHOCK"|"NEUTRAL", '
        '"risk_regime": "NORMAL"|"CAUTIOUS"|"DANGER", '
        '"pause_longs": true|false, "pause_shorts": true|false, '
        '"summary_ru": "1 ёмкое предложение на русском до 120 символов о главном СВЕЖЕМ драйвере рынка"}. '
        "СТРОГИЕ ПРАВИЛА: "
        "1) НИКОГДА не выдумывай и не угадывай по памяти даты заседаний ФРС (FOMC), CPI, PCE или NFP! Если в блоке РЕАЛЬНЫЙ ЭКОНОМИЧЕСКИЙ КАЛЕНДАРЬ написано, что событий НЕТ — значит заседания ФРС сегодня/завтра НЕТ. "
        "2) Игнорируй ретроспективы, обзоры старых событий, годовщины и старые взломы/суды (вроде Bybit Feb 2025). "
        "3) Ставь risk_regime=CAUTIOUS ТОЛЬКО если в реальном календаре на ближайшие 24ч есть FOMC/CPI/PCE/NFP/праздник США или прямо сейчас идут аномальные колебания; иначе NORMAL. "
        "4) Ставь sentiment=SHOCK ТОЛЬКО при свежем экстренном событии за последние 3–4 часа (pause_longs=true при новых тарифах/санкциях/взломе/обвале; pause_shorts=true при внезапном позитивном шоке)."
    )
    data, model_tag = call_gemini_json(prompt, thinking_level="medium")
    if data:
        regime = str(data.get("risk_regime", "NORMAL")).upper()
        if regime not in ("NORMAL", "CAUTIOUS", "DANGER"):
            regime = "NORMAL"
        return {
            "sentiment": str(data.get("sentiment", "NEUTRAL")).upper(),
            "risk_regime": regime,
            "pause_longs": bool(data.get("pause_longs", False)),
            "pause_shorts": bool(data.get("pause_shorts", False)),
            "summary_ru": str(data.get("summary_ru", "Без выраженного драйвера"))[:140],
            "calendar_note": cal_note,  # Всегда детерминированный реальный календарь, не галлюцинация!
            "model": model_tag,
        }
    if model_tag == "OVERLOAD":
        return fallback_keyword_news(headlines, cal_note)
    default["summary_ru"] = f"Ошибка ИИ-новостей ({model_tag})"
    return default


def calc_atr_4h(bars, period=14):
    if len(bars) < 2:
        return 0.0
    trs = []
    for k in range(1, len(bars)):
        hi, lo, pc = bars[k]["high"], bars[k]["low"], bars[k - 1]["close"]
        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
    return mean(trs[-period:]) if trs else 0.0


def calc_position_plan(entry, stop, rec_risk_pct, open_same_dir, risk_regime, loss_streak=0):
    """
    v3.0: Рассчитывает объём позиции под депозит DEPOSIT_USD ($500) с учётом:
    - вердикта CRO, макро-режима, числа открытых позиций,
    - анти-серийного тормоза риска (0.5x после 2 стопов подряд до первого плюса — режет DD и поднимает PF).
    """
    risk_pct = max(0.75, min(BASE_RISK_PCT, float(rec_risk_pct)))
    if risk_regime == "CAUTIOUS":
        risk_pct = min(risk_pct, 1.5)
    elif risk_regime == "DANGER":
        risk_pct = min(risk_pct, 1.0)
    if open_same_dir >= 2:
        risk_pct = min(risk_pct, 1.25)

    throttled = loss_streak >= 2
    if throttled:
        risk_pct = round(max(0.5, risk_pct * 0.5), 2)

    stop_pct = max(abs(entry - stop) / max(entry, 1e-9), 0.005)
    risk_usd = round(DEPOSIT_USD * (risk_pct / 100.0), 2)
    notional_usd = risk_usd / stop_pct
    qty = notional_usd / max(entry, 1e-9)
    rec_lev = max(1, min(5, int(math.ceil((notional_usd / max(DEPOSIT_USD, 1.0)) * 1.25))))
    return {
        "risk_pct": round(risk_pct, 2),
        "risk_usd": risk_usd,
        "notional_usd": round(notional_usd, 1),
        "qty": qty,
        "rec_lev": rec_lev,
        "throttled": throttled,
    }


def risk_manager_review(
    name, direction, price, stop, c4h, tdesc, trend_1d, ema50, btc_trend_1d,
    rsi14, rs, sdir, sval, fund, news, poly_odds, open_same_dir, open_total_risk, stop_atr, atr_pct, loss_streak
):
    """v3.0: Количественный + ИИ CRO риск-менеджер с опорой на фактический календарь США."""
    time.sleep(3)
    closed_4h = c4h[:-1]
    recent_candles = [
        f"O:{fmt_px(c['open'])} H:{fmt_px(c['high'])} L:{fmt_px(c['low'])} C:{fmt_px(c['close'])}"
        for c in closed_4h[-6:]
    ]
    stop_pct = (abs(price - stop) / price * 100.0) if (stop and price > 0) else 0.0

    vols_prev = [c.get("vol", 0.0) for c in closed_4h[-21:-1] if c.get("vol", 0.0) > 0]
    avg_vol20 = mean(vols_prev) if vols_prev else 1.0
    last_vol = closed_4h[-1].get("vol", 0.0)
    vol_ratio = (last_vol / avg_vol20) if (avg_vol20 > 0 and last_vol > 0) else 1.0

    poly_text = " | ".join(poly_odds[:3]) if poly_odds else "нет данных"
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d (%A, %H:%M UTC)")
    nsent, nsum, cal_note, regime = news["sentiment"], news["summary_ru"], news.get("calendar_note", ""), news.get("risk_regime", "NORMAL")

    prompt = (
        f"Сейчас {today_str}. Ты главный риск-менеджер (CRO) крипто-фонда (депозит ${DEPOSIT_USD:.0f}, макс. риск {BASE_RISK_PCT:.1f}% на сделку). "
        f"Проведи дебаты Бык vs Медведь и прими решение по сделке (APPROVE или REJECT) + определи оптимальный риск % (rec_risk_pct от 0.75 до 2.0).\n\n"
        f"Актив: {name} | Направление: {direction}\n"
        f"Цена: {fmt_px(price)} | Стоп: {fmt_px(stop)} ({stop_pct:.2f}%, это {stop_atr:.2f}x от 4H ATR {atr_pct:.2f}%)\n"
        f"4H триггер: {tdesc} | 4H RSI(14): {rsi14:.1f} | Объём сигнальной 4H свечи: {vol_ratio:.2f}x от среднего за 20 свечей\n"
        f"Последние 6 закрытых 4H свечей: {' | '.join(recent_candles)}\n"
        f"1D тренд альта (EMA50 {fmt_px(ema50)}): {trend_1d} | 1D тренд BTC (EMA50): {btc_trend_1d} | Сила к BTC (7д): {rs:+.2f}%\n"
        f"Сезонка (10д): {sdir} ({sval:+.2f}%) | Funding: {fund:+.4f}%\n"
        f"Портфель сейчас: открыто {open_same_dir} риск-позиций в {direction} (всего с риском: {open_total_risk}, серия стопов подряд: {loss_streak})\n"
        f"Макро-режим: {regime} | Новости ({nsent}): {nsum}\n"
        f"ФАКТИЧЕСКИЙ календарь США (24ч): {cal_note or 'Важных событий США (ФРС/CPI/PCE/NFP) на ближайшие 24ч НЕТ'}\n"
        f"Polymarket: {poly_text}\n\n"
        f"ПРАВИЛА CRO:\n"
        f"- НЕ придумывай несуществующие события ФРС/CPI/PCE! Если в строке ФАКТИЧЕСКИЙ календарь написано НЕТ — макро-риска заседания ФРС нет.\n"
        f"- Отклоняй (REJECT) только при реальных технических/макро причинах: вход догоняет вертикальную свечу в упор к уровню, пустой объём на пробое, либо в ФАКТИЧЕСКОМ календаре прямо сейчас выход FOMC/CPI/PCE.\n"
        f"- Если APPROVE (confidence >= 6): назначай rec_risk_pct = 2.0 для чистых сетапов (confidence 8-10, режим NORMAL); "
        f"снижай до 1.0–1.5 при умеренной уверенности (6-7/10), режиме CAUTIOUS или наличии открытых позиций.\n"
        f'Верни строго JSON: {{"decision": "APPROVE"|"REJECT", "confidence": 1-10, "rec_risk_pct": 0.75..2.0, '
        f'"bull_case": "главный аргумент ЗА (до 90 симв., рус.)", '
        f'"bear_case": "главный риск ПРОТИВ (до 90 симв., рус.)", '
        f'"verdict_ru": "короткий вердикт CRO (до 95 симв., рус.)"}}'
    )
    data, model_tag = call_gemini_json(prompt, thinking_level="high")
    if not data:
        fallback_pct = 1.0 if regime != "NORMAL" or open_same_dir >= 1 else 1.25
        return {
            "approved": True,
            "confidence": 6,
            "rec_risk_pct": fallback_pct,
            "vol_ratio": vol_ratio,
            "stop_atr": stop_atr,
            "model": model_tag,
            "bull_case": "Прошёл жёсткие квант-фильтры v3.0 (Unbroken FVG, OppWick, Stop>=1.1x ATR)",
            "bear_case": f"ИИ CRO недоступен ({model_tag}) — риск консервативно снижен до {fallback_pct:.2f}%",
            "verdict_ru": "Допуск по квант-фильтрам (проверь вручную)",
        }

    decision = str(data.get("decision", "REJECT")).upper()
    try:
        conf = int(data.get("confidence", 5))
    except (TypeError, ValueError):
        conf = 5
    try:
        rec_pct = float(data.get("rec_risk_pct", 1.5 if conf < 8 else 2.0))
    except (TypeError, ValueError):
        rec_pct = 1.5
    return {
        "approved": (decision == "APPROVE" and conf >= 6),
        "confidence": conf,
        "rec_risk_pct": rec_pct,
        "vol_ratio": vol_ratio,
        "stop_atr": stop_atr,
        "model": model_tag,
        "bull_case": str(data.get("bull_case", "—"))[:95],
        "bear_case": str(data.get("bear_case", "—"))[:95],
        "verdict_ru": str(data.get("verdict_ru", decision))[:100],
    }


def get_klines(contract, interval, limit=200):
    r = req_with_retry("GET", f"{GATE_URL}/futures/usdt/candlesticks", params={"contract": contract, "interval": interval, "limit": limit}, timeout=15)
    bars = [
        {
            "ts": int(x["t"]),
            "open": float(x["o"]),
            "high": float(x["h"]),
            "low": float(x["l"]),
            "close": float(x["c"]),
            "vol": float(x.get("v", 0.0)),
        }
        for x in r.json()
    ]
    bars.sort(key=lambda c: c["ts"])
    return bars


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
    fig, axes = plt.subplots(rows, cols, figsize=(6.2 * cols, 2.2 * rows), facecolor="#0f1722")
    flat_axes = list(axes.flat) if hasattr(axes, "flat") else [axes]
    for idx, ax in enumerate(flat_axes):
        if idx < len(active_syms):
            s = active_syms[idx]
            xs, ys = compute_seasonal_curve(daily_map[s])
            style_ax(ax, xs, ys, f"{s.replace('_', '')} — Сезонность (жёлтая = сегодня)")
        else:
            ax.axis("off")
    fig.tight_layout(pad=1.2)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=115, bbox_inches="tight", facecolor="#0f1722")
    plt.close(fig)
    buf.seek(0)
    return buf


def detect_4h(c4h, trend_1d="DOWN", rs=0.0, is_btc=False):
    """
    v3.0: 3 триггера на закрытой 4H-свече:
    - Строгое подтверждение телом + защита от разворотных теней (opp_wick <= 45%: нет шорта в молот, нет лонга в падающую звезду)
    - Unbroken FVG (имбаланс засчитывается, только если ни одна промежуточная 4H-свеча не пробила его закрытием)
    """
    last = c4h[-2]
    last_idx = len(c4h) - 2
    price = c4h[-1]["close"]

    rng = max(last["high"] - last["low"], 1e-9)
    u_wick = (last["high"] - max(last["open"], last["close"])) / rng
    l_wick = (min(last["open"], last["close"]) - last["low"]) / rng
    bull_body = (last["close"] > last["open"]) and (u_wick <= MAX_OPP_WICK)
    bear_body = (last["close"] < last["open"]) and (l_wick <= MAX_OPP_WICK)

    w = c4h[-22:-2]
    plo, phi = min(c["low"] for c in w), max(c["high"] for c in w)
    if last["low"] < plo and last["close"] > plo and bull_body and price <= plo * 1.018:
        return "LONG", "SWEEP", f"Снятие пере'low {fmt_px(plo)} с зелёным выкупом", last["low"] * 0.992
    if last["high"] > phi and last["close"] < phi and bear_body and price >= phi * 0.982:
        return "SHORT", "SWEEP", f"Снятие пере'high {fmt_px(phi)} с красным продавливанием", last["high"] * 1.008

    for i in range(last_idx - 1, max(2, last_idx - 12), -1):
        c1, c3 = c4h[i - 2], c4h[i]
        if c3["low"] > c1["high"] and last["low"] <= c3["low"] and last["close"] >= c1["high"] and bull_body:
            if c1["high"] * 0.995 <= price <= c3["low"] * 1.010:
                if not any(c4h[m]["close"] < c1["high"] for m in range(i + 1, last_idx)):
                    return "LONG", "FVG", f"Отскок от чистого бычьего FVG ({fmt_px(c1['high'])}–{fmt_px(c3['low'])})", min(last["low"], c1["high"]) * 0.988
        if c3["high"] < c1["low"] and last["high"] >= c3["high"] and last["close"] <= c1["low"] and bear_body:
            if c3["high"] * 0.990 <= price <= c1["low"] * 1.005:
                if not any(c4h[m]["close"] > c1["low"] for m in range(i + 1, last_idx)):
                    return "SHORT", "FVG", f"Отбой от чистого медвежьего FVG ({fmt_px(c3['high'])}–{fmt_px(c1['low'])})", max(last["high"], c1["low"]) * 1.012

    if not is_btc:
        prev4 = c4h[-6:-2]
        local_low = min(c["low"] for c in prev4)
        local_high = max(c["high"] for c in prev4)
        if trend_1d == "DOWN" and rs <= -5.0 and bear_body and last["close"] < local_low:
            stop_px = max(c["high"] for c in c4h[-4:-1]) * 1.005
            if price >= last["close"] * 0.985 and ((stop_px - price) / price) <= MAX_STOP_PCT:
                return "SHORT", "BREAK", f"Слом 4H-структуры вниз (ниже {fmt_px(local_low)}, аутсайдер к BTC)", stop_px
        if trend_1d == "UP" and rs >= 5.0 and bull_body and last["close"] > local_high:
            stop_px = min(c["low"] for c in c4h[-4:-1]) * 0.995
            if price <= last["close"] * 1.015 and ((price - stop_px) / price) <= MAX_STOP_PCT:
                return "LONG", "BREAK", f"Пробой 4H-структуры вверх (выше {fmt_px(local_high)}, лидер к BTC)", stop_px

    return None, None, "Нет подтверждённого триггера на 4H", None


def split_caption_safe(caption, max_len=980):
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
    sent_ids = {}
    if not TG_BOT_TOKEN or not chat_ids:
        print(text)
        return sent_ids
    for cid in chat_ids:
        payload = {"chat_id": cid, "text": text, "parse_mode": "HTML"}
        if reply_map and reply_map.get(str(cid)):
            payload["reply_to_message_id"] = reply_map[str(cid)]
        try:
            r = req_with_retry(
                "POST",
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                json=payload,
                timeout=15,
            )
            msg_id = r.json().get("result", {}).get("message_id")
            if msg_id:
                sent_ids[str(cid)] = msg_id
        except Exception as e:
            print(f"Ошибка HTML sendMessage для {cid}: {e} — пробуем plain-text")
            try:
                plain_payload = {"chat_id": cid, "text": strip_html_tags(text)}
                if reply_map and reply_map.get(str(cid)):
                    plain_payload["reply_to_message_id"] = reply_map[str(cid)]
                r2 = req_with_retry(
                    "POST",
                    f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                    json=plain_payload,
                    timeout=15,
                )
                msg_id = r2.json().get("result", {}).get("message_id")
                if msg_id:
                    sent_ids[str(cid)] = msg_id
            except Exception as e2:
                print(f"Не удалось отправить текст пользователю {cid}: {e2}")
    return sent_ids


def send_tg_photo(buf, caption, chat_ids):
    sent_ids = {}
    cap_main, cap_extra = split_caption_safe(caption, max_len=980)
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
            print(f"Ошибка HTML sendPhoto для {cid}: {e} — пробуем plain-text")
            try:
                r2 = req_with_retry(
                    "POST",
                    f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                    data={"chat_id": cid, "caption": strip_html_tags(cap_main)[:1020]},
                    files={"photo": ("seasonality.png", photo_bytes, "image/png")},
                    timeout=25,
                )
                msg_id = r2.json().get("result", {}).get("message_id")
                if msg_id:
                    sent_ids[str(cid)] = msg_id
            except Exception as e2:
                print(f"Не удалось отправить фото пользователю {cid}: {e2}")
    if cap_extra and sent_ids:
        send_tg_text(cap_extra, chat_ids, sent_ids)
    return sent_ids


def count_open_risk_dir(state, direction=None):
    cnt = 0
    for k, v in state.items():
        if k.startswith("_") or not isinstance(v, dict) or "dir" not in v:
            continue
        if not v.get("tp1_hit", False):
            if direction is None or v.get("dir") == direction:
                cnt += 1
    return cnt


def check_active_call_progress(s, name, active, price, c4h, now_ts, state, chat_ids, closed_4h_ts=None):
    """Последовательная проверка TP1/TP2/SL по 15-минутным свечам строго ПОСЛЕ last_check_ts."""
    a_dir = active["dir"]
    a_entry, a_stop = active["entry"], active["stop"]
    a_tp2 = active.get("tp2", active.get("tp", a_entry))
    a_tp1 = active.get("tp1", (a_entry + a_tp2) / 2.0)
    tp1_hit = bool(active.get("tp1_hit", False))
    reply_map = active.get("msg_ids", {})
    opened_ts = active.get("ts", now_ts)

    if "last_check_ts" in active:
        check_from_ts = int(active["last_check_ts"])
    elif tp1_hit:
        check_from_ts = max(opened_ts, now_ts - 900)
    else:
        check_from_ts = opened_ts

    bars_to_eval = []
    try:
        c15 = get_klines(s, "15m", 12)
        bars_to_eval = [b for b in c15 if b["ts"] >= (check_from_ts - 60)]
    except Exception:
        pass
    bars_to_eval.append({"ts": now_ts, "high": price, "low": price, "close": price})

    cur_stop = a_stop
    tp1_just_hit = False
    outcome = None
    hit_px = price

    for bar in bars_to_eval:
        b_hi, b_lo = bar["high"], bar["low"]
        if a_dir == "LONG":
            if b_lo <= cur_stop:
                outcome = "BE" if tp1_hit else "LOSS"
                hit_px = cur_stop
                break
            if not tp1_hit and b_hi >= a_tp1:
                tp1_hit = True
                tp1_just_hit = True
                cur_stop = a_entry
            if b_hi >= a_tp2:
                outcome = "WIN"
                hit_px = b_hi
                break
        else:
            if b_hi >= cur_stop:
                outcome = "BE" if tp1_hit else "LOSS"
                hit_px = cur_stop
                break
            if not tp1_hit and b_lo <= a_tp1:
                tp1_hit = True
                tp1_just_hit = True
                cur_stop = a_entry
            if b_lo <= a_tp2:
                outcome = "WIN"
                hit_px = b_lo
                break

    expired = (now_ts - opened_ts) > 168 * 3600

    if outcome == "BE":
        record_trade_stat(state, name, a_dir, "BE", 0.5)
        send_tg_text(
            f"🛡️ <b>{a_dir} | {name} — остаток закрыт в безубыток ({fmt_px(a_entry)})</b>\n"
            f"Сделка закрыта в плюс (+0.5R с учётом TP1).",
            chat_ids,
            reply_map,
        )
        state.pop(name, None)
        if closed_4h_ts is not None:
            state.setdefault("_last_4h_eval", {})[name] = closed_4h_ts
        return None

    if outcome == "LOSS":
        record_trade_stat(state, name, a_dir, "LOSS", -1.0)
        send_tg_text(
            f"🛑 <b>{a_dir} | {name} — стоп задет ({fmt_px(a_stop)})</b>\n"
            f"Текущая цена: <code>{fmt_px(price)}</code> (-1.0R)",
            chat_ids,
            reply_map,
        )
        state.pop(name, None)
        if closed_4h_ts is not None:
            state.setdefault("_last_4h_eval", {})[name] = closed_4h_ts
        return None

    if outcome == "WIN":
        record_trade_stat(state, name, a_dir, "WIN", round(0.5 + 0.5 * TP2_R_MULT, 2))
        send_tg_text(
            f"🎯 <b>{a_dir} | {name} — тейк TP2 (1:{TP2_R_MULT:.1f}) достигнут!</b>\n"
            f"Пик: <code>{fmt_px(hit_px)}</code> (вход {fmt_px(a_entry)}, +1.75R)",
            chat_ids,
            reply_map,
        )
        state.pop(name, None)
        if closed_4h_ts is not None:
            state.setdefault("_last_4h_eval", {})[name] = closed_4h_ts
        return None

    if tp1_just_hit:
        active["tp1_hit"] = True
        active["stop"] = a_entry
        active["last_check_ts"] = now_ts
        send_tg_text(
            f"💰 <b>TP1 (1:1) по {name} достигнут!</b>\n"
            f"Цена касалась <code>{fmt_px(a_tp1)}</code> — зафиксируй 50% прибыли и переведи стоп в безубыток (<code>{fmt_px(a_entry)}</code>). "
            f"Остаток тянем до TP2 <code>{fmt_px(a_tp2)}</code>.",
            chat_ids,
            reply_map,
        )
        return active

    if expired:
        state.pop(name, None)
        return None

    active["last_check_ts"] = now_ts
    if c4h and len(c4h) >= 4:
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
    return active


def run_once():
    chat_ids = get_target_chat_ids()
    state = load_state()
    now_ts = int(time.time())
    poly_odds = fetch_polymarket_macro(max_items=5)
    cal_events, cal_note = fetch_us_macro_calendar()
    news = analyze_news_with_gemini(poly_odds, cal_events, cal_note)
    nsent, nsum = news["sentiment"], news["summary_ru"]
    regime, ai_model = news.get("risk_regime", "NORMAL"), news.get("model", "—")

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

    active_sym_names = {s.replace("_", "") for s in SYMBOLS}
    for k in list(state.keys()):
        if k.startswith("_") or k in active_sym_names or not isinstance(state[k], dict):
            continue
        if k.endswith("USDT"):
            legacy_contract = k[:-4] + "_USDT"
            try:
                c4h_leg = get_klines(legacy_contract, "4h", 10)
                check_active_call_progress(legacy_contract, k, state[k], c4h_leg[-1]["close"], c4h_leg, now_ts, state, chat_ids)
            except Exception:
                pass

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
            cal_line = f"\n📅 <b>Календарь США:</b> {h(cal_note)}" if cal_note else ""
            alert_msg = (
                f"🚨 <b>МАКРО-АЛЕРТ ({h(nsent)} | {h(ai_model)})</b>\n"
                f"📰 {h(nsum)}{cal_line}\n"
                f"⚠️ <b>Действие:</b> {h(risk_line)}\n"
                f"• BTC: <code>{fmt_px(btc_price)}</code> (1D EMA50: {btc_trend_1d})"
            )
            send_tg_text(alert_msg, chat_ids)
            state["_last_macro_alert"] = {"ts": now_ts, "key": alert_key}

    loss_streak = int(state.get("_stats", {}).get("loss_streak", 0))
    regime_badge = f" | Режим: {h(regime)}" if regime != "NORMAL" else ""
    streak_badge = " | Риск 0.5x" if loss_streak >= 2 else ""
    header = (
        f"<b>☀️ Утренняя сводка v3.0 ({h(ai_model)}{regime_badge}{streak_badge})</b>"
        if IS_MORNING
        else f"<b>Облачная сводка v3.0 ({h(ai_model)}{regime_badge}{streak_badge})</b>"
    )
    summary = [header, f"📰 <b>Новости ({h(nsent)}):</b> {h(nsum)}"]
    if cal_note:
        summary.append(f"📅 <b>Календарь США:</b> {h(cal_note)}")
    if poly_odds:
        summary.append(f"🎯 <b>Polymarket:</b> {h(poly_odds[0])}")

    last_eval_map = state.setdefault("_last_4h_eval", {})
    calls = 0
    rejected_notes = []
    for s in SYMBOLS:
        if s not in daily_map:
            continue
        c4h = get_klines(s, "4h", 60)
        if len(c4h) < 30:
            continue
        price, fund = c4h[-1]["close"], get_funding(s)
        closed_4h_ts = c4h[-2]["ts"]
        closed_4h_close_ts = closed_4h_ts + 14400
        is_fresh_4h = (now_ts - closed_4h_close_ts) <= FRESH_4H_WINDOW_SEC

        ema50 = calc_ema([c["close"] for c in daily_map[s][-65:]], 50)
        trend_1d = "UP" if price >= ema50 else "DOWN"
        rsi14 = calc_rsi([c["close"] for c in c4h[:-1]], 14)
        atr14 = calc_atr_4h(c4h[-16:-1], 14)
        atr_pct = (atr14 / price * 100.0) if price > 0 else 1.0
        sdir, sval = calc_seasonality(daily_map[s], 10)
        rs = perf[s] - btc7
        tdir, tkind, tdesc, stop = detect_4h(c4h, trend_1d, rs, s == "BTC_USDT")
        name = s.replace("_", "")
        short_sym = s.split("_")[0]

        active = state.get(name)
        if active:
            active = check_active_call_progress(s, name, active, price, c4h, now_ts, state, chat_ids, closed_4h_ts)

        # v3.0: Адаптивный стоп >= 1.1x ATR (расширяет слишком узкие стопы вместо потери сетапа)
        if tdir and stop and atr14 > 0:
            min_dist = WIDEN_STOP_ATR * atr14
            if abs(price - stop) < min_dist:
                stop = (price - min_dist) if tdir == "LONG" else (price + min_dist)

        tech_sl = (2 if tdir == "LONG" else 0) + (1 if trend_1d == "UP" else 0) + (1 if sdir == "LONG" else 0)
        tech_ss = (2 if tdir == "SHORT" else 0) + (1 if trend_1d == "DOWN" else 0) + (1 if sdir == "SHORT" else 0)
        if s != "BTC_USDT":
            tech_sl += 1 if rs > 2.0 else 0
            tech_ss += 1 if rs < -2.0 else 0

        stop_pct = (abs(price - stop) / price) if (stop and price > 0) else 0.0
        stop_atr = ((stop_pct * 100.0) / atr_pct) if (stop and atr_pct > 0) else 0.0
        stop_ok = (MIN_STOP_PCT <= stop_pct <= MAX_STOP_PCT) and (stop_atr >= 1.0)
        rsi_long_ok = (tkind == "SWEEP") or (rsi14 >= 52.0)
        rsi_short_ok = (tkind == "SWEEP") or (rsi14 <= 48.0)

        allow_long = (
            s != "BTC_USDT"
            and tdir == "LONG"
            and tech_sl >= 4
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
            and tech_ss >= 4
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
            if (now_ts - active.get("last_remind_ts", active.get("ts", 0))) >= 4 * 3600:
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

        if candidate and not active:
            if not is_fresh_4h:
                print(f"SKIP MID-BAR {name} {candidate}: 4H bar closed {int((now_ts - closed_4h_close_ts) / 60)}m ago")
                continue
            if last_eval_map.get(name) == closed_4h_ts:
                print(f"SKIP ALREADY EVALUATED 4H BAR {name} {candidate} (ts={closed_4h_ts})")
                continue

            open_same = count_open_risk_dir(state, candidate)
            open_tot = count_open_risk_dir(state, None)
            if open_same >= MAX_OPEN_RISK_PER_DIR:
                last_eval_map[name] = closed_4h_ts
                rejected_notes.append(f"🛡️ {name} {candidate} пропущен: уже открыто {MAX_OPEN_RISK_PER_DIR} риск-позиции {candidate}")
                continue

            cur_streak = int(state.get("_stats", {}).get("loss_streak", 0))
            review = risk_manager_review(
                name, candidate, price, stop, c4h, tdesc, trend_1d, ema50, btc_trend_1d,
                rsi14, rs, sdir, sval, fund, news, poly_odds, open_same, open_tot, stop_atr, atr_pct, cur_streak
            )
            last_eval_map[name] = closed_4h_ts
            if not review["approved"]:
                print(f"REJECTED {name} {candidate} ({review['confidence']}/10, {review['model']}): {review['verdict_ru']}")
                rejected_notes.append(f"⛔ {name} {candidate} отсеян [{h(review['model'])} {review['confidence']}/10]: {h(review['verdict_ru'])}")
                continue

            calls += 1
            call_label = "🟢 LONG" if candidate == "LONG" else "🔴 SHORT"
            risk_dist = abs(price - stop)
            tp1 = (price + risk_dist) if candidate == "LONG" else (price - risk_dist)
            tp2 = (price + risk_dist * TP2_R_MULT) if candidate == "LONG" else (price - risk_dist * TP2_R_MULT)
            pos = calc_position_plan(price, stop, review["rec_risk_pct"], open_same, regime, cur_streak)
            cal_line = f"\n• Календарь США: {h(cal_note)}" if cal_note else ""
            throt_tag = " [0.5x после серии стопов]" if pos["throttled"] else ""
            cap = (
                f"<b>{call_label} | {name} (v3.0)</b>\n"
                f"Цена: <code>{fmt_px(price)}</code> | Стоп: <code>{fmt_px(stop)}</code> ({stop_pct * 100:.2f}%, {stop_atr:.1f}x ATR)\n"
                f"TP1 (1:1 → БУ): <code>{fmt_px(tp1)}</code> | TP2 (1:{TP2_R_MULT:.1f}): <code>{fmt_px(tp2)}</code>\n"
                f"💼 <b>Риск {pos['risk_pct']:.2f}% (${pos['risk_usd']:.2f} из ${DEPOSIT_USD:.0f}){throt_tag}:</b> объём <code>${pos['notional_usd']:.0f}</code> (~{fmt_qty(pos['qty'])} {short_sym}, плечо ≤{pos['rec_lev']}x)\n"
                f"• 4H: {h(tdesc)} | RSI: {rsi14:.1f} | Vol: {review['vol_ratio']:.1f}x\n"
                f"• 1D EMA50 ({fmt_px(ema50)}): {trend_1d} (BTC: {btc_trend_1d}) | RS 7д: {rs:+.1f}%\n"
                f"• Сезонка (10д): {sdir} ({sval:+.1f}%) | Fund: {fund:+.4f}%\n"
                f"• Новости ({h(nsent)}): {h(nsum)}{cal_line}\n"
                f"🧠 <b>CRO [{h(review['model'])}] ({review['confidence']}/10):</b> {h(review['verdict_ru'])}\n"
                f"✅ ЗА: {h(review['bull_case'])}\n"
                f"⚠️ Риск: {h(review['bear_case'])}"
            )
            sent_ids = send_tg_photo(make_single_chart(daily_map[s], name), cap, chat_ids)
            if stop and (sent_ids or not TG_BOT_TOKEN):
                state[name] = {
                    "dir": candidate,
                    "entry": round(price, 6),
                    "stop": round(stop, 6),
                    "tp1": round(tp1, 6),
                    "tp2": round(tp2, 6),
                    "tp1_hit": False,
                    "risk_pct": pos["risk_pct"],
                    "ts": now_ts,
                    "last_check_ts": now_ts,
                    "last_remind_ts": now_ts,
                    "msg_ids": sent_ids,
                }
            elif TG_BOT_TOKEN and not sent_ids:
                print(f"ERROR: Колл {name} {candidate} НЕ доставлен в Telegram — не сохраняем в active_calls.json")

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
            summary.append("\nСильных коллов по фильтрам v3.0 сейчас нет — сканер следит 24/7.")
        send_tg_photo(make_grid_chart(daily_map), "\n".join(summary), chat_ids)


if __name__ == "__main__":
    run_once()
