"""
Hydranyx Team Task Manager — Telegram bot with forum topics

    📝 Create Task → 📋 ToDo → 🔄 Doing → 🧪 Test → ✅ Done   (any active → ❌ Canceled)

Features
    • Task cards with priority, deadline (Jalali calendar), assignee, description,
      checklist with progress bar and notes (reply to a card).
    • Quick add: send a message in the "new tasks" topic, e.g.
          طراحی صفحه لاگین #فوری @ali #فردا
          (next lines = description)
    • Interactive dashboard (/board), personal list (/mytasks), leaderboard (/stats).
    • Daily digest with overdue / due-today tasks (DIGEST_TIME, default 09:00).
"""

import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    ForceReply,
    InlineKeyboardButton as B,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest


# ================================================================ config ====

def load_dotenv(path=Path(__file__).with_name(".env")):
    """Minimal .env loader (KEY=VALUE per line)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN")
DB_PATH = os.environ.get("TASK_BOT_DB") or str(Path(__file__).with_name("team_tasks.sqlite3"))
# Set DATABASE_URL=postgresql://user:pass@host:5432/dbname to use PostgreSQL instead of SQLite
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
PROXY_URL = os.environ.get("PROXY_URL") or None  # e.g. socks5://127.0.0.1:10808
DIGEST_TIME = os.environ.get("DIGEST_TIME") or "09:00"
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT") or 50)  # seconds Telegram holds an idle getUpdates (max 50)

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo(os.environ.get("TASK_BOT_TZ") or "Asia/Tehran")
except Exception:
    LOCAL_TZ = datetime.now().astimezone().tzinfo

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("taskbot")

# Workflow:  Create Task (input only) -> ToDo -> Doing -> Test -> Done
#                                        \______________________-> Canceled
# topic key -> (topic name, icon colour). Allowed colours are fixed by Telegram.
TOPICS = {
    "create": ("📝 Create Task", 0x6FB9F0),
    "todo": ("📋 ToDo", 0xFFD67E),
    "doing": ("🔄 Doing", 0xCB86DB),
    "test": ("🧪 Test", 0xFF93B2),
    "done": ("✅ Done", 0x8EEE98),
    "canceled": ("❌ Canceled", 0xFB6F5F),
}
TOPIC_KEYS = tuple(TOPICS)
# task status -> topic key where its card lives
STATUS_TOPIC = {"open": "todo", "doing": "doing", "test": "test", "done": "done", "canceled": "canceled"}
STATUS_LABEL = {"open": "📋 ToDo", "doing": "🔄 Doing", "test": "🧪 Test", "done": "✅ Done", "canceled": "❌ Canceled"}
ACTIVE = "('open','doing','test')"  # SQL list of statuses still in progress

PRIORITIES = {1: ("🔴", "فوری"), 2: ("🟠", "بالا"), 3: ("🟡", "متوسط"), 4: ("🟢", "کم")}
PRIORITY_TAGS = {
    "فوری": 1, "urgent": 1, "بالا": 2, "مهم": 2, "high": 2,
    "متوسط": 3, "medium": 3, "کم": 4, "low": 4,
}
DUE_TAGS = {"امروز": 0, "فردا": 1, "پسفردا": 2, "پس‌فردا": 2, "هفته": 7, "هفته_بعد": 7}

TG_TEXT, TG_CAPTION = 4096, 1024  # Telegram's own limits per message / per media caption
MAX_TITLE, MAX_DESC, MAX_ITEM, MAX_NOTE = 200, TG_TEXT, 100, 300
SEP = "━━━━━━━━━━━━━━"


# ============================================================ jalali/fa ====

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


# ============================================================== database ====
# Two backends with the same SQL:
#   • SQLite  (default)                -> file at TASK_BOT_DB
#   • PostgreSQL (when DATABASE_URL set) -> statements are translated on the fly
#     ("?" / ":name" placeholders, INSERT OR IGNORE, RETURNING id for lastrowid)

SCHEMA = """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_by_id INTEGER,
                created_by_name TEXT,
                created_at TEXT NOT NULL,
                completed_by_id INTEGER,
                completed_by_name TEXT,
                completed_at TEXT,
                message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS topics (
                chat_id INTEGER NOT NULL,
                stage TEXT NOT NULL,
                thread_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, stage)
            );
            CREATE TABLE IF NOT EXISTS checklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                user_id INTEGER,
                user_name TEXT,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                file_id TEXT NOT NULL,
                file_name TEXT,
                added_by TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS members (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                name TEXT,
                last_seen TEXT,
                PRIMARY KEY (chat_id, user_id)
            );
