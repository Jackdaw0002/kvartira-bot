"""
Мониторинг аренды квартир в Гомеле:
Kufar + Onliner + Realt + Domovita -> фильтры -> расстояние до ГГУ -> Gemini -> Telegram.
Запускается через GitHub Actions (кнопку запуска нажимает cron-job.org).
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


def env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


# ================== НАСТРОЙКИ ПОИСКА ==================
# Какие сайты проверять (можно выключить лишний переменной SOURCES).
SOURCES = set((os.environ.get("SOURCES") or "kufar,onliner,realt,domovita")
              .replace(" ", "").lower().split(","))

# Kufar: Гомель, долгосрочная аренда, 1-2 комнаты, до 180$ (с запасом больше 500 р.).
KUFAR_URL = os.environ.get("KUFAR_URL") or (
    "https://api.kufar.by/search-api/v2/search/rendered-paginated"
    "?cat=1010&cur=USD&gtsy=country-belarus~province-gomelskaja_oblast~locality-gomel"
    "&lang=ru&prc=r%3A0%2C180&rms=v.or%3A1%2C2&size=30&sort=lst.d&typ=let"
)
ONLINER_API = "https://r.onliner.by/sdapi/ak.api/search/apartments"
# Для Realt и Domovita лучше вставить свою ссылку из браузера (с фильтрами и
# сортировкой «сначала новые») в переменные REALT_URL / DOMOVITA_URL.
REALT_URL = os.environ.get("REALT_URL") or "https://realt.by/gomel-region/rent/flat-for-long/"
DOMOVITA_URL = os.environ.get("DOMOVITA_URL") or "https://domovita.by/gomel/flats/rent"

MAX_PRICE_BYN = env_float("MAX_PRICE_BYN", 500)   # не дороже, руб/мес
MIN_PRICE_BYN = env_float("MIN_PRICE_BYN", 150)   # дешевле — обычно койко-места
USD_TO_BYN = env_float("USD_TO_BYN", 3.0)         # если сайт не дал цену в рублях
ROOMS = {1, 2}

# Расстояние считается по прямой от точки напротив 2 корпуса ГГУ.
TARGET_NAME = "ГГУ"
TARGET_ADDRESS = os.environ.get("TARGET_ADDRESS") or "улица Кирова 94, Гомель"
TARGET_LAT = env_float("TARGET_LAT", 0)           # можно задать точку вручную
TARGET_LON = env_float("TARGET_LON", 0)
NEAR_KM = env_float("NEAR_KM", 1)                 # до 1 км — 🟢
MAX_DIST_KM = env_float("MAX_DIST_KM", 3)         # до 3 км — 🟡, дальше — отсев
MAX_CENTER_KM = env_float("MAX_CENTER_KM", 7)     # быстрый отсев окраин по данным Kufar

MAX_SEND = 15        # больше за раз не присылать, остальное придёт в следующий запуск
MAX_GEOCODE = 40     # сколько адресов искать на карте за один запуск

# ================== СЕКРЕТЫ ==================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-flash-latest"
DEBUG = bool(os.environ.get("DEBUG"))

SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_LIMIT = 5000
MINSK_TZ = timezone(timedelta(hours=3))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
GEO_HEADERS = {"User-Agent": "kvartira-bot/1.0 (github.com/Jackdaw0002/kvartira-bot)",
               "Accept-Language": "ru"}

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
6. Квартира не в самом Гомеле, а в пригороде или деревне.

У некоторых сайтов текста объявления нет или он обрывочный. Если информации мало —
НЕ отклоняй из-за этого, отклоняй только по явным признакам.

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
def load_state():
    """Возвращает (список просмотренных ID или None при первом запуске, кэш адресов)."""
    if not SEEN_FILE.exists():
        return None, {}
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return data.get("ids", []), data.get("geo", {})
    except (ValueError, OSError):
        return [], {}


def save_state(ids, geo):
    ids = ids[-SEEN_LIMIT:]
    if len(geo) > 3000:  # кэш адресов не должен расти бесконечно
        geo = dict(list(geo.items())[-3000:])
    SEEN_FILE.write_text(json.dumps({"ids": ids, "geo": geo}, ensure_ascii=False, indent=0),
                         encoding="utf-8")


def to_int(value):
    if isinstance(value, list):
        value = value[0] if value else None
    m = re.search(r"\d+", str(value)) if value is not None else None
    return int(m.group()) if m else None


def to_float(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    try:
        return float(str(value).replace(",", ".").replace("\u00a0", "").replace(" ", ""))
    except (TypeError, ValueError):
        return None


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
    value = to_float(raw)
    return round(value / 100) if value and value > 0 else None


def parse_coords(value):
    """Возвращает (lat, lon) или None. Для Беларуси широта 51-57, долгота 23-33."""
    if isinstance(value, dict):
        value = [value.get("lat") or value.get("latitude"),
                 value.get("lon") or value.get("lng") or value.get("longitude")]
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    a, b = to_float(value[0]), to_float(value[1])
    if a is None or b is None:
        return None
    if 50 < a < 57:
        return a, b
    if 50 < b < 57:
        return b, a
    return None


def distance_km(p1, p2):
    lat1, lon1 = p1
    lat2, lon2 = p2
    r = 6371.0
    a1, a2 = math.radians(lat1), math.radians(lat2)
    dp, dl = a2 - a1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(a1) * math.cos(a2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def strip_tags(text):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def http_get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=30, **kw)
    r.raise_for_status()
    return r


def make_ad(**kw):
    ad = {"id": "", "source": "", "link": "", "title": "", "text": "", "price_byn": None,
          "price_usd": None, "byn_estimated": False, "rooms": None, "address": "",
          "company": False, "center_km": None, "coords": None, "details": ""}
    ad.update(kw)
    if ad["price_byn"] is None and ad["price_usd"]:
        ad["price_byn"] = round(ad["price_usd"] * USD_TO_BYN)
        ad["byn_estimated"] = True
    return ad


def walk(obj):
    """Обходит весь JSON и отдаёт все словари внутри."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def next_data(page):
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


