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

# Два токена облака ИВПЭК: основное расписание + ежедневные изменения
CLOUD_SHARES = [
    {"token": "rmpeeCDjchcqJaB", "is_changes_folder": False},
    {"token": "nUhzqJPHwsLtOtG", "is_changes_folder": True},
]
CLOUD_BASE = "https://cloud.ivpek.ru"
MY_GROUP = "201"

MSK = timezone(timedelta(hours=3))
LAST_TRIGGER_TS = 0.0

MONTHS_GENITIVE = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
]

WEEKDAYS_RU = [
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"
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

GROUP_RE = re.compile(r"^\d{3}(?:-[А-Яа-яA-Za-z0-9]+)?$")

def send_push_notification(title, message):
    if not NTFY_TOPIC:
        return
    for attempt in range(1, 4):
        try:
            res = requests.post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=message.encode("utf-8"),
                headers={
                    "Title": title.encode("utf-8"),
                    "Priority": "high",
                    "Tags": "warning,school"
                },
                timeout=(15, 20)
            )
            if res.status_code == 200:
                print(f"Пуш успешно отправлен в ntfy ({NTFY_TOPIC})")
                return
            print(f"Попытка {attempt}: ntfy вернул HTTP {res.status_code}")
        except Exception as e:
            print(f"Попытка {attempt} отправки пуша не удалась: {e}")
            time.sleep(2)

def get_gist_data():
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    r = requests.get(url, headers=headers, timeout=15)
    if r.status_code == 200:
        content = r.json()["files"]["schedule_201.json"]["content"]
        try:
            raw = json.loads(content)
            if isinstance(raw, dict) and "groups" not in raw:
                return {"groups": {MY_GROUP: raw}, "weeklyBase": {}}
            if isinstance(raw, dict):
                raw.setdefault("groups", {})
                raw.setdefault("weeklyBase", {})
                return raw
        except Exception:
            pass
    return {"groups": {}, "weeklyBase": {}}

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
    res = requests.patch(url, headers=headers, json=payload, timeout=15)
    if res.status_code != 200:
        print(f"Ошибка сохранения Gist ({res.status_code}):", res.text[:200])

def parse_date_key_to_dt(date_key):
    parts = date_key.strip().split()
    if len(parts) < 2:
        return None
    try:
        day_num = int(parts[0])
        month_word = parts[1].lower()
        if month_word not in MONTHS_GENITIVE:
            return None
        month_num = MONTHS_GENITIVE.index(month_word)
        now = datetime.now(MSK)
        year = now.year
        if now.month == 12 and month_num == 1:
            year += 1
        elif now.month == 1 and month_num == 12:
            year -= 1
        return datetime(year, month_num, day_num, tzinfo=MSK)
    except Exception:
        return None

def get_weekday_name(date_key, date_str=""):
    m = re.search(r"\(([а-яА-ЯёЁ]+)\)", date_str or "")
    if m:
        return m.group(1).capitalize()
    dt = parse_date_key_to_dt(date_key)
    if dt:
        return WEEKDAYS_RU[dt.weekday()]
    return ""

def next_date_for_weekday(weekday_idx):
    """Возвращает ближайшую дату (сегодня или в ближайшие 6 дней) для указанного дня недели (0=Пн .. 6=Вс)"""
    now = datetime.now(MSK)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    delta = (weekday_idx - today_start.weekday()) % 7
    target = today_start + timedelta(days=delta)
    dk = f"{target.day} {MONTHS_GENITIVE[target.month]}"
    ds = f"{dk} ({WEEKDAYS_RU[weekday_idx]})"
    return dk, ds

def cleanup_old_dates(db):
    now = datetime.now(MSK)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    groups = db.get("groups", {})

    for grp, dates_dict in list(groups.items()):
        if not isinstance(dates_dict, dict):
            continue
        for date_key in list(dates_dict.keys()):
            dt = parse_date_key_to_dt(date_key)
            if dt and dt < today_start:
                del dates_dict[date_key]

