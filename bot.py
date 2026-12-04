import os
import re
import io
import time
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
PUBLIC_SHARE_URL = f"https://cloud.ivpek.ru/s/{CLOUD_SHARE_TOKEN}"
TARGET_GROUP = "201"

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

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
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
    res = requests.patch(url, headers=headers, json=payload, timeout=10)
    if res.status_code != 200:
        print(f"Ошибка сохранения Gist ({res.status_code}):", res.text[:200])

def extract_xlsx_links_from_text(text):
    """Запасной парсер ссылок на .xlsx из HTML или повреждённого XML"""
    files = []
    seen = set()

    # 1. Ищем href="..." или <d:href>...</d:href> заканчивающиеся на .xlsx
    patterns = [
        r'<[^>]*href[^>]*>([^<]+\.xlsx)</[^>]*href>',
        r'href=["\']([^"\']+\.xlsx(?:\?[^"\']*)?)["\']',
        r'(/public\.php/webdav/[^"\'<>\s]+\.xlsx)',
    ]
    for pat in patterns:
        for match in re.findall(pat, text, flags=re.I):
            unquoted = requests.utils.unquote(match).replace("&amp;", "&")
            clean_path = unquoted.split("?")[0]
            filename = clean_path.rstrip("/").split("/")[-1]
            if not filename or filename.startswith("~$") or filename in seen:
                continue
            seen.add(filename)
            if unquoted.startswith("http"):
                href = unquoted
            elif unquoted.startswith("/"):
                href = unquoted
            else:
                href = f"/public.php/webdav/{filename}"
            files.append((filename, href))

    # 2. Если в HTML Nextcloud имена файлов лежат в атрибутах data-file="...xlsx"
    for fn_raw in re.findall(r'data-file=["\']([^"\']+\.xlsx)["\']', text, flags=re.I):
        filename = requests.utils.unquote(fn_raw).replace("&amp;", "&").strip()
        if filename and not filename.startswith("~$") and filename not in seen:
            seen.add(filename)
            encoded_fn = requests.utils.quote(filename)
            files.append((filename, f"/public.php/webdav/{encoded_fn}"))

    return files

def list_cloud_excel_files():
    """Получает список всех .xlsx файлов из публичной папки облака колледжа"""
    try:
        resp = requests.request(
            "PROPFIND",
            WEBDAV_URL,
            auth=(CLOUD_SHARE_TOKEN, ""),
            headers={**BROWSER_HEADERS, "Depth": "1"},
            timeout=15
        )
        print(f"WebDAV статус: {resp.status_code}, Content-Type: {resp.headers.get('Content-Type', '')}")

        if resp.status_code in (200, 207):
            try:
                root = ET.fromstring(resp.content)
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
                        files.append((filename, href))
                if files:
                    return files
            except ET.ParseError as xml_err:
                print(f"WebDAV вернул не-XML ({xml_err}), пробуем извлечь ссылки из текста...")
                fallback_files = extract_xlsx_links_from_text(resp.text)
                if fallback_files:
                    print(f"Найдено файлов через запасной парсер: {len(fallback_files)}")
                    return fallback_files

        # Если WebDAV вернул HTML-заглушку без файлов — пробуем публичную веб-страницу папки
        pub_resp = requests.get(PUBLIC_SHARE_URL, headers=BROWSER_HEADERS, timeout=15)
        if pub_resp.status_code == 200:
            pub_files = extract_xlsx_links_from_text(pub_resp.text)
            if pub_files:
                print(f"Найдено файлов на публичной странице облака: {len(pub_files)}")
                return pub_files
            print("HTML публичной страницы (начало):", pub_resp.text[:300].replace("\n", " "))

        return []
    except Exception as e:
        print("Ошибка получения списка файлов из облака:", e)
        return []

def download_cloud_file(href):
    """Скачивает конкретный Excel-файл по WebDAV href"""
    if href.startswith("http"):
        url = href
    else:
        url = "https://cloud.ivpek.ru" + href
    r = requests.get(url, auth=(CLOUD_SHARE_TOKEN, ""), headers=BROWSER_HEADERS, timeout=20)
    if r.status_code == 200:
        return r.content
    print(f"Не удалось скачать файл {url}: HTTP {r.status_code}")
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
    for r in range(group_row + 1, min(group_row + 10, ws.max_row + 1)):
        pair_code = str(ws.cell(r, 1).value or "").strip()
        if pair_code not in PAIR_MAP:
            if any(str(ws.cell(r, col).value or "").strip().isdigit() for col in range(2, 10)):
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

    print("Найденные файлы:", [f[0] for f in files])
    db = get_gist_data()
    changed_any = False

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