# ================== KUFAR ==================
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


def parse_kufar(ad):
    params = param_map(ad.get("ad_parameters"))
    account = param_map(ad.get("account_parameters"))
    return make_ad(
        id=str(ad.get("ad_id") or ad.get("list_id") or ""),  # без префикса: как в старом seen.json
        source="Kufar",
        link=ad.get("ad_link") or "",
        title=(ad.get("subject") or "").strip(),
        text=(ad.get("body") or ad.get("body_short") or "").strip(),
        price_usd=parse_money(ad.get("price_usd")),
        price_byn=parse_money(ad.get("price_byn")),
        rooms=to_int(params.get("rooms")),
        address=str(account.get("address") or params.get("address") or "").strip(),
        company=bool(ad.get("company_ad")),
        center_km=to_float(params.get("distance_to_center_km")),
        coords=parse_coords(params.get("coordinates") or account.get("coordinates")),
        details=ad_details(ad),
    )


def fetch_kufar(target):
    data = http_get(KUFAR_URL).json()
    return [parse_kufar(x) for x in data.get("ads", [])]


# ================== ONLINER ==================
def parse_onliner(a):
    loc = a.get("location") or {}
    price = a.get("price") or {}
    conv = price.get("converted") or {}
    byn = to_float((conv.get("BYN") or {}).get("amount"))
    usd = to_float((conv.get("USD") or {}).get("amount"))
    cur = str(price.get("currency") or "").upper()
    if byn is None and cur == "BYN":
        byn = to_float(price.get("amount"))
    if usd is None and cur == "USD":
        usd = to_float(price.get("amount"))
    rent_type = str(a.get("rent_type") or "")
    rooms = to_int(rent_type) if rent_type[:1].isdigit() else 0  # "room" = комната
    lat, lon = to_float(loc.get("latitude")), to_float(loc.get("longitude"))
    owner = (a.get("contact") or {}).get("owner")
    aid = a.get("id")
    return make_ad(
        id=f"onliner:{aid}", source="Onliner",
        link=a.get("url") or f"https://r.onliner.by/ak/apartments/{aid}",
        title=f"{rooms}-комн. квартира" if rooms else "Комната",
        price_byn=round(byn) if byn else None, price_usd=round(usd) if usd else None,
        rooms=rooms, address=str(loc.get("user_address") or loc.get("address") or ""),
        company=owner is False,
        coords=(lat, lon) if lat and lon else None,
    )


