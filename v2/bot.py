"""
Hydranyx Team Task Manager v2 — one bot, two groups, private chats.

    📝 Create Task → 📋 Todo → 🔄 Doing → ✅ Done

    • Private chat   each defined user sees and manages their own tasks, and gets reminders.
    • Team group     four topics; everybody sees all cards, only the assignee or a bot admin acts.
    • Archive group  one closed topic listing every task; cards are edited, never removed.
"""

import asyncio
import logging
import os
import sys
from collections import defaultdict
from datetime import time as dtime, timedelta

from telegram import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    AIORateLimiter, Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

import cards
import db
import web
from util import LOCAL_TZ, esc, fa, now_iso, parse_date, split_text, today

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN")
PROXY_URL = os.environ.get("PROXY_URL") or None
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT") or 50)
DIGEST_TIME = os.environ.get("DIGEST_TIME") or "09:00"
EVENING_TIME = os.environ.get("EVENING_TIME") or "18:00"  # "off" disables the evening reminder
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "").replace(",", " ").split()]

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the bot token
logger = logging.getLogger("taskbot")

# topic key -> (name, icon colour). Telegram only allows a fixed set of colours.
TEAM_TOPICS = {
    "create": ("📝 Create Task", 0x6FB9F0),
    "todo": ("📋 Todo", 0xFFD67E),
    "doing": ("🔄 Doing", 0xCB86DB),
    "done": ("✅ Done", 0x8EEE98),
}
LOG_TOPICS = {"log": ("📌 تسک", 0x6FB9F0)}
HTML = {"parse_mode": ParseMode.HTML, "disable_web_page_preview": True}
SENDERS = {"photo": "send_photo", "video": "send_video", "animation": "send_animation", "document": "send_document",
           "audio": "send_audio", "voice": "send_voice", "video_note": "send_video_note"}

HELP = f"""🤖 <b>تسک منیجر تیم</b>
{cards.SEP}
<b>➕ ساخت تسک</b>
در تاپیک «📝 Create Task» گروه تیم بنویس، یا اینجا توی pv: /new
<code>طراحی صفحه لاگین #فوری @ali #فردا</code>
• اولویت: #فوری #بالا #متوسط #کم
• مهلت: #امروز #فردا #هفته یا ۱۴۰۵/۱۰/۲۵ یا +۳
• مسئول: @username
• خط اول عنوان، خط‌های بعدی توضیحات، خط‌هایی که با - شروع بشن چک‌لیست
• عکس و فایل با کپشن هم قبوله

<b>🔁 روند</b>: 📋 Todo ← 🔄 Doing ← ✅ Done
هر کس فقط تسک خودش رو مدیریت می‌کنه؛ ادمین‌ها همه رو.
ریپلای روی کارت در گروه تیم = یادداشت یا فایل

<b>📊 دستورات</b>
/mytasks تسک‌های من · /board وضعیت تیم · /new تسک جدید
/cancel انصراف از کاری که وسطشی · /id آیدی عددی من"""
ADMIN_HELP = """

<b>👑 ادمین</b>
/panel پنل ادمین (کاربران، گروه‌ها، گزارش)
/users کاربران · <code>/adduser 123456 نام</code>
/setup_team داخل گروه تیم · /setup_archive داخل گروه آرشیو
/digest ارسال گزارش کلی به گروه‌ها"""


# ============================================================ card syncing ====

_locks = defaultdict(asyncio.Lock)


def missing(exc):
    return "message to edit not found" in str(exc).lower() or "message_id_invalid" in str(exc).lower()


async def edit_card(bot, chat_id, message_id, text, markup):
    """Edit a card; False means the message no longer exists."""
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=markup, **HTML)
    except BadRequest as exc:
        if missing(exc):
            return False
        if "not modified" not in str(exc).lower():
            raise
    return True


async def remove_card(bot, chat_id, message_id, note):
    """Delete an old card. If Telegram refuses (e.g. too old), leave a stub without buttons."""
    try:
        await bot.delete_message(chat_id, message_id)
    except BadRequest as exc:
        if "not found" not in str(exc).lower():
            await edit_card(bot, chat_id, message_id, note, None)


async def sync_group_card(bot, task, kind, chat_id, thread_id, text, markup):
    card = db.get_card(task["id"], kind)
    if card and card["chat_id"] == chat_id and card["thread_id"] == thread_id:
        if await edit_card(bot, chat_id, card["message_id"], text, markup):
            return
        card = None  # someone deleted it -> post it again
    sent = await bot.send_message(chat_id, text, message_thread_id=thread_id, reply_markup=markup,
                                  disable_notification=kind == "log", **HTML)
    db.save_card(task["id"], kind, chat_id, thread_id, sent.message_id)
    if card and card["chat_id"] == chat_id and kind == "team":
        await remove_card(bot, chat_id, card["message_id"],
                          f"↪️ تسک #{task['id']} منتقل شد به {cards.STATUS_LABEL[task['status']]}")


async def sync_task(bot, task_id, skip=None):
    """Make every copy of the card match the database. skip = private message already up to date."""
    async with _locks[task_id]:
        task = db.get_task(task_id)

        async def archive():
            chat_id = db.get_setting("log_chat")
            if chat_id:
                await sync_group_card(bot, task, "log", chat_id, db.get_setting("topic_log"),
                                      cards.card_text(task), None)

        async def team():
            chat_id = db.get_setting("team_chat")
            if not chat_id:
                return
            if task["status"] == "deleted":
                card = db.get_card(task_id, "team")
                if card:
                    await remove_card(bot, card["chat_id"], card["message_id"], f"🗑 تسک #{task_id} حذف شد.")
                    db.drop_card(task_id, "team")
                return
            await sync_group_card(bot, task, "team", chat_id, db.get_setting(f"topic_{task['status']}"),
                                  cards.card_text(task), cards.team_kb(task, bot.username))

        async def private():
            card = db.get_card(task_id, "dm")
            if not card or card["message_id"] == skip:
                return
            user = db.active_user(card["chat_id"])
            if not user or task["assignee_id"] != card["chat_id"]:
                db.drop_card(task_id, "dm")
                await edit_card(bot, card["chat_id"], card["message_id"],
                                f"↪️ تسک #{task_id} دیگه به تو سپرده نیست.", None)
            else:
                await edit_card(bot, card["chat_id"], card["message_id"], cards.card_text(task),
                                cards.private_kb(task, user))

        for step in (archive, team, private):  # one failing chat must not block the others
            try:
                await step()
            except TelegramError as exc:
                logger.warning("Sync of task %s (%s) failed: %s", task_id, step.__name__, exc)


