#!/usr/bin/env python3
"""Куфар -> Телеграм. Личный бот: фильтры, ключевые слова, AI-проверка фото.

Фильтры можно менять прямо в чате с ботом командами (/help) — они применяются
при следующем запуске workflow. Только стандартная библиотека Python.
Критерии хранятся в config.json, уже отправленное и offset Telegram — в state.json.
AI-проверка (оригинальность/состояние по фото): Google Gemini, ключ в GEMINI_API_KEY.
"""
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Windows-консоль иначе падает на эмодзи в логах (на GitHub Actions не влияет)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"

API = "https://api.kufar.by/search-api/v2/search/rendered-paginated"
IMG = "https://rms.kufar.by/v1/gallery/"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SENT_LIMIT = 3000
KEEPALIVE_DAYS = 30  # раз в месяц трогаем state.json, чтобы Actions не отключил workflow
IMG_MAX_BYTES = 4_000_000
NO_MAX = 10**9
DEFAULT_MODEL = "gemini-3.5-flash-lite"  # gemini-2.5-flash отключили для новых ключей (API отдаёт 404)

CATS = {
    "8080": "Женская одежда",
    "19010": "Мужская одежда",
    "19020": "Мужская обувь / кроссовки",
    "12140": "Детская одежда",
    "12150": "Детская одежда",
    "8020": "Женские сумки",
    "1010": "Квартиры",
}

# коды регионов Куфара (проверено запросами к API)
REGION_NAMES = {
    "1": "Брестская область",
    "2": "Гомельская область",
    "3": "Гродненская область",
    "4": "Могилёвская область",
    "5": "Минская область",
    "6": "Витебская область",
    "7": "Минск",
}

CITY_CODES = {
    "минск": "7",
    "минская": "5",
    "минская область": "5",
    "брест": "1",
    "брестская": "1",
    "витебск": "6",
    "витебская": "6",
    "гомель": "2",
    "гомельская": "2",
    "гродно": "3",
    "гродненская": "3",
    "могилев": "4",
    "могилёв": "4",
    "могилевская": "4",
    "могилёвская": "4",
}

HELP = """🤖 Что я умею
Присылаю новые объявления с Куфара по твоим фильтрам.

/show — показать текущие фильтры
/max 900 — макс. цена, Br (0 — без лимита)
/min 100 — мин. цена, Br
/words nike, adidas — нужные слова (любое из); без аргумента — очистить
/add зимняя куртка — добавить слово
/del слово — убрать слово
/ban реплика — добавить в исключения
/unban реплика — убрать из исключений
/cat 19020 — категория (без номера — список)
/city Минск — регион (или /city все)
/condition Новое — Новое / бу / любое
/param women_clothes_brand Nike — точное поле объявления
/unparam women_clothes_brand — убрать поле
/ai on|off — проверка фото через Gemini
/model gemini-3.5-flash-lite — сменить модель AI (без аргумента — текущая)
/pause — выключить уведомления
/resume — включить обратно

Команды применяются при следующем запуске бота — обычно в течение 5–10 минут."""

DEFAULT_PROMPT = """Ты помогаешь оценить объявление о продаже одежды/обуви по фотографиям.
Смотри на бирки, логотипы, шрифты, строчку, фурнитуру, подошву, общий вид вещи.
Ответь СТРОГО в JSON по схеме:
- "original": "оригинал" | "реплика" | "непонятно" — есть ли признаки подделки.
- "condition": "новое" | "хорошее" | "есть износ" | "сильно б/у" | "непонятно".
- "confidence": число от 0 до 1 — насколько уверен.
- "comment": до 120 символов по-русски, что конкретно увидел на фото.
По фотографиям отличить подделку часто невозможно: если явных признаков нет — "непонятно".
Не выдумывай деталей, которых не видно."""


# ---------------------------------------------------------------- HTTP

def http_json(url, payload=None, headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": UA, **(headers or {})}
    if data:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"HTTP {e.code}: {body or e.reason}") from None


def download(url, limit=IMG_MAX_BYTES):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("картинка слишком большая")
    return data


# ---------------------------------------------------------------- Куфар

def fetch_ads(cfg):
    q = {"lang": "ru", "cat": cfg["cat"], "size": cfg.get("size", 40)}
    q.update(cfg.get("params") or {})
    js = http_json(
        API + "?" + urllib.parse.urlencode(q),
        headers={"Accept": "application/json", "Referer": "https://www.kufar.by/"},
    )
    return js.get("ads") or []