def fetch_onliner(target):
    if target:  # ищем сразу в квадрате вокруг ГГУ
        lat, lon = target
        dlat = (MAX_DIST_KM + 0.5) / 111
        dlon = (MAX_DIST_KM + 0.5) / (111 * math.cos(math.radians(lat)))
        box = (lat - dlat, lon - dlon, lat + dlat, lon + dlon)
    else:       # весь Гомель
        box = (52.36, 30.85, 52.52, 31.10)
    ads = []
    for page in range(1, 4):
        params = [("rent_type[]", "1_room"), ("rent_type[]", "2_rooms"),
                  ("only_owner", "true"), ("order", "created_at:desc"), ("page", page),
                  ("bounds[lb][lat]", round(box[0], 5)), ("bounds[lb][long]", round(box[1], 5)),
                  ("bounds[rt][lat]", round(box[2], 5)), ("bounds[rt][long]", round(box[3], 5))]
        data = http_get(ONLINER_API, params=params).json()
        items = data.get("apartments") or []
        ads += [parse_onliner(x) for x in items if x.get("id")]
        last = to_int((data.get("page") or {}).get("last")) or 1
        if page >= last or not items:
            break
        time.sleep(1)
    return ads


# ================== REALT ==================
def parse_realt(o):
    code = o.get("code") or o.get("uuid")
    rates = o.get("priceRates") or {}
    byn, usd = to_float(rates.get("933")), to_float(rates.get("840"))
    if byn is None and usd is None:
        price, cur = to_float(o.get("price")), str(o.get("priceCurrency") or "").upper()
        if cur in ("933", "BYN"):
            byn = price
        elif cur in ("840", "USD"):
            usd = price
    address = o.get("address") or ", ".join(
        str(x) for x in (o.get("streetName"), o.get("houseNumber")) if x)
    town = str(o.get("townName") or "")
    if town and "Гомел" not in town:
        return None
    if town and "Гомел" not in address:
        address = f"{address}, {town}"
    link = str(o.get("url") or o.get("link") or "")
    if link.startswith("/"):
        link = "https://realt.by" + link
    if not link:
        link = f"https://realt.by/rent-flat-for-long/object/{code}/"
    text = strip_tags(str(o.get("description") or o.get("headline") or ""))
    return make_ad(
        id=f"realt:{code}", source="Realt", link=link,
        title=strip_tags(str(o.get("title") or o.get("headline") or "Квартира"))[:150],
        text=text, price_byn=round(byn) if byn else None, price_usd=round(usd) if usd else None,
        rooms=to_int(o.get("rooms")), address=str(address),
        company=bool(o.get("agencyName") or o.get("agencyUuid") or o.get("agency")),
        coords=parse_coords(o.get("location")),
    )


def fetch_realt(target):
    page = http_get(REALT_URL).text
    data = next_data(page)
    if not data:
        print(f"Realt: на странице нет данных __NEXT_DATA__ (длина {len(page)})")
        return []
    found = {}
    for d in walk(data):
        if d.get("code") and any(k in d for k in ("priceRates", "price", "priceCurrency")):
            found.setdefault(str(d["code"]), d)
    ads = [parse_realt(o) for o in found.values()]
    return [a for a in ads if a]


