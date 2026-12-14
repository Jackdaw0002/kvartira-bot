"""
Мониторинг аренды квартир на Kufar -> жёсткие фильтры -> Gemini -> Telegram.
Запускается по расписанию в GitHub Actions (см. .github/workflows/monitor.yml).
"""
import html
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ================== НАСТРОЙКИ ПОИСКА ==================
# Гомель, долгосрочная аренда, 1-2 комнаты, сначала новые.
# В запросе фильтр по цене до 180$ — это с запасом больше 500 р.,
# точный фильтр в рублях делает код ниже (MAX_PRICE_BYN).
# Если Kufar вернёт ошибку или 0 объявлений, вставьте сюда URL запроса,
# который видно в DevTools (F12 -> Network) на странице поиска kufar.by,
# или задайте его в переменной KUFAR_URL.
KUFAR_URL = os.environ.get("KUFAR_URL") or (
    "https://api.kufar.by/search-api/v2/search/rendered-paginated"
    "?cat=1010&cur=USD&gtsy=country-belarus~province-gomelskaja_oblast~locality-gomel"
    "&lang=ru&prc=r%3A0%2C180&rms=v.or%3A1%2C2&size=30&sort=lst.d&typ=let"
)

MAX_PRICE_BYN = float(os.environ.get("MAX_PRICE_BYN") or 500)  # не дороже, руб/мес
MIN_PRICE_BYN = float(os.environ.get("MIN_PRICE_BYN") or 150)  # дешевле — койко-места
USD_TO_BYN = float(os.environ.get("USD_TO_BYN") or 2.95)  # если Kufar не даст цену в руб.
MAX_CENTER_KM = float(os.environ.get("MAX_CENTER_KM") or 5)  # дальше от центра = окраина
ROOMS = {1, 2}

TARGET_NAME = "2 корпуса ГГУ (ул. Кирова)"
TARGET_LAT = float(os.environ.get("TARGET_LAT") or 0)   # координаты корпуса
TARGET_LON = float(os.environ.get("TARGET_LON") or 0)
MAX_DISTANCE_KM = float(os.environ.get("MAX_DISTANCE_KM") or 0)  # 0 = не фильтровать

# ================== СЕКРЕТЫ ==================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-flash-latest"
DEBUG = bool(os.environ.get("DEBUG"))

SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_LIMIT = 3000
MINSK_TZ = timezone(timedelta(hours=3))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
}

GEMINI_PROMPT = """Ты помогаешь искать квартиру в долгосрочную аренду в Гомеле.
Для каждого объявления из списка реши, подходит ли оно.

ОТКЛОНИ (ok=false), если:
1. Это агентство или посредник: упоминается комиссия, оплата услуг агента или агентства,
   договор с агентством, «подберу варианты» и т.п.
   ВАЖНО: фразы «без посредников», «агентствам не беспокоить», «без комиссии» пишут
   как раз собственники — такие объявления НЕ отклоняй.
2. Просят предоплату, задаток или перевод денег ДО просмотра квартиры.
3. Это посуточная аренда.
4. Сдаётся комната, часть квартиры или койко-место, а не квартира целиком.
5. Настоящая цена в тексте выше лимита. Цена в поле price_byn бывает приманкой:
   например, в поле ~200$, а в тексте «1800 руб. в месяц». Если в тексте указана
   месячная цена аренды (без учёта коммуналки) больше {MAX} руб. — отклони
   и напиши в reason, какая цена указана в тексте.
6. Квартира на окраине Гомеля или в пригороде. Смотри center_km (расстояние
   до центра, км). Если его нет — суди по адресу (например, Костюковка — окраина).

Ремонт: старый ремонт сам по себе НЕ причина отклонять. Отклони, только если из текста
ясно, что ремонт совсем убитый И санузел (ванная/туалет) в плохом состоянии.
Оцени санузел по тексту и полю details (там характеристики из карточки: тип санузла,
что есть в ванной и т.п.): "хороший", "обычный", "плохой" или "неизвестно".

Ответь строго JSON-массивом, по одному объекту на объявление:
[{"id": "...", "ok": true, "reason": "почему отклонено (пусто, если ok)",
  "bathroom": "...", "summary": "1-2 коротких предложения: что за квартира и главные условия"}]

Объявления:
""".replace("{MAX}", str(round(MAX_PRICE_BYN)))


# ================== ВСПОМОГАТЕЛЬНОЕ ==================
def load_seen():
    if not SEEN_FILE.exists():
        return None  # первый запуск
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8")).get("ids", [])
    except (ValueError, OSError):
        return []


def save_seen(ids):
    ids = ids[-SEEN_LIMIT:]
    SEEN_FILE.write_text(json.dumps({"ids": ids}, ensure_ascii=False, indent=0),
                         encoding="utf-8")


def to_int(value):
    if isinstance(value, list):
        value = value[0] if value else None
    m = re.search(r"\d+", str(value)) if value is not None else None
    return int(m.group()) if m else None


