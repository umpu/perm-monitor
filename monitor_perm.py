#!/usr/bin/env python3
"""
Мониторинг новостроек Пермского края на наш.дом.рф.

Файлы (рядом со скриптом):
  seen_ids.json     — технический список уже увиденных objId (для сравнения)
  seen_groups.json  — известные новостройки (ключи групп: застройщик + название + адрес)
  found_objects.txt — человекочитаемый лог: дата обнаружения + метка + данные объекта
  tg_state.json     — позиция чтения обновлений Telegram (offset)

Уведомления в Telegram включаются переменными окружения TG_TOKEN и TG_CHAT_ID;
дополнительные разрешённые чаты — TG_CHAT_IDS через запятую.
Бот приватный: карточки и приветствие уходят только в разрешённые чаты, остальным —
«бот приватный», владельцу — одно уведомление о новом незнакомце.
Только стандартная библиотека — внешние пакеты не нужны.
"""
import html, http.cookiejar, json, os, re, sys, tempfile, time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

# Портал на первом запросе отдаёт 307 с антибот-cookie spid и ждёт повтор с ней;
# общий CookieJar обязателен, иначе редирект зацикливается.
COOKIES = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIES))

TG_TOKEN   = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")   # владелец: отчёты и уведомления
TG_CHAT_IDS = [x.strip() for x in os.environ.get("TG_CHAT_IDS", "").split(",") if x.strip()]
# Кому можно слать карточки и приветствие: владелец + явно разрешённые чаты.
RECIPIENTS = list(dict.fromkeys(([TG_CHAT_ID] if TG_CHAT_ID else []) + TG_CHAT_IDS))

# Временные (сетевые / 5xx / 429) провалы отправки — только они валят прогон.
# Постоянный отказ конкретного чата (chat not found, бот заблокирован/кикнут)
# провалом прогона НЕ считается: получатель помечается невалидным и пропускается.
SEND_FAILURES = []

# --- Защита от лавины сообщений ---------------------------------------------
# Потолки выбраны консервативно под лимиты Telegram (1 сообщение/с на чат,
# 20/мин в группе, ~30/с массово) — держим заведомо ниже.
MAX_SENDS_PER_RUN_PER_CHAT = 5     # не более N карточек одному чату за прогон
MAX_SENDS_PER_HOUR_PER_CHAT = 20   # не более N карточек одному чату за скользящий час
MAX_CARDS_PER_RUN = 10             # не более N карточек за один прогон
ALERT_COOLDOWN_S = 6 * 3600        # один и тот же алерт — не чаще раза в 6 часов
INVALID_RETRY_S = 6 * 3600         # невалидный чат перепроверяем раз в TTL (≥ cooldown)
RETRY_AFTER_MAX_SLEEP = 30         # максимум ожидания по 429-retry_after
SEND_SPACING_S = float(os.environ.get("SEND_SPACING_S", "1"))   # пауза между отправками в чат (1/с)
SEND_RETRY_SLEEP = float(os.environ.get("SEND_RETRY_SLEEP", "1"))
# Постоянные причины отказа конкретного получателя (ретраить бессмысленно).
PERMANENT_MARKERS = (
    "chat not found", "bot was blocked", "bot was kicked", "bot was banned",
    "user is deactivated", "chat_id is empty", "peer_id_invalid", "peer invalid",
    "have no rights to send", "not enough rights",
)
RUN_COUNTS = {}   # счётчик отправок за текущий прогон: chat -> n
LAST_SEND = {}    # время последней отправки в чат за прогон (для 1/с)
_TG_STATE = None  # кэш tg_state.json: offset, strangers, invalid_recipients, send_history, alerts

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API_URL = "https://xn--80az8a.xn--d1aqf.xn--p1ai/%D1%81%D0%B5%D1%80%D0%B2%D0%B8%D1%81%D1%8B/api/kn/object"
REGION_CODE = 59
SEEN_FILE   = os.path.join(BASE_DIR, "seen_ids.json")
GROUPS_FILE = os.path.join(BASE_DIR, "seen_groups.json")   # известные новостройки (ключи групп)
FOUND_FILE = os.path.join(BASE_DIR, "found_objects.txt")
TG_STATE_FILE = os.path.join(BASE_DIR, "tg_state.json")   # offset чтения обновлений Telegram
PAGE_SIZE = 50
MAX_WORKERS = 10
QUICK_PAGES = 3   # быстрый режим: только первые 50–150 самых свежих записей

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://xn--80az8a.xn--d1aqf.xn--p1ai/",
    "Origin":  "https://xn--80az8a.xn--d1aqf.xn--p1ai",
}