def schedule_sync(context, task_id, skip=None):
    """Group chats are limited to ~20 messages a minute, so never make the user wait for them."""
    context.application.create_task(sync_task(context.bot, task_id, skip))


async def dm(bot, user_id, text, markup=None):
    try:
        return await bot.send_message(user_id, text, reply_markup=markup, **HTML)
    except TelegramError as exc:  # never started the bot, or blocked it
        logger.info("Cannot message user %s: %s", user_id, exc)


async def notify_assignee(context, task_id, actor_id):
    task = db.get_task(task_id)
    uid = task["assignee_id"]
    user = db.active_user(uid) if uid and uid != actor_id else None
    if not user:
        return
    await dm(context.bot, uid, f"🔔 {cards.person(actor_id, link=False)} این تسک رو به تو سپرد:")
    sent = await dm(context.bot, uid, cards.card_text(task), cards.private_kb(task, user))
    old = db.get_card(task_id, "dm")
    if sent:
        db.save_card(task_id, "dm", uid, None, sent.message_id)
    if old and sent:
        try:
            await edit_card(context.bot, old["chat_id"], old["message_id"], f"↪️ تسک #{task_id} جابه‌جا شد.", None)
        except TelegramError as exc:
            logger.info("Old private card of task %s: %s", task_id, exc)


# ============================================================ task actions ====