"""

# columns added in later versions (old databases get them via ALTER TABLE)
MIGRATIONS = (
    ("claimed_by_id", "INTEGER"),
    ("claimed_by_name", "TEXT"),
    ("claimed_at", "TEXT"),
    ("thread_id", "INTEGER"),
    ("description", "TEXT"),
    ("priority", "INTEGER NOT NULL DEFAULT 3"),
    ("due_date", "TEXT"),
    ("card_att", "INTEGER"),  # attachment shown as the card's media (NULL = text card)
    ("test_at", "TEXT"),
    ("approved_by_name", "TEXT"),
    ("canceled_by_name", "TEXT"),
    ("canceled_at", "TEXT"),
)


def _pg_type(ddl):
    # Telegram ids don't fit in 32-bit INTEGER -> BIGINT everywhere in Postgres
    return ddl.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY").replace("INTEGER", "BIGINT")


# ---- PostgreSQL ---------------------------------------------------------------

_pg = None
_ID_TABLES = {"tasks", "checklist", "notes", "attachments"}
_INSERT_RE = re.compile(r"^\s*INSERT\s+(OR\s+IGNORE\s+)?INTO\s+(\w+)", re.IGNORECASE)
_pg_cache = {}


def _pg_sql(sql):
    """Translate SQLite-flavoured SQL to psycopg/PostgreSQL. Returns (sql, has_returning_id)."""
    if sql in _pg_cache:
        return _pg_cache[sql]
    out, i, quoted = [], 0, False
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            quoted = not quoted
            out.append(ch)
        elif quoted:
            out.append("%%" if ch == "%" else ch)
        elif ch == "%":
            out.append("%%")
        elif ch == "?":
            out.append("%s")
        elif (ch == ":" and i + 1 < len(sql) and (sql[i + 1].isalpha() or sql[i + 1] == "_")
              and (i == 0 or sql[i - 1] != ":")):
            j = i + 1
            while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            out.append(f"%({sql[i + 1:j]})s")
            i = j
            continue
        else:
            out.append(ch)
        i += 1
    text = "".join(out).rstrip().rstrip(";")

    returning = False
    m = _INSERT_RE.match(text)
    if m:
        if m.group(1):  # INSERT OR IGNORE -> ON CONFLICT DO NOTHING
            text = text[:m.start(1)] + text[m.end(1):] + " ON CONFLICT DO NOTHING"
        if m.group(2).lower() in _ID_TABLES and "RETURNING" not in text.upper():
            text += " RETURNING id"
            returning = True
    _pg_cache[sql] = (text, returning)
    return text, returning


class _Cursor:
    def __init__(self, rows, rowcount, lastrowid):
        self._rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


def _pg_connection(reset=False):
    global _pg
    import psycopg
    from psycopg.rows import dict_row

    if reset and _pg is not None:
        try:
            _pg.close()
        except Exception:
            pass
        _pg = None
    if _pg is None or _pg.closed:
        _pg = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row)
    return _pg


class PGConnection:
    """sqlite3-like wrapper (autocommit) so the rest of the bot stays engine-agnostic."""

    def execute(self, sql, params=()):
        import psycopg

        text, returning = _pg_sql(sql)
        for attempt in range(2):
            try:
                with _pg_connection(reset=attempt > 0).cursor() as cur:
                    # always pass params so "%%" escapes are interpreted consistently
                    cur.execute(text, params if params else ())
                    rows = cur.fetchall() if cur.description else []
                    rowcount = cur.rowcount
                break
            except psycopg.OperationalError:  # dropped connection -> reconnect once
                if attempt:
                    raise
        lastrowid = rows[0]["id"] if returning and rows else None
        return _Cursor(rows, rowcount, lastrowid)

    def executemany(self, sql, seq):
        for params in seq:
            self.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---- common -------------------------------------------------------------------

def db():
    if USE_PG:
        return PGConnection()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    if USE_PG:
        conn = PGConnection()
        for statement in _pg_type(SCHEMA).split(";"):
            if statement.strip():
                conn.execute(statement)
        for column, ddl in MIGRATIONS:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN IF NOT EXISTS {column} {_pg_type(ddl)}")
        conn.execute("UPDATE topics SET stage = 'todo' WHERE stage = 'new' "
                     "AND NOT EXISTS (SELECT 1 FROM topics t2 WHERE t2.chat_id = topics.chat_id AND t2.stage = 'todo')")
        logger.info("Database: PostgreSQL")
        return

    with db() as conn:
        conn.executescript(SCHEMA)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        for column, ddl in MIGRATIONS:
            if column not in existing:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {ddl}")
        # old 3-topic setup: the "new tasks" topic becomes ToDo
        conn.execute("UPDATE OR IGNORE topics SET stage = 'todo' WHERE stage = 'new'")
    logger.info("Database: SQLite (%s)", DB_PATH)


def q_one(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).fetchone()


def q_all(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).fetchall()


def q_exec(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).rowcount


def load_task(task_id, chat_id):
    return q_one("SELECT * FROM tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id))


def task_by_message(chat_id, message_id):
    return q_one("SELECT * FROM tasks WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))


def get_topics(chat_id):
    rows = q_all("SELECT stage, thread_id FROM topics WHERE chat_id = ?", (chat_id,))
    return {row["stage"]: row["thread_id"] for row in rows}


def set_topic(chat_id, stage, thread_id):
    q_exec(
        """INSERT INTO topics (chat_id, stage, thread_id) VALUES (?, ?, ?)
           ON CONFLICT(chat_id, stage) DO UPDATE SET thread_id = excluded.thread_id""",
        (chat_id, stage, thread_id),
    )


def delete_topic(chat_id, stage):
    q_exec("DELETE FROM topics WHERE chat_id = ? AND stage = ?", (chat_id, stage))


def remember_member(chat_id, user):
    q_exec(
        """INSERT INTO members (chat_id, user_id, username, name, last_seen) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(chat_id, user_id) DO UPDATE SET
             username = excluded.username, name = excluded.name, last_seen = excluded.last_seen""",
        (chat_id, user.id, user.username, user.full_name, now_iso()),
    )


MEDIA_KINDS = {
    "photo": ("🖼", "عکس"), "video": ("🎬", "ویدیو"), "animation": ("🎞", "گیف"),
    "document": ("📄", "فایل"), "audio": ("🎵", "صوت"), "voice": ("🎙", "ویس"),
    "video_note": ("⏺", "ویدیو مسیج"),
}


def extract_media(message):
    """Return (kind, file_id, file_name) for a media message, else None."""
    if message.photo:
        return "photo", message.photo[-1].file_id, None
    if message.animation:  # must be checked before document
        return "animation", message.animation.file_id, message.animation.file_name
    for kind in ("video", "document", "audio", "voice", "video_note"):
        obj = getattr(message, kind)
        if obj:
            return kind, obj.file_id, getattr(obj, "file_name", None)
    return None


def add_attachment(task_id, media, user):
    kind, file_id, name = media
    q_exec(
        "INSERT INTO attachments (task_id, kind, file_id, file_name, added_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, kind, file_id, name, display_name(user), now_iso()),
    )


def attachments_of(task_id):
    return q_all("SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,))


def card_media(task_id):
    """First attachment that can carry a caption -> shown directly on the card."""
    return q_one(
        "SELECT * FROM attachments WHERE task_id = ? AND kind != 'video_note' ORDER BY id LIMIT 1",
        (task_id,),
    )


def member_label(row):
    return f"@{row['username']}" if row["username"] else (row["name"] or str(row["user_id"]))


# =============================================================== helpers ====

def esc(value):
    return html.escape(str(value or ""), quote=False)


def tg_len(text):
    """Length the way Telegram counts it (UTF-16 units: most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2


def visible_len(markup):
    """tg_len of an HTML message: tags don't count toward Telegram's limits."""
    return tg_len(html.unescape(re.sub(r"<[^>]*>", "", markup)))


def split_text(text, limit=TG_TEXT):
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


def display_name(user):
    return f"@{user.username}" if user.username else (user.full_name or str(user.id))


def mention(user_id, name):
    """@username notifies by itself; otherwise use a text-mention link."""
    if not name:
        return "—"
    if name.startswith("@") or not user_id:
        return esc(name)
    return f'<a href="tg://user?id={user_id}">{esc(name)}</a>'


def progress_bar(done, total, width=10):
    filled = round(width * done / total) if total else 0
    return "▰" * filled + "▱" * (width - filled)


def msg_link(chat_id, message_id):
    s = str(chat_id)
    if message_id and s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/{message_id}"
    return None


def due_info(task):
    """Returns (label, overdue: bool) or (None, False)."""
    if not task["due_date"]:
        return None, False
    due = date.fromisoformat(task["due_date"])
    label = fmt_jdate(due)
    if task["status"] == "done":
        if task["completed_at"] and to_local(task["completed_at"]).date() > due:
            return label + " · 🐢 با تأخیر", False
        return label + " · 👌 به‌موقع", False
    if task["status"] == "canceled":
        return label, False
    delta = (due - today()).days
    if delta < 0:
        return f"{label} · ⚠️ <b>{fa(-delta)} روز گذشته</b>", True
    if delta == 0:
        return f"{label} · ⏳ <b>امروز</b>", False
    if delta == 1:
        return f"{label} · فردا", False
    return f"{label} · {fa(delta)} روز مانده", False


def short_due(task):
    if not task["due_date"]:
        return ""
    delta = (date.fromisoformat(task["due_date"]) - today()).days
    if delta < 0:
        return f"⚠️ {fa(-delta)} روز تأخیر"
    if delta == 0:
        return "⏳ امروز"
    return f"📅 {fa(delta)} روز"


async def is_admin(bot, chat_id, user_id, message=None):
    if message is not None and message.sender_chat and message.sender_chat.id == chat_id:
        return True  # anonymous admin
    for attempt in range(3):
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            return member.status in ("administrator", "creator")
        except NetworkError:
            if attempt == 2:
                raise
            await asyncio.sleep(1)
        except TelegramError:
            return False


async def can_edit(bot, task, user_id):
    if user_id in (task["created_by_id"], task["claimed_by_id"]):
        return True
    return await is_admin(bot, task["chat_id"], user_id)


async def safe_delete(bot, chat_id, message_id):
    """Delete a message; return True if it is gone (deleted or never existed)."""
    if not message_id:
        return True
    try:
        await bot.delete_message(chat_id, message_id)
        return True
    except TelegramError as exc:
        err = str(exc).lower()
        if "not found" in err:  # already deleted by someone
            return True
        logger.info("Could not delete message %s in %s: %s", message_id, chat_id, exc)
        return False


async def retire_card(bot, chat_id, message_id, note, link=None):
    """Remove an old task card. Bots can't delete messages older than 48 hours,
    so if deletion fails, overwrite the old card with a short stub (no buttons)."""
    if await safe_delete(bot, chat_id, message_id):
        return
    text = note + (f"\n<a href=\"{link}\">مشاهده کارت ←</a>" if link else "")
    for edit in (
        lambda: bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                      parse_mode=ParseMode.HTML, disable_web_page_preview=True),
        lambda: bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text,
                                         parse_mode=ParseMode.HTML),
    ):
        try:
            await edit()
            return
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return
    try:  # last resort: at least drop the buttons
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except TelegramError:
        pass


# ================================================================== card ====