def http_get(url, params=None, timeout=30):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=HEADERS)
    with OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def fetch_page(offset):
    params = {"offset": offset, "limit": PAGE_SIZE, "objStatus": 0,
              "place": REGION_CODE,
              "sortField": "objPublDt", "sortType": "desc"}
    for attempt in range(3):
        try:
            d = http_get(API_URL, params).get("data", {})
            return d.get("list", []), d.get("total", 0)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))

def object_url(obj_id):
    """Карточка объекта в каталоге (проверено в браузере 2026-11-10)."""
    return f"https://наш.дом.рф/сервисы/каталог-новостроек/объект/{obj_id}"

def quarter(d):
    """'2029-03-31' → 'I кв. 2029'."""
    try:
        y, m = d.split("-")[0], int(d.split("-")[1])
        return f"{('I', 'II', 'III', 'IV')[(m - 1) // 3]} кв. {y}"
    except Exception:
        return d or "?"

def norm_name(s):
    """«Новый Парковый. Этап 2» и «… Этап 3» — один проект: срезаем номер этапа/очереди/корпуса."""
    s = (s or "").strip().strip('"').lower()
    s = re.sub(r"\s*[.,—-]?\s*(этап|очередь|корпус|литер|секция|дом)\s*№?\s*[0-9ivx]+.*$", "", s)
    return s.strip(" .—-")

def clean_name(raw):
    """Название без внешних кавычек; парные ASCII-кавычки внутри — «…», одиночная убирается."""
    name = (raw or "").strip()
    while len(name) >= 2 and name[0] in "\"'«»„“" and name[-1] in "\"'«»„“":
        name = name[1:-1].strip()
    out, opened = [], False
    for ch in name:
        if ch == '"':
            out.append("»" if opened else "«")
            opened = not opened
        else:
            out.append(ch)
    if opened:  # непарная кавычка в данных — не оставляем висящую
        for i in range(len(out) - 1, -1, -1):
            if out[i] == "«":
                del out[i]
                break
    return "".join(out).strip()

def group_key(o):
    """Новостройка = проект застройщика: название без номера этапа/корпуса,
    иначе — адрес. Так новый этап уже известного проекта не считается новостью."""
    dev = (o.get("developer") or {}).get("devId")
    name = norm_name(o.get("objCommercNm"))
    if name:
        return ("n", dev, name)
    return ("a", dev, o.get("objAddr") or "")

def group_info(objs):
    o = objs[0]
    dev = (o.get("developer") or {}).get("shortName") or "?"
    name = clean_name(o.get("objCommercNm")) or "объект без названия"
    addr = o.get("objAddr") or "?"
    dates = sorted(d for d in {x.get("objReady100PercDt") or "" for x in objs} if d)
    when = "?" if not dates else (
        quarter(dates[0]) if len(dates) < 2 else f"{quarter(dates[0])} — {quarter(dates[-1])}")
    ids = ", ".join(str(x["objId"]) for x in sorted(objs, key=lambda x: x["objId"]))
    n = len(objs)
    newest = max(x["objId"] for x in objs)
    return name, addr, dev, when, ids, n, newest

def group_line(objs):
    name, addr, dev, when, ids, n, newest = group_info(objs)
    corpus = "корпус" if n == 1 else f"корпусов {n}"
    return f"«{name}» | {addr} | {dev} | {corpus} | ID {ids} | {object_url(newest)}"

def esc(s):
    return html.escape(str(s), quote=False)

def card_text(objs):
    """Карточка для Telegram (parse_mode=HTML): название ЖК жирным, текст экранирован."""
    name, addr, dev, when, ids, n, newest = group_info(objs)
    lines = [f"<b>{esc(name)}</b>", esc(addr), esc(dev)]
    if n > 1:
        lines += [f"корпусов {n}", f"ID: {ids}"]
    lines += ["", esc(object_url(newest))]
    return "\n".join(lines)

def tg_api(method, params=None, timeout=15):
    """Вызов Telegram Bot API; None — если токен не задан."""
    if not TG_TOKEN:
        return None
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "description": str(e)}
    except Exception as e:
        return {"ok": False, "description": str(e)}

