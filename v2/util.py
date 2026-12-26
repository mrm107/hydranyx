"""Jalali dates, Persian formatting and text helpers (carried over from v1)."""

import html
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def load_dotenv(path=Path(__file__).with_name(".env")):
    """Minimal .env loader (KEY=VALUE per line). Runs first: settings are read at import."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo(os.environ.get("TASK_BOT_TZ") or "Asia/Tehran")
except Exception:
    LOCAL_TZ = datetime.now().astimezone().tzinfo

DUE_TAGS = {"امروز": 0, "فردا": 1, "پسفردا": 2, "پس‌فردا": 2, "هفته": 7, "هفته_بعد": 7}

FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
J_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
            "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def fa(value):
    return str(value).translate(FA_DIGITS)


def g2j(gy, gm, gd):
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def j2g(jy, jm, jd):
    jy += 1595
    days = (-355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + jd
            + ((jm - 1) * 31 if jm < 7 else (jm - 7) * 30 + 186))
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    month_days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gm = 0
    while gm < 12 and gd > month_days[gm]:
        gd -= month_days[gm]
        gm += 1
    return gy, gm + 1, gd


def today():
    return datetime.now(LOCAL_TZ).date()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def to_local(iso):
    return datetime.fromisoformat(iso).astimezone(LOCAL_TZ)


def fmt_jdate(d):
    jy, jm, jd = g2j(d.year, d.month, d.day)
    return fa(f"{jy}/{jm:02d}/{jd:02d}")


def fmt_jdt(iso):
    if not iso:
        return ""
    dt = to_local(iso)
    return fmt_jdate(dt.date()) + fa(f" · {dt:%H:%M}")


def fmt_duration(start_iso, end_iso):
    secs = int((datetime.fromisoformat(end_iso) - datetime.fromisoformat(start_iso)).total_seconds())
    d, rem = divmod(max(secs, 0), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d} روز")
    if h:
        parts.append(f"{h} ساعت")
    if m and not d:
        parts.append(f"{m} دقیقه")
    return fa(" و ".join(parts) or "کمتر از یک دقیقه")


def parse_date(text):
    """Accepts: امروز/فردا/پس‌فردا, +3, 3 روز, 1405/08/20, 08/20, 2026-11-20."""
    s = text.strip().translate(EN_DIGITS).replace("-", "/").replace(".", "/")
    s = s.lstrip("#").replace(" ", "")
    if s in DUE_TAGS:
        return today() + timedelta(days=DUE_TAGS[s])
    m = re.fullmatch(r"\+?(\d{1,3})(روز|d)?", s)
    if m and (s.startswith("+") or m.group(2)):
        return today() + timedelta(days=int(m.group(1)))
    parts = s.split("/")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    try:
        if len(nums) == 3 and nums[0] > 1700:          # Gregorian Y/M/D
            return date(*nums)
        if len(nums) == 3:                              # Jalali Y/M/D
            jy, jm, jd = nums
        elif len(nums) == 2:                            # Jalali M/D (this year)
            jy = g2j(*today().timetuple()[:3])[0]
            jm, jd = nums
        else:
            return None
        if not (1 <= jm <= 12 and 1 <= jd <= 31):
            return None
        result = date(*j2g(jy, jm, jd))
        if len(nums) == 2 and result < today():         # "08/20" already passed -> next year
            result = date(*j2g(jy + 1, jm, jd))
        return result
    except ValueError:
        return None


def esc(value):
    return html.escape(str(value or ""), quote=False)


def tg_len(text):
    """Length the way Telegram counts it (UTF-16 units: most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2


def visible_len(markup):
    """tg_len of an HTML message: tags don't count toward Telegram's limits."""
    return tg_len(html.unescape(re.sub(r"<[^>]*>", "", markup)))


def split_text(text, limit=4096):
    """Split text into parts that each fit in one Telegram message (at a line/word end if possible)."""
    parts = []
    while tg_len(text) > limit:
        cut = limit
        while tg_len(text[:cut]) > limit:
            cut -= max(1, (tg_len(text[:cut]) - limit) // 2)
        at = max(text.rfind("\n", cut // 2, cut), text.rfind(" ", cut // 2, cut))
        cut = at if at > 0 else cut
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    return [p for p in parts + [text] if p.strip()]


def progress_bar(done, total, width=10):
    filled = round(width * done / total) if total else 0
    return "▰" * filled + "▱" * (width - filled)
