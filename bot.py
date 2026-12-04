import os
import re
import io
import time
import json
import asyncio
import requests
import urllib3.util.connection
import openpyxl
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from aiohttp import web

urllib3.util.connection.HAS_IPV6 = False

GIST_ID = os.environ["GIST_ID"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
NTFY_TOPIC = "ugscli"

CLOUD_SHARE_TOKEN = "nUhzqJPHwsLtOtG"
CLOUD_BASE = "https://cloud.ivpek.ru"
MY_GROUP = "201"  # Для этой группы приходят пуш-уведомления

MSK = timezone(timedelta(hours=3))
LAST_TRIGGER_TS = 0.0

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

COMMON_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "X-Requested-With": "XMLHttpRequest",
}

def send_push_notification(title, message):
    if not NTFY_TOPIC:
        return
    try:
        res = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={
                "Title": title.encode("utf-8"),
                "Priority": "high",
                "Tags": "warning,school"
            },
            timeout=10
        )
        if res.status_code == 200:
            print(f"Пуш успешно отправлен в ntfy ({NTFY_TOPIC})")
    except Exception as e:
        print("Ошибка отправки пуша:", e)

def get_gist_data():
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    r = requests.get(url, headers=headers, timeout=10)
    if r.status_code == 200:
        content = r.json()["files"]["schedule_201.json"]["content"]
        try:
            raw = json.loads(content)
            # Миграция со старого одногруппового формата на мультигрупповой
            if isinstance(raw, dict) and "groups" not in raw:
                return {"groups": {MY_GROUP: raw}}
            return raw if isinstance(raw, dict) else {"groups": {}}
        except Exception:
            return {"groups": {}}
    return {"groups": {}}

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
    res = requests.patch(url, headers=headers, json=payload, timeout=10)
    if res.status_code != 200:
        print(f"Ошибка сохранения Gist ({res.status_code}):", res.text[:200])

def cleanup_old_dates(db):
    """Удаляет прошедшие даты (оставляет сегодня и будущие дни)"""
    now = datetime.now(MSK)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    groups = db.get("groups", {})

    for grp, dates_dict in list(groups.items()):
        if not isinstance(dates_dict, dict):
            continue
        for date_key in list(dates_dict.keys()):
            parts = date_key.strip().split()
            if len(parts) < 2:
                continue
            try:
                day_num = int(parts[0])
                month_word = parts[1].lower()
                if month_word not in MONTHS_GENITIVE:
                    continue
                month_num = MONTHS_GENITIVE.index(month_word)
                year = now.year
                if now.month == 12 and month_num == 1:
                    year += 1
                elif now.month == 1 and month_num == 12:
                    year -= 1
                dt = datetime(year, month_num, day_num, tzinfo=MSK)
                if dt < today_start:
                    del dates_dict[date_key]
            except Exception:
                continue

def parse_webdav_xml(xml_bytes):
    root = ET.fromstring(xml_bytes)
    files = []
    for response in root.findall(".//{DAV:}response"):
        href_el = response.find("{DAV:}href")
        if href_el is None or not href_el.text:
            continue
        href = requests.utils.unquote(href_el.text)
        if href.lower().endswith(".xlsx"):
            filename = href.rstrip("/").split("/")[-1]
            if filename.startswith("~$"):
                continue
            files.append((filename, href_el.text.strip()))
    return files

def list_cloud_excel_files():
    candidates = [
        (f"{CLOUD_BASE}/dav/public-files/{CLOUD_SHARE_TOKEN}/", ("public", CLOUD_SHARE_TOKEN)),
        (f"{CLOUD_BASE}/public.php/webdav/", (CLOUD_SHARE_TOKEN, "")),
        (f"{CLOUD_BASE}/remote.php/dav/public-files/{CLOUD_SHARE_TOKEN}/", ("public", CLOUD_SHARE_TOKEN)),
    ]
    for url, auth_pair in candidates:
        try:
            resp = requests.request(
                "PROPFIND",
                url,
                auth=auth_pair,
                headers={**COMMON_HEADERS, "Depth": "1", "Content-Type": "application/xml"},
                timeout=15
            )
            ctype = resp.headers.get("Content-Type", "")
            if resp.status_code in (200, 207) and ("xml" in ctype.lower() or resp.text.lstrip().startswith("<?xml")):
                files = parse_webdav_xml(resp.content)
                if files:
                    return [(fn, href, auth_pair) for fn, href in files]
        except Exception as e:
            print(f"Ошибка при запросе {url}: {e}")
    return []

def download_cloud_file(href, auth_pair):
    url = href if href.startswith("http") else CLOUD_BASE + href
    r = requests.get(url, auth=auth_pair, headers=COMMON_HEADERS, timeout=20)
    return r.content if r.status_code == 200 else None

def clean_room(val):
    if val is None:
        return "—"
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s if s and s.lower() != "nan" else "—"