def classify_telegram(resp, exc=None):
    """Разложить отказ Telegram на постоянный и временный.

    Возвращает (kind, detail, retry_after), kind ∈ {"ok","permanent","transient"}.
    """
    if exc is not None:
        return ("transient", str(exc), None)
    if resp and resp.get("ok"):
        return ("ok", resp.get("result", {}).get("message_id"), None)
    resp = resp or {}
    desc = resp.get("description") or "нет ответа от Telegram"
    low = str(desc).lower()
    retry_after = (resp.get("parameters") or {}).get("retry_after")
    code = resp.get("error_code")
    if retry_after is not None or code == 429:
        return ("transient", desc, retry_after)      # flood control — временно, по retry_after
    if isinstance(code, int) and 500 <= code < 600:
        return ("transient", desc, None)             # сбой на стороне Telegram
    if any(m in low for m in PERMANENT_MARKERS):
        return ("permanent", desc, None)             # чат невалиден / бот заблокирован
    if code == 403:
        return ("permanent", desc, None)
    # 400 бывает и из-за формата карточки (parse entities, слишком длинный текст):
    # такой ответ не делает чат невалидным. Постоянные отказы ловятся выше.
    return ("transient", desc, None)                 # прочее считаем временным


def _tg_send(text, chat_id, timeout=15):
    """Одна отправка sendMessage. Возвращает (kind, detail, retry_after).

    Без токена (локальный прогон) отправка не выполняется.
    При 429 — один ограниченный повтор после retry_after.
    """
    if not TG_TOKEN:
        return ("skipped", None, None)
    payload = {"chat_id": chat_id, "text": str(text)[:4000],
               "parse_mode": "HTML", "disable_web_page_preview": "true"}
    kind, detail, retry_after = classify_telegram(tg_api("sendMessage", payload, timeout=timeout))
    if kind == "transient" and retry_after and SEND_RETRY_SLEEP > 0:
        wait = min(float(retry_after), RETRY_AFTER_MAX_SLEEP)
        if 0 < wait <= RETRY_AFTER_MAX_SLEEP:
            time.sleep(wait)
            kind, detail, retry_after = classify_telegram(
                tg_api("sendMessage", payload, timeout=timeout))
    return (kind, detail, retry_after)


def send_telegram(text, chat_id=None, count_failure=True):
    """Простое сообщение (приветствие, «бот приватный», тест).

    Временный провал при count_failure=True попадает в SEND_FAILURES (валят прогон);
    постоянный отказ чата прогон не валит.
    """
    chat_id = chat_id or (RECIPIENTS[0] if RECIPIENTS else "")
    if not TG_TOKEN:
        return False  # токена нет — локальный запуск без уведомлений
    if not chat_id:
        msg = "TG_CHAT_ID/TG_CHAT_IDS не заданы, а TG_TOKEN задан"
        print("Telegram error:", msg)
        if count_failure:
            SEND_FAILURES.append(msg)
        return False
    kind, detail, _ = _tg_send(text, chat_id)
    if kind == "ok":
        print("Telegram: message_id", detail)
        return True
    if kind == "permanent":
        print("Telegram permanent:", detail)   # не валит прогон
        return False
    print("Telegram transient:", detail)
    if count_failure:
        SEND_FAILURES.append(detail)
    return False


def tg_state():
    """Общий кэш tg_state.json с полями защиты от лавины."""
    global _TG_STATE
    if _TG_STATE is None:
        st = load_tg_state()
        st.setdefault("invalid_recipients", [])
        st.setdefault("invalid_since", {})
        st.setdefault("send_history", {})
        st.setdefault("alerts", {})
        _TG_STATE = st
    return _TG_STATE


def _hour_count(st, chat, now):
    hist = [t for t in st["send_history"].get(chat, []) if now - float(t) < 3600]
    st["send_history"][chat] = hist
    return len(hist)


def budget_allows(st, chat):
    """Не превышен ли потолок отправок для чата (за прогон и за скользящий час)."""
    now = time.time()
    if RUN_COUNTS.get(chat, 0) >= MAX_SENDS_PER_RUN_PER_CHAT:
        return False
    if _hour_count(st, chat, now) >= MAX_SENDS_PER_HOUR_PER_CHAT:
        return False
    return True