def parse_webdav_xml(xml_bytes):
    root = ET.fromstring(xml_bytes)
    files = []
    folders = []
    for response in root.findall(".//{DAV:}response"):
        href_el = response.find("{DAV:}href")
        if href_el is None or not href_el.text:
            continue
        raw_href = href_el.text.strip()
        href = requests.utils.unquote(raw_href)
        if href.lower().endswith(".xlsx"):
            filename = href.rstrip("/").split("/")[-1]
            if not filename.startswith("~$"):
                files.append((filename, raw_href))
        elif raw_href.endswith("/"):
            folders.append(raw_href)
    return files, folders

def list_cloud_excel_files_for_token(share_token):
    candidates = [
        (f"{CLOUD_BASE}/dav/public-files/{share_token}/", ("public", share_token)),
        (f"{CLOUD_BASE}/public.php/webdav/", (share_token, "")),
        (f"{CLOUD_BASE}/remote.php/dav/public-files/{share_token}/", ("public", share_token)),
    ]

    for base_url, auth_pair in candidates:
        try:
            for depth in ("infinity", "1"):
                resp = requests.request(
                    "PROPFIND",
                    base_url,
                    auth=auth_pair,
                    headers={**COMMON_HEADERS, "Depth": depth, "Content-Type": "application/xml"},
                    timeout=15
                )
                ctype = resp.headers.get("Content-Type", "")
                if resp.status_code in (200, 207) and ("xml" in ctype.lower() or resp.text.lstrip().startswith("<?xml")):
                    files, folders = parse_webdav_xml(resp.content)
                    if depth == "1" and len(folders) > 1:
                        seen_hrefs = {f[1] for f in files}
                        for folder_href in folders:
                            sub_url = folder_href if folder_href.startswith("http") else CLOUD_BASE + folder_href
                            if sub_url.rstrip("/") == base_url.rstrip("/"):
                                continue
                            sub_resp = requests.request(
                                "PROPFIND",
                                sub_url,
                                auth=auth_pair,
                                headers={**COMMON_HEADERS, "Depth": "1", "Content-Type": "application/xml"},
                                timeout=15
                            )
                            if sub_resp.status_code in (200, 207):
                                sub_files, _ = parse_webdav_xml(sub_resp.content)
                                for fn, fh in sub_files:
                                    if fh not in seen_hrefs:
                                        seen_hrefs.add(fh)
                                        files.append((fn, fh))
                    if files:
                        return [(fn, href, auth_pair) for fn, href in files]
        except Exception as e:
            print(f"Ошибка при запросе {base_url}: {e}")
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

def extract_date_from_text(text):
    if not text:
        return None, None
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if m:
        day_num = int(m.group(1))
        month_num = int(m.group(2))
        if 1 <= month_num <= 12:
            month_word = MONTHS_GENITIVE[month_num]
            date_key = f"{day_num} {month_word}"
            day_match = re.search(r"\(([а-яА-ЯёЁ]+)\)", text)
            weekday_part = f" ({day_match.group(1).capitalize()})" if day_match else ""
            date_str = f"{day_num} {month_word}{weekday_part}"
            return date_key, date_str

    m_word = re.search(r"(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)", text, re.I)
    if m_word:
        day_num = int(m_word.group(1))
        month_word = m_word.group(2).lower()
        date_key = f"{day_num} {month_word}"
        day_match = re.search(r"\(([а-яА-ЯёЁ]+)\)", text)
        weekday_part = f" ({day_match.group(1).capitalize()})" if day_match else ""
        date_str = f"{date_key}{weekday_part}"
        return date_key, date_str

    # Если в основном расписании указан только день недели (например, "ПОНЕДЕЛЬНИК", "ВТОРНИК"...)
    for idx, wd in enumerate(WEEKDAYS_RU[:6]):
        if re.search(rf"\b{wd}\b", text, re.I):
            return next_date_for_weekday(idx)

    return None, None

def norm_cell_str(val):
    if val is None:
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s