async def create_task(context, user, text, media=None, **overrides):
    data = cards.parse_quick_add(text) if text.strip() else {
        "title": "", "description": None, "priority": 3, "due_date": None, "assignee_id": None, "checklist": []}
    data.update(overrides)
    title = data["title"] or (media and "📎 تسک با پیوست")
    if not title:
        return None
    with db.db() as conn:
        task_id = conn.execute(
            """INSERT INTO v2_tasks (title, description, priority, due_date, creator_id, assignee_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (title, data["description"], data["priority"], data["due_date"], user["user_id"], data["assignee_id"],
             now_iso()),
        ).lastrowid
        conn.executemany("INSERT INTO v2_checklist (task_id, text) VALUES (?, ?)",
                         [(task_id, item) for item in data["checklist"]])
    if media:
        add_file(task_id, media)
    db.add_event(task_id, user["user_id"], "تسک رو ساخت")
    await notify_assignee(context, task_id, user["user_id"])
    schedule_sync(context, task_id)
    return task_id


def add_file(task_id, media):
    db.q_exec("INSERT INTO v2_files (task_id, kind, file_id) VALUES (?, ?, ?)", (task_id, *media))


def extract_media(message):
    if message.photo:
        return "photo", message.photo[-1].file_id
    for kind in ("animation", "video", "document", "audio", "voice", "video_note"):  # animation before document
        if getattr(message, kind):
            return kind, getattr(message, kind).file_id
    return None


def add_note(task_id, user, text, media):
    if media:
        add_file(task_id, media)
    if text:
        db.q_exec("INSERT INTO v2_notes (task_id, user_id, text, created_at) VALUES (?, ?, ?, ?)",
                  (task_id, user["user_id"], text[:cards.MAX_NOTE], now_iso()))


def join_album(context, message, media):
    """Later items of an album belong to the task its first item created or was added to."""
    task_id = context.chat_data.get("albums", {}).get(message.media_group_id) if message.media_group_id else None
    if task_id is None or not media:
        return None
    add_file(task_id, media)
    if message.caption:
        db.q_exec("UPDATE v2_tasks SET description = CASE WHEN description IS NULL THEN ? "
                  "ELSE description || ? END WHERE id = ?",
                  (message.caption, "\n" + message.caption, task_id))
    return task_id


def remember_album(context, message, task_id):
    if message.media_group_id:
        context.chat_data.setdefault("albums", {})[message.media_group_id] = task_id


# (statuses it is allowed from, SQL, message, history entry)
TRANSITIONS = {
    "start": ("'todo'", "status = 'doing', started_at = :now, assignee_id = COALESCE(assignee_id, :uid)",
              "💪 رفت توی Doing. موفق باشی!", "شروع کرد"),
    "done": ("'todo','doing'", "status = 'done', completed_at = :now", "🎉 انجام شد!", "انجام داد ✅"),
    "back": ("'doing'", "status = 'todo', started_at = NULL", "↩️ برگشت به Todo", "برگردوند به Todo"),
    "reopen": ("'done'", "status = 'todo', started_at = NULL, completed_at = NULL", "🔄 دوباره باز شد", "بازگشایی کرد"),
}

PROMPTS = {
    "title": "✏️ عنوان جدید رو بفرست.",
    "desc": "📝 توضیحات رو بفرست. (برای پاک کردن: -)",
    "chkadd": "☑️ آیتم‌ها رو بفرست، هر خط یکی.",
    "duetext": "📅 مهلت رو بفرست. مثال: ۱۴۰۵/۱۰/۲۵ یا ۱۰/۲۵ یا +۵ یا فردا",
    "note": "💬 یادداشت یا فایل رو بفرست.",
}
NEW_PROMPT = ("➕ <b>تسک جدید</b>\nعنوانش رو بنویس و بفرست (عکس و فایل هم میشه).\n"
              "مسئول و مهلت رو بعدش با دکمه می‌پرسم.\n\n"
              "یا همه رو یکجا بنویس:\n<code>طراحی صفحه لاگین #فوری @ali #فردا</code>")


def prompt_view(action, task=None, error=""):
    """The question that temporarily replaces a card or the menu, with a cancel button."""
    error = f"❌ {error}\n\n" if error else ""
    if action == "new":
        return error + NEW_PROMPT, cards.kb([[cards.B("✖️ انصراف", callback_data="m:home")]])
    return (f"{error}{PROMPTS[action]}\n\n<code>#{task['id']}</code> {esc(task['title'])}",
            cards.kb([[cards.b("✖️ انصراف", "open", task["id"])]]))


OPEN_TO_ALL = ("open", "files", "full", "note")
ASSIGNING = ("asg", "setasg", "wasg")


async def transition(bot, task, action, uid):
    """Move a task to another stage. False if its state changed in the meantime."""
    allowed_from, assignments, _, event = TRANSITIONS[action]
    guard = " AND assignee_id IS NOT NULL" if action == "done" or not uid else ""
    if action == "start" and task["assignee_id"] is None and uid:
        guard = " AND assignee_id IS NULL"  # two people pressing at once: first one wins
    if not db.q_exec(f"UPDATE v2_tasks SET {assignments} WHERE id = :id AND status IN ({allowed_from}){guard}",
                     {"id": task["id"], "now": now_iso(), "uid": uid}):
        return False
    db.add_event(task["id"], uid, event)
    if action == "done" and task["creator_id"] != uid and db.active_user(task["creator_id"]):
        await dm(bot, task["creator_id"],
                 f"✅ {cards.person(uid, link=False)} تسک «{esc(task['title'])}» رو انجام داد.")
    return True


async def on_task_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, action, raw_id, *rest = q.data.split(":")
    arg, tid = (rest[0] if rest else ""), int(raw_id)
    user, task = db.active_user(q.from_user.id), db.get_task(tid)
    private = q.message.chat.type == ChatType.PRIVATE
    if not user:
        await q.answer("⛔️ تو جزو کاربرهای تعریف‌شده نیستی. توی pv به بات /start بده.", show_alert=True)
        return
    if not task or task["status"] == "deleted":
        await q.answer("این تسک حذف شده.", show_alert=True)
        return

    # ---- permissions: one place for every button ----
    if action in OPEN_TO_ALL or (action == "start" and task["assignee_id"] is None):
        allowed = True
    elif action in ASSIGNING:
        allowed = cards.can_assign(task, user)
    elif action in ("del", "delyes"):
        allowed = cards.is_admin(user)
    else:
        allowed = cards.can_manage(task, user)
        if action == "wdue":  # last question to the creator, who may have just assigned it to somebody else
            allowed = allowed or (task["creator_id"] == user["user_id"] and task["due_date"] is None)
    if not allowed:
        owner = db.get_user(task["assignee_id"]) if task["assignee_id"] else None
        await q.answer(f"⛔️ این تسک مال {owner['name']} هست؛ فقط خودش یا ادمین می‌تونه." if owner
                       else "⛔️ اجازه این کار رو نداری.", show_alert=True)
        return
    if task["status"] == "done" and action not in OPEN_TO_ALL + ("reopen", "done", "start", "back", "edit", "del", "delyes"):
        await q.answer("این تسک انجام شده؛ اول بازگشاییش کن.", show_alert=True)
        return

    async def redraw(text, markup):
        if not await edit_card(context.bot, q.message.chat_id, q.message.message_id, text, markup):
            await context.bot.send_message(q.message.chat_id, text, reply_markup=markup, **HTML)

    async def assign(target):
        if target["user_id"] != task["assignee_id"]:
            db.q_exec("UPDATE v2_tasks SET assignee_id = ? WHERE id = ?", (target["user_id"], tid))
            db.add_event(tid, user["user_id"], f"سپرد به {target['name']}")
            await notify_assignee(context, tid, user["user_id"])

    async def show_markup(markup):
        await q.answer()
        try:
            await q.edit_message_reply_markup(markup)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def show(markup_fn=None):
        """Redraw the clicked private card, then bring the other copies up to date."""
        fresh = db.get_task(tid)
        if private:
            await edit_card(context.bot, q.message.chat_id, q.message.message_id, cards.card_text(fresh),
                            markup_fn(fresh) if markup_fn else cards.private_kb(fresh, user))
        schedule_sync(context, tid, skip=q.message.message_id if private else None)

    # ---- workflow ----
    if action in TRANSITIONS:
        if await transition(context.bot, task, action, user["user_id"]):
            await q.answer(TRANSITIONS[action][2])
        else:
            await q.answer("وضعیت این تسک قبلاً عوض شده.", show_alert=True)
        await show()
    elif action == "open":
        await q.answer()
        if private:
            db.clear_state(user["user_id"])  # also the "cancel" button of a prompt
            await edit_card(context.bot, q.message.chat_id, q.message.message_id, cards.card_text(task),
                            cards.private_kb(task, user))
        else:
            await show_markup(cards.team_kb(task, context.bot.username))

    # ---- questions right after creating a task ----
    elif action == "wasg" and private:
        if arg == "none":
            await q.answer()
            await redraw(cards.card_text(task), cards.private_kb(task, user))
            return
        target = db.active_user(int(arg))
        if not target:
            await q.answer("این کاربر دیگه فعال نیست.", show_alert=True)
            return
        await q.answer(f"👤 {target['name']}"[:200])
        await assign(target)
        await redraw(*cards.wizard_view(db.get_task(tid), user))
        schedule_sync(context, tid, skip=q.message.message_id)
    elif action == "wdue" and private:
        await q.answer("✅ تسک آماده‌ست")
        if arg.isdigit():
            db.q_exec("UPDATE v2_tasks SET due_date = ? WHERE id = ?",
                      ((today() + timedelta(days=int(arg))).isoformat(), tid))
        await show()

    # ---- editing ----
    elif action == "edit" and private:
        await show_markup(cards.edit_kb(task, user))
    elif action == "pri":
        await show_markup(cards.priority_kb(task))
    elif action == "setpri" and arg.isdigit() and int(arg) in cards.PRIORITIES:
        db.q_exec("UPDATE v2_tasks SET priority = ? WHERE id = ?", (int(arg), tid))
        db.add_event(tid, user["user_id"], f"اولویت: {cards.PRIORITIES[int(arg)][1]}")
        await q.answer("✅ ثبت شد")
        await show()
    elif action == "due":
        await show_markup(cards.due_kb(task))
    elif action == "setdue":
        due = (today() + timedelta(days=int(arg))).isoformat() if arg.isdigit() else None
        db.q_exec("UPDATE v2_tasks SET due_date = ? WHERE id = ?", (due, tid))
        db.add_event(tid, user["user_id"], "مهلت رو عوض کرد" if due else "مهلت رو برداشت")
        await q.answer("✅ ثبت شد")
        await show()
    elif action == "asg":
        await show_markup(cards.assign_kb(task, user["user_id"] if private else None))
    elif action == "setasg":
        target = db.active_user(int(arg))
        if not target:
            await q.answer("این کاربر دیگه فعال نیست.", show_alert=True)
            return
        await q.answer(f"👤 مسئول: {target['name']}"[:200])
        await assign(target)
        await show()
    elif action == "chk":
        await show_markup(cards.checklist_kb(task))
    elif action == "chktog":
        db.q_exec("UPDATE v2_checklist SET done = 1 - done WHERE id = ? AND task_id = ?", (int(arg), tid))
        await q.answer()
        await show(cards.checklist_kb)
    elif action == "chkclean":
        db.q_exec("DELETE FROM v2_checklist WHERE task_id = ? AND done = 1", (tid,))
        await q.answer("🧹 پاک شد")
        await show(cards.checklist_kb)
    elif action in PROMPTS and private:
        db.set_state(user["user_id"], action, tid, q.message.message_id)
        await q.answer()
        await redraw(*prompt_view(action, task))

    # ---- reading ----
    elif action == "files" and private:
        await q.answer()
        for f in db.q_all("SELECT * FROM v2_files WHERE task_id = ? ORDER BY id", (tid,)):
            try:
                await getattr(context.bot, SENDERS[f["kind"]])(q.message.chat_id, f["file_id"])
            except TelegramError as exc:
                logger.warning("Cannot send file %s: %s", f["id"], exc)
    elif action == "full" and private:
        await q.answer()
        for part in split_text(task["description"] or "—"):
            await context.bot.send_message(q.message.chat_id, part, disable_web_page_preview=True)

    # ---- deleting (admins only; the archive keeps the card) ----
    elif action == "del":
        await show_markup(cards.kb([[cards.b("🗑 بله، حذف شود", "delyes", tid), cards.b("« نه", "open", tid)]]))
    elif action == "delyes":
        db.q_exec("UPDATE v2_tasks SET status = 'deleted' WHERE id = ?", (tid,))
        db.add_event(tid, user["user_id"], "حذف کرد 🗑")
        await q.answer("🗑 حذف شد (توی آرشیو می‌مونه)")
        await show()
    else:
        await q.answer()


# ================================================================ messages ====

async def apply_state(update, context, user, state):
    """Private message that answers a prompt. The prompt turns into the result and the answer
    is removed, so the whole conversation stays one message."""
    message, action, tid = update.effective_message, state["action"], state["task_id"]
    text, media = (message.text or message.caption or "").strip(), extract_media(message)
    uid, task = user["user_id"], db.get_task(tid) if tid else None

    async def finish(view):
        done = state["message_id"] and await edit_card(context.bot, message.chat_id, state["message_id"], *view)
        if not done:
            sent = await context.bot.send_message(message.chat_id, view[0], reply_markup=view[1], **HTML)
            if db.get_state(uid):  # still waiting for an answer
                db.set_state(uid, action, tid, sent.message_id)
        await delete_quietly(message)

    if action == "new":
        new_id = await create_task(context, user, text, media)
        if not new_id:
            await finish(prompt_view("new", error="عنوان تسک خالیه."))
            return
        db.clear_state(uid)
        remember_album(context, message, new_id)
        await finish(cards.wizard_view(db.get_task(new_id), user))
        return

    # permissions may have changed since the prompt was shown
    editable = task and task["status"] in ("todo", "doing") and cards.can_manage(task, user)
    if not task or task["status"] == "deleted" or (action != "note" and not editable):
        db.clear_state(uid)
        await finish(("دیگه نمی‌تونی این تسک رو ویرایش کنی.", cards.kb([[cards.B("« منو", callback_data="m:home")]])))
        return
    if action == "note":
        add_note(tid, user, text, media)
        remember_album(context, message, tid)
    elif not text:
        await finish(prompt_view(action, task, "اینجا فقط متن قبوله."))
        return
    elif action == "title":
        db.q_exec("UPDATE v2_tasks SET title = ? WHERE id = ?", (" ".join(text.split())[:cards.MAX_TITLE], tid))
        db.add_event(tid, uid, "عنوان رو عوض کرد")
    elif action == "desc":
        db.q_exec("UPDATE v2_tasks SET description = ? WHERE id = ?",
                  (None if text == "-" else text[:cards.MAX_DESC], tid))
        db.add_event(tid, uid, "توضیحات رو عوض کرد")
    elif action == "chkadd":
        room = cards.MAX_ITEMS - db.q_one("SELECT COUNT(*) AS n FROM v2_checklist WHERE task_id = ?", (tid,))["n"]
        items = [item for item in (line.strip(" -•*")[:cards.MAX_ITEM] for line in text.splitlines()) if item]
        if len(items) > room:
            await finish(prompt_view(action, task, f"چک‌لیست فقط برای {fa(max(room, 0))} آیتم دیگه جا داره."))
            return
        for item in items:
            db.q_exec("INSERT INTO v2_checklist (task_id, text) VALUES (?, ?)", (tid, item))
    elif action == "duetext":
        due = parse_date(text)
        if not due:
            await finish(prompt_view(action, task, "تاریخ رو نفهمیدم."))
            return
        db.q_exec("UPDATE v2_tasks SET due_date = ? WHERE id = ?", (due.isoformat(), tid))
        db.add_event(tid, uid, "مهلت رو عوض کرد")
    db.clear_state(uid)
    task = db.get_task(tid)
    markup = cards.checklist_kb(task) if action == "chkadd" else cards.private_kb(task, user)
    await finish((cards.card_text(task), markup))
    schedule_sync(context, tid, skip=state["message_id"])


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, user = update.effective_message, db.active_user(update.effective_user.id)
    if not user:
        await request_access(update, context)
        return
    album_task = join_album(context, message, extract_media(message))
    if album_task:
        schedule_sync(context, album_task)
        await delete_quietly(message)
        return
    state = db.get_state(user["user_id"])
    if state:
        await apply_state(update, context, user, state)
        return
    await message.reply_text("این رو به عنوان تسک بسازم؟", reply_to_message_id=message.message_id, reply_markup=cards.kb([
        [cards.B("➕ آره، بسازش", callback_data="m:make"), cards.B("نه، منو", callback_data="m:home")]]))


async def delete_quietly(message):
    try:
        await message.delete()
    except TelegramError as exc:
        logger.info("Cannot delete message: %s", exc)


async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat = update.effective_message, update.effective_chat
    if chat.id != db.get_setting("team_chat") or not update.effective_user:
        return
    text, media = (message.text or message.caption or "").strip(), extract_media(message)
    reply = message.reply_to_message
    card = reply and db.q_one("SELECT * FROM v2_cards WHERE kind = 'team' AND chat_id = ? AND message_id = ?",
                              (chat.id, reply.message_id))
    creating = message.is_topic_message and message.message_thread_id == db.get_setting("topic_create")
    in_album = message.media_group_id in context.chat_data.get("albums", {})
    if not (card or creating or in_album):
        return
    user = db.active_user(update.effective_user.id)
    if not user:  # also anonymous admins: Telegram hides who they are
        await message.reply_text("⛔️ فقط کاربرهای تعریف‌شده می‌تونن تسک بسازن یا یادداشت بذارن "
                                 "(ادمین ناشناس هم شناخته نمیشه). توی pv به بات /start بده.")
        return
    task_id = join_album(context, message, media)
    if task_id is None:
        if card:
            task_id = card["task_id"]
            add_note(task_id, user, text, media)
        else:
            task_id = await create_task(context, user, text, media)
            if task_id is None:
                await message.reply_text("عنوان تسک خالیه.")
                return
        remember_album(context, message, task_id)
    else:
        schedule_sync(context, task_id)
    if card:
        schedule_sync(context, task_id)
    await delete_quietly(message)


# ============================================================ users/access ====

async def request_access(update, context):
    tg_user, message = update.effective_user, update.effective_message
    known = db.get_user(tg_user.id)
    if known and known["status"] == "blocked":
        await message.reply_text("⛔️ به این بات دسترسی نداری.")
        return
    await message.reply_text(
        f"⛔️ این بات فقط برای کاربرهای تعریف‌شده‌ست.\nآیدی عددی تو: <code>{tg_user.id}</code>\n"
        + ("درخواستت برای ادمین‌ها فرستاده شد؛ بعد از تأیید خبرت می‌کنم." if db.admins()
           else "هنوز ادمینی تعریف نشده؛ این آیدی رو توی پنل وب یا ADMIN_IDS به عنوان ادمین اضافه کن."), **HTML)
    if known or not db.admins():  # admins are asked only once per person
        return
    db.save_user(tg_user.id, "pending", name=tg_user.full_name, username=tg_user.username)
    at = f" (@{esc(tg_user.username)})" if tg_user.username else ""
    for admin in db.admins():
        await dm(context.bot, admin["user_id"],
                 f"🙋 درخواست دسترسی:\n<b>{esc(tg_user.full_name)}</b>{at}\n<code>{tg_user.id}</code>",
                 user_kb(db.get_user(tg_user.id)))


def user_kb(user):
    uid = user["user_id"]

    def u(label, action):
        return cards.B(label, callback_data=f"u:{action}:{uid}")

    if user["status"] != "active":
        rows = [[u("✅ تأیید به عنوان عضو", "member"), u("👑 تأیید به عنوان ادمین", "admin")]]
        if user["status"] == "pending":
            rows.append([u("❌ رد", "block")])
    else:
        rows = [[u("👤 تبدیل به عضو عادی", "member") if cards.is_admin(user) else u("👑 ادمین کن", "admin")],
                [u("🚫 حذف دسترسی", "block")]]
    if user["status"] != "pending":
        rows.insert(0, [cards.B("📋 تسک‌هاش", callback_data=f"m:list:u{uid}:0")])
    return cards.kb(rows + [[cards.B("« کاربران", callback_data="u:list")]])


async def group_link(bot, chat_key, topic):
    """Linked name of a connected group (HTML), or None when it is not set up."""
    chat_id = db.get_setting(chat_key)
    if not chat_id:
        return None
    try:
        title = (await bot.get_chat(chat_id)).title
    except TelegramError as exc:
        logger.warning("Cannot read group %s: %s", chat_id, exc)
        return f"⚠️ بات به گروه دسترسی نداره ({chat_id})"
    link = f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{db.get_setting(topic)}"
    return f'✅ <a href="{link}">{esc(title)}</a>'


async def panel_view(bot):
    pending = db.q_one("SELECT COUNT(*) AS n FROM v2_users WHERE status = 'pending'")["n"]
    team = await group_link(bot, "team_chat", "topic_todo") or "❌ توی گروه /setup_team بزن"
    archive = await group_link(bot, "log_chat", "topic_log") or "❌ توی گروه /setup_archive بزن"
    evening = "خاموش" if EVENING_TIME.lower() == "off" else fa(EVENING_TIME)
    text = (f"{cards.team_report('👑 <b>پنل ادمین</b>')}\n{cards.SEP}\n"
            f"👥 گروه تیم: {team}\n📌 گروه آرشیو: {archive}\n"
            f"⏰ گزارش صبح: {fa(DIGEST_TIME)} · جمع‌بندی عصر: {evening}")
    users = "👥 کاربران" + (f" (⏳ {fa(pending)})" if pending else "")
    return text, cards.kb([
        [cards.B(users, callback_data="u:list")],
        [cards.B("⚠️ عقب‌افتاده", callback_data="m:list:overdue:0"),
         cards.B("🆓 بدون مسئول", callback_data="m:list:free:0")],
        [cards.B("☀️ ارسال گزارش به گروه‌ها", callback_data="u:digest")],
        [cards.B("🔁 همگام‌سازی کارت‌ها", callback_data="u:sync")],
        [cards.B("« منو", callback_data="m:home")],
    ])


def users_view():
    icons = {"pending": "⏳", "blocked": "🚫"}
    users = db.q_all("SELECT * FROM v2_users ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 "
                     "ELSE 2 END, role, name LIMIT 90")
    rows = [[cards.B(f"{icons.get(x['status']) or ('👑' if cards.is_admin(x) else '👤')} {x['name'][:40]}",
                     callback_data=f"u:view:{x['user_id']}")] for x in users]
    return ("👥 <b>کاربران</b>\n👑 ادمین · 👤 عضو · ⏳ منتظر تأیید · 🚫 بدون دسترسی\n\n"
            "برای اضافه شدن، هر نفر به بات /start بده تا اینجا تأییدش کنی.",
            cards.kb(rows + [[cards.B("« پنل", callback_data="u:panel")]]))


async def set_access(bot, target, action):
    """action: member / admin / block. False for the fixed admins of ADMIN_IDS."""
    uid = target["user_id"]
    if uid in ADMIN_IDS and action != "admin":
        return False
    if action == "block":
        db.save_user(uid, "blocked")
        db.clear_state(uid)
    else:
        db.save_user(uid, "active", role=action)
        if target["status"] != "active":
            await dm(bot, uid, "✅ دسترسیت تأیید شد! /start رو بزن.")
    return True


async def on_user_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    me = db.active_user(q.from_user.id)
    if not me or not cards.is_admin(me) or q.message.chat.type != ChatType.PRIVATE:
        await q.answer("⛔️ فقط ادمین.", show_alert=True)
        return
    _, action, *rest = q.data.split(":")
    if action == "digest":
        await q.answer("☀️ داره ارسال میشه")
        context.application.create_task(send_digest(context.bot))
        return
    if action == "sync":
        await q.answer("🔁 شروع شد؛ برای تسک‌های زیاد چند دقیقه طول می‌کشه")
        context.application.create_task(sync_all(context.bot, "'todo','doing'"))
        return
    if action in ("list", "panel"):
        await q.answer()
        text, markup = users_view() if action == "list" else await panel_view(context.bot)
        await edit_card(context.bot, q.message.chat_id, q.message.message_id, text, markup)
        return
    target = db.get_user(int(rest[0]))
    if not target:
        await q.answer("پیدا نشد.", show_alert=True)
        return
    uid = target["user_id"]
    if action != "view" and not await set_access(context.bot, target, action):
        await q.answer("ادمین اصلیه؛ فقط از ADMIN_IDS میشه برش داشت.", show_alert=True)
        return
    await q.answer("✅" if action != "view" else None)
    target = db.get_user(uid)
    c = db.counts(uid)
    status = {"active": "ادمین 👑" if cards.is_admin(target) else "عضو 👤", "pending": "منتظر تأیید ⏳",
              "blocked": "بدون دسترسی 🚫"}[target["status"]]
    text = f"<b>{esc(target['name'])}</b>\n<code>{uid}</code>\n{status}\nتسک باز: {fa(c['todo'] + c['doing'])}"
    if target["status"] == "blocked" and c["todo"] + c["doing"]:
        text += "\n⚠️ تسک‌های بازش هنوز به اسم خودشه؛ مسئولشون رو عوض کن."
    await edit_card(context.bot, q.message.chat_id, q.message.message_id, text, user_kb(target))


async def track_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Keep names and usernames current (needed for @username assignment)."""
    u = update.effective_user
    if u and not u.is_bot:
        db.q_exec("UPDATE v2_users SET name = ?, username = ? WHERE user_id = ? "
                  "AND (name <> ? OR COALESCE(username, '') <> ?)",
                  (u.full_name, u.username, u.id, u.full_name, u.username or ""))


# ================================================================ commands ====

def members_only(admin=False):
    """Command decorator: silent in groups for strangers, access request in private chat."""
    def wrap(fn):
        async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
            user = db.active_user(update.effective_user.id) if update.effective_user else None
            if not user:
                if update.effective_chat.type == ChatType.PRIVATE:
                    await request_access(update, context)
                elif admin:
                    await update.effective_message.reply_text("⛔️ فقط ادمین بات (با اکانت خودت، نه ناشناس).")
                return
            if admin and not cards.is_admin(user):
                await update.effective_message.reply_text("⛔️ فقط ادمین بات می‌تونه.")
                return
            await fn(update, context, user)
        return handler
    return wrap


@members_only()
async def start_command(update, context, user):
    message = update.effective_message
    if update.effective_chat.type != ChatType.PRIVATE:
        return
    db.clear_state(user["user_id"])
    arg = context.args[0] if context.args else ""
    if arg[:1] == "t" and arg[1:].isdigit():  # deep link from a team card
        task = db.get_task(int(arg[1:]))
        if task:
            await message.reply_text(cards.card_text(task), reply_markup=cards.private_kb(task, user), **HTML)
            return
    text, markup = cards.home_view(user)
    await message.reply_text(text, reply_markup=markup, **HTML)


@members_only()
async def help_command(update, context, user):
    await update.effective_message.reply_text(HELP + (ADMIN_HELP if cards.is_admin(user) else ""), **HTML)


@members_only()
async def mytasks_command(update, context, user):
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.effective_message.reply_text(cards.personal_report(user, "🙋"), **HTML)
        return
    text, markup = cards.list_view("mine", 0, user)
    await update.effective_message.reply_text(text, reply_markup=markup, **HTML)


@members_only()
async def board_command(update, context, user):
    await update.effective_message.reply_text(cards.team_report(), **HTML)


@members_only()
async def new_command(update, context, user):
    message, chat = update.effective_message, update.effective_chat
    parts = (message.text or "").split(maxsplit=1)
    private = chat.type == ChatType.PRIVATE
    if not private and chat.id != db.get_setting("team_chat"):
        return
    if len(parts) < 2:
        if private:
            text, markup = prompt_view("new")
            sent = await context.bot.send_message(chat.id, text, reply_markup=markup, **HTML)
            db.set_state(user["user_id"], "new", message_id=sent.message_id)
            await delete_quietly(message)
        else:
            await message.reply_text("بنویس: /new عنوان تسک")
        return
    task_id = await create_task(context, user, parts[1])
    if not task_id:
        await message.reply_text("عنوان تسک خالیه.")
    elif private:
        text, markup = cards.wizard_view(db.get_task(task_id), user)
        await context.bot.send_message(chat.id, text, reply_markup=markup, **HTML)
        await delete_quietly(message)
    else:
        await delete_quietly(message)


@members_only()
async def cancel_command(update, context, user):
    db.clear_state(user["user_id"])
    if update.effective_chat.type == ChatType.PRIVATE:
        text, markup = cards.home_view(user)
        await update.effective_message.reply_text(text, reply_markup=markup, **HTML)


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"<code>{update.effective_user.id}</code>", **HTML)


