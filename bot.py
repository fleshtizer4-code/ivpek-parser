import os
import re
import io
import json
import asyncio
import requests
import openpyxl
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from aiohttp import web

GIST_ID = os.environ["GIST_ID"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
NTFY_TOPIC = "ugscli"

CLOUD_SHARE_TOKEN = "nUhzqJPHwsLtOtG"
WEBDAV_URL = "https://cloud.ivpek.ru/public.php/webdav/"
TARGET_GROUP = "201"

MSK = timezone(timedelta(hours=3))

MONTHS_GENITIVE = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
]

PAIR_MAP = {
    "1/2": ("1", "08:00", "09:35"),
    "3/4": ("2", "09:45", "11:20"),
    "5/6": ("3", "12:00", "13:35"),
    "7/8": ("4", "13:45", "15:20"),
    "9/10": ("5", "15:30", "17:05"),
    "11/12": ("6", "17:15", "18:50"),
}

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
    r = requests.get(url, headers=headers, timeout=10)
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
    requests.patch(url, headers=headers, json=payload, timeout=10)

def list_cloud_excel_files():
    """Получает список всех .xlsx файлов из публичной папки облака колледжа через WebDAV"""
    try:
        resp = requests.request(
            "PROPFIND",
            WEBDAV_URL,
            auth=(CLOUD_SHARE_TOKEN, ""),
            headers={"Depth": "1"},
            timeout=15
        )
        if resp.status_code not in (200, 207):
            print(f"Ошибка WebDAV PROPFIND: {resp.status_code}")
            return []

        root = ET.fromstring(resp.content)
        files = []
        for response in root.findall(".//{DAV:}response"):
            href_el = response.find("{DAV:}href")
            if href_el is None or not href_el.text:
                continue
            href = requests.utils.unquote(href_el.text)
            if href.lower().endswith(".xlsx"):
                filename = href.rstrip("/").split("/")[-1]
                # Пропускаем временные файлы Excel (~$...)
                if filename.startswith("~$"):
                    continue
                files.append((filename, href))
        return files
    except Exception as e:
        print("Ошибка получения списка файлов из облака:", e)
        return []

def download_cloud_file(href):
    """Скачивает конкретный Excel-файл по WebDAV href"""
    if href.startswith("http"):
        url = href
    else:
        url = "https://cloud.ivpek.ru" + href
    r = requests.get(url, auth=(CLOUD_SHARE_TOKEN, ""), timeout=20)
    if r.status_code == 200:
        return r.content
    return None

def clean_room(val):
    if val is None:
        return "—"
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s if s and s.lower() != "nan" else "—"