def param_map(items):
    out = {}
    for it in items or []:
        key = it.get("p")
        if not key:
            continue
        vl = it.get("vl")
        out[key] = vl if vl not in (None, "", []) else it.get("v")
    return out


def parse_money(raw):
    """Kufar отдаёт цены в копейках/центах: 23157 -> 232."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return round(value / 100) if value > 0 else None


def to_float(value):
    if isinstance(value, list):
        value = value[0] if value else None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def parse_coords(value):
    """Возвращает (lat, lon) или None. Для Беларуси широта 51-57, долгота 23-33."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        a, b = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None
    if 50 < a < 57:
        return a, b
    if 50 < b < 57:
        return b, a
    return None


def distance_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


# ================== KUFAR ==================
def fetch_kufar():
    r = requests.get(KUFAR_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data.get("ads", [])


SKIP_DETAILS = {"type", "category", "region", "area", "coordinates", "address",
                "rooms", "name", "distance_to_center_km"}


def ad_details(ad):
    """Характеристики из карточки Kufar: санузел, что в ванной, этаж, год дома и т.п."""
    out = []
    for it in ad.get("ad_parameters") or []:
        if it.get("p") in SKIP_DETAILS or not it.get("pl"):
            continue
        val = it.get("vl")
        if val in (None, "", []):
            val = it.get("v")
        if isinstance(val, list):
            val = ", ".join(str(x) for x in val)
        if val not in (None, ""):
            out.append(f"{it['pl']}: {val}")
    return "; ".join(out)


def parse_ad(ad):
    params = param_map(ad.get("ad_parameters"))
    account = param_map(ad.get("account_parameters"))
    coords = parse_coords(params.get("coordinates") or account.get("coordinates"))
    dist = None
    if coords and TARGET_LAT and TARGET_LON:
        dist = distance_km(coords[0], coords[1], TARGET_LAT, TARGET_LON)
    price_usd = parse_money(ad.get("price_usd"))
    price_byn = parse_money(ad.get("price_byn"))
    byn_estimated = False
    if price_byn is None and price_usd is not None:
        price_byn = round(price_usd * USD_TO_BYN)
        byn_estimated = True
    return {
        "id": str(ad.get("ad_id") or ad.get("list_id") or ""),
        "link": ad.get("ad_link") or "",
        "title": (ad.get("subject") or "").strip(),
        "text": (ad.get("body") or ad.get("body_short") or "").strip(),
        "price": price_usd,
        "price_byn": price_byn,
        "byn_estimated": byn_estimated,
        "center_km": to_float(params.get("distance_to_center_km")),
        "rooms": to_int(params.get("rooms")),
        "address": str(account.get("address") or params.get("address") or "").strip(),
        "company": bool(ad.get("company_ad")),
        "coords": coords,
        "distance": dist,
        "details": ad_details(ad),
        "raw_price": ad.get("price_usd"),
        "raw_byn": ad.get("price_byn"),
    }


def hard_filter(ad):
    """Возвращает причину отказа или None, если объявление проходит."""
    if ad["company"]:
        return "объявление от компании"
    byn = ad["price_byn"]
    if byn is not None and not (MIN_PRICE_BYN <= byn <= MAX_PRICE_BYN):
        return f"цена {byn} р."
    if ad["rooms"] is not None and ad["rooms"] not in ROOMS:
        return f"комнат: {ad['rooms']}"
    if MAX_CENTER_KM and ad["center_km"] is not None and ad["center_km"] > MAX_CENTER_KM:
        return f"окраина: {ad['center_km']:.1f} км от центра"
    if MAX_DISTANCE_KM and ad["distance"] is not None and ad["distance"] > MAX_DISTANCE_KM:
        return f"далеко: {ad['distance']:.1f} км"
    return None


# ================== GEMINI ==================
FALLBACK_MODEL = "gemini-flash-lite-latest"   # если основная модель перегружена
RETRY_STATUSES = {429, 500, 502, 503, 504}    # временные ошибки Google


def gemini_request(body):
    """Запрос к Gemini с повторами: 2 попытки основной моделью, потом 2 запасной.
    Возвращает список вердиктов или None, если ничего не вышло."""
    models = [GEMINI_MODEL] + ([FALLBACK_MODEL] if FALLBACK_MODEL != GEMINI_MODEL else [])
    for model in models:
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        for attempt in range(2):
            try:
                r = requests.post(url, json=body, timeout=45,
                                  headers={"x-goog-api-key": GEMINI_API_KEY})
                if r.status_code in RETRY_STATUSES:
                    print(f"Gemini {model}: ошибка {r.status_code}, попытка {attempt + 1}")
                    time.sleep(10)
                    continue
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text)
            except requests.Timeout:
                print(f"Gemini {model}: таймаут, попытка {attempt + 1}")
            except Exception as e:  # noqa: BLE001  ключ, формат ответа и т.п.
                print(f"Gemini {model}: ошибка {e}")
                break  # повтор тем же запросом не поможет — пробуем другую модель
    return None