@members_only(admin=True)
async def users_command(update, context, user):
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.effective_message.reply_text("این دستور رو توی pv بزن.")
        return
    text, markup = users_view()
    await update.effective_message.reply_text(text, reply_markup=markup, **HTML)


@members_only(admin=True)
async def panel_command(update, context, user):
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.effective_message.reply_text("این دستور رو توی pv بزن.")
        return
    text, markup = await panel_view(context.bot)
    await update.effective_message.reply_text(text, reply_markup=markup, **HTML)


@members_only(admin=True)
async def adduser_command(update, context, user):
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("استفاده: /adduser 123456789 نام\n(هر کس آیدیش رو با /id می‌بینه)")
        return
    uid = int(context.args[0])
    known = db.get_user(uid)
    if known and known["status"] == "active":
        await update.effective_message.reply_text("این کاربر از قبل فعاله.")
        return
    db.save_user(uid, "active", name=" ".join(context.args[1:]) or None)
    await update.effective_message.reply_text("✅ اضافه شد. برای گرفتن یادآور باید خودش یک بار به بات /start بده.")


async def setup_group(update, context, topics, chat_key):
    message, chat, bot = update.effective_message, update.effective_chat, context.bot
    if chat.type != ChatType.SUPERGROUP or not chat.is_forum:
        await message.reply_text("این دستور رو داخل گروه بزن و قبلش Topics رو از تنظیمات گروه روشن کن.")
        return
    other = "log_chat" if chat_key == "team_chat" else "team_chat"
    if db.get_setting(other) == chat.id:
        await message.reply_text("این گروه قبلاً برای بخش دیگه تنظیم شده؛ گروه تیم و آرشیو باید جدا باشن.")
        return
    rights = await bot.get_chat_member(chat.id, bot.id)
    if not (getattr(rights, "can_manage_topics", False) and getattr(rights, "can_delete_messages", False)):
        await message.reply_text("ربات باید ادمین باشه با دسترسی‌های Manage Topics و Delete Messages.")
        return
    same_chat = db.get_setting(chat_key) == chat.id
    threads = {}
    for key, (name, color) in topics.items():
        thread = db.get_setting(f"topic_{key}") if same_chat else None
        if thread:
            try:
                await bot.edit_forum_topic(chat.id, thread, name=name)
            except BadRequest as exc:
                if "not_modified" not in str(exc).lower().replace(" ", "_"):
                    thread = None  # the topic was deleted
        if not thread:
            thread = (await bot.create_forum_topic(chat.id, name, icon_color=color)).message_thread_id
            if key == "create":
                await bot.send_message(chat.id, HELP, message_thread_id=thread, **HTML)
        threads[key] = thread
    for key, thread in threads.items():  # saved only once every topic exists
        db.set_setting(f"topic_{key}", thread)
    db.set_setting(chat_key, chat.id)
    if chat_key == "log_chat":  # closed topic: only the bot and group admins can write in it
        try:
            await bot.close_forum_topic(chat.id, db.get_setting("topic_log"))
        except BadRequest as exc:
            if "not_modified" not in str(exc).lower().replace(" ", "_"):
                raise
    await message.reply_text("✅ آماده شد. تسک‌های موجود هم کم‌کم اینجا قرار می‌گیرن.")
    context.application.create_task(sync_all(bot, "'todo','doing','done'"))


