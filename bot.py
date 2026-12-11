#!/usr/bin/env python3
"""Telegram-бот: график отключений ДТЭК Одесса по одному адресу.

Запускается раз в ~10 минут (GitHub Actions). За один запуск:
  1. читает сайт ДТЭК, по адресу определяет группу и график;
  2. принимает новые /start, /today, /stop из Telegram;
  3. если график изменился — рассылает новый график;
  4. в MORNING_HOUR (по Киеву) — рассылает утренний график.
Состояние хранится в state.json между запусками.
Если сайт закрыт антибот-проверкой, страница открывается через Chromium (playwright).
"""
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
SITE = "https://www.dtek-oem.com.ua"
PAGE = SITE + "/ua/shutdowns"
AJAX = SITE + "/ua/ajax"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")

CITY = os.environ.get("DTEK_CITY", "м. Одеса")
STREET = os.environ.get("DTEK_STREET", "")  # напр. "вул. Дерибасівська" — как на сайте ДТЭК
HOUSE = os.environ.get("DTEK_HOUSE", "")    # напр. "10"
LABEL = os.environ.get("ADDRESS_LABEL", "") or f"{STREET}, {HOUSE}"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
ACCESS_CODE = os.environ.get("ACCESS_CODE", "")
MORNING_HOUR = int(os.environ.get("MORNING_HOUR", "7"))
REMIND_MINUTES = int(os.environ.get("REMIND_MINUTES", "30"))  # за сколько минут напоминать
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
DRY_RUN = "--dry-run" in sys.argv or not TOKEN

DAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


# ---------------------------------------------------------------- ДТЭК
def _opener():
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", UA), ("Accept-Language", "uk,ru;q=0.8")]
    return op


def _js_value(html, name):
    m = re.search(r"DisconSchedule\." + name + r"\s*=\s*", html)
    if not m:
        raise RuntimeError(f"на странице нет DisconSchedule.{name}")
    return json.JSONDecoder().raw_decode(html, m.end())[0]


def _home_body(fact):
    return urllib.parse.urlencode({
        "method": "getHomeNum",
        "data[0][name]": "city", "data[0][value]": CITY,
        "data[1][name]": "street", "data[1][value]": STREET,
        "data[2][name]": "updateFact", "data[2][value]": fact.get("update", ""),
    })


def _csrf(html):
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    if not m:
        raise RuntimeError("нет csrf-token")
    return m.group(1)


def _fetch_simple():
    """Обычный HTTP-запрос (быстро, но ДТЭК может его заблокировать)."""
    op = _opener()
    html = op.open(PAGE, timeout=40).read().decode("utf-8")
    fact = _js_value(html, "fact")
    req = urllib.request.Request(AJAX, data=_home_body(fact).encode(), headers={
        "X-CSRF-Token": _csrf(html),
        "X-Requested-With": "XMLHttpRequest",
        "Referer": PAGE,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    })
    ans = json.loads(op.open(req, timeout=40).read().decode("utf-8"))
    return fact, ans


def _fetch_browser():
    """Через настоящий браузер (Chromium) — когда сайт закрыт антибот-проверкой."""
    from playwright.sync_api import sync_playwright
    exe = os.environ.get("CHROMIUM_PATH") or None
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe)
        try:
            page = browser.new_context(locale="uk-UA", timezone_id="Europe/Kyiv").new_page()
            page.goto(PAGE, wait_until="domcontentloaded", timeout=60000)
            html = ""
            for _ in range(20):  # ждём, пока пройдёт проверка и загрузится график
                html = page.content()
                if "DisconSchedule.fact" in html and "csrf-token" in html:
                    break
                page.wait_for_timeout(1500)
            fact = _js_value(html, "fact")
            text = page.evaluate(
                """async ([url, body, token]) => {
                    const r = await fetch(url, {method: 'POST', body, headers: {
                        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                        'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest'}});
                    return await r.text();
                }""",
                [AJAX, _home_body(fact), _csrf(html)],
            )
        finally:
            browser.close()
    return fact, json.loads(text)