def ask_gemini(ads):
    """Возвращает {id: вердикт}. Если ИИ недоступен — пропускает всё с пометкой."""
    fallback = {a["id"]: {"ok": True, "bathroom": "неизвестно",
                          "summary": "⚠️ ИИ-проверка не сработала, смотрите сами"}
                for a in ads}
    if not GEMINI_API_KEY or not ads:
        return fallback

    verdicts = {}
    for i in range(0, len(ads), 15):
        chunk = ads[i:i + 15]
        items = [{"id": a["id"], "title": a["title"], "price_byn": a["price_byn"],
                  "price_usd": a["price"], "rooms": a["rooms"],
                  "address": a["address"], "center_km": a["center_km"],
                  "details": a["details"][:800], "text": a["text"][:1500]}
                 for a in chunk]
        body = {
            "contents": [{"parts": [{"text": GEMINI_PROMPT +
                                     json.dumps(items, ensure_ascii=False)}]}],
            "generationConfig": {"responseMimeType": "application/json",
                                 "temperature": 0.2},
        }
        result = gemini_request(body)
        if result is None:
            for a in chunk:
                verdicts[a["id"]] = fallback[a["id"]]
        else:
            for v in result:
                verdicts[str(v.get("id"))] = v
    for a in ads:  # если ИИ пропустил какое-то объявление
        verdicts.setdefault(a["id"], fallback[a["id"]])
    return verdicts


# ================== TELEGRAM ==================
def tg_send(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram не настроен. Сообщение:\n" + text)
        return
    silent = datetime.now(MINSK_TZ).hour < 8  # ночью без звука
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
              "disable_notification": silent},
        timeout=30,
    )
    if not r.ok:
        print(f"Telegram ошибка {r.status_code}: {r.text[:300]}")
    time.sleep(1)


def format_ad(ad, verdict):
    e = html.escape
    lines = [f"🏠 <b>{e((ad['title'] or 'Квартира')[:200])}</b>"]
    if ad["price_byn"]:
        approx = "≈" if ad["byn_estimated"] else ""
        price = f"{approx}{ad['price_byn']} р."
        if ad["price"]:
            price += f" ({ad['price']}$)"
    else:
        price = "цена не указана"
    rooms = f" · {ad['rooms']}-комн." if ad["rooms"] else ""
    lines.append(f"💵 {price}{rooms}")
    if ad["address"]:
        dist = (f" · {ad['distance']:.1f} км до {TARGET_NAME}"
                if ad["distance"] is not None else "")
        if ad["center_km"] is not None:
            dist += f" · {ad['center_km']:.1f} км до центра"
        lines.append(f"📍 {e(ad['address'])}{dist}")
    lines.append(f"🛁 Санузел: {e(str(verdict.get('bathroom') or 'неизвестно'))}")
    if verdict.get("summary"):
        lines.append(f"📝 {e(str(verdict['summary'])[:600])}")
    text = "\n".join(lines)
    if len(text) > 3800:  # лимит Telegram — 4096 символов
        text = text[:3800] + "…"
    return text + "\n" + ad["link"]


# ================== ГЛАВНОЕ ==================
def main():
    seen = load_seen()
    first_run = seen is None
    seen = seen or []
    seen_set = set(seen)

    try:
        raw_ads = fetch_kufar()
    except Exception as e:  # noqa: BLE001
        print(f"Kufar ошибка: {e}")
        sys.exit(1)

    ads = [a for a in (parse_ad(x) for x in raw_ads) if a["id"]]
    print(f"Получено объявлений: {len(ads)}")
    if DEBUG:
        for a in ads[:3]:
            print(f"DEBUG {a['id']}: цена={a['price_byn']} р. (сырое {a['raw_byn']}), "
                  f"{a['price']}$ (сырое {a['raw_price']}), до центра={a['center_km']} км, "
                  f"комнат={a['rooms']}, адрес={a['address']!r}, "
                  f"координаты={a['coords']}, компания={a['company']}")
            print(f"   характеристики: {a['details'][:300]}")
    new_ads = [a for a in ads if a["id"] not in seen_set]

    if first_run:
        save_seen([a["id"] for a in ads])
        tg_send(f"✅ Мониторинг запущен. Сейчас на Kufar {len(ads)} подходящих "
                "объявлений, буду присылать только новые.")
        return

    candidates = []
    for a in new_ads:
        reason = hard_filter(a)
        if reason:
            print(f"Отсеяно {a['id']}: {reason}")
        else:
            candidates.append(a)

    verdicts = ask_gemini(candidates)
    sent = 0
    for a in candidates:
        v = verdicts[a["id"]]
        if v.get("ok", True):
            tg_send(format_ad(a, v))
            sent += 1
        else:
            print(f"ИИ отклонил {a['id']}: {v.get('reason')}")

    save_seen(seen + [a["id"] for a in new_ads])
    print(f"Новых: {len(new_ads)}, прошли фильтр: {len(candidates)}, отправлено: {sent}")


if __name__ == "__main__":
    main()