@members_only(admin=True)
async def setup_team_command(update, context, user):
    await setup_group(update, context, TEAM_TOPICS, "team_chat")


@members_only(admin=True)
async def setup_archive_command(update, context, user):
    await setup_group(update, context, LOG_TOPICS, "log_chat")


@members_only(admin=True)
async def digest_command(update, context, user):
    await send_digest(context.bot)


async def on_menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = db.active_user(q.from_user.id)
    if not user or q.message.chat.type != ChatType.PRIVATE:
        await q.answer("⛔️ دسترسی نداری.", show_alert=True)
        return
    await q.answer()
    _, action, *rest = q.data.split(":")
    db.clear_state(user["user_id"])
    if action == "make":  # "yes, make it a task" under a plain message
        source = q.message.reply_to_message
        task_id = source and await create_task(context, user, (source.text or source.caption or "").strip(),
                                               extract_media(source))
        if task_id:
            text, markup = cards.wizard_view(db.get_task(task_id), user)
        else:
            text, markup = prompt_view("new", error="اون پیام پیدا نشد؛ دوباره بفرستش.")
            db.set_state(user["user_id"], "new", message_id=q.message.message_id)
    elif action == "new":
        text, markup = prompt_view("new")
        db.set_state(user["user_id"], "new", message_id=q.message.message_id)
    elif action == "all":
        text, markup = cards.all_view()
    elif action == "list" and (rest[0] in cards.LISTS or (rest[0][:1] == "u" and rest[0][1:].isdigit())):
        text, markup = cards.list_view(rest[0], int(rest[1]), user)
    elif action == "team":
        text, markup = cards.team_report(), cards.kb([[cards.B("« منو", callback_data="m:home")]])
    else:
        text, markup = cards.home_view(user)
    # this message may have been a tracked task card; it is a menu now
    db.q_exec("DELETE FROM v2_cards WHERE kind = 'dm' AND chat_id = ? AND message_id = ?",
              (q.message.chat_id, q.message.message_id))
    await edit_card(context.bot, q.message.chat_id, q.message.message_id, text, markup)