def fetch_dtek():
    """Возвращает (fact, house_info) с сайта ДТЭК."""
    try:
        fact, ans = _fetch_simple()
    except Exception as e:  # noqa: BLE001
        print(f"обычный запрос не прошёл ({e}), открываю через браузер", file=sys.stderr)
        fact, ans = _fetch_browser()
    if not ans.get("result"):
        raise RuntimeError("ДТЭК не нашёл улицу")
    if ans.get("fact"):  # сайт может прислать более свежий график
        fact = ans["fact"]
    houses = ans.get("data") or {}
    if HOUSE not in houses:
        raise RuntimeError(f"дом {HOUSE} не найден на {STREET}")
    return fact, houses[HOUSE]


# ------------------------------------------------------------ график
# 48 получасовых слотов: '0' свет есть, '1' света нет, '?' возможно отключение
HALF = {
    "yes": "00", "no": "11", "first": "10", "second": "01",
    "maybe": "??", "mfirst": "?0", "msecond": "0?",
}


def day_slots(hours):
    return "".join(HALF.get(hours.get(str(h), "yes"), "00") for h in range(1, 25))


def schedules_for(fact, groups):
    """{'YYYY-MM-DD': слоты} для группы(групп) адреса. Несколько групп — объединяем."""
    out = {}
    for ts, by_group in (fact.get("data") or {}).items():
        day = datetime.fromtimestamp(int(ts), KYIV).date().isoformat()
        merged = None
        for g in groups:
            if g not in by_group:
                continue
            s = day_slots(by_group[g])
            if merged is None:
                merged = s
            else:  # худший вариант из групп
                merged = "".join(max(a, b, key="0?1".index) for a, b in zip(merged, s))
        if merged is not None:
            out[day] = merged
    return dict(sorted(out.items()))


def hhmm(slot):
    return "24:00" if slot == 48 else f"{slot // 2:02d}:{30 * (slot % 2):02d}"


def intervals(slots, ch):
    res, start = [], None
    for i, c in enumerate(slots + "x"):
        if c == ch and start is None:
            start = i
        elif c != ch and start is not None:
            res.append((start, i))
            start = None
    return res


def fmt_dur(minutes):
    h, m = divmod(max(0, int(minutes)), 60)
    if h and m:
        return f"{h} ч {m} мин"
    return f"{h} ч" if h else f"{m} мин"


def next_event(scheds, now):
    """Текст про ближайшее отключение / включение."""
    base = datetime.combine(now.date(), datetime.min.time(), KYIV)
    timeline = []
    for k in range(2):  # сегодня + завтра
        d = (now.date() + timedelta(days=k)).isoformat()
        if d not in scheds:
            break
        timeline.append(scheds[d])
    if not timeline:
        return "⏳ Нет данных графика на сегодня"
    line = "".join(timeline)
    cur = (now.hour * 60 + now.minute) // 30

    def at(i):
        return base + timedelta(minutes=30 * i)

    if line[cur] == "1":
        j = cur
        while j < len(line) and line[j] == "1":
            j += 1
        if j >= len(line):
            return "🔌 Сейчас света нет по графику, время включения пока неизвестно"
        t = at(j)
        day = "" if t.date() == now.date() else "завтра "
        return f"🔌 Сейчас света нет. Включат {day}в {t:%H:%M} (через {fmt_dur((t - now).total_seconds() / 60)})"
    j = cur + 1
    while j < len(line) and line[j] != "1":
        j += 1
    if j >= len(line):
        tail = "сегодня и завтра" if len(timeline) > 1 else "сегодня"
        return f"✅ По графику отключений {tail} больше нет"
    t = at(j)
    when = f"в {t:%H:%M}" if t.date() == now.date() else f"завтра в {t:%H:%M}"
    return f"⏳ Следующее отключение через {fmt_dur((t - now).total_seconds() / 60)} ({when})"