def card_text(task, compact=False, desc_limit=None, max_items=None):
    """Card layout (one item per line, no clutter):

        Title
        Description
        Checklist items
        Priority / Deadline / Status / Person

    The text is kept under Telegram's limit: 1024 for media captions (compact=True), else 4096.
    """
    if desc_limit is None:
        desc_limit = TG_TEXT
    if max_items is None:
        max_items = 30
    limit = TG_CAPTION if compact else TG_TEXT
    tid = task["id"]
    checklist = q_all("SELECT * FROM checklist WHERE task_id = ? ORDER BY id", (tid,))
    notes = q_all("SELECT * FROM notes WHERE task_id = ? ORDER BY id DESC", (tid,))
    n_files = len(attachments_of(tid)) - (1 if compact else 0)  # media card shows one itself
    p_icon, p_name = PRIORITIES.get(task["priority"] or 3, PRIORITIES[3])
    due_label, _ = due_info(task)
    status = task["status"]

    # --- title -------------------------------------------------------------
    lines = [f"<b>{esc(task['title'])}</b>"]

    # --- description ------------------------------------------------------
    if task["description"]:
        desc = task["description"]
        if len(desc) > desc_limit:
            desc = desc[:desc_limit] + "…"
        if desc.strip("…"):
            lines += ["", esc(desc)]

    # --- checklist ----------------------------------------------------------
    if checklist:
        shown = max_items
        lines.append("")
        for item in checklist[:shown]:
            text = esc(item["text"])
            lines.append(f"✅ <s>{text}</s>" if item["done"] else f"⬜ {text}")
        if len(checklist) > shown:
            lines.append(f"… و {fa(len(checklist) - shown)} مورد دیگر")

    # --- priority / deadline / status / person ------------------------------
    lines.append("")
    lines.append(f"{p_icon} {p_name}")
    if due_label:
        lines.append(f"📅 {due_label}")

    if status == "done":
        status_line = f"{STATUS_LABEL['done']} · {fmt_jdt(task['completed_at'])}"
        if task["claimed_at"] and task["completed_at"]:
            status_line += f" · ⏱ {fmt_duration(task['claimed_at'], task['completed_at'])}"
    elif status == "canceled":
        status_line = f"{STATUS_LABEL['canceled']} · {esc(task['canceled_by_name'])} · {fmt_jdt(task['canceled_at'])}"
    elif status == "open" and task["claimed_by_id"]:
        status_line = f"{STATUS_LABEL['open']} · هنوز شروع نشده"
    else:
        status_line = STATUS_LABEL[status]
    lines.append(status_line)

    person_id = task["completed_by_id"] if status == "done" else task["claimed_by_id"]
    person = task["completed_by_name"] if status == "done" else task["claimed_by_name"]
    lines.append(f"👤 {mention(person_id, person)}" if person else "👤 بدون مسئول")
    if status == "done" and task["approved_by_name"]:
        lines.append(f"🧪 تأیید: {esc(task['approved_by_name'])}")

    # --- extras (only when present) -------------------------------------------
    extra = []
    if n_files > 0:
        extra.append(f"📎 {fa(n_files)} پیوست")
    if notes:
        last = notes[0]
        text = last["text"] if len(last["text"]) <= 80 else last["text"][:80] + "…"
        more = f" (+{fa(len(notes) - 1)})" if len(notes) > 1 else ""
        extra.append(f"💬 {esc(last['user_name'])}: {esc(text)}{more}")
    if extra:
        lines += [""] + extra

    lines += ["", f"<code>#{tid}</code> · {esc(task['created_by_name'])} · {fmt_jdt(task['created_at'])}"]

    text = "\n".join(lines)
    excess = visible_len(text) - limit
    if excess > 0:
        # card too long -> at most 8 checklist items on media cards, then shorten the
        # description, then show even fewer items
        if compact and max_items > 8 and len(checklist) > 8:
            return card_text(task, compact, desc_limit, 8)
        if task["description"] and desc_limit > 0:
            current = min(desc_limit, len(task["description"]))
            return card_text(task, compact, max(0, current - excess - 1), max_items)
        if checklist and max_items > 0:
            return card_text(task, compact, 0, max(0, max_items - 2))
    return text


def kb(rows):
    return InlineKeyboardMarkup(rows)


def main_kb(task, text=None):
    """text = the rendered card, if the caller already has it (saves queries)."""
    t = task["id"]
    n_files = len(attachments_of(t)) - (1 if card_media(t) else 0)  # the card shows one itself
    files_row = [B(f"📎 پیوست‌های دیگر ({fa(n_files)})", callback_data=f"t:files:{t}")] if n_files > 0 else []
    tools = [B("☑️ چک‌لیست", callback_data=f"t:chk:{t}"), B("⚙️ مدیریت", callback_data=f"t:menu:{t}")]
    status = task["status"]
    if status == "open":
        rows = [[B("🙋 انجام میدم", callback_data=f"t:claim:{t}")], tools]
    elif status == "doing":
        rows = [
            [B("🧪 ارسال برای تست", callback_data=f"t:totest:{t}"), B("↩️ انصراف", callback_data=f"t:release:{t}")],
            tools,
        ]
    elif status == "test":
        rows = [
            [B("✅ تأیید، Done", callback_data=f"t:approve:{t}"), B("🔁 برگشت به Doing", callback_data=f"t:reject:{t}")],
            tools,
        ]
    elif status == "done":
        rows = [[B("🔄 بازگشایی", callback_data=f"t:reopen:{t}")]]
    else:  # canceled
        rows = [[B("♻️ بازیابی به ToDo", callback_data=f"t:restore:{t}")]]
    if files_row:
        rows.append(files_row)
    if task["description"]:
        text = text or card_text(task, compact=bool(card_media(t)))
        if esc(task["description"]) not in text:  # shortened on the card
            rows.append([B("📄 متن کامل", callback_data=f"t:full:{t}")])
    return kb(rows)


def manage_kb(t):
    return kb([
        [B("🔺 اولویت", callback_data=f"t:pri:{t}"), B("📅 مهلت", callback_data=f"t:due:{t}")],
        [B("👤 مسئول", callback_data=f"t:asg:{t}"), B("📝 توضیحات", callback_data=f"t:desc:{t}")],
        [B("✏️ ویرایش عنوان", callback_data=f"t:title:{t}"), B("❌ لغو تسک", callback_data=f"t:cancel:{t}")],
        [B("🗑 حذف کامل", callback_data=f"t:del:{t}"), B("« بازگشت", callback_data=f"t:back:{t}")],
    ])


def cancel_kb(t):
    return kb([[B("❌ بله، لغو شود", callback_data=f"t:cancelyes:{t}"),
                B("« نه", callback_data=f"t:menu:{t}")]])


def priority_kb(task):
    t, cur = task["id"], task["priority"]

    def btn(p):
        icon, name = PRIORITIES[p]
        return B(f"{icon} {name}" + (" ✓" if p == cur else ""), callback_data=f"t:setpri:{t}:{p}")

    return kb([[btn(1), btn(2)], [btn(3), btn(4)], [B("« بازگشت", callback_data=f"t:menu:{t}")]])


def due_kb(t):
    def btn(label, arg):
        return B(label, callback_data=f"t:setdue:{t}:{arg}")

    return kb([
        [btn("امروز", 0), btn("فردا", 1), btn("پس‌فردا", 2)],
        [btn("۳ روز", 3), btn("یک هفته", 7), btn("دو هفته", 14)],
        [btn("✏️ تاریخ دلخواه", "custom"), btn("❌ بدون مهلت", "none")],
        [B("« بازگشت", callback_data=f"t:menu:{t}")],
    ])


def assign_kb(task):
    t = task["id"]
    members = q_all(
        "SELECT * FROM members WHERE chat_id = ? ORDER BY last_seen DESC LIMIT 12", (task["chat_id"],)
    )
    rows = [[B("🙋 خودم", callback_data=f"t:setasg:{t}:me")]]
    buttons = [
        B(("✓ " if m["user_id"] == task["claimed_by_id"] else "") + member_label(m)[:24],
          callback_data=f"t:setasg:{t}:{m['user_id']}")
        for m in members
    ]
    rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([B("❌ بدون مسئول", callback_data=f"t:setasg:{t}:none"),
                 B("« بازگشت", callback_data=f"t:menu:{t}")])
    return kb(rows)


def checklist_kb(task):
    t = task["id"]
    items = q_all("SELECT * FROM checklist WHERE task_id = ? ORDER BY id LIMIT 15", (t,))
    rows = [
        [B(("✅ " if i["done"] else "⬜ ") + i["text"][:40], callback_data=f"t:chktog:{t}:{i['id']}")]
        for i in items
    ]
    extra = [B("➕ افزودن آیتم", callback_data=f"t:chkadd:{t}")]
    if any(i["done"] for i in items):
        extra.append(B("🧹 حذف تیک‌خورده‌ها", callback_data=f"t:chkclean:{t}"))
    rows.append(extra)
    rows.append([B("« بازگشت", callback_data=f"t:back:{t}")])
    return kb(rows)


def delete_kb(t):
    return kb([[B("🗑 بله، حذف شود", callback_data=f"t:delyes:{t}"),
                B("« نه", callback_data=f"t:menu:{t}")]])


async def publish(context, task, markup=None, fallback_thread=None):
    """Show the card in the topic matching its status (repost if it must move)."""
    bot = context.bot
    chat_id = task["chat_id"]
    target = get_topics(chat_id).get(STATUS_TOPIC[task["status"]])
    media = card_media(task["id"])
    media_id = media["id"] if media else None
    text = card_text(task, compact=bool(media))
    markup = markup or main_kb(task, text)

    # A text card can't become a media card by editing, so repost when that changes.
    same_kind = task["card_att"] == media_id
    if task["message_id"] and same_kind and (target is None or target == task["thread_id"]):
        try:
            if media:
                await bot.edit_message_caption(
                    chat_id=chat_id, message_id=task["message_id"], caption=text,
                    parse_mode=ParseMode.HTML, reply_markup=markup,
                )
            else:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=task["message_id"], text=text,
                    parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True,
                )
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            logger.warning("Edit failed for task %s, reposting: %s", task["id"], exc)

    old_message_id = task["message_id"]
    thread = target if target is not None else (task["thread_id"] or fallback_thread)
    async def send_card(thread_id):
        common = dict(chat_id=chat_id, parse_mode=ParseMode.HTML, reply_markup=markup, message_thread_id=thread_id)
        if media:
            send = getattr(bot, SENDERS[media["kind"]])  # e.g. bot.send_photo(photo=file_id, ...)
            return await send(caption=text, **{media["kind"]: media["file_id"]}, **common)
        return await bot.send_message(text=text, disable_web_page_preview=True, **common)

    try:
        sent = await send_card(thread)
    except BadRequest as exc:
        if thread is None or "thread" not in str(exc).lower():
            raise
        # topic was deleted in Telegram -> forget it and post in General
        logger.warning("Topic %s no longer exists (%s); posting task %s in General", thread, exc, task["id"])
        q_exec("DELETE FROM topics WHERE chat_id = ? AND thread_id = ?", (chat_id, thread))
        sent = await send_card(None)
    q_exec(
        "UPDATE tasks SET message_id = ?, thread_id = ?, card_att = ? WHERE id = ?",
        (sent.message_id, sent.message_thread_id if sent.is_topic_message else None, media_id, task["id"]),
    )
    # Remove the old card only after the new one exists (fallback: stub if older than 48h)
    if old_message_id and old_message_id != sent.message_id:
        await retire_card(
            bot, chat_id, old_message_id,
            f"↪️ تسک #{task['id']} منتقل شد به {STATUS_LABEL[task['status']]}",
            msg_link(chat_id, sent.message_id),
        )