# ================== DOMOVITA ==================
# «1 100 р.» или «480 р.»; не склеивает номер дома с ценой («140 480 р.» -> 480)
NUM = r"(?<![\d])(\d{1,2}[ \u00a0]\d{3}|\d{2,5})(?:[.,]\d+)?"
PRICE_BYN_RE = re.compile(NUM + r"\s*(?:р\.|руб|BYN|бел)", re.I)
PRICE_USD_RE = re.compile(NUM + r"\s*(?:\$|USD|у\.е)", re.I)
ROOMS_RE = re.compile(r"(\d)\s*-?\s*(?:комн|к\.?\s*кв)", re.I)
ADDR_RE = re.compile(
    r"((?:ул\.?|улица|пр-т|пр\.|проспект|пер\.|переулок|б-р|бульвар|пр-д|проезд)\s*"
    r"[А-ЯЁа-яё0-9 .\-]{2,40}?,?\s*\d+[А-Яа-я]?(?:/\d+)?|"
    r"[А-ЯЁ][А-ЯЁа-яё0-9 .\-]{2,40}?\s(?:ул|улица|пр|проспект|пер|переулок|б-р|бульвар)\.?,?\s*\d+[А-Яа-я]?)")


def parse_domovita_card(link, did, text):
    byn = PRICE_BYN_RE.search(text)
    usd = PRICE_USD_RE.search(text)
    rooms = ROOMS_RE.search(text)
    addr = ADDR_RE.search(text)
    if link.startswith("/"):
        link = "https://domovita.by" + link
    return make_ad(
        id=f"domovita:{did}", source="Domovita", link=link,
        title=(f"{rooms.group(1)}-комн. квартира" if rooms else "Квартира"),
        text=text[:1200],
        price_byn=round(to_float(byn.group(1))) if byn and to_float(byn.group(1)) else None,
        price_usd=round(to_float(usd.group(1))) if usd and to_float(usd.group(1)) else None,
        rooms=int(rooms.group(1)) if rooms else None,
        address=(addr.group(1).strip() + ", Гомель") if addr else "",
    )


HREF_RE = re.compile(r'href="([^"]+)"')


# Ссылка на объявление: /gomel/flats/rent/2-komnatnaa-kvartira-ul-urickogo-140
DOMO_AD_PATH = re.compile(r"/gomel/flats/rent/([a-z0-9\-]*(?:kvartir|komnat|studi)[a-z0-9\-]*)/?$")


def domovita_slug(href):
    if href.startswith("/"):
        href = "https://domovita.by" + href
    if "domovita.by" not in href or "m.domovita.by" in href:
        return None, href
    path = href.split("domovita.by", 1)[1].split("?")[0].split("#")[0]
    m = DOMO_AD_PATH.search(path)
    return (m.group(1) if m else None), href.split("?")[0].split("#")[0]


def domovita_links(page):
    """Первая ссылка на каждое объявление: (позиция, ссылка, slug)."""
    out, seen_ids = [], set()
    for m in HREF_RE.finditer(page):
        slug, href = domovita_slug(html.unescape(m.group(1)))
        if not slug or slug in seen_ids:
            continue
        seen_ids.add(slug)
        out.append((m.start(), href, slug))
    return out


def domovita_ld(page):
    """Данные объявлений из блоков application/ld+json: {slug: {price, address, name}}."""
    out = {}
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>',
                            page, re.S | re.I):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for d in walk(data):
            url = d.get("url") or d.get("@id")
            if not isinstance(url, str):
                continue
            slug, _ = domovita_slug(url)
            if not slug:
                continue
            offers = d.get("offers") if isinstance(d.get("offers"), dict) else {}
            addr = d.get("address")
            if isinstance(addr, dict):
                addr = ", ".join(str(addr.get(k)) for k in ("streetAddress", "addressLocality")
                                 if addr.get(k))
            info = out.setdefault(slug, {})
            info.setdefault("url", url)
            for key, val in (("price", offers.get("price") or d.get("price")),
                             ("currency", offers.get("priceCurrency")),
                             ("address", addr), ("name", d.get("name"))):
                if val and not info.get(key):
                    info[key] = val
    return out


