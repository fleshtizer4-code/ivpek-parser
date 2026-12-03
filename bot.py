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
BOT_USERNAME = os.environ.get("BOT_USERNAME", "@ivpek_rasp_bot")
NTFY_TOPIC = "ugscli"

MSK = timezone(timedelta(hours=3))

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
is_crawling = False

def send_push_notification(title, message):
    if not NTFY_TOPIC:
        return
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={
                "Title": title.encode("utf-8"),
                "Priority": "high",
                "Tags": "warning,school"
            },
            timeout=5
        )
    except Exception as e:
        print("Ошибка отправки пуша:", e)

def get_gist_data():
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    r = requests.get(url, headers=headers)
    if r.status_code == 200:
        content = r.json()["files"]["schedule_201.json"]["content"]
        try:
            return json.loads(content)
        except Exception:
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

def merge_into_db(db, raw_text):
    parsed = parse_bot_text(raw_text)
    if not parsed["lessons"] or not parsed["dateKey"]:
        return False, None

    key = parsed["dateKey"]
    old_lessons = db.get(key, {}).get("lessons", [])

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

    new_lessons = db[key]["lessons"]
    change_summary = None

    if parsed["isChange"] or (old_lessons and old_lessons != new_lessons):
        lines = [f"{l['num']} пара ({l['start']}): {l['subject']} — {l['room']}" for l in new_lessons]
        change_summary = f"Изменения на {key}:\n" + "\n".join(lines)

    print(f"Подготовлено к сохранению: {key} (пар: {len(new_lessons)})")
    return True, change_summary

def update_schedule_in_cloud(raw_text):
    db = get_gist_data()
    updated, alert_text = merge_into_db(db, raw_text)
    if updated:
        save_gist_data(db)
        print("Gist обновлён по входящему сообщению.")
        if alert_text:
            send_push_notification("⚡ Изменение в расписании!", alert_text)

@client.on(events.NewMessage(from_users=BOT_USERNAME))
async def handler(event):
    if is_crawling:
        return
    text = event.raw_text or ""
    if re.search(r"пара|расписание|изменение", text, re.I):
        update_schedule_in_cloud(text)

@client.on(events.MessageEdited(from_users=BOT_USERNAME))
async def edit_handler(event):
    if is_crawling:
        return
    text = event.raw_text or ""
    if re.search(r"пара|расписание|изменение", text, re.I):
        update_schedule_in_cloud(text)

async def click_button_by_text(msg, pattern, exact=False):
    if not msg or not msg.buttons:
        return None
    for r_idx, row in enumerate(msg.buttons):
        for c_idx, btn in enumerate(row):
            btn_text = (btn.text or "").strip()
            matched = (btn_text == pattern) if exact else bool(re.search(pattern, btn_text, re.I))
            if matched:
                await msg.click(r_idx, c_idx)
                await asyncio.sleep(1.5)
                updated_msgs = await client.get_messages(BOT_USERNAME, limit=3)
                for m in updated_msgs:
                    if m.id == msg.id:
                        return m
                return updated_msgs[0] if updated_msgs else None
    return None

async def crawl_calendar_days():
    global is_crawling
    is_crawling = True
    try:
        await client.send_message(BOT_USERNAME, "Показать расписание")
        await asyncio.sleep(2)

        msgs = await client.get_messages(BOT_USERNAME, limit=3)
        group_msg = next((m for m in msgs if m.buttons and "группу" in (m.raw_text or "").lower()), None)
        if not group_msg:
            print("Не найдено меню выбора группы")
            return

        cal_msg = await click_button_by_text(group_msg, r"Группа\s*201")
        if not cal_msg or not cal_msg.buttons:
            print("Не открылся календарь для группы 201")
            return

        db = get_gist_data()
        changed_any = False
        now_msk = datetime.now(MSK)
        current_month = now_msk.month

        for offset in range(0, 11):
            target_date = now_msk + timedelta(days=offset)
            if target_date.weekday() == 6:
                continue

            if target_date.month != current_month:
                cal_msg = await click_button_by_text(cal_msg, "→", exact=True)
                current_month = target_date.month
                if not cal_msg:
                    break

            day_str = str(target_date.day)
            cal_msg = await click_button_by_text(cal_msg, day_str, exact=True)
            await asyncio.sleep(1.2)

            recent = await client.get_messages(BOT_USERNAME, limit=4)
            for m in recent:
                text = m.raw_text or ""
                if re.search(r"\d+\s*Пара", text, re.I):
                    ok, alert_text = merge_into_db(db, text)
                    if ok:
                        changed_any = True
                        if alert_text:
                            send_push_notification("⚡ Обновилось расписание!", alert_text)
                    break

            if not cal_msg or not cal_msg.buttons or not any(
                any((b.text or "").strip().isdigit() for b in row) for row in cal_msg.buttons
            ):
                await client.send_message(BOT_USERNAME, "Показать расписание")
                await asyncio.sleep(1.8)
                msgs = await client.get_messages(BOT_USERNAME, limit=3)
                group_msg = next((m for m in msgs if m.buttons and "группу" in (m.raw_text or "").lower()), None)
                if group_msg:
                    cal_msg = await click_button_by_text(group_msg, r"Группа\s*201")

        if changed_any:
            save_gist_data(db)
            print(f"Календарь успешно синхронизирован! Всего дней в базе: {len(db)}")
    except Exception as e:
        print("Ошибка обхода календаря:", e)
    finally:
        is_crawling = False

async def periodic_check():
    await asyncio.sleep(4)
    while True:
        await crawl_calendar_days()
        await asyncio.sleep(7200)

async def health_check(request):
    return web.Response(text="IVPEK Parser is running!")

async def main():
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Неверный SESSION_STRING! Проверь переменную в Render.")
    asyncio.create_task(periodic_check())
    app = web.Application()
    app.router.add_route("*", "/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Сервер запущен на порту {port}")
    await client.run_until_disconnected()

if __name__ == "__main__":
    asyncio.run(main())