async def refresh(context, task_id, chat_id, markup_fn=None):
    task = load_task(task_id, chat_id)
    if task:
        await publish(context, task, markup_fn(task) if markup_fn else None)
    return task


# ======================================================== task creation ====

LABELS = {
    "priority": ("فوریت", "اولویت", "priority"),
    "due": ("مهلت", "زمان", "تاریخ", "ددلاین", "deadline", "due"),
    "assignee": ("مسئول", "انجام‌دهنده", "انجام دهنده", "assignee"),
}
LABEL_RE = re.compile(
    r"^\s*(" + "|".join(w for words in LABELS.values() for w in words) + r")\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
CHECK_RE = re.compile(r"^\s*(?:[-*•]|\[\s?\])\s+(.+)$")
DATE_TOKEN_RE = re.compile(r"[\d۰-۹]{1,4}[/\-][\d۰-۹]{1,2}([/\-][\d۰-۹]{1,2})?|\+[\d۰-۹]{1,3}")


def parse_quick_add(chat_id, text):
    """Free-form task text.

    • First line = title. #tags / @user / dates may be anywhere in it.
    • Any later line made only of tags (e.g. "#فوری @ali ۱۴۰۵/۰۸/۲۵") is metadata.
    • Labelled lines work too:  فوریت: فوری · مهلت: ۱۴۰۵/۰۸/۲۵ · مسئول: @ali
    • Lines starting with "-" are checklist items; everything else is description.
    """
    meta = {"priority": 3, "due": None, "assignee": None}

    def member(username):
        return q_one(
            "SELECT * FROM members WHERE chat_id = ? AND lower(username) = ?",
            (chat_id, username.lstrip("@").lower()),
        )

    def take(word):
        """Apply one token if it is metadata; return True when consumed."""
        bare = word.lstrip("#").lower()
        if word.startswith("#") and bare in PRIORITY_TAGS:
            meta["priority"] = PRIORITY_TAGS[bare]
            return True
        if word.startswith("#") and bare in DUE_TAGS:
            meta["due"] = today() + timedelta(days=DUE_TAGS[bare])
            return True
        if word.startswith("@") and len(word) > 1:
            row = member(word)
            if row:
                meta["assignee"] = row
                return True
            return False
        if DATE_TOKEN_RE.fullmatch(word):
            parsed = parse_date(word)
            if parsed:
                meta["due"] = parsed
                return True
        return False

    def take_label(kind, value):
        if kind == "priority":
            p = PRIORITY_TAGS.get(value.lstrip("#").strip().lower())
            if p:
                meta["priority"] = p
                return True
        elif kind == "due":
            d = parse_date(value)
            if d:
                meta["due"] = d
                return True
        elif kind == "assignee":
            row = member(value.split()[0])
            if row:
                meta["assignee"] = row
                return True
        return False

    lines = [l for l in text.strip().splitlines()]
    title_words = [w for w in lines[0].split() if not take(w)]

    checklist, desc_lines = [], []
    for line in lines[1:]:
        check = CHECK_RE.match(line)
        if check:
            checklist.append(check.group(1).strip()[:MAX_ITEM])
            continue
        label = LABEL_RE.match(line)
        if label:
            word = label.group(1).lower()
            kind = next(k for k, words in LABELS.items() if word in [w.lower() for w in words])
            if take_label(kind, label.group(2)):
                continue
        tokens = line.split()
        if tokens and all(t.startswith(("#", "@")) or DATE_TOKEN_RE.fullmatch(t) for t in tokens):
            # a line made only of tags: consume the recognised ones, keep the rest as text
            leftover = [t for t in tokens if not take(t)]
            if not leftover:
                continue
            line = " ".join(leftover)
        desc_lines.append(line)

    title = " ".join(title_words).strip()
    if len(title) > MAX_TITLE:  # long first line: the rest continues in the description
        cut = title.rfind(" ", MAX_TITLE // 2, MAX_TITLE + 1)
        cut = cut if cut > 0 else MAX_TITLE
        desc_lines.insert(0, title[cut:].strip())
        title = title[:cut]

    return {
        "title": title,
        "description": "\n".join(desc_lines).strip()[:MAX_DESC] or None,
        "priority": meta["priority"],
        "due": meta["due"],
        "assignee": meta["assignee"],
        "checklist": checklist[:30],
    }


def auto_title(kind, file_name):
    """Title of a task made from a media message without caption."""
    return (file_name or f"{MEDIA_KINDS[kind][0]} تسک با {MEDIA_KINDS[kind][1]}")[:MAX_TITLE]


def add_album_caption(task, text):
    """Caption found on a later album item (for files Telegram puts it on the last one).

    If the task still has its automatic title, the caption becomes title/description/tags
    exactly like a normal new task; otherwise it is appended to the description.
    """
    first = attachments_of(task["id"])[:1]
    untitled = first and not task["description"] \
        and task["title"] == auto_title(first[0]["kind"], first[0]["file_name"])
    if not untitled:
        old = task["description"]
        q_exec("UPDATE tasks SET description = ? WHERE id = ?",
               ((old + "\n" if old else "") + text[:MAX_DESC], task["id"]))
        return
    data = parse_quick_add(task["chat_id"], text)
    q_exec("UPDATE tasks SET title = ?, description = ?, priority = ? WHERE id = ?",
           (data["title"] or task["title"], data["description"], data["priority"], task["id"]))
    if data["due"]:
        q_exec("UPDATE tasks SET due_date = ? WHERE id = ?", (data["due"].isoformat(), task["id"]))
    if data["assignee"]:
        a = data["assignee"]
        q_exec("UPDATE tasks SET claimed_by_id = ?, claimed_by_name = ? WHERE id = ? AND status = 'open'",
               (a["user_id"], member_label(a), task["id"]))
    for item in data["checklist"]:
        q_exec("INSERT INTO checklist (task_id, text) VALUES (?, ?)", (task["id"], item))


async def create_task(update: Update, context: ContextTypes.DEFAULT_TYPE, raw: str, media=None):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not raw.strip() and not media:
        await message.reply_text(
            "متن تسک رو بعد از دستور بنویس:\n/new طراحی صفحه اصلی #فوری @ali #فردا"
        )
        return
    data = parse_quick_add(chat.id, raw) if raw.strip() else {
        "title": "", "description": None, "priority": 3, "due": None, "assignee": None, "checklist": [],
    }
    if not data["title"]:
        if not media:
            await message.reply_text("عنوان تسک خالیه.")
            return
        # media without caption: use file name or a generic title
        data["title"] = auto_title(media[0], media[2])

    a = data["assignee"]
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO tasks (chat_id, title, description, priority, due_date, status,
                                  created_by_id, created_by_name, created_at,
                                  claimed_by_id, claimed_by_name, claimed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                chat.id, data["title"], data["description"], data["priority"],
                data["due"].isoformat() if data["due"] else None,
                "open",  # always starts in ToDo, even when assigned
                user.id, display_name(user), now_iso(),
                a["user_id"] if a else None, member_label(a) if a else None, None,
            ),
        )
        conn.executemany(
            "INSERT INTO checklist (task_id, text) VALUES (?, ?)",
            [(cur.lastrowid, item) for item in data["checklist"]],
        )
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()

    if media:
        add_attachment(task["id"], media, user)
        if message.media_group_id:  # album: the other items join this task
            context.chat_data.setdefault("albums", {})[message.media_group_id] = task["id"]

    fallback = message.message_thread_id if message.is_topic_message else None
    await publish(context, task, fallback_thread=fallback)
    await safe_delete(context.bot, chat.id, message.message_id)
    return task


# ================================================================ prompts ====

PROMPTS = {
    "desc": ("📝 توضیحات تسک #{id} رو در <b>ریپلای</b> به همین پیام بنویس (برای پاک کردن: -)", "توضیحات..."),
    "title": ("✏️ عنوان جدید تسک #{id} رو در <b>ریپلای</b> به همین پیام بنویس", "عنوان جدید..."),
    "chkadd": ("☑️ آیتم‌های چک‌لیست تسک #{id} رو در <b>ریپلای</b> بنویس (هر خط یک آیتم)", "هر خط یک آیتم..."),
    "due": ("📅 مهلت تسک #{id} رو در <b>ریپلای</b> بنویس\nمثال: ۱۴۰۵/۰۸/۲۵ یا ۰۸/۲۵ یا +۵ یا فردا", "۱۴۰۵/۰۸/۲۵"),
}


async def ask(context, query, task, field):
    text, placeholder = PROMPTS[field]
    user = query.from_user
    msg = query.message
    sent = await context.bot.send_message(
        chat_id=task["chat_id"],
        text=f'<a href="tg://user?id={user.id}">{esc(user.first_name)}</a>، ' + text.format(id=task["id"]),
        parse_mode=ParseMode.HTML,
        reply_markup=ForceReply(selective=True, input_field_placeholder=placeholder),
        message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
    )
    context.chat_data.setdefault("prompts", {})[sent.message_id] = {
        "task_id": task["id"], "field": field, "user_id": user.id,
    }
    await query.answer("✍️ جوابت رو در ریپلای همون پیام بنویس")


async def handle_prompt_reply(update, context, prompt, prompt_msg_id):
    message, chat = update.effective_message, update.effective_chat
    task = load_task(prompt["task_id"], chat.id)
    text = message.text.strip()
    field = prompt["field"]

    if task is None:
        context.chat_data["prompts"].pop(prompt_msg_id, None)
        return

    if field == "desc":
        q_exec("UPDATE tasks SET description = ? WHERE id = ?",
               (None if text == "-" else text[:MAX_DESC], task["id"]))
    elif field == "title":
        q_exec("UPDATE tasks SET title = ? WHERE id = ?", (text[:MAX_TITLE], task["id"]))
    elif field == "chkadd":
        with db() as conn:
            for line in text.splitlines():
                line = line.strip(" -•*").strip()
                if line:
                    conn.execute("INSERT INTO checklist (task_id, text) VALUES (?, ?)",
                                 (task["id"], line[:MAX_ITEM]))
    elif field == "due":
        due = parse_date(text)
        if due is None:
            await message.reply_text("❌ تاریخ رو نفهمیدم. مثال: ۱۴۰۵/۰۸/۲۵ یا +۵ یا فردا\nدوباره روی پیام قبلی ریپلای کن.")
            return
        q_exec("UPDATE tasks SET due_date = ? WHERE id = ?", (due.isoformat(), task["id"]))

    context.chat_data["prompts"].pop(prompt_msg_id, None)
    await safe_delete(context.bot, chat.id, prompt_msg_id)
    await safe_delete(context.bot, chat.id, message.message_id)
    await refresh(context, task["id"], chat.id)


# ============================================================== commands ====

HELP = (
    "🤖 <b>تسک منیجر تیم</b>\n" + SEP + "\n"
    "<b>➕ ساخت تسک</b>\n"
    "در تاپیک «📝 Create Task» فقط بنویس، یا هر جا: <code>/new متن</code>\n\n"
    "<b>⚡ ساخت سریع</b> (همه اختیاری):\n"
    "<code>طراحی صفحه لاگین #فوری @ali #فردا</code>\n"
    "• اولویت: #فوری #بالا #متوسط #کم\n"
    "• مهلت: #امروز #فردا #هفته یا ۱۴۰۵/۰۸/۲۵ یا +۳\n"
    "• مسئول: @username (تسک توی ToDo می‌مونه تا خودش «انجام میدم» رو بزنه)\n"
    "• خط اول = عنوان · خط‌های بعدی = توضیحات\n"
    "• تگ‌ها (# @ تاریخ) هر جا باشن قبوله: خط اول، آخر، یا هر کدوم یه خط\n"
    "• یا با برچسب: فوریت: فوری · مهلت: ۱۴۰۵/۰۸/۲۵ · مسئول: @ali\n"
    "• خط‌هایی که با - شروع بشن = چک‌لیست\n\n"
    "<b>🔁 روند کار</b>\n"
    "📝 Create Task ← 📋 ToDo ← 🔄 Doing ← 🧪 Test ← ✅ Done\n"
    "🙋 انجام میدم: ToDo ← Doing\n"
    "🧪 ارسال برای تست: Doing ← Test\n"
    "✅ تأیید: Test ← Done · 🔁 برگشت: Test ← Doing\n"
    "↩️ انصراف: برمی‌گرده به ToDo\n"
    "❌ لغو تسک (در مدیریت): ← Canceled · ♻️ بازیابی ← ToDo\n"
    "⚙️ مدیریت ← اولویت، مهلت، مسئول، توضیحات، عنوان، لغو، حذف\n"
    "☑️ چک‌لیست ← زیرکارها با نوار پیشرفت\n"
    "💬 ریپلای روی کارت ← افزودن یادداشت یا فایل\n"
    "📎 عکس/فایل/ویس با کپشن ← تسک با پیوست (آلبوم هم قبوله)\n\n"
    "<b>📊 دستورات</b>\n"
    "/board داشبورد · /mytasks تسک‌های من\n"
    "/stats آمار و رتبه‌بندی · /digest گزارش امروز\n\n"
    "<b>⚙️ راه‌اندازی (مدیر)</b>\n"
    "Topics گروه روشن + ربات ادمین (Delete messages, Manage topics) ← /setup"
)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat = update.effective_message, update.effective_chat
    if chat.type != "supergroup" or not chat.is_forum:
        await message.reply_text("اول در تنظیمات گروه گزینه Topics رو روشن کن، بعد دوباره /setup بزن.")
        return
    if not await is_admin(context.bot, chat.id, update.effective_user.id, message):
        await message.reply_text("فقط مدیران گروه می‌تونن ربات رو راه‌اندازی کنن.")
        return

    existing = get_topics(chat.id)
    report = []
    for key, (name, color) in TOPICS.items():
        if key in existing:
            # already there (e.g. from the old 3-topic setup) -> just rename it.
            # If renaming fails the topic was deleted in Telegram -> create it again.
            try:
                await context.bot.edit_forum_topic(chat.id, existing[key], name=name)
                report.append(f"✏️ {name}")
                continue
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    report.append(f"✔️ {name}")
                    continue
                logger.info("Topic %s (%s) is gone, recreating: %s", key, existing[key], exc)
                delete_topic(chat.id, key)
        try:
            topic = await context.bot.create_forum_topic(chat.id, name, icon_color=color)
        except TelegramError as exc:
            await message.reply_text(f"ساخت تاپیک «{name}» ناموفق بود: {exc}\nربات باید ادمین با دسترسی Manage Topics باشه.")
            return
        set_topic(chat.id, key, topic.message_thread_id)
        report.append(f"🆕 {name}")
        if key == "create":
            await context.bot.send_message(
                chat.id, HELP, parse_mode=ParseMode.HTML, message_thread_id=topic.message_thread_id
            )

    await message.reply_text("✅ تاپیک‌ها آماده‌ان:\n" + "\n".join(report))


async def settopic_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat = update.effective_message, update.effective_chat
    if not message.is_topic_message:
        await message.reply_text("این دستور رو داخل همون تاپیکی بزن که می‌خوای تنظیم بشه.")
        return
    if not await is_admin(context.bot, chat.id, update.effective_user.id, message):
        await message.reply_text("فقط مدیران گروه می‌تونن تاپیک‌ها رو تنظیم کنن.")
        return
    stage = context.args[0].lower() if context.args else ""
    if stage not in TOPIC_KEYS:
        await message.reply_text(
            "استفاده (داخل تاپیک مورد نظر):\n"
            + "\n".join(f"/settopic {k} — {name}" for k, (name, _) in TOPICS.items())
        )
        return
    set_topic(chat.id, stage, message.message_thread_id)
    await message.reply_text("✅ این تاپیک تنظیم شد.")


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text("این دستور رو داخل گروه تیم بزن.")
        return
    parts = (update.effective_message.text or "").split(maxsplit=1)
    await create_task(update, context, parts[1] if len(parts) > 1 else "")


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not user or user.is_bot:
        return
    text = (message.text or message.caption or "").strip()
    media = extract_media(message)
    if not text and not media:
        return

    # more items of an album whose first item already became a task
    albums = context.chat_data.setdefault("albums", {})
    if media and message.media_group_id in albums:
        task = load_task(albums[message.media_group_id], chat.id)
        if task:
            add_attachment(task["id"], media, user)
            if text:
                add_album_caption(task, text)
            await safe_delete(context.bot, chat.id, message.message_id)
            await refresh(context, task["id"], chat.id)
        return

    reply = message.reply_to_message
    if reply and reply.from_user and reply.from_user.id == context.bot.id:
        prompt = context.chat_data.get("prompts", {}).get(reply.message_id)
        if prompt:
            if prompt["user_id"] == user.id and message.text:
                await handle_prompt_reply(update, context, prompt, reply.message_id)
            return
        task = task_by_message(chat.id, reply.message_id)
        if task:  # reply to a card -> attachment and/or note
            if media:
                add_attachment(task["id"], media, user)
                if message.media_group_id:
                    albums[message.media_group_id] = task["id"]
            if text:
                q_exec(
                    "INSERT INTO notes (task_id, user_id, user_name, text, created_at) VALUES (?, ?, ?, ?, ?)",
                    (task["id"], user.id, display_name(user), text[:MAX_NOTE], now_iso()),
                )
            await safe_delete(context.bot, chat.id, message.message_id)
            await refresh(context, task["id"], chat.id)
            return

    if message.is_topic_message:
        topics = get_topics(chat.id)
        input_topic = topics.get("create", topics.get("todo"))  # old setups without Create Task
        if input_topic == message.message_thread_id:
            await create_task(update, context, text, media)


SENDERS = {
    "photo": "send_photo", "video": "send_video", "animation": "send_animation",
    "document": "send_document", "audio": "send_audio", "voice": "send_voice",
    "video_note": "send_video_note",
}


async def send_attachments(context, query, task):
    shown = card_media(task["id"])
    files = [f for f in attachments_of(task["id"]) if not shown or f["id"] != shown["id"]]
    if not files:
        await query.answer("پیوست دیگه‌ای نیست.", show_alert=True)
        return
    await query.answer(f"📎 {fa(len(files))} پیوست زیر کارت فرستاده شد")
    msg = query.message
    for f in files:
        send = getattr(context.bot, SENDERS[f["kind"]])
        kwargs = {"chat_id": task["chat_id"], "reply_to_message_id": msg.message_id,
                  "message_thread_id": msg.message_thread_id if msg.is_topic_message else None,
                  f["kind"]: f["file_id"]}
        if f["kind"] != "video_note":
            kwargs["caption"] = f"📎 تسک #{task['id']} · {f['added_by'] or ''}"
        try:
            await send(**kwargs)
        except TelegramError as exc:
            logger.warning("Could not send attachment %s: %s", f["id"], exc)


async def send_full_text(context, query, task):
    if not task["description"]:
        await query.answer("این تسک توضیحات نداره.", show_alert=True)
        return
    await query.answer("📄 متن کامل زیر کارت فرستاده شد")
    msg = query.message
    for part in split_text(task["description"]):
        await context.bot.send_message(
            chat_id=task["chat_id"], text=part, reply_to_message_id=msg.message_id,
            message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
            disable_web_page_preview=True,
        )


# ================================================================ buttons ====

async def on_task_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, raw_id, *rest = q.data.split(":")
    arg = rest[0] if rest else ""
    chat_id, user = q.message.chat_id, q.from_user
    task = load_task(int(raw_id), chat_id)
    if task is None:
        await q.answer("این تسک پیدا نشد (شاید حذف شده).", show_alert=True)
        return
    tid = task["id"]

    async def show(markup):
        try:
            await q.edit_message_reply_markup(markup)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        await q.answer()

    async def transition(sql, params, ok, fail):
        if q_exec(sql, params) == 1:
            await q.answer(ok)
        else:
            await q.answer(fail, show_alert=True)
        fresh = await refresh(context, tid, chat_id)
        # The clicked card may be a stale duplicate (not the one stored in the DB),
        # so publish() wouldn't touch it. Remove it explicitly.
        clicked = q.message.message_id
        if fresh and fresh["message_id"] != clicked:
            await retire_card(
                context.bot, chat_id, clicked,
                f"↪️ تسک #{tid} منتقل شد به {STATUS_LABEL[fresh['status']]}",
                msg_link(chat_id, fresh["message_id"]),
            )

    is_owner = task["claimed_by_id"] == user.id
    is_creator = task["created_by_id"] == user.id
    changed = "وضعیت تسک تغییر کرده."

    # ---- workflow ------------------------------------------------------
    if action == "files":
        await send_attachments(context, q, task)
        return

    if action == "full":
        await send_full_text(context, q, task)
        return

    if action == "claim":
        # assigned task: only the assignee (or an admin) can start it
        if task["claimed_by_id"] and not is_owner and not await is_admin(context.bot, chat_id, user.id):
            await q.answer(f"این تسک به {task['claimed_by_name']} سپرده شده؛ فقط خودش می‌تونه شروعش کنه.",
                           show_alert=True)
            return
        await transition(
            """UPDATE tasks SET status='doing', claimed_by_id=?, claimed_by_name=?, claimed_at=?
               WHERE id=? AND status='open'""",
            (user.id, display_name(user), now_iso(), tid),
            "💪 شروع شد! تسک رفت Doing. موفق باشی!", "این تسک قبلاً شروع شده.",
        )
        return

    # Doing -> Test / Doing -> ToDo : only the assignee or an admin
    if action in ("totest", "release"):
        if not is_owner and not await is_admin(context.bot, chat_id, user.id):
            await q.answer(f"این تسک دست {task['claimed_by_name']} هست؛ فقط خودش یا مدیر.", show_alert=True)
            return
        if action == "totest":
            await transition(
                "UPDATE tasks SET status='test', test_at=? WHERE id=? AND status='doing'",
                (now_iso(), tid), "🧪 تسک رفت برای تست.", changed,
            )
        else:
            await transition(
                """UPDATE tasks SET status='open', claimed_by_id=NULL, claimed_by_name=NULL, claimed_at=NULL
                   WHERE id=? AND status='doing'""",
                (tid,), "تسک برگشت به ToDo.", changed,
            )
        return

    # Test -> Done / Test -> Doing : a reviewer (anyone but the assignee), the creator or an admin
    if action in ("approve", "reject"):
        if is_owner and not is_creator and not await is_admin(context.bot, chat_id, user.id):
            await q.answer("کار خودت رو نمی‌تونی تأیید کنی؛ یکی دیگه باید تستش کنه.", show_alert=True)
            return
        if action == "approve":
            await transition(
                """UPDATE tasks SET status='done', completed_by_id=claimed_by_id,
                   completed_by_name=claimed_by_name, completed_at=?, approved_by_name=?
                   WHERE id=? AND status='test'""",
                (now_iso(), display_name(user), tid), "🎉 تأیید شد. تسک Done شد!", changed,
            )
        else:
            await transition(
                "UPDATE tasks SET status='doing', test_at=NULL WHERE id=? AND status='test'",
                (tid,), "🔁 برگشت به Doing. (دلیلش رو با ریپلای روی کارت بنویس)", changed,
            )
        return

    # Done -> ToDo / Canceled -> ToDo : creator or admin
    if action in ("reopen", "restore"):
        if not is_creator and not await is_admin(context.bot, chat_id, user.id):
            await q.answer("فقط ثبت‌کننده یا مدیر می‌تونه این کار رو بکنه.", show_alert=True)
            return
        await transition(
            f"""UPDATE tasks SET status='open', claimed_by_id=NULL, claimed_by_name=NULL, claimed_at=NULL,
               test_at=NULL, completed_by_id=NULL, completed_by_name=NULL, completed_at=NULL,
               approved_by_name=NULL, canceled_by_name=NULL, canceled_at=NULL
               WHERE id=? AND status='{'done' if action == 'reopen' else 'canceled'}'""",
            (tid,), "🔄 تسک برگشت به ToDo.", changed,
        )
        return

    # ---- everything below edits the task -------------------------------
    if not await can_edit(context.bot, task, user.id):
        await q.answer("فقط ثبت‌کننده، مسئول تسک یا مدیر گروه می‌تونه این کار رو بکنه.", show_alert=True)
        return
    if task["status"] in ("done", "canceled") and action != "back":
        await q.answer("این تسک بسته شده؛ اول بازگشایی یا بازیابی کن.", show_alert=True)
        return

    if action in ("cancel", "cancelyes"):
        if not is_creator and not await is_admin(context.bot, chat_id, user.id):
            await q.answer("فقط ثبت‌کننده یا مدیر می‌تونه تسک رو لغو کنه.", show_alert=True)
            return
        if action == "cancel":
            await show(cancel_kb(tid))
        else:
            await transition(
                f"UPDATE tasks SET status='canceled', canceled_by_name=?, canceled_at=? WHERE id=? AND status IN {ACTIVE}",
                (display_name(user), now_iso(), tid), "❌ تسک لغو شد.", changed,
            )
        return

    if action == "back":
        await show(main_kb(task))
    elif action == "menu":
        await show(manage_kb(tid))
    elif action == "pri":
        await show(priority_kb(task))
    elif action == "setpri":
        q_exec("UPDATE tasks SET priority = ? WHERE id = ?", (int(arg), tid))
        await q.answer(f"اولویت: {PRIORITIES[int(arg)][1]}")
        await refresh(context, tid, chat_id)
    elif action == "due":
        await show(due_kb(tid))
    elif action == "setdue":
        if arg == "custom":
            await ask(context, q, task, "due")
            return
        due = None if arg == "none" else (today() + timedelta(days=int(arg))).isoformat()
        q_exec("UPDATE tasks SET due_date = ? WHERE id = ?", (due, tid))
        await q.answer("📅 مهلت ثبت شد" if due else "مهلت حذف شد")
        await refresh(context, tid, chat_id)
    elif action == "asg":
        await show(assign_kb(task))
    elif action == "setasg":
        if arg == "none":
            q_exec("""UPDATE tasks SET status='open', claimed_by_id=NULL, claimed_by_name=NULL, claimed_at=NULL,
                      test_at=NULL WHERE id=?""", (tid,))
            await q.answer("مسئول حذف شد")
        else:
            if arg == "me":
                uid, name = user.id, display_name(user)
            else:
                row = q_one("SELECT * FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, int(arg)))
                if row is None:
                    await q.answer("این عضو پیدا نشد.", show_alert=True)
                    return
                uid, name = row["user_id"], member_label(row)
            # Assigning never changes the stage: in ToDo the assignee still has to press "انجام میدم".
            q_exec(
                """UPDATE tasks SET claimed_by_id=?, claimed_by_name=?,
                   claimed_at = CASE WHEN status='open' THEN NULL
                                     WHEN claimed_by_id=? THEN claimed_at ELSE ? END
                   WHERE id=?""",
                (uid, name, uid, now_iso(), tid),
            )
            await q.answer(f"👤 مسئول: {name}")
        await refresh(context, tid, chat_id)
    elif action in ("desc", "title", "chkadd"):
        await ask(context, q, task, action)
    elif action == "chk":
        await show(checklist_kb(task))
    elif action == "chktog":
        q_exec("UPDATE checklist SET done = 1 - done WHERE id = ? AND task_id = ?", (int(arg), tid))
        await q.answer()
        await refresh(context, tid, chat_id, checklist_kb)
    elif action == "chkclean":
        q_exec("DELETE FROM checklist WHERE task_id = ? AND done = 1", (tid,))
        await q.answer("🧹 پاک شد")
        await refresh(context, tid, chat_id, checklist_kb)
    elif action == "del":
        await show(delete_kb(tid))
    elif action == "delyes":
        q_exec("DELETE FROM tasks WHERE id = ?", (tid,))
        await retire_card(context.bot, chat_id, task["message_id"], f"🗑 تسک #{tid} حذف شد.")
        await q.answer(f"🗑 تسک #{tid} حذف شد.")
    else:
        await q.answer()


# ============================================================ dashboard ====

def task_line(task, show_assignee=True):
    icon = PRIORITIES.get(task["priority"] or 3, PRIORITIES[3])[0]
    title = esc(task["title"][:45] + ("…" if len(task["title"]) > 45 else ""))
    link = msg_link(task["chat_id"], task["message_id"])
    label = f'<a href="{link}">#{task["id"]} {title}</a>' if link else f"#{task['id']} {title}"
    extra = []
    if show_assignee and task["claimed_by_name"]:
        extra.append(f"👤 {esc(task['claimed_by_name'])}")
    if short_due(task):
        extra.append(short_due(task))
    return f"{icon} {label}" + (f"\n      {' · '.join(extra)}" if extra else "")


def board_counts(chat_id):
    t = today().isoformat()
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    row = q_one(
        """SELECT
             SUM(CASE WHEN status='open' THEN 1 ELSE 0 END) AS open_n,
             SUM(CASE WHEN status='doing' THEN 1 ELSE 0 END) AS doing_n,
             SUM(CASE WHEN status='test' THEN 1 ELSE 0 END) AS test_n,
             SUM(CASE WHEN status IN ('open','doing','test') AND due_date < ? THEN 1 ELSE 0 END) AS overdue_n,
             SUM(CASE WHEN status IN ('open','doing','test') AND due_date = ? THEN 1 ELSE 0 END) AS today_n,
             SUM(CASE WHEN status IN ('open','doing','test') AND priority = 1 THEN 1 ELSE 0 END) AS urgent_n,
             SUM(CASE WHEN status='done' AND completed_at >= ? THEN 1 ELSE 0 END) AS week_done
           FROM tasks WHERE chat_id = ?""",
        (t, t, week_ago, chat_id),
    )
    return {k: row[k] or 0 for k in row.keys()}


def board_home(chat_id):
    c = board_counts(chat_id)
    text = (
        f"📊 <b>داشبورد تسک‌ها</b> · {fmt_jdate(today())}\n{SEP}\n"
        f"📋 ToDo: <b>{fa(c['open_n'])}</b>\n"
        f"🔄 Doing: <b>{fa(c['doing_n'])}</b>\n"
        f"🧪 Test: <b>{fa(c['test_n'])}</b>\n"
        f"⚠️ عقب‌افتاده: <b>{fa(c['overdue_n'])}</b>\n"
        f"⏳ مهلت امروز: <b>{fa(c['today_n'])}</b>\n"
        f"🔴 فوری باز: <b>{fa(c['urgent_n'])}</b>\n"
        f"✅ Done (۷ روز اخیر): <b>{fa(c['week_done'])}</b>"
    )
    markup = kb([
        [B("📋 ToDo", callback_data="b:open"), B("🔄 Doing", callback_data="b:doing"), B("🧪 Test", callback_data="b:test")],
        [B("⚠️ عقب‌افتاده", callback_data="b:overdue"), B("🙋 تسک‌های من", callback_data="b:mine")],
        [B("✅ Done", callback_data="b:done"), B("❌ Canceled", callback_data="b:canceled"), B("🏆 آمار", callback_data="b:stats")],
        [B("🔄 به‌روزرسانی", callback_data="b:home")],
    ])
    return text, markup


BOARD_FILTERS = {
    "open": ("📋 <b>ToDo</b>", "status='open'", "priority, COALESCE(due_date,'9999'), id"),
    "doing": ("🔄 <b>Doing</b>", "status='doing'", "priority, COALESCE(due_date,'9999'), id"),
    "test": ("🧪 <b>Test</b>", "status='test'", "test_at, id"),
    "overdue": ("⚠️ <b>عقب‌افتاده</b>", "status IN ('open','doing','test') AND due_date < :today", "due_date, priority"),
    "mine": ("🙋 <b>تسک‌های من</b>", "status IN ('open','doing','test') AND claimed_by_id = :uid", "status, priority, COALESCE(due_date,'9999')"),
    "done": ("✅ <b>اخیراً Done</b>", "status='done'", "completed_at DESC"),
    "canceled": ("❌ <b>Canceled</b>", "status='canceled'", "canceled_at DESC"),
}


def board_list(chat_id, flt, user_id):
    title, where, order = BOARD_FILTERS[flt]
    rows = q_all(
        f"SELECT * FROM tasks WHERE chat_id = :chat AND {where} ORDER BY {order} LIMIT 25",
        {"chat": chat_id, "today": today().isoformat(), "uid": user_id},
    )
    lines = [title, SEP]
    lines += [task_line(r, show_assignee=flt != "mine") for r in rows] or ["🎉 چیزی نیست!"]
    return "\n".join(lines), kb([[B("« داشبورد", callback_data="b:home")]])


def stats_text(chat_id):
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    rows = q_all(
        """SELECT completed_by_id AS uid, MAX(completed_by_name) AS name,
                  COUNT(*) AS total,
                  SUM(CASE WHEN completed_at >= ? THEN 1 ELSE 0 END) AS week,
                  SUM(CASE WHEN due_date IS NOT NULL THEN 1 ELSE 0 END) AS with_due,
                  SUM(CASE WHEN due_date IS NOT NULL AND substr(completed_at,1,10) <= due_date
                           THEN 1 ELSE 0 END) AS on_time
           FROM tasks WHERE chat_id = ? AND status = 'done' AND completed_by_id IS NOT NULL
           GROUP BY completed_by_id ORDER BY week DESC, total DESC LIMIT 15""",
        (week_ago, chat_id),
    )
    doing = {r["claimed_by_id"]: r["n"] for r in q_all(
        "SELECT claimed_by_id, COUNT(*) AS n FROM tasks WHERE chat_id = ? AND status IN ('doing','test') GROUP BY claimed_by_id",
        (chat_id,),
    )}
    if not rows:
        return "🏆 <b>آمار تیم</b>\n" + SEP + "\nهنوز تسکی انجام نشده."
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>آمار تیم</b> (مرتب بر اساس ۷ روز اخیر)", SEP]
    for i, r in enumerate(rows):
        badge = medals[i] if i < 3 else f"{fa(i + 1)}."
        on_time = f" · به‌موقع {fa(round(100 * r['on_time'] / r['with_due']))}٪" if r["with_due"] else ""
        lines.append(
            f"{badge} <b>{esc(r['name'])}</b>\n"
            f"      این هفته {fa(r['week'] or 0)} · کل {fa(r['total'])} · در دست {fa(doing.get(r['uid'], 0))}{on_time}"
        )
    return "\n".join(lines)


async def board_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = board_home(update.effective_chat.id)
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def mytasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = board_list(update.effective_chat.id, "mine", update.effective_user.id)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(stats_text(update.effective_chat.id), parse_mode=ParseMode.HTML)


async def on_board_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    flt = q.data.split(":", 1)[1]
    chat_id = q.message.chat_id
    if flt == "home":
        text, markup = board_home(chat_id)
    elif flt == "stats":
        text, markup = stats_text(chat_id), kb([[B("« داشبورد", callback_data="b:home")]])
    elif flt in BOARD_FILTERS:
        text, markup = board_list(chat_id, flt, q.from_user.id)
    else:
        await q.answer()
        return
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                  disable_web_page_preview=True)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    await q.answer()


# ================================================================= digest ====

def digest_text(chat_id):
    c = board_counts(chat_id)
    if not (c["open_n"] or c["doing_n"]):
        return None
    t = today().isoformat()
    overdue = q_all(
        "SELECT * FROM tasks WHERE chat_id=? AND status IN ('open','doing','test') AND due_date < ? ORDER BY due_date LIMIT 15",
        (chat_id, t),
    )
    due_today = q_all(
        "SELECT * FROM tasks WHERE chat_id=? AND status IN ('open','doing','test') AND due_date = ? ORDER BY priority LIMIT 15",
        (chat_id, t),
    )
    urgent_free = q_all(
        "SELECT * FROM tasks WHERE chat_id=? AND status='open' AND claimed_by_id IS NULL AND priority <= 2 ORDER BY priority, id LIMIT 10",
        (chat_id,),
    )

    def with_owner(task):
        owner = mention(task["claimed_by_id"], task["claimed_by_name"]) if task["claimed_by_name"] else "🆓 بدون مسئول"
        return task_line(task, show_assignee=False) + f"\n      {owner}"

    lines = [
        f"☀️ <b>گزارش روزانه</b> · {fmt_jdate(today())}", SEP,
        f"📋 ToDo {fa(c['open_n'])} · 🔄 Doing {fa(c['doing_n'])} · 🧪 Test {fa(c['test_n'])} · ✅ هفته {fa(c['week_done'])}",
    ]
    if overdue:
        lines += ["", "⚠️ <b>عقب‌افتاده</b>"] + [with_owner(x) for x in overdue]
    if due_today:
        lines += ["", "⏳ <b>مهلت امروز</b>"] + [with_owner(x) for x in due_today]
    if urgent_free:
        lines += ["", "🔥 <b>فوری و بدون مسئول</b> — کی برمی‌داره؟"] + [task_line(x) for x in urgent_free]
    return "\n".join(lines)


async def send_digest(context, chat_id):
    text = digest_text(chat_id)
    if text:
        await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    return text


async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    for row in q_all("SELECT DISTINCT chat_id FROM tasks WHERE status IN ('open','doing','test')"):
        chat_id = row["chat_id"]
        # refresh cards so "N days left / overdue" stays correct
        for task in q_all(
            "SELECT * FROM tasks WHERE chat_id=? AND status IN ('open','doing','test') AND due_date IS NOT NULL", (chat_id,)
        ):
            try:
                await publish(context, task)
            except TelegramError as exc:
                logger.warning("Refresh failed for task %s: %s", task["id"], exc)
        try:
            await send_digest(context, chat_id)
        except TelegramError as exc:
            logger.warning("Digest failed for chat %s: %s", chat_id, exc)


async def digest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await send_digest(context, update.effective_chat.id):
        await update.effective_message.reply_text("🎉 هیچ تسک بازی نیست.")


# ================================================================== main ====

async def track_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    if chat and user and not user.is_bot and chat.type in ("group", "supergroup"):
        remember_member(chat.id, user)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, NetworkError):
        logger.warning("Network problem talking to Telegram: %r", context.error)
        return
    logger.error("Unhandled error", exc_info=context.error)


