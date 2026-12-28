"""Storage for the v2 task bot: SQLite by default, PostgreSQL when DATABASE_URL is set.

All tables are prefixed with v2_, so sharing a database with v1 is safe.
"""

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from util import LOCAL_TZ, now_iso, today

logger = logging.getLogger("taskbot.db")

DB_PATH = os.environ.get("TASK_BOT_DB") or str(Path(__file__).with_name("taskbot_v2.sqlite3"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

SCHEMA = """
    CREATE TABLE IF NOT EXISTS v2_settings (
        name TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS v2_users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'member',
        status TEXT NOT NULL DEFAULT 'pending',
        custom_name INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS v2_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL DEFAULT 'todo',
        priority INTEGER NOT NULL DEFAULT 3,
        due_date TEXT,
        creator_id INTEGER NOT NULL,
        assignee_id INTEGER,  -- old single assignee, moved to v2_assignees
        created_at TEXT NOT NULL,
        started_at TEXT,
        completed_at TEXT,
        private INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS v2_assignees (
        task_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        PRIMARY KEY (task_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS v2_checklist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS v2_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS v2_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        file_id TEXT NOT NULL,
        file_name TEXT
    );
    CREATE TABLE IF NOT EXISTS v2_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        what TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS v2_cards (
        task_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        thread_id INTEGER,
        message_id INTEGER NOT NULL,
        PRIMARY KEY (task_id, kind)
    );
    CREATE TABLE IF NOT EXISTS v2_prompts (
        user_id INTEGER PRIMARY KEY,
        action TEXT NOT NULL,
        task_id INTEGER,
        message_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS v2_drafts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        data TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
"""

# columns added after the first release: (table, column, type)
NEW_COLUMNS = [
    ("v2_users", "custom_name", "INTEGER NOT NULL DEFAULT 0"),  # 1 = set by an admin, Telegram must not overwrite it
    ("v2_files", "file_name", "TEXT"),
    ("v2_tasks", "private", "INTEGER NOT NULL DEFAULT 0"),  # 1 = only its creator (and the web panel) sees it
]


def _pg_type(ddl):
    # Telegram ids don't fit in 32-bit INTEGER -> BIGINT everywhere in Postgres
    return ddl.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY").replace("INTEGER", "BIGINT")


# ---- PostgreSQL ---------------------------------------------------------------

_pg = None
_ID_TABLES = {"v2_tasks", "v2_checklist", "v2_notes", "v2_files", "v2_events", "v2_drafts"}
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


def db():
    if USE_PG:
        return PGConnection()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        for statement in SCHEMA.split(";"):
            conn.execute(_pg_type(statement) if USE_PG else statement)
        for table, column, kind in NEW_COLUMNS:
            if USE_PG:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {_pg_type(kind)}")
            elif column not in [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    if not get_setting("assignees_moved"):  # once: tasks used to have a single assignee and one private card
        q_exec("INSERT OR IGNORE INTO v2_assignees (task_id, user_id) "
               "SELECT id, assignee_id FROM v2_tasks WHERE assignee_id IS NOT NULL")
        q_exec("UPDATE v2_cards SET kind = 'dm:' || chat_id WHERE kind = 'dm'")
        set_setting("assignees_moved", 1)
    logger.info("Database: %s", "PostgreSQL" if USE_PG else f"SQLite ({DB_PATH})")


def q_one(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).fetchone()


def q_all(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).fetchall()


def q_exec(sql, params=()):
    with db() as conn:
        return conn.execute(sql, params).rowcount


# ---- settings / conversation state ----------------------------------------------

def get_setting(name):
    row = q_one("SELECT value FROM v2_settings WHERE name = ?", (name,))
    return int(row["value"]) if row else None


def set_setting(name, value):
    q_exec("""INSERT INTO v2_settings (name, value) VALUES (?, ?)
              ON CONFLICT(name) DO UPDATE SET value = excluded.value""", (name, str(value)))


def set_state(user_id, action, task_id=None, message_id=None):
    """Wait for this user's next message; message_id is the bot message that asked for it."""
    q_exec("""INSERT INTO v2_prompts (user_id, action, task_id, message_id) VALUES (?, ?, ?, ?)
              ON CONFLICT(user_id) DO UPDATE SET action = excluded.action, task_id = excluded.task_id,
                message_id = excluded.message_id""",
           (user_id, action, task_id, message_id))


def get_state(user_id):
    return q_one("SELECT * FROM v2_prompts WHERE user_id = ?", (user_id,))


def clear_state(user_id):
    q_exec("DELETE FROM v2_prompts WHERE user_id = ?", (user_id,))


# ---- drafts (tasks waiting for confirmation) ------------------------------------------

def add_draft(user_id, data):
    with db() as conn:
        return conn.execute("INSERT INTO v2_drafts (user_id, data, created_at) VALUES (?, ?, ?)",
                            (user_id, json.dumps(data, ensure_ascii=False), now_iso())).lastrowid


def get_draft(draft_id, user_id):
    row = q_one("SELECT data FROM v2_drafts WHERE id = ? AND user_id = ?", (draft_id, user_id))
    return json.loads(row["data"]) if row else None


def save_draft(draft_id, data):
    q_exec("UPDATE v2_drafts SET data = ? WHERE id = ?", (json.dumps(data, ensure_ascii=False), draft_id))


def drop_draft(draft_id, user_id):
    """False if it was already gone, so pressing "create" twice makes one task."""
    return q_exec("DELETE FROM v2_drafts WHERE id = ? AND user_id = ?", (draft_id, user_id)) > 0


def drop_old_drafts(days=7):
    q_exec("DELETE FROM v2_drafts WHERE created_at < ?",
           ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),))


# ---- users ------------------------------------------------------------------------

def get_user(user_id):
    return q_one("SELECT * FROM v2_users WHERE user_id = ?", (user_id,))


def active_user(user_id):
    return q_one("SELECT * FROM v2_users WHERE user_id = ? AND status = 'active'", (user_id,))


def active_users():
    return q_all("SELECT * FROM v2_users WHERE status = 'active' ORDER BY name, user_id")


def admins():
    return q_all("SELECT * FROM v2_users WHERE status = 'active' AND role = 'admin'")


def user_by_username(username):
    return q_one("SELECT * FROM v2_users WHERE status = 'active' AND lower(username) = ?",
                 (username.lstrip("@").lower(),))


def name_key(name):
    """What a name is compared by: "علی رضایی", "علی_رضایی" and "علي رضايي" are the same person."""
    return re.sub(r"[\s_\u200c]+", "", str(name)).translate(str.maketrans("يك", "یک")).lower()


def user_by_name(name):
    """The only active user with this name; None if nobody or several people have it."""
    found = [u for u in active_users() if name_key(u["name"]) == name_key(name)]
    return found[0] if len(found) == 1 else None


def set_name(user_id, name):
    """Name chosen by an admin. None = follow the Telegram name again (updated at their next message)."""
    if name:
        q_exec("UPDATE v2_users SET name = ?, custom_name = 1 WHERE user_id = ?", (name, user_id))
    else:
        q_exec("UPDATE v2_users SET custom_name = 0 WHERE user_id = ?", (user_id,))


def save_user(user_id, status, role="member", name=None, username=None):
    """Create a user or change status/role; a known name is kept unless a new one is given."""
    q_exec("""INSERT INTO v2_users (user_id, username, name, role, status) VALUES (?, ?, ?, ?, ?)
              ON CONFLICT(user_id) DO UPDATE SET role = excluded.role, status = excluded.status""",
           (user_id, username, name or str(user_id), role, status))
    if name:
        q_exec("UPDATE v2_users SET name = ?, username = COALESCE(?, username) WHERE user_id = ?", (name, username, user_id))


# ---- tasks --------------------------------------------------------------------------

def get_task(task_id):
    return q_one("SELECT * FROM v2_tasks WHERE id = ?", (task_id,))


def purge_task(task_id):
    """Remove every trace of a personal task; team tasks are only marked as deleted."""
    for table in ("assignees", "checklist", "notes", "files", "events", "cards"):
        q_exec(f"DELETE FROM v2_{table} WHERE task_id = ?", (task_id,))
    q_exec("DELETE FROM v2_tasks WHERE id = ?", (task_id,))


def assignees(task_id):
    return q_all("SELECT u.* FROM v2_assignees a JOIN v2_users u ON u.user_id = a.user_id "
                 "WHERE a.task_id = ? ORDER BY u.name, u.user_id", (task_id,))


def assignee_ids(task_id):
    return {row["user_id"] for row in q_all("SELECT user_id FROM v2_assignees WHERE task_id = ?", (task_id,))}


def assign(task_id, user_id):
    q_exec("INSERT OR IGNORE INTO v2_assignees (task_id, user_id) VALUES (?, ?)", (task_id, user_id))


def unassign(task_id, user_id):
    q_exec("DELETE FROM v2_assignees WHERE task_id = ? AND user_id = ?", (task_id, user_id))


def private_cards(task_id):
    """Each assignee has their own copy of the card; its kind is dm:<user id>."""
    return q_all("SELECT * FROM v2_cards WHERE task_id = ? AND kind LIKE 'dm:%'", (task_id,))


def get_card(task_id, kind):
    return q_one("SELECT * FROM v2_cards WHERE task_id = ? AND kind = ?", (task_id, kind))


def files_of(task_id):
    return q_all("SELECT * FROM v2_files WHERE task_id = ? ORDER BY id", (task_id,))


def move_message(chat_id, old_id, new_id):
    """A private message was replaced by a new one: follow it."""
    q_exec("UPDATE v2_cards SET message_id = ? WHERE chat_id = ? AND message_id = ?", (new_id, chat_id, old_id))
    q_exec("UPDATE v2_prompts SET message_id = ? WHERE user_id = ? AND message_id = ?", (new_id, chat_id, old_id))


def save_card(task_id, kind, chat_id, thread_id, message_id):
    q_exec("""INSERT INTO v2_cards (task_id, kind, chat_id, thread_id, message_id) VALUES (?, ?, ?, ?, ?)
              ON CONFLICT(task_id, kind) DO UPDATE SET chat_id = excluded.chat_id,
                thread_id = excluded.thread_id, message_id = excluded.message_id""",
           (task_id, kind, chat_id, thread_id, message_id))


def drop_card(task_id, kind):
    q_exec("DELETE FROM v2_cards WHERE task_id = ? AND kind = ?", (task_id, kind))


def add_event(task_id, user_id, what):
    q_exec("INSERT INTO v2_events (task_id, user_id, what, created_at) VALUES (?, ?, ?, ?)",
           (task_id, user_id, what, now_iso()))


def day_start_iso():
    """Local midnight as a UTC timestamp comparable with stored ones."""
    return datetime.combine(today(), time(), tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat()


COUNTS = """
    COALESCE(SUM(CASE WHEN status = 'todo' THEN 1 ELSE 0 END), 0) AS todo,
    COALESCE(SUM(CASE WHEN status = 'doing' THEN 1 ELSE 0 END), 0) AS doing,
    COALESCE(SUM(CASE WHEN status IN ('todo','doing') AND due_date < :today THEN 1 ELSE 0 END), 0) AS overdue,
    COALESCE(SUM(CASE WHEN status IN ('todo','doing') AND due_date = :today THEN 1 ELSE 0 END), 0) AS due_today,
    COALESCE(SUM(CASE WHEN status = 'done' AND completed_at >= :midnight THEN 1 ELSE 0 END), 0) AS done_today,
    COALESCE(SUM(CASE WHEN (status = 'done' AND completed_at >= :midnight) OR status = 'doing'
                        OR (status = 'todo' AND due_date <= :today) THEN 1 ELSE 0 END), 0) AS today_total
"""


def counts(user_id=None, personal=False):
    """Task counters of one person, or of the whole team. personal = with the person's own
    personal tasks; only for what that person sees."""
    params = {"today": today().isoformat(), "midnight": day_start_iso()}
    where = "WHERE private = 0" if not personal else "WHERE 1 = 1"
    if user_id is not None:
        where, params["uid"] = f"{where} AND id IN (SELECT task_id FROM v2_assignees WHERE user_id = :uid)", user_id
    return q_one(f"SELECT {COUNTS} FROM v2_tasks {where}", params)
