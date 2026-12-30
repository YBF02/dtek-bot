"""
Сповіщення про графік відключень ДТЕК (dtek-krem) для кількох черг.
Запускається GitHub Actions кожні 30 хв (одноразовий запуск, не постійна програма).

Хто на яку чергу підписаний, зберігає Cloudflare Worker (worker.js): він відповідає
на /start і кнопки. Цей скрипт за один запуск:
  1. Відкриває https://www.dtek-krem.com.ua/ua/shutdowns браузером Chromium
     (сайт за захистом Incapsula) і бере window.DisconSchedule.fact.
  2. Малює картинку графіка і передає Worker'у графіки всіх черг із QUEUES.
  3. Якщо графік черги змінився або з'явився новий день — пише підписникам цієї черги.
  4. Раз на день (після DAILY_HOUR за Києвом) надсилає графік на сьогодні.
  5. Оновлює закріплене повідомлення в кожного підписника.
  6. Зберігає стан у state.json (workflow комітить його; ID чатів там немає).

Формат fact: data -> {"<unix_ts 00:00 Київ>": {"GPV5.2": {"1".."24": стан}}}
"1" = 00:00–01:00. Стани: yes / no / first (нема перші 30 хв) / second (нема другі 30 хв).
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
KYIV = ZoneInfo("Europe/Kyiv")
BOT_TOKEN = os.environ["BOT_TOKEN"]
WORKER_URL = os.environ["WORKER_URL"].strip().rstrip("/")
API_SECRET = os.environ["API_SECRET"].strip()
GROUPS = [g.strip() for g in os.getenv("QUEUES", "5.2,1.1").split(",") if g.strip()]
DAILY_HOUR = int(os.getenv("DAILY_HOUR", "7"))
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
FAIL_ALERT_AFTER = 6  # 6 невдалих запусків поспіль (~3 год) -> одне попередження
TG_API = os.getenv("TG_API", "https://api.telegram.org")
CAPTION_LIMIT = 1024  # обмеження Telegram на підпис під фото
EMERGENCY_TEXT = "🚨 <b>Екстрені відключення: плановий графік не діє.</b>"
PANEL_KEYBOARD = json.dumps({"inline_keyboard": [[{"text": "⬅️ Змінити чергу", "callback_data": "menu"}]]})
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

ON, OFF, POSSIBLE = 0, 1, 2
HALVES = {
    "yes": (ON, ON), "no": (OFF, OFF), "first": (OFF, ON), "second": (ON, OFF),
    # у тижневому шаблоні preset; у fact не підтверджені
    "maybe": (POSSIBLE, POSSIBLE), "mfirst": (POSSIBLE, ON), "msecond": (ON, POSSIBLE),
}


# ---------- Worker ----------
def worker(path: str, **body) -> dict:
    req = urllib.request.Request(
        WORKER_URL + path, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {API_SECRET}", "Content-Type": "application/json",
                 "User-Agent": "dtek-notify/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Worker {path}: HTTP {e.code} {e.read().decode(errors='replace')[:200]}") from e


# ---------- Telegram ----------
def tg(method: str, **params) -> dict:
    """Запит до Telegram; при ліміті (429) або збої мережі пробує до 3 разів."""
    data = urllib.parse.urlencode(params).encode()
    r = {}
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"{TG_API}/bot{BOT_TOKEN}/{method}", data=data, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                r = json.load(e)
            except ValueError:
                r = {"ok": False, "error_code": e.code, "description": f"HTTP {e.code}"}
            if e.code != 429 and e.code < 500:
                return r
            pause = (r.get("parameters") or {}).get("retry_after", 2)
        except OSError as e:
            r, pause = {"ok": False, "description": f"мережа: {type(e).__name__}"}, 2
        if attempt < 2:
            time.sleep(min(pause, 60))
    return r


def is_gone(r: dict) -> bool:
    """Користувач заблокував бота або чату вже немає."""
    return r.get("error_code") == 403 or "chat not found" in r.get("description", "")


class Subscribers:
    def __init__(self):
        self.chats = worker("/api/chats")["chats"]
        self.gone: set[int] = set()
        self.errors: list[str] = []

    def of(self, group: str | None = None) -> list[dict]:
        return [c for c in self.chats
                if c["chat_id"] not in self.gone and (group is None or c["grp"] == group)]

    def _check(self, r: dict) -> bool:
        if r.get("ok") or "not modified" in r.get("description", ""):
            return True
        print("Telegram error:", r.get("error_code"), r.get("description"), file=sys.stderr)
        return False

    @staticmethod
    def _send(chat_id: int, text: str, silent: bool, photo: str | None) -> dict:
        common = {"chat_id": chat_id, "parse_mode": "HTML", "disable_notification": str(silent).lower()}
        if photo and len(text) <= CAPTION_LIMIT:
            r = tg("sendPhoto", photo=photo, caption=text, **common)
            if r.get("ok") or is_gone(r):
                return r
            print("Картинка не надіслалась, шлю текст:", r.get("description"), file=sys.stderr)
        return tg("sendMessage", text=text, **common)

    def broadcast(self, text: str, group: str | None = None, silent=False, photo: str | None = None) -> bool:
        """False — не дійшло нікому через збій (тоді наступний запуск повторить)."""
        delivered = failed = 0
        for c in self.of(group):
            r = self._send(c["chat_id"], text, silent, photo)
            if self._check(r):
                delivered += 1
            elif is_gone(r):
                self.gone.add(c["chat_id"])
            else:
                failed += 1
                self.errors.append(r.get("description", str(r)))
            time.sleep(0.05)  # не більше ~20 повідомлень за секунду
        return delivered > 0 or failed == 0

    def update_panels(self, group: str, text: str, photo: str | None):
        for c in self.of(group):
            if not c["panel_id"]:
                continue
            target = {"chat_id": c["chat_id"], "message_id": c["panel_id"], "reply_markup": PANEL_KEYBOARD}
            attempts = [("editMessageText", {"text": text, "parse_mode": "HTML"}),
                        ("editMessageCaption", {"caption": text, "parse_mode": "HTML"})]
            if photo and len(text) <= CAPTION_LIMIT:
                attempts.insert(0, ("editMessageMedia", {"media": json.dumps(
                    {"type": "photo", "media": photo, "caption": text, "parse_mode": "HTML"})}))
            for method, params in attempts:
                if self._check(tg(method, **target, **params)):
                    break
            time.sleep(0.05)

    def cleanup(self):
        if self.gone:
            worker("/api/remove", chat_ids=sorted(self.gone))
            print(f"Видалено неактивних підписників: {len(self.gone)}")


# ---------- ДТЕК ----------
HEADFUL = os.getenv("HEADFUL") == "1"          # у GitHub запускаємо "видимий" браузер під Xvfb
BROWSER_STATE = Path(os.getenv("BROWSER_STATE", ".cache/browser_state.json"))
MIRROR_URL = ("https://raw.githubusercontent.com/mrkaktuz/outages-data/data/dtek-krem.json")
MIRROR2_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
SOURCE_USED = "сайт ДТЕК"

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['uk-UA', 'uk', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
if (!window.chrome) window.chrome = {runtime: {}};
"""