def is_group_header_row(ws, r):
    pair_code = norm_cell_str(ws.cell(r, 1).value)
    if pair_code in PAIR_MAP:
        return False
    found = 0
    for c in range(2, ws.max_column + 1):
        v = norm_cell_str(ws.cell(r, c).value)
        if GROUP_RE.fullmatch(v):
            found += 1
    return found >= 1 and any(
        norm_cell_str(ws.cell(rr, 1).value) in PAIR_MAP
        for rr in range(r + 1, min(r + 4, ws.max_row + 1))
    )

def parse_all_groups_from_excel(file_bytes, filename, force_change=False):
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    file_is_change = force_change or bool(re.search(r"изменен", filename, re.I))
    fn_date_key, fn_date_str = extract_date_from_text(filename)

    results = []

    for ws in wb.worksheets:
        sheet_is_change = file_is_change
        sheet_date_key, sheet_date_str = extract_date_from_text(ws.title)
        if not sheet_date_key:
            sheet_date_key, sheet_date_str = fn_date_key, fn_date_str

        row_dates = {}
        for r in range(1, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                val = str(ws.cell(r, c).value or "")
                if not val.strip():
                    continue
                if re.search(r"ИЗМЕНЕНИЕ", val, re.I):
                    sheet_is_change = True
                dk, ds = extract_date_from_text(val)
                if dk:
                    row_dates[r] = (dk, ds)
                    if not sheet_date_key:
                        sheet_date_key, sheet_date_str = dk, ds

        group_headers = []
        for r in range(1, ws.max_row + 1):
            pair_code = norm_cell_str(ws.cell(r, 1).value)
            if pair_code in PAIR_MAP:
                continue
            for c in range(2, ws.max_column + 1):
                cell_val = norm_cell_str(ws.cell(r, c).value)
                if GROUP_RE.fullmatch(cell_val):
                    has_pairs_below = any(
                        norm_cell_str(ws.cell(rr, 1).value) in PAIR_MAP
                        for rr in range(r + 1, min(r + 4, ws.max_row + 1))
                    )
                    if has_pairs_below:
                        best_dk, best_ds = sheet_date_key, sheet_date_str
                        earlier_date_rows = [dr for dr in row_dates.keys() if dr <= r]
                        if earlier_date_rows:
                            nearest_r = max(earlier_date_rows)
                            best_dk, best_ds = row_dates[nearest_r]
                        if best_dk:
                            group_headers.append((cell_val, r, c, best_dk, best_ds))

        if not group_headers:
            continue

        by_date = {}
        for group_name, group_row, group_col, dk, ds in group_headers:
            lessons = []
            for r in range(group_row + 1, min(group_row + 12, ws.max_row + 1)):
                pair_code = norm_cell_str(ws.cell(r, 1).value)
                if pair_code not in PAIR_MAP:
                    if is_group_header_row(ws, r):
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

                time_cell = norm_cell_str(ws.cell(r, 2).value)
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
                    "isChanged": sheet_is_change
                })

            if lessons:
                if dk not in by_date:
                    by_date[dk] = {"dateKey": dk, "dateStr": ds, "isChange": sheet_is_change, "groups": {}}
                by_date[dk]["groups"][group_name] = lessons

        results.extend(by_date.values())

    return results

def merge_lessons(base_lessons, change_lessons):
    """Накладывает точечные замены поверх основного расписания дня"""
    if not base_lessons:
        return change_lessons

    by_num = {str(l["num"]): dict(l) for l in base_lessons}
    for ch in change_lessons:
        num = str(ch["num"])
        subj_low = ch["subject"].strip().lower()
        if subj_low in ("нет", "отмена", "отменена", "-", "—"):
            by_num.pop(num, None)
        else:
            by_num[num] = dict(ch)

    return sorted(by_num.values(), key=lambda x: int(x["num"]))

