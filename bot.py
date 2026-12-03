import os
import re
import json
import asyncio
import requests
from datetime import datetime, timedelta, timezone
from aiohttp import web
from telethon import TelegramClient, events
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STRING = os.environ["SESSION_STRING"]
GIST_ID = os.environ["GIST_ID"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
BOT_USERNAME = os.environ.get("BOT_USERNAME", "@ivpek_rasp_bot") # Замени на точный @username бота

# Часовой пояс МСК (UTC+3)
MSK = timezone(timedelta(hours=3))

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)

def get_gist_data():
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    r = requests.get(url, headers=headers)
    if r.status_code == 200:
        content = r.json()["files"]["schedule_201.json"]["content"]
        try:
            return json.loads(content)
        except:
            return {}
    return {}

def save_gist_data(data):
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    payload = {
        "files": {
            "schedule_201.json": {
                "content": json.dumps(data, ensure_ascii=False, indent=2)
            }
        }
    }
    requests.patch(url, headers=headers, json=payload)

def parse_bot_text(raw):
    is_change = bool(re.search(r"ИЗМЕНЕНИЕ", raw, re.I))
    date_str = "Сегодня"
    date_key = ""

    date_match = re.search(r"(\d{1,2})\s+([а-яё]+)", raw, re.I)
    if date_match:
        day_num = int(date_match.group(1))
        month_word = date_match.group(2).lower()
        date_str = f"{day_num} {month_word}"
        date_key = f"{day_num} {month_word}"

    lines = [l.strip() for l in raw.split("\n") if l.strip()]
    lessons = []
    current = None

    for line in lines:
        para_match = re.search(r"(\d+)\s*Пара", line, re.I)
        if para_match and len(line) < 15:
            if current and current["subject"] and current["start"]:
                lessons.append(current)
            current = {
                "num": para_match.group(1),
                "subjectParts": [],
                "room": "—",
                "start": "",
                "end": "",
                "isChanged": is_change
            }
            continue

        if not current:
            continue

        clean = re.sub(r"^[^а-яА-ЯёЁa-zA-Z0-9]+", "", line).strip()
        if not clean:
            continue

        time_match = re.search(r"(\d{1,2}[.:]\d{2})\s*[-–—]\s*(\d{1,2}[.:]\d{2})", clean)
        if time_match:
            s = time_match.group(1).replace(".", ":")
            if len(s) == 4: s = "0" + s
            e = time_match.group(2).replace(".", ":")
            if len(e) == 4: e = "0" + e
            current["start"] = s
            current["end"] = e
            continue

        if re.search(r"каб", clean, re.I) or re.search(r"\s[-–—]\s*\d+", clean):
            parts = re.split(r"\s*[-–—]\s*", clean)
            current["room"] = parts[1].strip() if len(parts) > 1 else "—"
            continue

        current["subjectParts"].append(clean)
        current["subject"] = " ".join(current["subjectParts"])

    if current and current["subject"] and current["start"]:
        lessons.append(current)

    for l in lessons:
        l.pop("subjectParts", None)

    return {"isChange": is_change, "dateStr": date_str, "dateKey": date_key, "lessons": lessons}

def update_schedule_in_cloud(raw_text):
    parsed = parse_bot_text(raw_text)
    if not parsed["lessons"] or not parsed["dateKey"]:
        return

    db = get_gist_data()
    key = parsed["dateKey"]

    if parsed["isChange"] and key in db and "lessons" in db[key]:
        existing = list(db[key]["lessons"])
        for new_l in parsed["lessons"]:
            found = False
            for idx, item in enumerate(existing):
                if item["num"] == new_l["num"]:
                    existing[idx] = new_l
                    found = True
                    break
            if not found:
                existing.append(new_l)
        existing.sort(key=lambda x: int(x["num"]))
        db[key] = {"dateStr": parsed["dateStr"], "lessons": existing}
    else:
        db[key] = {"dateStr": parsed["dateStr"], "lessons": parsed["lessons"]}

    save_gist_data(db)
    print(f"Обновлено в Gist: {key} (пар: {len(db[key]['lessons'])})")

# Слушаем все новые сообщения и замены от бота в реальном времени
@client.on(events.NewMessage(from_users=BOT_USERNAME))
async def handler(event):
    text = event.raw_text
    if re.search(r"пара|расписание|изменение", text, re.I):
        update_schedule_in_cloud(text)

# Фоновая задача: каждые 2 часа нажимаем кнопку "Расписание на завтра" в боте
async def periodic_check():
    await client.wait_until_ready()
    while True:
        try:
            await client.send_message(BOT_USERNAME, "Расписание на завтра")
            await asyncio.sleep(5)
            await client.send_message(BOT_USERNAME, "Расписание на сегодня")
        except Exception as e:
            print("Ошибка запроса:", e)
        await asyncio.sleep(7200) # раз в 2 часа

# Мини-сервер для Render, чтобы сервис не падал
async def health_check(request):
    return web.Response(text="IVPEK Parser is running!")

async def main():
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Неверный SESSION_STRING! Проверь переменную в Render.")
    asyncio.create_task(periodic_check())
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Сервер запущен на порту {port}")
    await client.run_until_disconnected()

if __name__ == "__main__":
    asyncio.run(main())