def parse_all_groups_from_excel(file_bytes, filename):
    """Извлекает расписание для ВСЕХ групп, найденных в листе Excel"""
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    ws = wb.active

    is_change = bool(re.search(r"изменен", filename, re.I))
    date_str = ""
    date_key = ""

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

    if not date_key:
        m_fn = re.search(r"(\d{1,2})\s+([а-яё]+)", filename, re.I)
        if m_fn:
            day_num = int(m_fn.group(1))
            month_word = m_fn.group(2).lower()
            date_key = f"{day_num} {month_word}"
            date_str = date_key

    if not date_key:
        return None

    # Ищем все ячейки с номерами групп (например: 101, 201, 302, 201-А и т.п.)
    group_headers = []
    for r in range(1, ws.max_row + 1):
        for c in range(2, ws.max_column + 1):
            cell_val = str(ws.cell(r, c).value or "").strip()
            if cell_val.endswith(".0"):
                cell_val = cell_val[:-2]
            # Номер группы в колледже: 3 цифры (иногда с буквой через дефис), не кабинет и не часы
            if re.fullmatch(r"\d{3}(?:-[А-Яа-яA-Za-z0-9]+)?", cell_val):
                # Проверяем, что ниже этой строки идут коды пар (1/2, 3/4...)
                has_pairs_below = any(
                    str(ws.cell(rr, 1).value or "").strip() in PAIR_MAP
                    for rr in range(r + 1, min(r + 4, ws.max_row + 1))
                )
                if has_pairs_below:
                    group_headers.append((cell_val, r, c))

    if not group_headers:
        return None

    groups_result = {}
    for group_name, group_row, group_col in group_headers:
        lessons = []
        for r in range(group_row + 1, min(group_row + 10, ws.max_row + 1)):
            pair_code = str(ws.cell(r, 1).value or "").strip()
            if pair_code not in PAIR_MAP:
                if any(re.fullmatch(r"\d{3}(?:-[А-Яа-яA-Za-z0-9]+)?", str(ws.cell(r, col).value or "").strip().removesuffix(".0")) for col in range(2, 10)):
                    break
                continue

            subj_raw = ws.cell(r, group_col).value
            if not subj_raw or str(subj_raw).strip().lower() in ("", "nan", "none"):
                continue

            subj_lines = [line.strip() for line in str(subj_raw).split("\n") if line.strip()]
            subject_clean = " ".join(subj_lines)

            room_raw = ws.cell(r, group_col + 1).value
            room_clean = clean_room(room_raw)

            num_str, default_start, default_end = PAIR_MAP[pair_code]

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

        if lessons:
            groups_result[group_name] = lessons

    return {
        "dateKey": date_key,
        "dateStr": date_str,
        "isChange": is_change,
        "groups": groups_result
    }

def sync_from_college_cloud():
    files = list_cloud_excel_files()
    if not files:
        print("Файлы в облаке не найдены или облако недоступно.")
        return

    db = get_gist_data()
    if "groups" not in db:
        db["groups"] = {}

    cleanup_old_dates(db)
    changed_any = False

    files.sort(key=lambda x: (1 if re.search(r"изменен", x[0], re.I) else 0, x[0]))

    for filename, href, auth_pair in files:
        content = download_cloud_file(href, auth_pair)
        if not content:
            continue
        parsed = parse_all_groups_from_excel(content, filename)
        if not parsed or not parsed["groups"]:
            continue

        key = parsed["dateKey"]
        for grp_name, new_lessons in parsed["groups"].items():
            if grp_name not in db["groups"]:
                db["groups"][grp_name] = {}

            old_entry = db["groups"][grp_name].get(key)
            old_lessons = old_entry.get("lessons", []) if old_entry else []

            if old_lessons != new_lessons:
                db["groups"][grp_name][key] = {
                    "dateStr": parsed["dateStr"],
                    "lessons": new_lessons
                }
                changed_any = True
                print(f"[{grp_name}] Обновлено из '{filename}' -> {key} ({len(new_lessons)} пар)")

                if grp_name == MY_GROUP:
                    lines = [f"{l['num']} пара ({l['start']}): {l['subject']} — каб. {l['room']}" for l in new_lessons]
                    title = f"⚡ Изменение на {key}!" if parsed["isChange"] else f"📅 Расписание на {key}"
                    send_push_notification(title, "\n".join(lines))

    if changed_any:
        db["updatedAt"] = datetime.now(MSK).strftime("%d.%m %H:%M")
        save_gist_data(db)
        print(f"Gist успешно обновлён! Всего групп в базе: {len(db['groups'])}")
    else:
        print("Новых изменений в облаке колледжа нет.")

async def periodic_check():
    await asyncio.sleep(2)
    while True:
        try:
            await asyncio.to_thread(sync_from_college_cloud)
        except Exception as e:
            print("Ошибка цикла синхронизации:", e)
        await asyncio.sleep(900)

async def health_check(request):
    global LAST_TRIGGER_TS
    now = time.time()
    if now - LAST_TRIGGER_TS > 120:
        LAST_TRIGGER_TS = now
        asyncio.create_task(asyncio.to_thread(sync_from_college_cloud))
    return web.Response(text="IVPEK Multi-Group Excel Parser is running!")

async def main():
    asyncio.create_task(periodic_check())
    app = web.Application()
    app.router.add_route("*", "/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Мультигрупповой парсер облака ИВПЭК запущен на порту {port}")
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