def domovita_diagnostics(page):
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    print(f"Domovita: не нашёл объявлений. Длина страницы {len(page)}, "
          f"заголовок: {strip_tags(title.group(1)) if title else '—'}")
    marks = [w for w in ("__NEXT_DATA__", "__NUXT__", "application/ld+json",
                         "__INITIAL_STATE__", "captcha", "cloudflare") if w in page]
    print(f"Domovita: на странице есть: {marks or 'ничего особенного'}")
    hrefs = []
    for m in HREF_RE.finditer(page):
        h = m.group(1)
        if any(w in h for w in ("flat", "rent", "kvart", "arend")) and h not in hrefs:
            hrefs.append(h)
    print(f"Domovita: примеры ссылок: {hrefs[:12]}")


def fetch_domovita(target):
    page = http_get(DOMOVITA_URL).text
    firsts = domovita_links(page)
    ld = domovita_ld(page)
    if not firsts and not ld:
        domovita_diagnostics(page)
        return []
    ads, used = [], set()
    for i, (pos, link, slug) in enumerate(firsts):
        end = firsts[i + 1][0] if i + 1 < len(firsts) else pos + 6000
        ad = parse_domovita_card(link, slug, strip_tags(page[pos:end]))
        fill_from_ld(ad, ld.get(slug), slug)
        ads.append(ad)
        used.add(slug)
    for slug, info in ld.items():  # объявления, которые есть только в ld+json
        if slug not in used:
            ad = parse_domovita_card(info.get("url", ""), slug, str(info.get("name") or ""))
            fill_from_ld(ad, info, slug)
            ads.append(ad)
    return ads


def fill_from_ld(ad, info, slug):
    """Дополняет объявление данными из ld+json и из самой ссылки."""
    info = info or {}
    if ad["price_byn"] is None and info.get("price"):
        price = to_float(info["price"])
        cur = str(info.get("currency") or "BYN").upper()
        if price and cur in ("BYN", "BYR"):
            ad["price_byn"] = round(price)
        elif price and cur == "USD":
            ad["price_usd"] = round(price)
            ad["price_byn"], ad["byn_estimated"] = round(price * USD_TO_BYN), True
    if not ad["address"] and info.get("address"):
        ad["address"] = str(info["address"])
    if info.get("name") and ad["title"] == "Квартира":
        ad["title"] = strip_tags(str(info["name"]))[:150]
    if ad["rooms"] is None:  # «2-komnatnaa-kvartira-...» -> 2 комнаты
        m = re.match(r"(\d)-komn", slug)
        if m:
            ad["rooms"] = int(m.group(1))
            if ad["title"] == "Квартира":
                ad["title"] = f"{m.group(1)}-комн. квартира"


FETCHERS = {"kufar": fetch_kufar, "onliner": fetch_onliner,
            "realt": fetch_realt, "domovita": fetch_domovita}


# ================== КАРТА (OpenStreetMap) ==================
ABBR = [(r"\bпр-т\b\.?", "проспект"), (r"\bпр-д\b\.?", "проезд"), (r"\bпр\b\.?", "проспект"),
        (r"\bул\b\.?", "улица"), (r"\bпер\b\.?", "переулок"), (r"\bб-р\b\.?", "бульвар"),
        (r"\bпл\b\.?", "площадь"), (r"\bмкр\b\.?", "микрорайон"), (r"\bш\b\.?", "шоссе"),
        (r"\bтуп\b\.?", "тупик")]
DROP_PARTS = ("област", "район", "беларус", "belarus")


def normalize_address(addr):
    parts = [p.strip() for p in re.split(r",", addr or "") if p.strip()]
    parts = [p for p in parts if not any(w in p.lower() for w in DROP_PARTS)]
    parts = [re.sub(r"^г\.?\s*", "", p) for p in parts]
    merged = []
    for p in parts:  # «Речицкий пр, 58» -> «Речицкий проспект 58»
        if merged and re.fullmatch(r"\d+[А-Яа-яA-Za-z]?(?:/\d+)?(?:\s*к\.?\s*\d+)?", p):
            merged[-1] += " " + p
        else:
            merged.append(p)
    text = ", ".join(merged)
    for pat, full in ABBR:
        text = re.sub(pat, full, text, flags=re.I)
    if "гомел" not in text.lower():
        text += ", Гомель"
    return text