def upcoming_outage(scheds, now):
    """(начало, конец) ближайшего будущего отключения или None."""
    base = datetime.combine(now.date(), datetime.min.time(), KYIV)
    line = ""
    for k in range(2):
        d = (now.date() + timedelta(days=k)).isoformat()
        if d not in scheds:
            break
        line += scheds[d]
    j = (now.hour * 60 + now.minute) // 30 + 1
    if j - 1 < len(line) and line[j - 1] == "1":  # света нет сейчас — пропускаем текущее отключение
        while j < len(line) and line[j] == "1":
            j += 1
    while j < len(line) and line[j] != "1":
        j += 1
    if j >= len(line):
        return None
    e = j
    while e < len(line) and line[e] == "1":
        e += 1
    at = lambda i: base + timedelta(minutes=30 * i)  # noqa: E731
    return at(j), (at(e) if e < len(line) else None)


def group_name(groups):
    return ", ".join(g.replace("GPV", "") for g in groups) or "—"


def build_message(title, scheds, groups, house, fact, now):
    lines = [title, f"🏠 {LABEL} · группа {group_name(groups)}", ""]
    for d, slots in scheds.items():
        day = datetime.fromisoformat(d).date()
        if day < now.date():
            continue
        name = "Сегодня" if day == now.date() else "Завтра" if day == now.date() + timedelta(days=1) else ""
        lines.append(f"📅 {name} {day:%d.%m} ({DAYS_RU[day.weekday()]})".replace("  ", " "))
        off = intervals(slots, "1")
        maybe = intervals(slots, "?")
        if not off and not maybe:
            lines.append("🟢 Отключений нет")
        lines += [f"🔴 {hhmm(a)}–{hhmm(b)}" for a, b in off]
        lines += [f"🟡 {hhmm(a)}–{hhmm(b)} возможно" for a, b in maybe]
        lines.append("")
    lines.append(next_event(scheds, now))
    if house.get("sub_type") and house.get("sub_type").startswith(("Екстрен", "Аварій")):
        lines.append(f"⚠️ {house['sub_type']}: {house.get('start_date', '')} – {house.get('end_date', '')}")
    if fact.get("update"):
        lines.append(f"🕒 Данные ДТЭК от {fact['update']}")
    return "\n".join(lines)


# ---------------------------------------------------------- Telegram
def tg(method, **params):
    if DRY_RUN:
        return {"ok": True, "result": []}
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(url, data=data, timeout=30) as r:
        return json.loads(r.read().decode())


def send(chat_id, text):
    if DRY_RUN:
        print(f"--- сообщение для {chat_id} ---\n{text}\n")
        return True
    try:
        tg("sendMessage", chat_id=chat_id, text=text)
        return True
    except urllib.error.HTTPError as e:
        print("send failed", chat_id, e.code, file=sys.stderr)
        return e.code not in (400, 403)  # 403 = пользователь заблокировал бота


def broadcast(state, text):
    state["subs"] = [c for c in state["subs"] if send(c, text)]


# -------------------------------------------------------------- main
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("subs", [])
    st.setdefault("offset", 0)
    st.setdefault("schedules", {})
    st.setdefault("groups", [])
    st.setdefault("morning_sent", "")
    st.setdefault("fails", 0)
    st.setdefault("reminded", [])
    return st