READ_FACT_JS = """() => {
  const f = window.DisconSchedule && window.DisconSchedule.fact;
  return f && f.data && Object.keys(f.data).length ? f : null;
}"""


def fact_from_html(html: str):
    """Запасний розбір: вирізати DisconSchedule.fact = {...} з HTML."""
    i = html.find("DisconSchedule.fact")
    if i < 0:
        return None
    i = html.find("{", i)
    depth, j, in_str, esc = 0, i, None, False
    while 0 <= j < len(html):
        c = html[j]
        if in_str:
            if esc: esc = False
            elif c == "\\": esc = True
            elif c == in_str: in_str = None
        elif c in "\"'": in_str = c
        elif c == "{": depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    f = json.loads(html[i:j + 1])
                    return f if f.get("data") else None
                except ValueError:
                    return None
        j += 1
    return None


async def fetch_from_site() -> dict:
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=not HEADFUL,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        ctx = await browser.new_context(
            user_agent=UA, locale="uk-UA", timezone_id="Europe/Kyiv",
            viewport={"width": 1366, "height": 768},
            storage_state=str(BROWSER_STATE) if BROWSER_STATE.exists() else None)
        await ctx.add_init_script(STEALTH_JS)
        try:
            for attempt in range(1, 3):
                page = await ctx.new_page()
                try:
                    await page.goto(URL, wait_until="domcontentloaded", timeout=60_000)
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 90
                    reloads = 0
                    while loop.time() < deadline:
                        fact = await page.evaluate(READ_FACT_JS)
                        if not fact:
                            fact = fact_from_html(await page.content())
                        if fact:
                            BROWSER_STATE.parent.mkdir(parents=True, exist_ok=True)
                            await ctx.storage_state(path=str(BROWSER_STATE))
                            print(f"Сайт ДТЕК: OK (спроба {attempt}, перезавантажень {reloads})")
                            return fact
                        html = (await page.content()).lower()
                        stub = "incapsula" in html or "imperva" in html or len(html) < 5000
                        await page.wait_for_timeout(3000 if stub else 1500)
                        if stub:
                            reloads += 1
                            await page.reload(wait_until="domcontentloaded", timeout=60_000)
                    print(f"Сайт ДТЕК: спроба {attempt} — дані не з'явились за 90 с", file=sys.stderr)
                except Exception as e:
                    print(f"Сайт ДТЕК: спроба {attempt} — {e}", file=sys.stderr)
                finally:
                    await page.close()
                await asyncio.sleep(5)
        finally:
            await browser.close()
    raise RuntimeError("сайт ДТЕК не віддав графік")


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def has_today(fact: dict) -> bool:
    today = datetime.now(KYIV).date()
    return any(day_date(ts) == today for ts in fact.get("data") or {})