async def post_init(app: Application):
    commands = [
        BotCommand("new", "➕ تسک جدید"),
        BotCommand("board", "📊 داشبورد"),
        BotCommand("mytasks", "🙋 تسک‌های من"),
        BotCommand("stats", "🏆 آمار تیم"),
        BotCommand("digest", "☀️ گزارش امروز"),
        BotCommand("help", "❓ راهنما"),
        BotCommand("setup", "⚙️ ساخت تاپیک‌ها (مدیر)"),
    ]
    try:
        await app.bot.set_my_commands(commands, scope=BotCommandScopeAllGroupChats())
        await app.bot.set_my_commands(commands)
    except TelegramError as exc:
        logger.warning("Could not set command menu: %s", exc)


def _masked(url):
    return re.sub(r"//([^:/@]+):[^@]+@", r"//\1:***@", url) if url else "none"


def wait_for_telegram():
    """Block until api.telegram.org answers, logging every failure clearly.

    (python-telegram-bot only logs bootstrap retries at DEBUG level, so without this
    a blocked network looks like a silent, idle bot.)
    """
    import httpx
    import time

    logger.info("Connecting to Telegram (proxy: %s)...", _masked(PROXY_URL))
    attempt = 0
    while True:
        attempt += 1
        try:
            with httpx.Client(proxy=PROXY_URL, timeout=30) as client:
                data = client.get(f"https://api.telegram.org/bot{TOKEN}/getMe").json()
            if data.get("ok"):
                logger.info("✅ Connected to Telegram as @%s", data["result"]["username"])
                return
            logger.error("❌ Telegram rejected the bot token: %s", data.get("description"))
            if data.get("error_code") == 401:
                raise SystemExit("Invalid BOT_TOKEN")
        except SystemExit:
            raise
        except Exception as exc:
            logger.error("❌ Cannot reach Telegram (attempt %d, proxy: %s): %r — retrying in 15s",
                         attempt, _masked(PROXY_URL), exc)
        time.sleep(15)