class Geocoder:
    def __init__(self, cache):
        self.cache = cache
        self.budget = MAX_GEOCODE
        self.last = 0.0

    def locate(self, address):
        """(lat, lon, точный_до_дома) или None. Без бюджета — 'later'."""
        key = normalize_address(address)
        if key in self.cache:
            v = self.cache[key]
            return tuple(v) if v else None
        if self.budget <= 0:
            return "later"
        self.budget -= 1
        wait = 1.1 - (time.time() - self.last)  # правило OpenStreetMap: не чаще 1 раза в секунду
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        try:
            r = requests.get("https://nominatim.openstreetmap.org/search", timeout=20,
                             headers=GEO_HEADERS,
                             params={"q": key, "format": "json", "limit": 1,
                                     "addressdetails": 1, "countrycodes": "by",
                                     "viewbox": "30.80,52.55,31.15,52.33", "bounded": 1})
            r.raise_for_status()
            res = r.json()
        except Exception as e:  # noqa: BLE001
            print(f"Карта: ошибка для «{key}»: {e}")
            return "later"
        if not res:
            self.cache[key] = None
            return None
        hit = res[0]
        precise = bool((hit.get("address") or {}).get("house_number"))
        value = [float(hit["lat"]), float(hit["lon"]), precise]
        self.cache[key] = value
        return tuple(value)


def find_target(geo):
    if TARGET_LAT and TARGET_LON:
        return (TARGET_LAT, TARGET_LON)
    found = geo.locate(TARGET_ADDRESS)
    if found and found != "later":
        return (found[0], found[1])
    print(f"⚠️ Не удалось найти на карте «{TARGET_ADDRESS}». Задайте TARGET_LAT/TARGET_LON.")
    return None


def place(ad, target, geo):
    """Расставляет ad['dist'], ad['dist_mark'] и возвращает причину отказа,
    'later' (отложить до следующего запуска) или None (подходит)."""
    ad["dist"], ad["dist_note"] = None, ""
    if not target:
        ad["dist_mark"] = "❓"
        ad["dist_note"] = "расстояние до ГГУ не посчитано"
        return None
    precise = True
    coords = ad["coords"]
    if not coords:
        found = geo.locate(ad["address"]) if ad["address"] else None
        if found == "later":
            return "later"
        if found:
            coords, precise = (found[0], found[1]), found[2]
    if not coords:
        ad["dist_mark"] = "❓"
        ad["dist_note"] = "адрес не нашёлся на карте"
        return None
    d = distance_km(coords, target)
    ad["dist"] = d
    if precise:
        if d > MAX_DIST_KM:
            return f"далеко: {d:.1f} км до ГГУ"
        ad["dist_mark"] = "🟢" if d <= NEAR_KM else "🟡"
        return None
    # нашлась только улица без дома — расстояние примерное
    if d > MAX_DIST_KM + 2:
        return f"далеко: ~{d:.1f} км до ГГУ (по улице)"
    ad["dist_mark"] = "❓"
    ad["dist_note"] = "примерно, дом не нашёлся на карте"
    return None


