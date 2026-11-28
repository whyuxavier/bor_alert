# Бориспіль | Монітор

import asyncio
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
from dotenv import load_dotenv
from telethon import TelegramClient, events

load_dotenv()

# ---------- Налаштування ----------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
ALERTS_TOKEN = os.environ["ALERTS_TOKEN"]
TARGET_CHANNEL = os.environ.get("TARGET_CHANNEL", "bor_alert")

# Папка з сесією та історією тривог (поза репозиторієм)
DATA_DIR = os.environ.get("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

CHANNELS = ["operinform", "war_monitor", "eRadarrua", "kyiv_nebo", "kyiv_airdef"]

BORYSPIL_RAION_UID = "78"
ALERT_HISTORY_FILE = os.path.join(DATA_DIR, "alert_history.json")

POLL_SECONDS = 7
DEDUP_WINDOW = timedelta(seconds=150)

# Глобальний кулдаун для повідомлень із каналів
FORWARD_COOLDOWN = timedelta(seconds=50)
last_forward_time = None

CHANNEL_LINK = '<a href="https://t.me/bor_alert">Бориспіль | Монітор</a>'
SIGNATURE = "@bor_alert"
KYIV_TZ = ZoneInfo("Europe/Kyiv")

BORYSPIL_WORDS = [
    "бориспіль", "борисполя", "щасливе", "гора", "гору", "дударків",
    "велика олександрівка", "олександрівка", "баришівка", "баришівку",
    "рогозів",
]

IGNORE_WORDS = [
    "бориспільський район", "бориспільського району", "бориспільському районі",
    "бориспільводоканал", "планові роботи", "багринова", "багринову гору",
    "чорна", "батиєва", "яр", "дніпро", "кривий ріг", "одеса",
    "рівне", "суми", "чернігів", "вовча",
]

# Заголовки блоків, які стосуються Київщини
KYIV_REGION_WORDS = [
    "київщина", "київщини", "київщину",
    "київська область", "київської області",
    "бориспільський район",
]

BULLET = re.compile(r"^\s*[-–—•*▪●▶►➡]")
REGION_HEADER = re.compile(
    r"^\W*[^\W\d_][\w'’ʼ\- ]{2,40}?(щина|ччина|щини|область|області)\W*$",
    flags=re.IGNORECASE,
)

DIRECTIONS = {
    "північ", "півночі", "північний", "північного",
    "південний", "південь", "півдня", "південного",
    "схід", "сходу", "східний", "східного",
    "захід", "заходу", "західний", "західного",
}

# Спеціальні фрази, які відстежуються лише під час червоної тривоги
BALLISTIC_PHRASE = "загроза балістики з"
NO_FIXATION_PHRASE = "без фіксації"

ALERT_TEXT = {
    "yellow": "<b>🟡 Повітряна тривога!</b>\n<i>Жовтий рівень!</i>",
    "red": "<b>🔴 Повітряна тривога!</b>\n<i>Червоний рівень!</i>",
    "active": "<b>🚨 Повітряна тривога!</b>",
}

STATUS_TEXT = {
    "yellow": "🟡 Триває жовта тривога",
    "red": "🔴 Триває червона тривога",
    "active": "⚠️ Тривога триває",
}

MONTHS = [
    "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
]


# ---------- Стан ----------
client = TelegramClient(
    os.path.join(DATA_DIR, "monitor_session"),
    API_ID,
    API_HASH,
)

last_alert_status = None  # None / no_alert / yellow / red / active
alert_start_time = None

boryspil_target_sent = False
recent_messages = []

# По одному повідомленню кожного типу на цикл тривоги
ballistic_threat_sent = False
no_fixation_sent = False


def kyiv_now():
    return datetime.now(KYIV_TZ).replace(tzinfo=None)


# ---------- Обробка тексту ----------
def contains_phrase(text, phrase):
    pattern = (
        r"(?<!\w)"
        + re.escape(phrase).replace(r"\ ", r"\s+")
        + r"(?!\w)"
    )
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


def has_any(text, words):
    return any(contains_phrase(text, w) for w in words)


def normalize(text):
    text = re.sub(r"@\w+", " ", text.lower())
    text = re.sub(r"[^\w\s]", " ", text)
    return set(text.split())


def clean_message(text):
    text = text.replace("🛵", "")
    text = text.replace("🚛", "")
    text = re.sub(r"@\w+", "", text)
    text = re.sub(r"[ \t]+", " ", text)

    lines = [line.strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def sign(text, username=None):
    """Додає @username джерела або власний підпис."""
    return f"{text}\n\n@{username}" if username else f"{text}\n\n{SIGNATURE}"


def fix_place_names(text):
    """Виправляє регістр відстежуваних назв."""
    for word in BORYSPIL_WORDS:
        pattern = (
            r"(?<!\w)"
            + re.escape(word).replace(r"\ ", r"\s+")
            + r"(?!\w)"
        )

        text = re.sub(
            pattern,
            lambda m: " ".join(
                w.capitalize() for w in m.group(0).split()
            ),
            text,
            flags=re.IGNORECASE,
        )

    return text


def is_region_header(line):
    """Рядок-заголовок області, не пункт списку."""
    return (
        not BULLET.match(line)
        and REGION_HEADER.match(line.strip()) is not None
    )


def keep_kyiv_sections(message):
    """Якщо повідомлення поділене на області, залишає блоки Київщини."""
    lines = message.splitlines()

    headers = [
        i for i, line in enumerate(lines)
        if line.strip() and is_region_header(line)
    ]

    if len(headers) < 2:
        return message

    kept = lines[:headers[0]]
    found = False

    for n, start in enumerate(headers):
        end = headers[n + 1] if n + 1 < len(headers) else len(lines)

        if has_any(lines[start].lower(), KYIV_REGION_WORDS):
            kept += lines[start:end]
            found = True

    if not found:
        return message

    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


# Рядок-пункт списку
LIST_LINE = re.compile(
    r"^\W*(?:\d+\s+|(?:біля|в бік|у бік|на|до|курсом?|летить|рухається|напрям\w*)\b)",
    flags=re.IGNORECASE,
)


def keep_boryspil_lines(message):
    """Якщо повідомлення — список напрямків, залишає рядки про Бориспіль."""
    lines = [line for line in message.splitlines() if line.strip()]

    if sum(bool(LIST_LINE.match(line)) for line in lines) < 2:
        return message

    targets = [
        i for i, line in enumerate(lines)
        if has_any(line, BORYSPIL_WORDS)
    ]

    if not targets:
        return ""

    first = targets[0]

    kept = [
        line for i, line in enumerate(lines)
        if i in targets or (i < first and "київщина" in line.lower())
    ]

    return "\n".join(kept)


def is_duplicate(tokens, now):
    if len(tokens) < 3:
        return False

    recent_messages[:] = [
        m for m in recent_messages
        if now - m["time"] <= DEDUP_WINDOW
    ]

    directions = tokens & DIRECTIONS

    for item in recent_messages:
        old = item["tokens"]
        old_directions = old & DIRECTIONS

        if directions and old_directions and directions != old_directions:
            continue

        shared = tokens & old

        if (
            len(shared) >= 3
            and len(shared) / len(tokens | old) >= 0.72
        ):
            return True

    return False


# ---------- Історія тривог ----------
def load_alert_history():
    if not os.path.exists(ALERT_HISTORY_FILE):
        return []

    try:
        with open(ALERT_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    except Exception as e:
        print(f"⚠️ Не вдалося завантажити історію тривог: {e}")
        return []


alert_history = load_alert_history()


def save_finished_alert(start, finish):
    alert_history.append({
        "started_at": start.isoformat(),
        "finished_at": finish.isoformat(),
    })

    try:
        with open(ALERT_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(alert_history, f, ensure_ascii=False, indent=2)

    except Exception as e:
        print(f"⚠️ Не вдалося зберегти історію тривог: {e}")


def get_day_statistics(day):
    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)

    count = 0
    total = timedelta(0)
    periods = []

    for item in alert_history:
        try:
            periods.append((
                datetime.fromisoformat(item["started_at"]),
                datetime.fromisoformat(item["finished_at"]),
            ))

        except Exception:
            continue

    # Тривога, яка ще триває, враховується до поточного моменту
    if last_alert_status in STATUS_TEXT and alert_start_time:
        periods.append((alert_start_time, kyiv_now()))

    for start, finish in periods:
        if finish <= day_start or start >= day_end:
            continue

        count += 1
        total += min(finish, day_end) - max(start, day_start)

    return count, total


def parse_alert_time(value):
    if not value:
        return None

    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(KYIV_TZ).replace(tzinfo=None)


# ---------- Повідомлення з каналів ----------
@client.on(events.NewMessage(chats=CHANNELS))
async def new_message(event):
    global boryspil_target_sent, last_forward_time
    global ballistic_threat_sent, no_fixation_sent

    raw = event.raw_text or ""
    lowered = raw.lower()

    # ==================================================
    # ГЛОБАЛЬНИЙ КУЛДАУН 50 СЕКУНД
    # ==================================================
    # Якщо будь-яке повідомлення з каналу було успішно
    # відправлено, протягом наступних 50 секунд усі нові
    # повідомлення з CHANNELS відкидаються повністю.
    #
    # Вони не додаються до черги, не аналізуються,
    # не запам'ятовуються та не відправляються пізніше.
    # ==================================================

    now = kyiv_now()

    if (
        last_forward_time is not None
        and now - last_forward_time < FORWARD_COOLDOWN
    ):
        remaining = FORWARD_COOLDOWN - (now - last_forward_time)

        print(
            f"⏳ Кулдаун: повідомлення відкинуто "
            f"(залишилось {int(remaining.total_seconds())} сек)"
        )
        return

    chat = await event.get_chat()
    source = getattr(chat, "username", None)

    # Спеціальні повідомлення
    is_ballistic = contains_phrase(lowered, BALLISTIC_PHRASE)
    is_no_fixation = contains_phrase(lowered, NO_FIXATION_PHRASE)

    # ---------- Балістика / без фіксації ----------
    if is_ballistic or is_no_fixation:

        if last_alert_status != "red":
            print(
                "⏭️ Спеціальна фраза пропущена: "
                "немає активної червоної тривоги"
            )
            return

        # Загроза балістики — один раз за цикл червоної тривоги
        if is_ballistic and not ballistic_threat_sent:
            message = clean_message(raw)

            try:
                await client.send_message(
                    TARGET_CHANNEL,
                    sign(message, source),
                )

            except Exception as e:
                print(
                    f"⚠️ Не вдалося надіслати повідомлення "
                    f"про балістику: {e}"
                )
                return

            ballistic_threat_sent = True

            # Запускаємо кулдаун після успішної відправки
            last_forward_time = kyiv_now()

            print(
                f"📤 Надіслано повідомлення про загрозу балістики "
                f"| {kyiv_now():%H:%M:%S}"
            )
            print(message)
            print("-" * 40)
            return

        # Без фіксації — лише після балістики, один раз за цикл
        if (
            is_no_fixation
            and ballistic_threat_sent
            and not no_fixation_sent
        ):
            message = clean_message(raw)

            try:
                await client.send_message(
                    TARGET_CHANNEL,
                    sign(message, source),
                )

            except Exception as e:
                print(
                    f"⚠️ Не вдалося надіслати повідомлення "
                    f"«без фіксації»: {e}"
                )
                return

            no_fixation_sent = True

            # Запускаємо кулдаун після успішної відправки
            last_forward_time = kyiv_now()

            print(
                f"📤 Надіслано повідомлення «без фіксації» "
                f"| {kyiv_now():%H:%M:%S}"
            )
            print(message)
            print("-" * 40)
            return

        print(
            "⏭️ Спеціальне повідомлення пропущено: "
            "умову вже використано або ще не виконано"
        )
        return

    # ---------- Дорозвідка ----------
    # Дорозвідка — лише під час тривоги, після повідомлення
    # про Бориспіль
    is_recon = "область дорозвідка" in lowered

    if is_recon:
        if not (
            boryspil_target_sent
            and last_alert_status in STATUS_TEXT
        ):
            return

    elif not has_any(lowered, BORYSPIL_WORDS):
        return

    # ---------- Фільтрація повідомлення ----------
    message = clean_message(raw)
    message = fix_place_names(message)

    if not is_recon:
        message = keep_kyiv_sections(message)
        message = keep_boryspil_lines(message)

    # Ігнор перевіряємо після фільтрації
    if not message or has_any(message.lower(), IGNORE_WORDS):
        return

    now = kyiv_now()
    tokens = normalize(message)

    # ---------- Дедуплікація ----------
    if is_duplicate(tokens, now):
        print("⏭️ Дублікат пропущено")
        return

    entry = {
        "time": now,
        "tokens": tokens,
    }

    recent_messages.append(entry)

    # ---------- Відправлення ----------
    try:
        await client.send_message(
            TARGET_CHANNEL,
            sign(message, source),
            silent=is_recon,
        )

    except Exception as e:
        recent_messages.remove(entry)
        print(f"⚠️ Не вдалося надіслати повідомлення: {e}")
        return

    # Звичайне повідомлення про Бориспіль
    if not is_recon:
        boryspil_target_sent = True

    # Кулдаун запускається після УСПІШНОЇ публікації
    # будь-якого повідомлення з каналів, включно з дорозвідкою
    last_forward_time = kyiv_now()

    print(
        f"📤 Надіслано ({'дорозвідка' if is_recon else 'Бориспіль'}) "
        f"| {kyiv_now():%H:%M:%S}"
    )
    print(message)
    print("-" * 40)


# ---------- alerts.in.ua ----------
async def get_boryspil_alert(session):
    url = "https://api.alerts.in.ua/v1/alerts/active.json"
    headers = {
        "Authorization": f"Bearer {ALERTS_TOKEN}"
    }

    async with session.get(url, headers=headers) as response:
        if response.status != 200:
            raise Exception(f"API HTTP {response.status}")

        data = await response.json()

    for alert in data.get("alerts", []):
        if (
            str(alert.get("location_uid")) == BORYSPIL_RAION_UID
            and alert.get("alert_type") == "air_raid"
        ):
            return alert

    return None


async def monitor_alerts():
    global last_alert_status, alert_start_time, boryspil_target_sent
    global ballistic_threat_sent, no_fixation_sent

    timeout = aiohttp.ClientTimeout(total=5)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            try:
                alert = await get_boryspil_alert(session)

                if alert is None:
                    status = "no_alert"

                elif alert.get("alert_level") in ("yellow", "red"):
                    status = alert["alert_level"]

                else:
                    status = "active"

                # ---------- Перший запуск ----------
                if last_alert_status is None:
                    last_alert_status = status

                    if alert:
                        alert_start_time = (
                            parse_alert_time(alert.get("started_at"))
                            or kyiv_now()
                        )

                    print(f"🚨 Початковий статус: {status}")

                # ---------- Зміна статусу ----------
                elif status != last_alert_status:
                    print(f"🚨 {last_alert_status} → {status}")

                    # ---------- Відбій ----------
                    if status == "no_alert":
                        finished_at = kyiv_now()
                        duration_text = ""

                        if alert_start_time:
                            minutes_total = int(
                                (finished_at - alert_start_time)
                                .total_seconds() // 60
                            )

                            hours, minutes = divmod(minutes_total, 60)

                            if hours:
                                duration_text = (
                                    f"\n⏱ Тривалість: "
                                    f"{hours} год {minutes} хв"
                                )
                            else:
                                duration_text = (
                                    f"\n⏱ Тривалість: {minutes} хв"
                                )

                        await client.send_message(
                            TARGET_CHANNEL,
                            "<b>🟢 Відбій повітряної тривоги!</b>"
                            + duration_text
                            + f"\n\n{SIGNATURE}",
                            parse_mode="html",
                        )

                        # Зберігаємо історію після успішного відбою
                        if alert_start_time:
                            save_finished_alert(
                                alert_start_time,
                                finished_at,
                            )

                        alert_start_time = None
                        boryspil_target_sent = False

                        # Скидаємо спеціальні повідомлення
                        # для наступного циклу тривоги
                        ballistic_threat_sent = False
                        no_fixation_sent = False

                    # ---------- Початок / зміна тривоги ----------
                    else:
                        if (
                            last_alert_status == "no_alert"
                            or alert_start_time is None
                        ):
                            alert_start_time = (
                                parse_alert_time(alert.get("started_at"))
                                or kyiv_now()
                            )

                        await client.send_message(
                            TARGET_CHANNEL,
                            ALERT_TEXT[status],
                            parse_mode="html",
                        )

                    last_alert_status = status

            except Exception as e:
                print(f"⚠️ Помилка моніторингу тривог: {e}")

            await asyncio.sleep(POLL_SECONDS)


# ---------- Ранкова статистика ----------
async def daily_statistics():
    while True:
        now = kyiv_now()

        report_time = now.replace(
            hour=8,
            minute=0,
            second=0,
            microsecond=0,
        )

        if now >= report_time:
            report_time += timedelta(days=1)

        # +1 секунда, щоб уникнути подвійної відправки
        await asyncio.sleep(
            (report_time - now).total_seconds() + 1
        )

        try:
            day = (kyiv_now() - timedelta(days=1)).date()

            count, duration = get_day_statistics(day)

            total_minutes = int(duration.total_seconds() // 60)
            hours, minutes = divmod(total_minutes, 60)

            current = STATUS_TEXT.get(
                last_alert_status,
                "🟢 Спокійно",
            )

            message = (
                "<b>☀️ Доброго ранку!</b>\n\n"
                f"<b>📊 Статистика за "
                f"{day.day} {MONTHS[day.month - 1]}:</b>\n"
                f"🚨 Тривог: <b>{count}</b>\n"
                f"⏱ Загальна тривалість у Бориспільському "
                f"районі: <b>{hours} год {minutes} хв</b>\n\n"
                f"Наразі: <b>{current}</b>\n\n"
                f"📡 {CHANNEL_LINK}"
            )

            await client.send_message(
                TARGET_CHANNEL,
                message,
                parse_mode="html",
                silent=True,
                link_preview=False,
            )

            print(
                f"📊 Статистика надіслана: "
                f"{count} тривог, {hours} год {minutes} хв"
            )

        except Exception as e:
            print(f"⚠️ Помилка статистики дня: {e}")


# ---------- Запуск ----------
client.start()  # акаунт користувача, сесія monitor_session

print("=" * 40)
print("🟢 БОТ ЗАПУЩЕНИЙ")
print(f"Час запуску: {kyiv_now():%d.%m.%Y %H:%M:%S}")
print(f"📡 Канали: {CHANNELS}")
print(f"📨 Надсилаємо у: {TARGET_CHANNEL}")
print("=" * 40)

client.loop.create_task(daily_statistics())
client.loop.create_task(monitor_alerts())

client.run_until_disconnected()