def main():
    if not TOKEN:
        raise RuntimeError("توکن ربات پیدا نشد. در فایل .env بنویس: BOT_TOKEN=توکن_از_BotFather")
    init_db()
    wait_for_telegram()

    def make_request(pool_size):
        return HTTPXRequest(
            connection_pool_size=pool_size, proxy=PROXY_URL,
            connect_timeout=30, read_timeout=30, write_timeout=30, pool_timeout=30,
        )

    app = (
        Application.builder()
        .token(TOKEN)
        .request(make_request(16))
        # long polling waits up to POLL_TIMEOUT s on Telegram's side -> read timeout must be longer
        .get_updates_request(HTTPXRequest(
            connection_pool_size=2, proxy=PROXY_URL,
            connect_timeout=30, read_timeout=POLL_TIMEOUT + 20, write_timeout=30, pool_timeout=30,
        ))
        .post_init(post_init)
        .build()
    )
    app.add_error_handler(error_handler)
    app.add_handler(TypeHandler(Update, track_member), group=-1)
    app.add_handler(CommandHandler(["start", "help"], help_command))
    app.add_handler(CommandHandler("setup", setup_command))
    app.add_handler(CommandHandler("settopic", settopic_command))
    app.add_handler(CommandHandler(["new", "add"], new_command))
    app.add_handler(CommandHandler(["board", "tasks"], board_command))
    app.add_handler(CommandHandler("mytasks", mytasks_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("digest", digest_command))
    app.add_handler(CallbackQueryHandler(on_task_button, pattern=r"^t:\w+:\d+(:\w+)?$"))
    app.add_handler(CallbackQueryHandler(on_board_button, pattern=r"^b:\w+$"))
    media_filter = (
        filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL
        | filters.AUDIO | filters.VOICE | filters.VIDEO_NOTE
    )
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & ((filters.TEXT & ~filters.COMMAND) | media_filter), on_message
    ))

    if app.job_queue:
        hh, mm = (int(x) for x in DIGEST_TIME.split(":"))
        app.job_queue.run_daily(daily_job, time=dtime(hh, mm, tzinfo=LOCAL_TZ))
        logger.info("Daily digest scheduled at %s", DIGEST_TIME)
    else:
        logger.warning("JobQueue unavailable — install python-telegram-bot[job-queue] for daily digest")

    logger.info("Team Task Manager is running...")
    # timeout=50: one idle request per ~50 s instead of ~10 s (≈5x less traffic); updates still arrive instantly
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1, timeout=POLL_TIMEOUT)


if __name__ == "__main__":
    main()