# ================== ФИЛЬТРЫ ==================
def hard_filter(ad):
    """Возвращает причину отказа или None, если объявление проходит."""
    if ad["company"]:
        return "объявление от компании/агентства"
    byn = ad["price_byn"]
    if byn is not None and not (MIN_PRICE_BYN <= byn <= MAX_PRICE_BYN):
        return f"цена {byn} р."
    if ad["rooms"] is not None and ad["rooms"] not in ROOMS:
        return f"комнат: {ad['rooms']}"
    if MAX_CENTER_KM and ad["center_km"] is not None and ad["center_km"] > MAX_CENTER_KM:
        return f"окраина: {ad['center_km']:.1f} км от центра"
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
        items = [{"id": a["id"], "site": a["source"], "title": a["title"],
                  "price_byn": a["price_byn"], "price_usd": a["price_usd"],
                  "rooms": a["rooms"], "address": a["address"],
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
                if isinstance(v, dict):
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
    lines = [f"{ad.get('dist_mark', '🏠')} <b>{e((ad['title'] or 'Квартира')[:200])}</b>"]
    if ad["price_byn"]:
        approx = "≈" if ad["byn_estimated"] else ""
        price = f"{approx}{ad['price_byn']} р."
        if ad["price_usd"]:
            price += f" ({ad['price_usd']}$)"
    else:
        price = "цена не указана"
    rooms = f" · {ad['rooms']}-комн." if ad["rooms"] else ""
    lines.append(f"💵 {price}{rooms}")
    where = e(ad["address"]) if ad["address"] else "адрес не указан"
    if ad.get("dist") is not None:
        approx = "~" if ad.get("dist_note") else ""
        where += f" · {approx}{ad['dist']:.1f} км до {TARGET_NAME}"
    if ad.get("dist_note"):
        where += f" ({e(ad['dist_note'])})"
    lines.append(f"📍 {where}")
    lines.append(f"🛁 Санузел: {e(str(verdict.get('bathroom') or 'неизвестно'))}")
    if verdict.get("summary"):
        lines.append(f"📝 {e(str(verdict['summary'])[:600])}")
    lines.append(f"🌐 {ad['source']}")
    text = "\n".join(lines)
    if len(text) > 3800:  # лимит Telegram — 4096 символов
        text = text[:3800] + "…"
    return text + "\n" + ad["link"]


# ================== ГЛАВНОЕ ==================
def main():
    seen, geo_cache = load_state()
    first_run = seen is None
    seen = seen or []
    seen_set = set(seen)
    geo = Geocoder(geo_cache)
    target = find_target(geo)
    if target:
        print(f"Точка ГГУ: {target[0]:.5f}, {target[1]:.5f}")

    ads, failed = [], []
    for name, fetch in FETCHERS.items():
        if name not in SOURCES:
            continue
        try:
            got = [a for a in fetch(target) if a and a["id"]]
            print(f"{name}: получено объявлений: {len(got)}")
            if DEBUG and got:
                sample = {k: got[0][k] for k in ("id", "price_byn", "price_usd", "rooms",
                                                 "address", "coords", "company", "link")}
                print(f"   DEBUG пример: {sample}")
            ads += got
        except Exception as e:  # noqa: BLE001  один сломанный сайт не мешает остальным
            failed.append(name)
            print(f"{name}: ошибка: {e}")
    if not ads and failed:
        sys.exit(1)

    unique = {}
    for a in ads:
        unique.setdefault(a["id"], a)
    ads = list(unique.values())

    if first_run:
        save_state([a["id"] for a in ads], geo.cache)
        tg_send(f"✅ Мониторинг запущен. Сейчас найдено {len(ads)} объявлений, "
                "буду присылать только новые.")
        return

    new_ads = [a for a in ads if a["id"] not in seen_set]
    done = []          # ID, которые больше не нужно проверять
    candidates = []
    postponed = 0
    for a in new_ads:
        reason = hard_filter(a)
        if not reason:
            reason = place(a, target, geo)
        if reason == "later":
            postponed += 1      # не успели найти адрес — проверим в следующий раз
            continue
        if reason:
            print(f"Отсеяно {a['id']}: {reason}")
            done.append(a["id"])
        else:
            candidates.append(a)

    # ближние — первыми
    candidates.sort(key=lambda a: a["dist"] if a.get("dist") is not None else 99)
    to_check = candidates[:MAX_SEND]
    verdicts = ask_gemini(to_check)
    sent = 0
    for a in to_check:
        v = verdicts[a["id"]]
        if v.get("ok", True):
            tg_send(format_ad(a, v))
            sent += 1
        else:
            print(f"ИИ отклонил {a['id']}: {v.get('reason')}")
        done.append(a["id"])

    save_state(seen + done, geo.cache)
    print(f"Новых: {len(new_ads)}, прошли фильтры: {len(candidates)}, отправлено: {sent}, "
          f"отложено на следующий запуск: {postponed + max(0, len(candidates) - MAX_SEND)}")


if __name__ == "__main__":
    main()