def record_send(st, chat):
    RUN_COUNTS[chat] = RUN_COUNTS.get(chat, 0) + 1
    st["send_history"].setdefault(chat, []).append(time.time())
    LAST_SEND[chat] = time.time()


def alert_once(st, key, text):
    """Одно уведомление владельцу на ключ, не чаще ALERT_COOLDOWN_S."""
    now = time.time()
    if now - float(st["alerts"].get(key, 0)) < ALERT_COOLDOWN_S:
        return False
    st["alerts"][key] = now
    send_telegram(text, chat_id=(TG_CHAT_ID or None), count_failure=False)
    return True


def deliver_card(text, recipients, st):
    """Разослать карточку по получателям с потолками и классификацией ошибок.

    Доставленной считается, если ушла хотя бы одному валидному получателю
    (в приоритете — владельцу). Провал вспомогательного чата НЕ делает карточку
    недоставленной. Возвращает dict: delivered, transient, capped, disabled.
    """
    if not TG_TOKEN:
        # Локальный прогон без токена: ничего не отправляем и не пишем
        # фиктивную историю отправок в tg_state.json.
        return {"delivered": False, "transient": False, "capped": False, "disabled": True}
    if not recipients:
        msg = "TG_TOKEN задан, но получатели (TG_CHAT_ID/TG_CHAT_IDS) не заданы"
        print("Telegram error:", msg)
        SEND_FAILURES.append(msg)
        return {"delivered": False, "transient": True, "capped": False, "disabled": False}
    delivered = False
    transient = False
    capped = False
    disabled = False
    invalid = set(st["invalid_recipients"])
    since = st["invalid_since"]
    now = time.time()
    for chat in recipients:
        retry = False
        if chat in invalid:
            # Самолечение: невалидный чат перепроверяем раз в INVALID_RETRY_S.
            if now - float(since.get(chat, 0)) > INVALID_RETRY_S:
                retry = True
            else:
                continue
        if not budget_allows(st, chat):
            capped = True
            print(f"Telegram cap: {chat} — потолок отправок за окно")
            alert_once(st, f"cap:{chat}",
                       "Мониторинг новостроек: сработал потолок отправок в чат "
                       f"{chat}. Отправки приостановлены до восстановления окна.")
            continue  # чат остаётся в invalid: под потолком НЕ разжалован
        if retry:
            # Снимаем метку только когда реально дошли до попытки отправки.
            invalid.discard(chat)
            since.pop(chat, None)
            print(f"Telegram retry invalid: {chat}")
        last = LAST_SEND.get(chat)
        if last and SEND_SPACING_S > 0:
            gap = time.time() - last
            if gap < SEND_SPACING_S:
                time.sleep(SEND_SPACING_S - gap)
        kind, detail, _ = _tg_send(text, chat)
        if kind == "ok":
            delivered = True
            invalid.discard(chat)
            since.pop(chat, None)
            record_send(st, chat)
            print("Telegram: message_id", detail)
        elif kind == "skipped":
            disabled = True
        elif kind == "permanent":
            if chat not in invalid:
                invalid.add(chat)
                since[chat] = now
                alert_once(st, f"bad_chat:{chat}",
                           "Мониторинг новостроек: постоянный сбой отправки в чат "
                           f"{chat}: {detail}. Чат помечен невалидным и пропущен; "
                           "проверьте TG_CHAT_IDS.")
            print(f"Telegram permanent: {chat} — {detail}")
        else:
            transient = True
            print(f"Telegram transient: {chat} — {detail}")
    st["invalid_recipients"] = sorted(invalid)
    st["invalid_since"] = {k: v for k, v in since.items() if k in invalid}
    return {"delivered": delivered, "transient": transient, "capped": capped,
            "disabled": disabled}