def fetch_from_mirror() -> dict:
    """Публічна копія тих самих даних ДТЕК (github.com/mrkaktuz/outages-data)."""
    d = get_json(MIRROR_URL)
    fact = (d.get("raw") or {}).get("fact") or {}
    if not (d.get("status") or {}).get("ok") or not has_today(fact):
        raise RuntimeError("немає свіжих даних")
    return fact


def fetch_from_mirror2() -> dict:
    """Друга незалежна копія (github.com/uapowerguardkit/outage-data-ua)."""
    d = get_json(MIRROR2_URL)
    fact = d.get("fact") or {}
    if not (d.get("lastUpdateStatus") or {}).get("ok") or not has_today(fact):
        raise RuntimeError("немає свіжих даних")
    if not fact.get("update"):
        changed = datetime.fromisoformat(d["lastUpdated"].replace("Z", "+00:00")).astimezone(KYIV)
        fact["update"] = f"{changed:%d.%m.%Y %H:%M}"
    return fact


def fetch_emergency() -> bool | None:
    """Чи оголошено екстрені відключення (тоді плановий графік не діє). None — невідомо."""
    try:
        d = get_json(MIRROR2_URL)
        if not (d.get("lastUpdateStatus") or {}).get("ok") or not has_today(d.get("fact") or {}):
            return None
        return bool((d.get("meta") or {}).get("emergency"))
    except Exception as e:
        print(f"Ознаку екстрених відключень не отримано: {e}", file=sys.stderr)
        return None


async def fetch_fact() -> dict:
    global SOURCE_USED
    try:
        return await fetch_from_site()
    except Exception as e:
        print(f"{e}; пробую запасні джерела", file=sys.stderr)
    for name, fetch in (("outages-data", fetch_from_mirror), ("outage-data-ua", fetch_from_mirror2)):
        try:
            fact = await asyncio.to_thread(fetch)
        except Exception as e:
            print(f"Запасне джерело {name}: {e}", file=sys.stderr)
            continue
        SOURCE_USED = f"копія даних ДТЕК ({name})"
        print(f"Запасне джерело {name}: OK (оновлено {fact.get('update')})")
        return fact
    raise RuntimeError("жодне джерело не віддало графік")


# ---------- обробка ----------
def day_slots(hours: dict) -> list[int]:
    out = []
    for h in range(1, 25):
        out.extend(HALVES.get(hours.get(str(h), "yes"), (POSSIBLE, POSSIBLE)))
    return out