# =========================================================== scheduled jobs ====

async def sync_all(bot, statuses):
    for row in db.q_all(f"SELECT id FROM v2_tasks WHERE status IN ({statuses}) ORDER BY id"):
        await sync_task(bot, row["id"])


async def send_digest(bot):
    text = cards.team_report("☀️ <b>گزارش روزانه</b>")
    for key in ("team_chat", "log_chat"):
        chat_id = db.get_setting(key)
        if chat_id:
            try:
                await bot.send_message(chat_id, text, **HTML)
            except TelegramError as exc:
                logger.warning("Digest to %s failed: %s", key, exc)


async def send_reminders(bot, greeting):
    for user in db.active_users():
        c = db.counts(user["user_id"])
        if c["todo"] or c["doing"] or c["done_today"]:
            await dm(bot, user["user_id"], cards.personal_report(user, greeting),
                     cards.kb([[cards.B("🙋 تسک‌های من", callback_data="m:list:mine:0")]]))


async def morning_job(context: ContextTypes.DEFAULT_TYPE):
    await send_digest(context.bot)
    await send_reminders(context.bot, "☀️ صبح بخیر")


async def evening_job(context: ContextTypes.DEFAULT_TYPE):
    await send_reminders(context.bot, "🌙 جمع‌بندی امروز،")