def ad_params(ad):
    return {p.get("p"): p.get("vl") for p in (ad.get("ad_parameters") or [])}


def price_usd(ad):
    try:
        return round(int(ad.get("price_usd") or 0) / 100, 2)
    except (TypeError, ValueError):
        return 0.0


USD_TO_BYN = 3.0  # только для пересчёта старых лимитов, заданных в долларах


def price_byn(ad):
    """Цена объявления в белорусских рублях (Куфар отдаёт в копейках)."""
    try:
        if ad.get("price_byn") is not None:
            return round(int(ad.get("price_byn") or 0) / 100, 2)
    except (TypeError, ValueError):
        pass
    return round(price_usd(ad) * USD_TO_BYN, 2)


def fmt_money(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return f"{v} Br"
    s = f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"
    return s.replace(",", " ") + " Br"


def migrate_config(cfg):
    """Старые лимиты в долларах (min_price_usd/max_price_usd) -> белорусские рубли.
    Возвращает True, если что-то поменяли."""
    changed = False
    for usd_key, byn_key in (("min_price_usd", "min_price_byn"), ("max_price_usd", "max_price_byn")):
        if usd_key not in cfg:
            continue
        val = cfg.pop(usd_key)
        try:
            val = float(val or 0)
        except (TypeError, ValueError):
            val = 0.0
        if byn_key not in cfg:
            if usd_key == "max_price_usd" and (val <= 0 or val >= NO_MAX):
                cfg[byn_key] = NO_MAX
            else:
                cfg[byn_key] = int(round(val * USD_TO_BYN))
        changed = True
    return changed


def text_of(ad):
    return f"{ad.get('subject') or ''} {ad.get('body_short') or ''}".lower()


def matches(ad, cfg):
    p = price_byn(ad)
    if p == 0 and cfg.get("skip_zero_price", True):
        return False
    if p < (cfg.get("min_price_byn", 0) or 0):
        return False
    if p > (cfg.get("max_price_byn", NO_MAX) or NO_MAX):
        return False

    text = text_of(ad)
    include = [w.lower() for w in (cfg.get("include_words") or [])]
    exclude = [w.lower() for w in (cfg.get("exclude_words") or [])]
    if include and not any(w in text for w in include):
        return False
    if any(w in text for w in exclude):
        return False

    params = ad_params(ad)
    for key, wanted in (cfg.get("param_filters") or {}).items():
        val = params.get(key)
        if val is None:
            return False
        got = [str(x).lower() for x in val] if isinstance(val, list) else [str(val).lower()]
        if not any(str(w).lower() in got for w in wanted):
            return False
    return True


# ---------------------------------------------------------------- AI-проверка

def image_url(img):
    return IMG + img["path"]


def ai_check(ad, cfg, api_key):
    """Возвращает dict или None. Ошибки не роняют бота."""
    ai = cfg.get("ai") or {}
    model = ai.get("model") or DEFAULT_MODEL
    images = [i for i in (ad.get("images") or []) if i.get("path")]
    images = images[: int(ai.get("max_images", 2))]
    if not images:
        return None

    parts = [{"text": ai.get("prompt") or DEFAULT_PROMPT}]
    for img in images:
        try:
            raw = download(image_url(img))
        except Exception as e:  # noqa: BLE001
            print(f"  ai: не скачал фото ({e})")
            continue
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(raw).decode("ascii"),
            }
        })
    if len(parts) == 1:
        return None

    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "original": {"type": "STRING"},
                    "condition": {"type": "STRING"},
                    "confidence": {"type": "NUMBER"},
                    "comment": {"type": "STRING"},
                },
                "required": ["original", "condition", "confidence", "comment"],
            },
        },
    }
    try:
        r = http_json(
            GEMINI.format(model=model),
            body,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        )
        raw = r["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("не JSON-объект")
        return data
    except Exception as e:  # noqa: BLE001
        print(f"  ai: проверка не удалась ({e})")
        return None


# ---------------------------------------------------------------- Сообщение об объявлении

def format_ad(ad, ai=None, limit=4000):
    params = ad_params(ad)
    brand = next((str(v) for k, v in params.items() if k.endswith("_brand") and v), "")
    size = next((v for k, v in params.items() if k.endswith("_size") and v), "")
    if isinstance(size, list):
        size = ", ".join(str(s) for s in size)
    condition = params.get("condition") or ""
    place = ", ".join(x for x in (params.get("area"), params.get("region")) if x)

    price = price_byn(ad)
    head = [f"🆕 {ad.get('subject') or 'Без названия'}"]
    head.append(f"💰 {fmt_money(price)}" if price else "💰 цена не указана")
    info = " · ".join(str(x) for x in (brand, size, condition) if x)
    if info:
        head.append(f"🏷 {info}")
    if place:
        head.append(f"📍 {place}")
    if ai:
        try:
            conf = int(round(float(ai.get("confidence", 0)) * 100))
        except (TypeError, ValueError):
            conf = 0
        head.append(f"🤖 {ai.get('original', '?')} · {ai.get('condition', '?')} ({conf}%)")
        if ai.get("comment"):
            head.append(f"   {str(ai['comment'])[:160]}")

    link = ad.get("ad_link") or f"https://www.kufar.by/item/{ad.get('ad_id')}"
    tail = ["", link]
    fixed = len("\n".join(head)) + len("\n".join(tail)) + 2
    room = limit - fixed
    body = (ad.get("body_short") or "").strip()
    if body and room > 40:
        if len(body) > room:
            body = body[:room].rstrip() + "…"
        return "\n".join(head) + "\n\n" + body + "\n" + "\n".join(tail)
    return "\n".join(head) + "\n" + "\n".join(tail)


# ---------------------------------------------------------------- Телеграм: отправка и приём

def tg_call(token, method, payload):
    r = http_json(f"https://api.telegram.org/bot{token}/{method}", payload)
    if not r.get("ok"):
        raise RuntimeError(r.get("description") or str(r))
    return r


def fetch_updates(token, last_update_id):
    q = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if last_update_id is not None:
        q["offset"] = int(last_update_id) + 1
    r = http_json(f"https://api.telegram.org/bot{token}/getUpdates?{urllib.parse.urlencode(q)}")
    if not r.get("ok"):
        raise RuntimeError(r.get("description") or str(r))
    return r.get("result") or []


def send_ad(token, chat_id, ad, ai):
    images = [i for i in (ad.get("images") or []) if i.get("path")]
    if images:
        try:
            tg_call(token, "sendPhoto", {
                "chat_id": chat_id,
                "photo": image_url(images[0]),
                "caption": format_ad(ad, ai, limit=1024),
            })
            return
        except Exception as e:  # noqa: BLE001
            print(f"  sendPhoto не прошёл ({e}), отправляю текстом")
    tg_call(token, "sendMessage", {
        "chat_id": chat_id,
        "text": format_ad(ad, ai, limit=4000),
        "disable_web_page_preview": False,
    })


# ---------------------------------------------------------------- Команды в чате

def _words(arg):
    return [w.strip() for w in arg.replace(",", " ").split() if w.strip()][:20]


def cfg_summary(cfg, sent_count):
    params = cfg.get("params") or {}
    cat = str(cfg.get("cat", ""))
    cat_line = f"{cat} — {CATS[cat]}" if cat in CATS else cat
    rgn = str(params.get("rgn", ""))
    region = REGION_NAMES.get(rgn, f"rgn={rgn}") if rgn else "вся Беларусь"
    minp = cfg.get("min_price_byn", 0) or 0
    maxp = cfg.get("max_price_byn", NO_MAX)
    max_txt = "без верхнего лимита" if not maxp or maxp >= NO_MAX else f"до {fmt_money(maxp)}"
    pf = cfg.get("param_filters") or {}
    condition = ", ".join(str(x) for x in (pf.get("condition") or [])) or "любое"
    extra = []
    for k, v in pf.items():
        if k == "condition":
            continue
        extra.append(f"{k}={' / '.join(str(x) for x in (v if isinstance(v, list) else [v]))}")
    inc = ", ".join(cfg.get("include_words") or []) or "—"
    exc = ", ".join(cfg.get("exclude_words") or []) or "—"
    ai = cfg.get("ai") or {}
    lines = [
        "⚙️ Текущие фильтры",
        f"Категория: {cat_line}",
        f"Регион: {region}",
        f"Цена: от {fmt_money(minp)}, {max_txt}",
        f"Состояние: {condition}",
        f"Слова (любое из): {inc}",
        f"Исключения: {exc}",
    ]
    if extra:
        lines.append("Точные поля: " + "; ".join(extra))
    lines.append(f"AI-проверка фото: {'вкл (' + str(ai.get('model', '')) + ')' if ai.get('enabled') else 'выкл'}")
    lines.append(f"Уведомления: {'на паузе' if cfg.get('paused') else 'вкл'}")
    lines.append(f"Уже отправлено объявлений: {sent_count}")
    return "\n".join(lines)


def handle_command(text, cfg, sent_count):
    """Возвращает (ответ, изменён_ли_config). cfg мутируется на месте."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return "Я понимаю только команды. Список: /help", False
    parts = raw.split(None, 1)
    cmd = parts[0][1:].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    low = arg.lower()

    if cmd in ("start", "help", "помощь"):
        return HELP, False
    if cmd in ("show", "status", "settings", "настройки"):
        return cfg_summary(cfg, sent_count), False

    if cmd in ("max", "min"):
        if not arg:
            return f"Напиши число в белорусских рублях (Br): /{cmd} 900", False
        arg_norm = arg.replace("\u00a0", " ")
        m = re.search(r"\d+(?: \d+)*(?:[.,]\d+)?", arg_norm)
        if not m:
            return "Нужно число в белорусских рублях, например: /max 900", False
        val = float(m.group(0).replace(" ", "").replace(",", "."))
        if val < 0:
            return "Цена не может быть отрицательной", False
        val = int(val) if val.is_integer() else round(val, 2)
        if cmd == "max":
            if val == 0:
                cfg["max_price_byn"] = NO_MAX
                return "✅ Максимальная цена: без ограничения", True
            cfg["max_price_byn"] = val
            return f"✅ Максимальная цена: {fmt_money(val)}", True
        cfg["min_price_byn"] = val
        return f"✅ Минимальная цена: {fmt_money(val)}", True

    if cmd in ("words", "keywords", "слова"):
        if not arg:
            cfg["include_words"] = []
            return "✅ Слова-триггеры очищены (буду присылать всё подходящее по другим фильтрам)", True
        words = _words(arg)
        cfg["include_words"] = words
        return "✅ Слова (достаточно любого): " + ", ".join(words), True

    if cmd in ("add", "добавить"):
        word = arg.strip()
        if not word:
            return "Напиши слово: /add зимняя куртка", False
        items = cfg.get("include_words") or []
        if any(str(x).lower() == word.lower() for x in items):
            return f"«{word}» уже в списке", False
        items.append(word[:100])
        cfg["include_words"] = items[:20]
        return f"✅ Добавил слово: {word}", True

    if cmd in ("del", "remove", "убрать"):
        if not arg:
            return "Напиши слово: /del зимняя куртка", False
        items = cfg.get("include_words") or []
        keep = [x for x in items if str(x).lower() != low]
        if len(keep) == len(items):
            return f"Слова «{arg}» в списке нет", False
        cfg["include_words"] = keep
        return f"✅ Убрал слово: {arg}", True

    if cmd in ("ban", "exclude", "бан"):
        word = arg.strip()
        if not word:
            return "Напиши слово: /ban реплика", False
        items = cfg.get("exclude_words") or []
        if any(str(x).lower() == word.lower() for x in items):
            return f"«{word}» уже в исключениях", False
        items.append(word[:100])
        cfg["exclude_words"] = items[:50]
        return f"✅ Добавил в исключения: {word}", True

    if cmd in ("unban", "unexclude", "разбан"):
        if not arg:
            return "Напиши слово: /unban реплика", False
        items = cfg.get("exclude_words") or []
        keep = [x for x in items if str(x).lower() != low]
        if len(keep) == len(items):
            return f"Слова «{arg}» в исключениях нет", False
        cfg["exclude_words"] = keep
        return f"✅ Убрал из исключений: {arg}", True

    if cmd in ("cat", "category", "категория"):
        if not arg:
            lines = ["Категории (проверены):"]
            for k, v in CATS.items():
                lines.append(f"{k} — {v}")
            lines += ["", "Установить: /cat 19020"]
            return "\n".join(lines), False
        if not arg.isdigit():
            return "Категория — это число из списка /cat", False
        cfg["cat"] = arg
        return f"✅ Категория: {arg}" + (f" — {CATS[arg]}" if arg in CATS else ""), True

    if cmd in ("city", "region", "город", "регион"):
        params = cfg.setdefault("params", {})
        if not arg:
            r = str(params.get("rgn", ""))
            now = REGION_NAMES.get(r, f"rgn={r}") if r else "вся Беларусь"
            return (f"Сейчас регион: {now}\n"
                    "Поставить: /city Минск | Минская | Брест | Витебск | Гомель | Гродно | Могилев | все"), False
        if low in ("все", "all", "any", "любой", "любая"):
            params.pop("rgn", None)
            return "✅ Регион: вся Беларусь (rgn не задан)", True
        code = CITY_CODES.get(low)
        if not code:
            return ("Не знаю такой город. Варианты: Минск, Минская, Брест, Витебск, "
                    "Гомель, Гродно, Могилев, все"), False
        params["rgn"] = code
        return f"✅ Регион: {REGION_NAMES[code]}", True

    if cmd in ("condition", "состояние"):
        pf = cfg.get("param_filters") or {}
        if not arg:
            cur = ", ".join(str(x) for x in (pf.get("condition") or [])) or "не задано"
            return f"Сейчас: {cur}\n/condition Новое | /condition бу | /condition любое", False
        if low in ("новое", "new", "новый"):
            pf["condition"] = ["Новое"]
            cfg["param_filters"] = pf
            return "✅ Только новые вещи", True
        if low in ("бу", "б/у", "б.у", "used"):
            pf["condition"] = ["Б/у"]
            cfg["param_filters"] = pf
            return "✅ Только б/у", True
        if low in ("любое", "any", "все", "off", "нет"):
            if "condition" in pf:
                pf.pop("condition")
                if pf:
                    cfg["param_filters"] = pf
                else:
                    cfg.pop("param_filters", None)
                return "✅ Состояние: любое", True
            return "Состояние и так не ограничено", False
        return "Варианты: /condition Новое | /condition бу | /condition любое", False

    if cmd in ("param", "поле"):
        key, _, val = arg.partition(" ")
        key, val = key.strip(), val.strip()
        if not key or not val:
            return ("Формат: /param имя_поля значение\n"
                    "Например: /param women_clothes_brand Nike\n"
                    "Несколько через запятую: /param women_clothes_brand Nike, Adidas"), False
        if not re.fullmatch(r"[a-z0-9_]{1,40}", key):
            return "Имя поля — латиница/цифры/подчёркивание, например women_clothes_brand", False
        vals = [v.strip() for v in val.split(",") if v.strip()][:20]
        pf = cfg.setdefault("param_filters", {})
        pf[key] = vals
        return f"✅ Поле {key} = {', '.join(vals)}", True

    if cmd in ("unparam", "убратьполе"):
        key = arg.strip()
        pf = cfg.get("param_filters") or {}
        if key not in pf:
            return f"Поля {key} в фильтрах нет", False
        pf.pop(key)
        if pf:
            cfg["param_filters"] = pf
        else:
            cfg.pop("param_filters", None)
        return f"✅ Убрал поле {key}", True

    if cmd == "ai":
        if low in ("on", "вкл", "включить", "1", "true", "да"):
            cfg.setdefault("ai", {})["enabled"] = True
            extra = "" if os.environ.get("GEMINI_API_KEY") else " (но в секретах GitHub нет GEMINI_API_KEY — проверка не заработает)"
            return "✅ AI-проверка фото включена" + extra, True
        if low in ("off", "выкл", "выключить", "0", "false", "нет"):
            cfg.setdefault("ai", {})["enabled"] = False
            return "✅ AI-проверка фото выключена", True
        return "Формат: /ai on или /ai off", False

    if cmd == "model":
        ai = cfg.setdefault("ai", {})
        if not arg:
            return (f"Сейчас модель: {ai.get('model') or '(по умолчанию ' + DEFAULT_MODEL + ')'}\n"
                    f"Рекомендуемая: {DEFAULT_MODEL}\n"
                    f"Поставить: /model {DEFAULT_MODEL}\n"
                    "Список доступных для твоего ключа: https://generativelanguage.googleapis.com/v1beta/models?key=КЛЮЧ"), False
        if not re.fullmatch(r"[A-Za-z0-9._-]{3,60}", arg):
            return "Имя модели — латиница, цифры, точка, дефис. Пример: /model gemini-3.5-flash-lite", False
        ai["model"] = arg
        return f"✅ Модель AI: {arg}", True

    if cmd in ("pause", "пауза", "стоп"):
        cfg["paused"] = True
        return "⏸ Уведомления на паузе. Включить: /resume", True
    if cmd in ("resume", "продолжить"):
        cfg["paused"] = False
        return "▶️ Уведомления снова включены", True

    return f"Не знаю команду /{cmd}. Список: /help", False


# ---------------------------------------------------------------- Состояние

def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print("state.json битый, начинаю с нуля")
    return {"sent": [], "last_push": None}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- Главный цикл

def process_commands(token, chat_id, cfg, state, sent_count):
    """Читает новые сообщения из Telegram, применяет команды. Возвращает (config_changed, updates_handled)."""
    try:
        updates = fetch_updates(token, state.get("last_update_id"))
    except Exception as e:  # noqa: BLE001
        print(f"getUpdates FAIL: {e}")
        if "HTTP 401" in str(e) or "HTTP 404" in str(e):
            raise
        return False, False

    config_changed = False
    handled = False
    for upd in updates:
        handled = True
        state["last_update_id"] = upd["update_id"]  # даже чужие апдейты: чтобы не читать их вечно
        msg = upd.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(chat_id):
            print(f"команда из чужого чата {(msg.get('chat') or {}).get('id')} — игнорирую")
            continue
        reply, changed = handle_command(msg.get("text") or "", cfg, sent_count)
        if changed:
            config_changed = True
        if reply:
            try:
                tg_call(token, "sendMessage", {
                    "chat_id": chat_id, "text": reply[:4000], "disable_web_page_preview": True,
                })
            except Exception as e:  # noqa: BLE001
                print(f"  ответ на команду не ушёл: {e}")
        print(f"команда: {(msg.get('text') or '')[:60]!r} -> {'изменено' if changed else 'показано'}")
    return config_changed, handled


def main():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    config_changed = migrate_config(cfg)  # старые лимиты в $ -> Br
    state = load_state()
    sent = state.get("sent") or []
    sent_set = set(sent)

    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    ai_key = os.environ.get("GEMINI_API_KEY", "").strip()
    dry_run = not token or not chat_id

    updates_handled = False
    if not dry_run:
        cmd_changed, updates_handled = process_commands(token, chat_id, cfg, state, len(sent))
        config_changed = config_changed or cmd_changed
        if config_changed:
            save_config(cfg)
            print("config.json обновлён (команды из чата / пересчёт цен в Br)")

    ai = cfg.get("ai") or {}
    ai_on = bool(ai.get("enabled")) and bool(ai_key)
    if ai.get("enabled") and not ai_key:
        print("AI включён в конфиге, но нет GEMINI_API_KEY — проверка фото пропускается")

    fresh = []
    ads = []
    if cfg.get("paused"):
        print("На паузе: Куфар не опрашиваю")
    else:
        ads = fetch_ads(cfg)
        print(f"api: {len(ads)} объявлений получено")
        fresh = [a for a in ads if a.get("ad_id") not in sent_set and matches(a, cfg)]
        fresh.sort(key=lambda a: a.get("list_time") or "", reverse=True)
        fresh = fresh[: int(cfg.get("max_messages_per_run", 10))]
        print(f"новых подходящих: {len(fresh)}")

    if dry_run:
        print("DRY RUN (нет TELEGRAM_TOKEN/TELEGRAM_CHAT_ID) — только показываю:")
        print(cfg_summary(cfg, len(sent)))
        for ad in fresh:
            print("-" * 40)
            print(format_ad(ad))
        return

    if not sent and cfg.get("seed_on_first_run", True):
        state["sent"] = [a.get("ad_id") for a in ads if a.get("ad_id")][:SENT_LIMIT]
        state["last_push"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        save_state(state)
        print(f"первый запуск: запомнил {len(state['sent'])} текущих объявлений, "
              "отправка начнётся со следующего раза")
        return

    sent_now = []
    ai_budget = int(ai.get("max_checks_per_run", 5))
    for ad in fresh:
        verdict = None
        if ai_on and ai_budget > 0:
            ai_budget -= 1
            verdict = ai_check(ad, cfg, ai_key)
            if verdict:
                print(f"  ai {ad['ad_id']}: {verdict.get('original')} / {verdict.get('condition')}")
        try:
            send_ad(token, chat_id, ad, verdict)
            sent_now.append(ad["ad_id"])
            print(f"отправлено {ad['ad_id']}: {ad.get('subject')}")
        except Exception as e:  # noqa: BLE001 — одно сообщение не должно ронять пачку
            print(f"ошибка отправки {ad['ad_id']}: {e}")

    now = datetime.now(timezone.utc)
    last_push = state.get("last_push")
    try:
        stale = not last_push or (now - datetime.fromisoformat(last_push)) > timedelta(days=KEEPALIVE_DAYS)
    except ValueError:
        stale = True

    if sent_now:
        state["sent"] = (sent_now + sent)[:SENT_LIMIT]
    if sent_now or stale or updates_handled:
        state["last_push"] = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        save_state(state)
        print(f"state сохранён (всего помню {len(state['sent'])})")
    else:
        print("state без изменений")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: {e}")
        sys.exit(1)