def update_weekly_template(db, grp_name, weekday_name, lessons, is_change):
    if not weekday_name or not lessons:
        return
    weekly = db.setdefault("weeklyBase", {})
    grp_week = weekly.setdefault(grp_name, {})
    existing = grp_week.get(weekday_name, [])

    if not is_change:
        clean_base = [{**l, "isChanged": False} for l in lessons]
        grp_week[weekday_name] = clean_base
    else:
        by_num = {str(l["num"]): dict(l) for l in existing}
        for l in lessons:
            num = str(l["num"])
            subj_low = l["subject"].strip().lower()
            if num not in by_num and subj_low not in ("нет", "отмена", "отменена", "-", "—"):
                by_num[num] = {**l, "isChanged": False}
        grp_week[weekday_name] = sorted(by_num.values(), key=lambda x: int(x["num"]))

def sync_from_college_cloud():
    all_files = []
    for share in CLOUD_SHARES:
        token = share["token"]
        is_ch_folder = share["is_changes_folder"]
        found = list_cloud_excel_files_for_token(token)
        print(f"Папка {token}: найдено {len(found)} файлов -> {[f[0] for f in found]}")
        for fn, href, auth_pair in found:
            all_files.append((fn, href, auth_pair, is_ch_folder))

    if not all_files:
        print("Файлы в облаке не найдены или облако недоступно.")
        return

    db = get_gist_data()
    db.setdefault("groups", {})
    db.setdefault("weeklyBase", {})

    cleanup_old_dates(db)
    changed_any = False

    # Сначала грузим все основные расписания (is_ch_folder == False), затем изменения
    all_files.sort(key=lambda x: (1 if (x[3] or re.search(r"изменен", x[0], re.I)) else 0, x[0]))

    merged_snapshot = {}

    for filename, href, auth_pair, is_ch_folder in all_files:
        content = download_cloud_file(href, auth_pair)
        if not content:
            continue
        parsed_list = parse_all_groups_from_excel(content, filename, force_change=is_ch_folder)
        if not parsed_list:
            continue

        for parsed in parsed_list:
            key = parsed["dateKey"]
            is_ch = parsed["isChange"]
            for grp_name, lessons in parsed["groups"].items():
                if grp_name not in merged_snapshot:
                    merged_snapshot[grp_name] = {}

                if not is_ch or key not in merged_snapshot[grp_name]:
                    merged_snapshot[grp_name][key] = {
                        "dateStr": parsed["dateStr"],
                        "lessons": lessons,
                        "isChange": is_ch
                    }
                else:
                    combined = merge_lessons(merged_snapshot[grp_name][key]["lessons"], lessons)
                    merged_snapshot[grp_name][key]["lessons"] = combined
                    merged_snapshot[grp_name][key]["isChange"] = True
                    if "(" in parsed["dateStr"]:
                        merged_snapshot[grp_name][key]["dateStr"] = parsed["dateStr"]

    for grp_name, dates_map in merged_snapshot.items():
        if grp_name not in db["groups"]:
            db["groups"][grp_name] = {}

        for key, info in dates_map.items():
            weekday_name = get_weekday_name(key, info["dateStr"])
            update_weekly_template(db, grp_name, weekday_name, info["lessons"], info["isChange"])

            old_entry = db["groups"][grp_name].get(key)
            old_lessons = old_entry.get("lessons", []) if old_entry else []
            weekly_lessons = db.get("weeklyBase", {}).get(grp_name, {}).get(weekday_name, [])

            base_for_day = weekly_lessons if weekly_lessons else old_lessons
            if info["isChange"] and base_for_day:
                final_lessons = merge_lessons(base_for_day, info["lessons"])
            else:
                final_lessons = info["lessons"]

            if old_lessons != final_lessons:
                db["groups"][grp_name][key] = {
                    "dateStr": info["dateStr"],
                    "lessons": final_lessons
                }
                changed_any = True
                print(f"[{grp_name}] Обновлено -> {key} ({len(final_lessons)} пар)")

                if grp_name == MY_GROUP:
                    lines = [f"{l['num']} пара ({l['start']}): {l['subject']} — каб. {l['room']}" for l in final_lessons]
                    title = f"⚡ Изменение на {key}!" if info["isChange"] else f"📅 Расписание на {key}"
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