def extract_group(fact: dict, group: str) -> dict[str, list[int]]:
    gkey = f"GPV{group}"
    midnight = int(datetime.now(KYIV).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    today = max(int(fact.get("today", 0)), midnight)
    days = {str(int(ts)): day_slots(g[gkey])
            for ts, g in fact["data"].items() if int(ts) >= today and gkey in g}
    return dict(sorted(days.items(), key=lambda kv: int(kv[0])))


def intervals(slots):
    res, i = [], 0
    while i < 48:
        if slots[i] == ON:
            i += 1
            continue
        j = i
        while j < 48 and slots[j] == slots[i]:
            j += 1
        res.append((i, j, slots[i]))
        i = j
    return res


def hm(i): return f"{i // 2:02d}:{30 * (i % 2):02d}"


def dur(n):
    h, m = divmod(n * 30, 60)
    return " ".join(x for x in (f"{h} год" if h else "", f"{m} хв" if m else "") if x)


def day_date(ts: str):
    return datetime.fromtimestamp(int(ts), KYIV).date()


def format_day(ts: str, slots: list[int]) -> str:
    d = day_date(ts)
    word = {0: "Сьогодні", 1: "Завтра"}.get((d - datetime.now(KYIV).date()).days)
    label = f"{word}, {d:%d.%m.%Y}" if word else f"{d:%d.%m.%Y}"
    lines = [f"📅 <b>{label}</b>"]
    ivs = intervals(slots)
    if not ivs:
        lines.append("✅ Відключень не заплановано")
    for a, b, k in ivs:
        lines.append(f"{'🔴' if k == OFF else '🟡 можливо'} {hm(a)}–{hm(b)} ({dur(b - a)})")
    off = sum(s == OFF for s in slots)
    if off:
        lines.append(f"Без світла: {dur(off)}")
    return "\n".join(lines)


# ---------- картинка ----------
FONT_DIR = Path(os.getenv("FONT_DIR", "/usr/share/fonts/truetype/dejavu"))


def draw_schedule(group: str, days: dict[str, list[int]], updated: str, emergency=False) -> bytes:
    """PNG: рядок із 24 годин на кожен день. Сіре — світла немає, біле — є."""
    from PIL import Image, ImageDraw, ImageFont
    k = 2  # малюємо вдвічі більшим і зменшуємо, щоб краї були гладкі
    ink, muted, grid, off, yellow = "#1c2536", "#6b7280", "#b4bac4", "#c9ced6", "#ffd94a"
    pad, cw, head_h, cell_h, day_h = 40, 50, 74, 74, 236
    w, h = pad * 2 + cw * 24, 130 + 20 * emergency + day_h * max(len(days), 1) + 76
    img = Image.new("RGB", (w * k, h * k), "white")
    d = ImageDraw.Draw(img)

    def font(size, bold=True):
        return ImageFont.truetype(str(FONT_DIR / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), size * k)

    def text(x, y, t, size, fill=ink, anchor="lm", bold=True):
        d.text((x * k, y * k), t, font=font(size, bold), fill=fill, anchor=anchor)

    def rect(x0, y0, x1, y1, **kw):
        d.rectangle((x0 * k, y0 * k, x1 * k, y1 * k), **kw)

    def bolt(cx, cy, crossed):
        pts = [(3, -17), (-10, 3), (-1, 3), (-4, 17), (10, -4), (1, -4)]
        d.polygon([((cx + x) * k, (cy + y) * k) for x, y in pts], fill=ink if crossed else yellow)
        if crossed:
            line = [((cx - 13) * k, (cy - 13) * k), ((cx + 13) * k, (cy + 13) * k)]
            d.line(line, fill=off, width=7 * k)
            d.line(line, fill=ink, width=3 * k)

    colors = {ON: "white", OFF: off, POSSIBLE: "#fff0b3"}
    d.rounded_rectangle((pad * k, 28 * k, (pad + 250) * k, 92 * k), radius=32 * k, fill=yellow)
    text(pad + 125, 60, f"Черга {group}", 32, anchor="mm")
    text(pad + 280, 60, "Графік відключень", 32)

    if emergency:
        text(pad, 112, "Екстрені відключення: плановий графік не діє", 24, "#c62828")
    y = 130 + 20 * emergency
    if not days:
        text(w / 2, y + day_h / 2, "Даних немає (N/A)", 32, muted, "mm")
    for ts, slots in days.items():
        date = day_date(ts)
        word = {0: "Сьогодні ", 1: "Завтра "}.get((date - datetime.now(KYIV).date()).days, "")
        text(pad, y + 22, f"{word}{date:%d.%m}", 30)
        total = sum(s == OFF for s in slots)
        text(w - pad, y + 22, f"Без світла: {dur(total)}" if total else "Відключень немає", 24, muted, "rm")
        top, mid = y + 52, y + 52 + head_h
        for i in range(24):
            x = pad + i * cw
            label = Image.new("RGB", (head_h * k, cw * k), "white")
            ImageDraw.Draw(label).text((head_h * k / 2, cw * k / 2), f"{i:02d}-{i + 1:02d}",
                                       font=font(20), fill=ink, anchor="mm")
            img.paste(label.rotate(90, expand=True), (x * k, top * k))
            a, b = slots[2 * i], slots[2 * i + 1]
            rect(x, mid, x + cw / 2, mid + cell_h, fill=colors[a])
            rect(x + cw / 2, mid, x + cw, mid + cell_h, fill=colors[b])
            if a == b == OFF:
                bolt(x + cw / 2, mid + cell_h / 2, True)
        for i in range(25):
            rect(pad + i * cw - .5, top, pad + i * cw + .5, mid + cell_h, fill=grid)
        for yy in (top, mid, mid + cell_h):
            rect(pad, yy - .5, w - pad, yy + .5, fill=grid)
        y += day_h

    y += 28
    x = pad
    legend = [((ON, ON), "Світло є"), ((OFF, OFF), "Немає"), ((OFF, ON), "Немає перші 30 хв"),
              ((ON, OFF), "Немає другі 30 хв")]
    if any(POSSIBLE in s for s in days.values()):
        legend.append(((POSSIBLE, POSSIBLE), "Можливо"))
    for (a, b), label in legend:
        rect(x, y - 15, x + 15, y + 15, fill=colors[a])
        rect(x + 15, y - 15, x + 30, y + 15, fill=colors[b])
        rect(x, y - 15, x + 30, y + 15, outline=grid, width=k)
        text(x + 40, y, label, 19, muted, bold=False)
        x += 40 + d.textlength(label, font=font(19, False)) / k + 26
    text(w - pad, 60, f"Оновлено: {updated}", 18, muted, "rm", bold=False)

    out = io.BytesIO()
    img.resize((w, h), Image.LANCZOS).save(out, "PNG", optimize=True)
    return out.getvalue()


def make_pictures(days: dict, updated: str, emergency: bool) -> tuple[dict, dict]:
    """(картинки для Worker'а, посилання на них). Без картинки бот просто шле текст."""
    pictures, urls = {}, {}
    for g in GROUPS:
        try:
            png = draw_schedule(g, days[g], updated, emergency)
        except Exception as e:
            print(f"::warning::Картинку для черги {g} не намальовано: {e}")
            continue
        pictures[g] = base64.b64encode(png).decode()
        # хеш в адресі: Telegram кешує картинки за посиланням
        urls[g] = f"{WORKER_URL}/img/{g}/{hashlib.sha256(png).hexdigest()[:16]}.png"
    return pictures, urls


# ---------- стан ----------
def load_state() -> dict:
    st = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    groups = st.get("groups")
    if groups is None:
        # state.json попередньої версії бота: там була лише черга 5.2
        groups = {"5.2": {"days": st["days"], "daily_sent": st.get("daily_sent")}} if st.get("days") else {}
    return {"groups": groups, "update": st.get("update"), "fails": st.get("fails", 0),
            "emergency": st.get("emergency", False)}


def save_state(st: dict):
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- головне ----------
def setup_bot():
    """Готує базу Worker'а і під'єднує до нього бота (повторний виклик безпечний)."""
    worker("/api/init", groups=GROUPS)
    r = tg("setWebhook", url=f"{WORKER_URL}/telegram", secret_token=API_SECRET,
           allowed_updates=json.dumps(["message", "callback_query", "my_chat_member"]))
    if not r.get("ok"):
        raise RuntimeError(f"Telegram setWebhook: {r.get('description')}")
    tg("setMyCommands", commands=json.dumps([
        {"command": "start", "description": "Обрати або змінити чергу"},
        {"command": "stop", "description": "Вимкнути сповіщення"}]))


def process_group(group: str, gst: dict, days: dict, subs: Subscribers, source: str,
                  photo: str | None):
    now = datetime.now(KYIV)
    today = now.date().isoformat()

    # 1) нові дні та зміни; якщо не дійшло нікому — старе значення лишається, буде повтор
    known = {ts: s for ts, s in gst.get("days", {}).items() if ts in days}
    for ts, slots in days.items():
        old = known.get(ts)
        if old != slots:
            head = "🆕 Новий графік" if old is None else "🔄 Графік змінено"
            if subs.broadcast(f"{head} — черга {group}\n\n{format_day(ts, slots)}\n\n{source}", group, photo=photo):
                known[ts] = slots
    gst["days"] = known

    # 2) щоденне повідомлення
    if now.hour >= DAILY_HOUR and gst.get("daily_sent") != today:
        tday = next((ts for ts in days if day_date(ts) == now.date()), None)
        body = format_day(tday, days[tday]) if tday else "Графік на сьогодні: N/A (ДТЕК не опублікував)"
        if subs.broadcast(f"☀️ Графік на сьогодні — черга {group}\n\n{body}\n\n{source}", group, photo=photo):
            gst["daily_sent"] = today


def panel_text(group: str, days: dict, source: str) -> str:
    body = "\n\n".join(format_day(ts, s) for ts, s in days.items()) or "Даних немає (N/A)"
    return f"📌 <b>Актуальний графік — черга {group}</b>\n\n{body}\n\n{source}"


def main():
    try:
        setup_bot()
    except Exception as e:
        print(f"::error::{e}. Перевірте секрети BOT_TOKEN, WORKER_URL, API_SECRET.")
        sys.exit(1)

    st = load_state()
    try:
        fact = asyncio.run(fetch_fact())
    except Exception as e:
        print(e, file=sys.stderr)
        st["fails"] += 1
        save_state(st)
        if st["fails"] == FAIL_ALERT_AFTER:
            subs = Subscribers()
            subs.broadcast("⚠️ Вже ~3 год не вдається отримати графік із сайту ДТЕК. "
                           "Показую останній відомий (закріплене повідомлення).")
            subs.cleanup()
        print("::error::Ні сайт ДТЕК, ні запасні джерела не віддали графік (див. лог вище)")
        sys.exit(1)

    upd = fact.get("update", "N/A")
    emergency = fetch_emergency()
    if emergency is None:  # невідомо — лишаємо попередній стан, щоб не оголосити хибне скасування
        emergency = st["emergency"]
    source = f"Оновлено: {upd}\nДжерело: {SOURCE_USED}"
    if emergency:
        source = f"{EMERGENCY_TEXT}\n\n{source}"
    days = {g: extract_group(fact, g) for g in GROUPS}
    panels = {g: panel_text(g, days[g], source) for g in GROUPS}

    # спершу графіки у Worker, щоб кнопки одразу показували нове
    pictures, urls = make_pictures(days, upd, emergency)
    worker("/api/schedules", texts=panels, urls=urls, pictures=pictures)
    subs = Subscribers()

    if st["fails"] >= FAIL_ALERT_AFTER:
        subs.broadcast("✅ Зв'язок із сайтом ДТЕК відновлено.", silent=True)
    st["fails"] = 0
    if emergency != st["emergency"]:
        if subs.broadcast(f"{EMERGENCY_TEXT}\nСвітло можуть вимикати поза графіком." if emergency
                          else "✅ Екстрені відключення скасовано, знову діє плановий графік."):
            st["emergency"] = emergency

    for g in GROUPS:
        gst = st["groups"].setdefault(g, {})
        process_group(g, gst, days[g], subs, source, urls.get(g))
        version = hashlib.sha256((panels[g] + urls.get(g, "")).encode()).hexdigest()[:16]
        if gst.get("panel") != version:  # закріплене чіпаємо, лише коли щось змінилось
            subs.update_panels(g, panels[g], urls.get(g))
            gst["panel"] = version
    st["update"] = upd
    save_state(st)
    subs.cleanup()

    print("OK: " + ", ".join(f"черга {g} — підписників {len(subs.of(g))}, днів {len(days[g])}" for g in GROUPS)
          + f"; оновлено: {upd}")
    if subs.errors:
        print(f"::error::Telegram не прийняв повідомлень: {len(subs.errors)}. Перша помилка: {subs.errors[0]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