async def nightly_job(context: ContextTypes.DEFAULT_TYPE):
    """Refresh "days left" on open cards; cards somebody deleted get posted again."""
    await sync_all(context.bot, "'todo','doing'")


# ==================================================================== main ====

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, NetworkError) and not isinstance(context.error, BadRequest):
        logger.warning("Network problem: %s", context.error)
        return
    logger.error("Unhandled error", exc_info=context.error)


async def post_init(app: Application):
    group = [BotCommand("new", "➕ تسک جدید"), BotCommand("board", "📊 وضعیت تیم"),
             BotCommand("mytasks", "🙋 خلاصه تسک‌های من")]
    private = [BotCommand("start", "🏠 منو"), BotCommand("mytasks", "🙋 تسک‌های من"), BotCommand("new", "➕ تسک جدید"),
               BotCommand("board", "📊 وضعیت تیم"), BotCommand("help", "❓ راهنما")]
    try:
        await app.bot.set_my_commands(group, scope=BotCommandScopeAllGroupChats())
        await app.bot.set_my_commands(private, scope=BotCommandScopeAllPrivateChats())
    except TelegramError as exc:
        logger.warning("Could not set command menu: %s", exc)
    await web.start(app, sys.modules[__name__])


def clock(value):
    hour, minute = map(int, value.split(":"))
    return dtime(hour, minute, tzinfo=LOCAL_TZ)