def main():
    if not STREET or not HOUSE:
        sys.exit("Укажите адрес: переменные DTEK_STREET и DTEK_HOUSE")
    now = datetime.now(KYIV)
    state = load_state()
    before = json.dumps(state, sort_keys=True)

    # 1. Данные ДТЭК (3 попытки)
    fact = house = None
    for attempt in range(3):
        try:
            fact, house = fetch_dtek()
            break
        except Exception as e:  # noqa: BLE001
            print(f"ДТЭК, попытка {attempt + 1}: {e}", file=sys.stderr)
            time.sleep(10)

    if fact is None:
        state["fails"] += 1
        if state["fails"] == 6:  # ~1 час подряд без данных
            broadcast(state, "⚠️ Не получается получить данные с сайта ДТЭК уже около часа. Проверьте график на сайте вручную.")
    else:
        if state["fails"] >= 6:
            broadcast(state, "✅ Связь с сайтом ДТЭК восстановлена.")
        state["fails"] = 0

    groups = house.get("sub_type_reason") or [] if house else state["groups"]
    scheds = schedules_for(fact, groups) if fact else state["schedules"]
    fact = fact or {}
    house = house or {}

    # 2. Команды из Telegram
    upd = tg("getUpdates", offset=state["offset"], timeout=0)
    for u in upd.get("result", []):
        state["offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if not chat or not text:
            continue
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd == "/start":
            if ACCESS_CODE and arg.strip() != ACCESS_CODE and chat not in state["subs"]:
                send(chat, "🔒 Этот бот семейный. Откройте его по ссылке-приглашению.")
                continue
            if chat not in state["subs"]:
                state["subs"].append(chat)
            send(chat, build_message("👋 Готово! Буду присылать график каждое утро и сразу при изменениях.",
                                     scheds, groups, house, fact, now))
        elif cmd in ("/today", "/now", "/график") and chat in state["subs"]:
            send(chat, build_message("💡 Текущий график", scheds, groups, house, fact, now))
        elif cmd == "/stop" and chat in state["subs"]:
            state["subs"].remove(chat)
            send(chat, "Отписала вас от уведомлений. Чтобы вернуться — /start по ссылке-приглашению.")

    # 3. Изменения графика
    if fact.get("data"):
        today = now.date().isoformat()
        old = state["schedules"]
        first_run = not old
        changed = new_day = False
        for d, s in scheds.items():
            if d < today:
                continue
            if d in old and old[d] != s:
                changed = True
            elif d not in old and d > today:
                new_day = True
        group_changed = state["groups"] and set(state["groups"]) != set(groups)

        if not first_run and (changed or group_changed):
            title = "⚠️ ДТЭК изменил график!"
            if group_changed:
                title += f"\nВаша группа теперь: {group_name(groups)} (была {group_name(state['groups'])})"
            broadcast(state, build_message(title, scheds, groups, house, fact, now))
        elif not first_run and new_day:
            broadcast(state, build_message("🗓 Опубликован график на завтра", scheds, groups, house, fact, now))

        state["schedules"] = {d: s for d, s in scheds.items() if d >= today}
        state["groups"] = groups

    # 4. Утренняя рассылка
    today = now.date().isoformat()
    if now.hour >= MORNING_HOUR and state["morning_sent"] != today and scheds:
        broadcast(state, build_message("☀️ Доброе утро! График на сегодня", scheds, groups, house, fact, now))
        state["morning_sent"] = today

    # 5. Напоминание перед отключением
    up = upcoming_outage(scheds, now) if scheds else None
    if up:
        start, end = up
        left = (start - now).total_seconds() / 60
        key = start.isoformat()
        if 0 < left <= REMIND_MINUTES + 10 and key not in state["reminded"]:
            till = f" до {end:%H:%M}" if end else ""
            broadcast(state, f"🔔 Через {fmt_dur(left)} отключение света (с {start:%H:%M}{till})\n"
                             f"🏠 {LABEL}\n🔋 Самое время зарядить телефон и пауэрбанк!")
            state["reminded"] = (state["reminded"] + [key])[-20:]

    after = json.dumps(state, sort_keys=True)
    if after != before:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
    print("ok", now.isoformat(), "группа", groups, "подписчиков", len(state["subs"]),
          "hash", hashlib.md5(after.encode()).hexdigest()[:8])


if __name__ == "__main__":
    main()