def deliver_and_classify(records, recipients, st):
    """Отправить карточки и вернуть (undelivered, skipped) — наборы group_key.

    undelivered — временный/потолочный сбой без доставки: повторить в след. прогоне.
    skipped     — все получатели постоянно невалидны и доставки нет: чтобы не
                  крутить бесконечный ретрай, объект считается разобранным (в seen).
    """
    undelivered = set()
    skipped = set()
    if not records:
        return undelivered, skipped
    if TG_TOKEN and not recipients:
        msg = "TG_TOKEN задан, но получатели (TG_CHAT_ID/TG_CHAT_IDS) не заданы"
        print("Telegram error:", msg)
        SEND_FAILURES.append(msg)
        return {group_key(g[0]) for g in records}, skipped
    for i, g in enumerate(records):
        key = group_key(g[0])
        if i >= MAX_CARDS_PER_RUN:
            # Не отправленные из-за лимита карточки нельзя помечать обработанными:
            # уведомление потерялось бы навсегда.
            undelivered.add(key)
            print(f"Telegram cap: карточка отложена (лимит {MAX_CARDS_PER_RUN} за прогон)")
            continue
        res = deliver_card(card_text(g), recipients, st)
        if res["delivered"] or res.get("disabled"):
            continue
        if res["transient"] or res["capped"]:
            undelivered.add(key)
        else:
            skipped.add(key)   # только постоянные отказы: ретраить нечего
    return undelivered, skipped


def fail_if_send_errors():
    """Провал шага только при ВРЕМЕННЫХ сбоях отправки.

    Постоянный отказ чата (chat not found / бот заблокирован) и потолок отправок
    прогон НЕ валят — иначе один битый чат делал бы 99/99 запусков красными.
    """
    if SEND_FAILURES:
        print(f"ОШИБКА: сообщений не отправлено — {len(SEND_FAILURES)}; "
              f"первая причина: {SEND_FAILURES[0]}")
        sys.exit(1)

def load_tg_state():
    try:
        with open(TG_STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_tg_state(st=None):
    try:
        with open(TG_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st if st is not None else tg_state(), f)
    except Exception as e:
        print("tg_state не сохранён:", e)

def latest_object():
    """Последняя новостройка в списке: максимальный objId среди свежих записей."""
    try:
        first, _ = fetch_page(0)
        perm = [o for o in first if o.get("rpdRegionCd") == REGION_CODE]
        return max(perm, key=lambda x: x["objId"]) if perm else None
    except Exception as e:
        print("Пример для приветствия недоступен:", e)
        return None

def greeting_text():
    text = ("Привет! Это приватный бот мониторинга новостроек Пермского края.\n"
            "Когда на наш.дом.рф появляется новая новостройка, я присылаю карточку.")
    o = latest_object()
    if o:
        text += ("\n\nНиже — пример карточки. Сейчас это последняя новостройка в списке:\n\n"
                 + card_text([o]))
    return text

def who_msg(msg):
    """«Имя Фамилия @username» автора сообщения (для уведомления владельцу)."""
    who = msg.get("from") or {}
    name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x).strip()
    uname = f" @{who['username']}" if who.get("username") else ""
    return esc(name or "без имени") + esc(uname)

def handle_updates():
    """Приём обновлений: /start — приветствие разрешённым чатам, всем остальным —
    «бот приватный», а владельцу одно уведомление о новом незнакомце."""
    if not TG_TOKEN:
        return
    st = tg_state()
    resp = tg_api("getUpdates", {"offset": st.get("offset", 0), "timeout": 0,
                                 "allowed_updates": '["message"]'})
    if not resp:
        return
    if not resp.get("ok"):
        print("Telegram getUpdates:", resp.get("description"))
        return
    allowed = set(RECIPIENTS)
    strangers = set(st.get("strangers") or [])
    for upd in resp.get("result", []):
        st["offset"] = max(st.get("offset", 0), upd["update_id"] + 1)
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        text = (msg.get("text") or "").strip()
        if not chat_id:
            continue
        if chat_id not in allowed:
            send_telegram("Этот бот приватный.", chat_id=chat_id, count_failure=False)
            if chat_id not in strangers:
                strangers.add(chat_id)
                send_telegram("Незнакомый чат написал боту: " + who_msg(msg) +
                              f"\nid {chat_id}. Ответил «Этот бот приватный».\n"
                              "Если это ваш человек — пришлите id, добавлю в TG_CHAT_IDS.",
                              count_failure=False)
            continue
        cmd = text.split()[0].split("@")[0] if text else ""
        if cmd == "/start":
            send_telegram(greeting_text(), chat_id=chat_id, count_failure=False)
    st["strangers"] = sorted(strangers)
    save_tg_state()

def scan(max_pages=None):
    first, total = fetch_page(0)
    if not first:
        return []
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    if max_pages:
        pages = min(pages, max_pages)
    all_objects = list(first)
    offsets = list(range(PAGE_SIZE, pages * PAGE_SIZE, PAGE_SIZE))
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        for page in ex.map(fetch_page, offsets):
            all_objects.extend(page[0])
    return all_objects