def parse_excel_bytes(file_bytes, filename):
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    ws = wb.active

    is_change = bool(re.search(r"изменен", filename, re.I))
    date_str = ""
    date_key = ""

    # Ищем дату в верхних 12 строках (например: "НА 03.12.2026 (ЧЕТВЕРГ)")
    for r in range(1, min(15, ws.max_row + 1)):
        for c in range(1, min(15, ws.max_column + 1)):
            val = str(ws.cell(r, c).value or "")
            if re.search(r"ИЗМЕНЕНИЕ", val, re.I):
                is_change = True
            m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", val)
            if m:
                day_num = int(m.group(1))
                month_num = int(m.group(2))
                if 1 <= month_num <= 12:
                    month_word = MONTHS_GENITIVE[month_num]
                    date_key = f"{day_num} {month_word}"
                    day_match = re.search(r"\(([а-яА-ЯёЁ]+)\)", val)
                    weekday_part = f" ({day_match.group(1).capitalize()})" if day_match else ""
                    date_str = f"{day_num} {month_word}{weekday_part}"
                    break
        if date_key:
            break

    # Если в шапке дата не нашлась, пробуем вытащить из имени файла ("Изменение на 3 декабря.xlsx")
    if not date_key:
        m_fn = re.search(r"(\d{1,2})\s+([а-яё]+)", filename, re.I)
        if m_fn:
            day_num = int(m_fn.group(1))
            month_word = m_fn.group(2).lower()
            date_key = f"{day_num} {month_word}"
            date_str = date_key

    if not date_key:
        return None

    # Ищем ячейку с номером нашей группы ("201")
    group_row = None
    group_col = None
    for r in range(1, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            cell_val = str(ws.cell(r, c).value or "").strip()
            if cell_val.endswith(".0"):
                cell_val = cell_val[:-2]
            if cell_val == TARGET_GROUP:
                group_row = r
                group_col = c
                break
        if group_row:
            break

    if not group_row or not group_col:
        return None

    lessons = []
    # Читаем пары под строкой заголовка группы (обычно 6 строк: 1/2 .. 11/12)
    for r in range(group_row + 1, min(group_row + 10, ws.max_row + 1)):
        pair_code = str(ws.cell(r, 1).value or "").strip()
        if pair_code not in PAIR_MAP:
            # Если наткнулись на следующий блок групп — останавливаемся
            if any(str(ws.cell(r, col).value or "").strip().isdigit() for col in range(2, 10)):
                break
            continue

        subj_raw = ws.cell(r, group_col).value
        if not subj_raw or str(subj_raw).strip().lower() in ("", "nan", "none"):
            continue

        # Убираем лишние переносы строк внутри ячейки предмета
        subj_lines = [line.strip() for line in str(subj_raw).split("\n") if line.strip()]
        subject_clean = " ".join(subj_lines)

        room_raw = ws.cell(r, group_col + 1).value
        room_clean = clean_room(room_raw)

        num_str, default_start, default_end = PAIR_MAP[pair_code]

        # Проверяем, не указано ли во 2-м столбце нестандартное время
        time_cell = str(ws.cell(r, 2).value or "").strip()
        tm = re.search(r"(\d{1,2})[.:](\d{2})\s*[-–—]\s*(\d{1,2})[.:](\d{2})", time_cell)
        if tm:
            start_t = f"{int(tm.group(1)):02d}:{tm.group(2)}"
            end_t = f"{int(tm.group(3)):02d}:{tm.group(4)}"
        else:
            start_t, end_t = default_start, default_end

        lessons.append({
            "num": num_str,
            "subject": subject_clean,
            "room": room_clean,
            "start": start_t,
            "end": end_t,
            "isChanged": is_change
        })

    return {
        "dateKey": date_key,
        "dateStr": date_str,
        "isChange": is_change,
        "lessons": lessons
    }

def sync_from_college_cloud():
    files = list_cloud_excel_files()
    if not files:
        print("Файлы в облаке не найдены или облако недоступно.")
        return

    db = get_gist_data()
    changed_any = False

    # Сортируем файлы так, чтобы сначала шли обычные расписания, а поверх них накладывались "Изменения"
    files.sort(key=lambda x: (1 if re.search(r"изменен", x[0], re.I) else 0, x[0]))

    for filename, href in files:
        content = download_cloud_file(href)
        if not content:
            continue
        parsed = parse_excel_bytes(content, filename)
        if not parsed or not parsed["lessons"]:
            continue

        key = parsed["dateKey"]
        old_entry = db.get(key)
        old_lessons = old_entry.get("lessons", []) if old_entry else []
        new_lessons = parsed["lessons"]

        if old_lessons != new_lessons:
            db[key] = {
                "dateStr": parsed["dateStr"],
                "lessons": new_lessons
            }
            changed_any = True
            print(f"Обновлено из файла '{filename}' -> {key} ({len(new_lessons)} пар)")

            lines = [f"{l['num']} пара ({l['start']}): {l['subject']} — каб. {l['room']}" for l in new_lessons]
            title = f"⚡ Изменение на {key}!" if parsed["isChange"] else f"📅 Расписание на {key}"
            send_push_notification(title, "\n".join(lines))

    if changed_any:
        save_gist_data(db)
        print("Gist успешно обновлён из облака колледжа!")
    else:
        print("Новых изменений в облаке колледжа нет.")

async def periodic_check():
    await asyncio.sleep(3)
    while True:
        try:
            await asyncio.to_thread(sync_from_college_cloud)
        except Exception as e:
            print("Ошибка цикла синхронизации:", e)
        # Проверяем облако колледжа каждые 15 минут (900 сек)
        await asyncio.sleep(900)

async def health_check(request):
    return web.Response(text="IVPEK Direct Excel Parser is running!")

async def main():
    asyncio.create_task(periodic_check())
    app = web.Application()
    app.router.add_route("*", "/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Прямой парсер облака ИВПЭК запущен на порту {port}")
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