def add_handlers(app):
    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, track_user), group=-1)
    new_only = filters.UpdateType.MESSAGE  # edited messages must not run commands or create tasks again
    for names, fn in {
        "start": start_command, "help": help_command, "mytasks": mytasks_command, "board": board_command,
        "new": new_command, "cancel": cancel_command, "id": id_command, "users": users_command, "panel": panel_command,
        "adduser": adduser_command, "setup_team": setup_team_command, "setup_archive": setup_archive_command,
        "digest": digest_command,
    }.items():
        app.add_handler(CommandHandler(names, fn, filters=new_only))
    app.add_handler(CallbackQueryHandler(on_task_button, pattern=r"^t:\w+:\d+(:\w+)?$"))
    app.add_handler(CallbackQueryHandler(on_menu_button, pattern=r"^m:(home|new|make|all|team|list:\w+:\d+)$"))
    app.add_handler(CallbackQueryHandler(on_user_button, pattern=r"^u:(list|panel|digest|sync|(view|member|admin|block):\d+)$"))
    content = new_only & ~filters.COMMAND & (
        filters.TEXT | filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL
        | filters.AUDIO | filters.VOICE | filters.VIDEO_NOTE)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & content, on_private_message))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & content, on_group_message))


def prepare_db():
    db.init_db()
    for uid in ADMIN_IDS:
        db.save_user(uid, "active", role="admin")
    if not db.admins():
        logger.warning("No admin yet: send /id to the bot, add that number in the web panel (or ADMIN_IDS)")


def main():
    if not TOKEN:
        raise SystemExit("توکن ربات پیدا نشد. در فایل .env بنویس: BOT_TOKEN=توکن_از_BotFather")
    prepare_db()

    def request(pool, read):
        return HTTPXRequest(connection_pool_size=pool, proxy=PROXY_URL, connect_timeout=30, read_timeout=read,
                            write_timeout=30, pool_timeout=30)

    app = (Application.builder().token(TOKEN).request(request(16, 30))
           .get_updates_request(request(2, POLL_TIMEOUT + 20))
           .rate_limiter(AIORateLimiter(max_retries=3)).post_init(post_init)
           .post_shutdown(web.stop).build())
    add_handlers(app)
    app.job_queue.run_daily(morning_job, clock(DIGEST_TIME))
    if EVENING_TIME.lower() != "off":
        app.job_queue.run_daily(evening_job, clock(EVENING_TIME))
    app.job_queue.run_daily(nightly_job, clock("00:05"))
    logger.info("Task bot v2 starting (reports %s, evening %s, proxy %s)", DIGEST_TIME, EVENING_TIME,
                "on" if PROXY_URL else "off")
    app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=-1, timeout=POLL_TIMEOUT)


if __name__ == "__main__":
    main()