def load_seen():
    """None — файла ещё нет (первый запуск); исключение — файл не читается."""
    if not os.path.exists(SEEN_FILE):
        return None
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("ожидается JSON-список")
        return set(data)
    except Exception as e:
        raise RuntimeError(f"Не удалось прочитать {SEEN_FILE}: {e}") from e

def load_seen_groups():
    """None — файла ещё нет (первый прогон); исключение — файл не читается."""
    if not os.path.exists(GROUPS_FILE):
        return None
    try:
        with open(GROUPS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list) or not all(isinstance(k, (list, tuple)) for k in data):
            raise ValueError("ожидается JSON-список ключей групп")
        return {tuple(k) for k in data}
    except Exception as e:
        raise RuntimeError(f"Не удалось прочитать {GROUPS_FILE}: {e}") from e

def atomic_write_text(path, text):
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def save_seen_groups(keys):
    atomic_write_text(GROUPS_FILE, json.dumps(sorted(k for k in keys), ensure_ascii=False))

def main():
    RUN_COUNTS.clear()
    LAST_SEND.clear()
    if "--test-send" in sys.argv:
        perm = [o for o in scan() if o.get("rpdRegionCd") == REGION_CODE]
        if not perm:
            print("В каталоге нет объектов региона.")
            sys.exit(1)
        o = max(perm, key=lambda x: x["objId"])
        print(f"тест: последняя новостройка ID {o['objId']}: {o.get('objAddr')}")
        send_telegram("Тест из CI — так будет выглядеть карточка:\n\n" + card_text([o]))
        print("тест отправлен")
        fail_if_send_errors()
        return

    if "--test-greeting" in sys.argv:
        send_telegram(greeting_text())
        print("приветствие отправлено")
        fail_if_send_errors()
        return

    handle_updates()

    quick = "--quick" in sys.argv
    try:
        all_objects = scan(QUICK_PAGES if quick else None)
    except Exception as e:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Ошибка API: {e}")
        sys.exit(1)
    if not all_objects:
        print("API вернул пустой список.")
        SEND_FAILURES.append("API вернул пустой список")
        fail_if_send_errors()
        return

    try:
        seen = load_seen()
    except RuntimeError as e:
        print(f"ОШИБКА: {e}; состояние не изменено")
        sys.exit(1)
    perm = [o for o in all_objects if o.get("rpdRegionCd") == REGION_CODE]
    if not perm:
        if quick:
            print("В свежих записях нет объектов региона.")
            return
        print("API не вернул объектов региона.")
        SEND_FAILURES.append("API не вернул объектов региона")
        fail_if_send_errors()
        return
    seen_missing = seen is None
    if seen_missing:
        if os.path.exists(FOUND_FILE) or os.path.exists(GROUPS_FILE):
            print(f"ОШИБКА: {SEEN_FILE} отсутствует, но файлы состояния уже есть; "
                  "состояние не изменено")
            sys.exit(1)
        seen = set()
    elif not seen and os.path.exists(FOUND_FILE):
        print(f"ОШИБКА: {SEEN_FILE} пуст, но журнал {FOUND_FILE} есть; "
              "состояние не изменено")
        sys.exit(1)
    new_ids = {o["objId"] for o in perm} - seen

    # Новое появилось в свежих записях — тогда берём полный список,
    # чтобы занести в журнал всё и не потерять объект, вставший не по порядку дат.
    if quick and new_ids:
        print("Новое в свежих записях — полный проход по API")
        all_objects = scan()
        perm = [o for o in all_objects if o.get("rpdRegionCd") == REGION_CODE]
        new_ids = {o["objId"] for o in perm} - seen

    by_id = {o["objId"]: o for o in perm}
    current_ids = set(by_id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    baseline = seen_missing or (not seen and not os.path.exists(FOUND_FILE))

    # Корпуса одной новостройки — одна запись: группируем по застройщику, названию и адресу.
    groups = {}
    undelivered = set()   # группы: временный/потолочный сбой — повторить в след. прогоне
    skipped = set()       # группы: все получатели постоянно невалидны — не ретраить
    for i in new_ids:
        o = by_id[i]
        groups.setdefault(group_key(o), []).append(o)

    # Новый корпус в уже известной новостройке — не новость: молча добавляем в seen.
    try:
        known = load_seen_groups()
    except RuntimeError as e:
        print(f"ОШИБКА: {e}; состояние не изменено")
        sys.exit(1)
    first_groups = known is None
    if first_groups:
        if seen_missing:
            known = set()
        else:
            # seen_ids есть, а список известных ЖК пропал/не читается: не превращаем
            # весь текущий каталог в лавину «новых» — останавливаем прогон.
            print(f"ОШИБКА: {GROUPS_FILE} отсутствует при непустом {SEEN_FILE}; "
                  "состояние не изменено")
            sys.exit(1)
    elif not known and seen:
        print(f"ОШИБКА: {GROUPS_FILE} пуст при непустом {SEEN_FILE}; "
              "состояние не изменено")
        sys.exit(1)
    records = sorted((g for k, g in groups.items() if k not in known),
                     key=lambda g: max((o.get("objPublDt") or "") for o in g),
                     reverse=True)
    quiet = len(groups) - len(records)

    if baseline:
        lines = [
            f"# Базовая линия от {now}: объектов {len(current_ids)}, новостроек {len(records)}",
            "# Формат: дата обнаружения | метка | новостройка | адрес | застройщик | ввод | корпусов | ID",
        ]
        lines += [f"{now} | базовая линия | {group_line(g)}" for g in records]
        atomic_write_text(FOUND_FILE, "\n".join(lines) + "\n")
        print(f"Базовая линия записана: {len(records)} новостроек ({len(current_ids)} объектов) → {FOUND_FILE}")
    else:
        if records:
            print(f"[{now}] Новых новостроек: {len(records)} (объектов {len(new_ids)})")
            for g in records:
                print(f"  {group_line(g)}")
            # Разослать карточки: доставка считается выполненной, если ушла хотя бы
            # одному валидному получателю. Провал вспомогательного чата не возвращает
            # объект в очередь; постоянные отказы помечают чат невалидным; потолки
            # ограничивают число отправок. См. deliver_card / deliver_and_classify.
            undelivered, skipped = deliver_and_classify(records, RECIPIENTS, tg_state())
            if skipped:
                print(f"[{now}] Пропущено (все получатели невалидны): {len(skipped)}")
            # Журнал дописываем один раз — по группам, которые не ушли в ретрай.
            # Это защищает от дублей при повторной доставке и потолочных сбоях.
            journal_groups = [g for g in records if group_key(g[0]) not in undelivered]
            if journal_groups:
                existing_lines = []
                if os.path.exists(FOUND_FILE):
                    with open(FOUND_FILE, encoding="utf-8") as f:
                        existing_lines = f.read().splitlines()
                new_lines = []
                for g in journal_groups:
                    suffix = f"| {group_line(g)}"
                    if not any(line.endswith(suffix) for line in existing_lines):
                        line = f"{now} | НОВЫЙ | {group_line(g)}"
                        new_lines.append(line)
                if new_lines:
                    prefix = ""
                    if os.path.exists(FOUND_FILE) and os.path.getsize(FOUND_FILE) > 0:
                        with open(FOUND_FILE, "rb") as f:
                            f.seek(-1, os.SEEK_END)
                            if f.read(1) != b"\n":
                                prefix = "\n"
                    with open(FOUND_FILE, "a", encoding="utf-8") as f:
                        f.write(prefix + "\n".join(new_lines) + "\n")
        else:
            tail = "" if quick else f" Всего в Пермском крае: {len(perm)}"
            print(f"[{now}] Новых объектов нет.{tail}")
        if quiet:
            print(f"[{now}] Новых корпусов в известных новостройках: {quiet} — не показываю")

    # В seen попадают все текущие объекты, кроме тех, что реально нужно повторить
    # (временный/потолочный сбой). Постоянно невалидные чаты НЕ держат объект в
    # очереди — иначе битый chat_id зацикливал бы бесконечную отправку.
    retry_ids = {o["objId"] for k, g in groups.items() if k in undelivered for o in g}
    seen |= (current_ids - retry_ids)
    atomic_write_text(SEEN_FILE, json.dumps(sorted(seen), ensure_ascii=False))
    known |= {group_key(o) for o in perm if o["objId"] not in retry_ids}
    save_seen_groups(known)
    save_tg_state()
    fail_if_send_errors()

if __name__ == "__main__":
    main()
