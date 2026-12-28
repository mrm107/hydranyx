"""Everything that is rendered: task cards, lists, reports and their keyboards."""

import re
from datetime import date, timedelta

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup

import db
from util import (
    DUE_TAGS, esc, fa, fmt_jdate, parse_date, progress_bar, tg_len, to_local, today,
    visible_len,
)

STATUS_LABEL = {"todo": "📋 Todo", "doing": "🔄 Doing", "done": "✅ Done", "deleted": "🗑 حذف‌شده"}
PRIORITIES = {1: ("🔴", "فوری"), 2: ("🟠", "بالا"), 3: ("🟡", "متوسط"), 4: ("🟢", "کم")}
PRIORITY_TAGS = {
    "فوری": 1, "urgent": 1, "بالا": 2, "مهم": 2, "high": 2,
    "متوسط": 3, "medium": 3, "کم": 4, "low": 4,
}
PRIVATE_TAGS = {"شخصی", "private", "personal"}
MAX_TITLE, MAX_DESC, MAX_ITEM, MAX_ITEMS, MAX_NOTE = 200, 4000, 100, 20, 300
TG_TEXT, TG_CAPTION = 4096, 1024  # Telegram's limits for a message, and for text under a photo or file
VISUAL = ("photo", "video", "animation")  # shown inside the card; everything else is an attachment
PAGE = 8
SEP = "━━━━━━━━━━━━━━"


def kb(rows):
    return InlineKeyboardMarkup([row for row in rows if row])


def profile_url(user):
    return f"https://t.me/{user['username']}" if user["username"] else f"tg://user?id={user['user_id']}"


def person(user_id, link=True, ping=False):
    """Linked name. ping = a real mention, which notifies the person when a new card is posted."""
    if user_id == 0:  # changes made in the web panel
        return "پنل وب"
    user = db.get_user(user_id) if user_id else None
    if not user:
        return "—"
    name = esc(user["name"])
    url = f"tg://user?id={user_id}" if ping else profile_url(user)
    return f'<a href="{url}">{name}</a>' if link else name


def people(task):
    """Linked names of everybody the task is assigned to."""
    return "، ".join(person(u["user_id"], ping=True) for u in db.assignees(task["id"]))


HASHTAG_RE = re.compile(r"(?<![\w/&#])#([\w\u200c]+)")


def rich(text):
    """HTML of free text; "#name" of a user becomes their linked name. Never longer than the original."""
    out, end = [], 0
    for m in HASHTAG_RE.finditer(text or ""):
        user = db.user_by_name(m.group(1))
        if user:
            label = esc(m.group(1).replace("_", " "))
            out += [esc(text[end:m.start()]), f'<a href="{profile_url(user)}">{label}</a>']
            end = m.end()
    return "".join(out) + esc((text or "")[end:])


def card_files(task_id):
    """(files that can be shown inside the card, the remaining attachments).

    All images can be shown (one at a time); without images the first file is.
    """
    files = db.files_of(task_id)
    shown = [f for f in files if f["kind"] in VISUAL]
    if not shown:
        shown = [f for f in files if f["kind"] != "video_note"][:1]  # Telegram: no caption on those
    ids = {f["id"] for f in shown}
    return shown, [f for f in files if f["id"] not in ids]


def is_admin(user):
    return user["role"] == "admin"


def can_see(task, user):
    """A personal task belongs to its creator; not even bot admins see it in Telegram."""
    return not task["private"] or task["creator_id"] == user["user_id"]


def can_manage(task, user):
    if task["private"]:
        return can_see(task, user)
    return is_admin(user) or user["user_id"] in db.assignee_ids(task["id"])


def can_assign(task, user):
    """The creator may also choose who does it."""
    return not task["private"] and (can_manage(task, user) or task["creator_id"] == user["user_id"])


def can_delete(task, user):
    return task["creator_id"] == user["user_id"] or (is_admin(user) and not task["private"])


# ================================================================== cards ====

def card_text(task):
    """HTML of a task card."""
    tid, status = task["id"], task["status"]
    checklist = db.q_all("SELECT * FROM v2_checklist WHERE task_id = ? ORDER BY id", (tid,))
    notes = db.q_all("SELECT * FROM v2_notes WHERE task_id = ? ORDER BY id DESC", (tid,))
    shown, files = card_files(tid)
    limit = TG_CAPTION if shown else TG_TEXT

    title = f"<b>{esc(task['title'])}</b>"
    if status == "done":
        title = f"✅ <s>{title}</s>"
    elif status == "deleted":
        title = f"🗑 <s>{title}</s>"

    head = [""]
    if checklist:
        done = sum(1 for i in checklist if i["done"])
        head += [f"{progress_bar(done, len(checklist))} {fa(done)}/{fa(len(checklist))}"]
    items = [f"✅ <s>{esc(i['text'])}</s>" if i["done"] else f"⬜ {esc(i['text'])}" for i in checklist]
    tail = []
    icon, name = PRIORITIES[task["priority"]]
    tail += [f"{icon} {name}"]
    if task["due_date"]:
        tail.append(f"📅 {fmt_jdate(date.fromisoformat(task['due_date']))}")
    who = people(task)
    if task["private"]:
        tail.append("🔒 شخصی")
    elif who:
        tail.append(f"{'👥' if len(db.assignee_ids(tid)) > 1 else '👤'} {who}")
    line = STATUS_LABEL[status]
    if status == "done":
        line += f" · {fmt_jdate(to_local(task['completed_at']).date())}"
    tail.append(line)
    if files or notes:
        tail.append("")
    if files:
        tail.append(f"📎 {esc((files[0]['file_name'] or 'فایل')[:60])}")
    for note in notes[:3][::-1]:
        text = note["text"][:120] + ("…" if len(note["text"]) > 120 else "")
        tail.append(f"💬 {person(note['user_id'])}: {rich(text)}")
    tail += ["", f"<code>#{tid}</code>"]

    # lines starting with an English word ("Todo") or a number would be left-aligned
    head, tail = ([f"\u200f{line}" if line else "" for line in part] for part in (head, tail))

    # a caption is short: show fewer checklist items until the rest and some description fit
    desc = task["description"] or ""
    wanted = min(tg_len(desc), 200)
    for keep in range(len(items), -1, -1):
        more = [f"… و {fa(len(items) - keep)} آیتم دیگه"] if keep < len(items) else []
        body = head + items[:keep] + more + ([""] if items else []) + tail
        room = limit - visible_len("\n".join([title, "", ""] + body))
        if room >= wanted:
            break
    if not desc or room < 2:
        return "\n".join([title] + body)
    if tg_len(desc) > room:
        while tg_len(desc) > room - 1:
            desc = desc[:-max(1, (tg_len(desc) - room + 1) // 2)]
        desc += "…"
    return "\n".join([title, "", rich(desc)] + body)


def card_view(task, markup, index=0):
    """(text, buttons, file shown inside the message) of a task card."""
    shown = card_files(task["id"])[0]
    return card_text(task), markup, shown[index % len(shown)] if shown else None


def gallery_row(task, index):
    """Pages through the images inside the same message."""
    n = len(card_files(task["id"])[0])
    index = index % n if n else 0
    return [b(f"🖼 تصویر بعدی ({fa(index + 1)} از {fa(n)})", "img", task["id"], (index + 1) % n)] if n > 1 else []


def b(label, action, tid, *args):
    return B(label, callback_data=":".join(["t", action, str(tid), *map(str, args)]))


def status_row(task):
    t = task["id"]
    if task["status"] == "todo":
        row = [b("▶️ انجام میدم", "start", t)]
        return row + [b("✅ انجام شد", "done", t)] if db.assignee_ids(t) else row
    if task["status"] == "doing":
        return [b("✅ انجام شد", "done", t), b("↩️ برگشت به Todo", "back", t)]
    return [b("🔄 بازگشایی", "reopen", t)]


def team_kb(task, bot_username, index=0):
    """Buttons on the shared card; the rest of the management happens in private chat."""
    t = task["id"]
    more = [B("⚙️ مدیریت و جزئیات", url=f"https://t.me/{bot_username}?start=t{t}")]
    assign = [b("👤 تعیین مسئول", "asg", t)] if task["status"] != "done" and not db.assignee_ids(t) else []
    return kb([gallery_row(task, index), status_row(task), assign, more])


def private_kb(task, user, index=0):
    """Card buttons in private chat, limited to what this user may do."""
    t, rows = task["id"], []
    if task["status"] == "deleted":
        return kb([[B("« منو", callback_data="m:home")]])
    rows.append(gallery_row(task, index))
    if can_manage(task, user) or not db.assignee_ids(t):
        rows.append(status_row(task))
    # others find it under "edit"
    if task["status"] != "done" and can_assign(task, user) and not (can_manage(task, user) and db.assignee_ids(t)):
        rows.append([b("👤 تعیین مسئول", "asg", t)])
    tools = [b("💬 یادداشت / فایل", "note", t)]
    if can_manage(task, user) and task["status"] != "done":
        tools.insert(0, b("✏️ ویرایش", "edit", t))
    rows.append(tools)
    reading = []
    if card_files(t)[1]:
        reading.append(b("📎 پیوست‌ها", "files", t))
    if task["description"] and rich(task["description"]) not in card_text(task):
        reading.append(b("📄 متن کامل", "full", t))
    rows.append(reading)
    if can_delete(task, user):
        rows.append([b("🗑 حذف تسک", "del", t)])
    return kb(rows + [[B("« تسک‌های من", callback_data="m:list:mine:0"), B("🏠 منو", callback_data="m:home")]])


def edit_kb(task, user):
    t, rows = task["id"], []
    if task["status"] != "done":
        rows = [
            ([] if task["private"] else [b("👤 مسئول", "asg", t)]) + [b("📅 مهلت", "due", t), b("🔺 اولویت", "pri", t)],
            [b("✏️ عنوان", "title", t), b("📝 توضیحات", "desc", t), b("☑️ چک‌لیست", "chk", t)],
        ]
    return kb(rows + [[b("« بازگشت", "open", t)]])


def priority_kb(task):
    buttons = [b(f"{icon} {name}" + (" ✓" if p == task["priority"] else ""), "setpri", task["id"], p)
               for p, (icon, name) in PRIORITIES.items()]
    return kb([buttons[:2], buttons[2:], [b("« بازگشت", "open", task["id"])]])


def due_buttons(t, action):
    return [[b("امروز", action, t, 0), b("فردا", action, t, 1), b("پس‌فردا", action, t, 2)],
            [b("۳ روز", action, t, 3), b("یک هفته", action, t, 7), b("دو هفته", action, t, 14)]]


def due_kb(task):
    t = task["id"]
    return kb(due_buttons(t, "setdue") + [
        [b("✏️ تاریخ دلخواه", "duetext", t), b("❌ بدون مهلت", "setdue", t, "none")], [b("« بازگشت", "open", t)]])


def assign_buttons(task, action, me=None):
    """Team members two per row, pressing one adds or removes them; in private chat the user comes first as "me"."""
    chosen = db.assignee_ids(task["id"])
    people = sorted(db.active_users()[:90], key=lambda u: u["user_id"] != me)
    buttons = [b(("✅ " if u["user_id"] in chosen else "")
                 + ("🙋 خودم" if u["user_id"] == me else u["name"][:24]), action, task["id"], u["user_id"])
               for u in people]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def assign_kb(task, me=None):
    return kb(assign_buttons(task, "setasg", me) + [[b("« بازگشت", "open", task["id"])]])


def wizard_view(task, user, assigning=False):
    """What to show after creating a task: the next open question, all in the same message."""
    t, (text, markup, media) = task["id"], card_view(task, private_kb(task, user))

    def ask(question):
        # drop the card if both do not fit in one message
        full = f"{text}\n\n👇 <b>{question}</b>"
        return full if visible_len(full) <= (TG_CAPTION if media else TG_TEXT) else f"<b>{esc(task['title'])}</b>\n\n👇 <b>{question}</b>"

    chosen = db.assignee_ids(t)
    if assigning or not chosen:
        go_on = b("✔️ ادامه", "wasg", t, "next") if chosen else b("⏭ فعلاً بدون مسئول", "wasg", t, "none")
        return ask("مسئول این تسک کیه؟ (می‌تونی چند نفر رو بزنی)"), kb(assign_buttons(task, "wasg", user["user_id"])
                                              + [[go_on]]), media
    if task["due_date"] is None:
        return ask("مهلتش تا کیه؟"), kb(due_buttons(t, "wdue") + [[b("⏭ بدون مهلت", "wdue", t, "none")]]), media
    return text, markup, media


def draft_view(draft_id, draft, user, error=""):
    """Preview of a task made from a voice message. Unclear names are asked first, one at a time."""
    def button(label, action, *args):
        return B(label, callback_data=":".join(["v", action, str(draft_id), *map(str, args)]))

    icon, name = PRIORITIES[draft["priority"]]
    lines = [f"❌ {esc(error)}", ""] if error else []
    lines += ["🎙 <b>پیش‌نمایش تسک</b> (هنوز ساخته نشده)", SEP, f"<b>{esc(draft['title'])}</b>"]
    if draft["description"]:
        lines += ["", esc(draft["description"])]
    lines += [f"⬜ {esc(item)}" for item in draft["checklist"][:10]]
    if len(draft["checklist"]) > 10:
        lines.append(f"… و {fa(len(draft['checklist']) - 10)} آیتم دیگه")
    lines += ["", f"{icon} اولویت: {name}"]
    if draft["due_date"]:
        due = date.fromisoformat(draft["due_date"])
        days = (due - today()).days
        when = {0: "امروز", 1: "فردا"}.get(days, f"{fa(days)} روز دیگه" if days > 0 else "⚠️ گذشته")
        lines.append(f"📅 مهلت: {fmt_jdate(due)} ({when})")
    elif draft["bad_due"]:
        lines.append(f"📅 مهلت: ⚠️ «{esc(draft['bad_due'])}» رو نفهمیدم")
    else:
        lines.append("📅 مهلت: —")
    private = draft.get("private")
    if private:
        lines.append("🔒 شخصی؛ توی گروه‌ها نمیره")
    else:
        lines.append("👤 مسئول: " + ("، ".join(person(uid) for uid in draft["assignee_ids"]) or "—"))
    if draft["transcript"]:
        lines += ["", f"🗣 <i>{esc(draft['transcript'])}</i>"]

    rows, last = [], [button("✏️ اصلاح", "fix"), button("✖️ انصراف", "cancel")]
    if draft["unresolved"] and not private:
        asked = draft["unresolved"][0]
        options = [u for u in db.active_users() if u["user_id"] in asked["ids"]]
        question = "کدومه؟" if options else "رو بین کاربرها پیدا نکردم. کیه؟"
        lines += ["", f"👇 <b>«{esc(asked['said'])}» {question}</b>"]
        buttons = [button("🙋 خودم" if u["user_id"] == user["user_id"] else u["name"][:24], "pick", u["user_id"])
                   for u in options or db.active_users()[:90]]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)] + [[button("⏭ بدون این نفر", "pick", 0)]]
    else:
        rows = [[button("✅ بساز", "make")]]
    switch = button("👥 تیمی بشه" if private else "🔒 شخصی بشه", "priv")
    return "\n".join(lines), kb(rows + [[switch], last])


def checklist_kb(task):
    t = task["id"]
    items = db.q_all("SELECT * FROM v2_checklist WHERE task_id = ? ORDER BY id", (t,))
    rows = [[b(("✅ " if i["done"] else "⬜ ") + i["text"][:40], "chktog", t, i["id"])] for i in items]
    tools = [b("➕ افزودن", "chkadd", t)]
    if any(i["done"] for i in items):
        tools.append(b("🧹 حذف تیک‌خورده‌ها", "chkclean", t))
    return kb(rows + [tools, [b("« بازگشت", "open", t)]])


# ================================================================== lists ====

MINE = "id IN (SELECT task_id FROM v2_assignees WHERE user_id = :uid)"
NOBODY = "id NOT IN (SELECT task_id FROM v2_assignees)"
SHARED = "private = 0"  # everything except personal tasks; "mine" has them, because only their owner opens it
LISTS = {
    "mine": ("🙋 <b>تسک‌های من</b>", f"status IN ('todo','doing') AND {MINE}",
             "status, priority, COALESCE(due_date,'9999'), id"),
    "minedone": ("🏁 <b>انجام‌شده‌های من</b>", f"status = 'done' AND {MINE}", "completed_at DESC"),
    "todo": ("📋 <b>Todo</b>", f"status = 'todo' AND {SHARED}", "priority, COALESCE(due_date,'9999'), id"),
    "doing": ("🔄 <b>Doing</b>", f"status = 'doing' AND {SHARED}", "priority, COALESCE(due_date,'9999'), id"),
    "done": ("✅ <b>Done</b>", f"status = 'done' AND {SHARED}", "completed_at DESC"),
    "overdue": ("⚠️ <b>عقب‌افتاده</b>", f"status IN ('todo','doing') AND due_date < :today AND {SHARED}",
                "due_date, priority, id"),
    "free": ("🆓 <b>بدون مسئول</b>", f"status IN ('todo','doing') AND {NOBODY} AND {SHARED}", "priority, id"),
}


def short_due(task):
    if not task["due_date"] or task["status"] == "done":
        return ""
    delta = (date.fromisoformat(task["due_date"]) - today()).days
    if delta < 0:
        return f" ⚠️{fa(-delta)} روز تأخیر"
    return " ⏳امروز" if delta == 0 else f" 📅{fa(delta)} روز"


def list_view(name, page, user):
    params = {"today": today().isoformat(), "uid": user["user_id"]}
    home = B("« منو", callback_data="m:home")
    back = [home]
    if name in LISTS:
        title, where, order = LISTS[name]
        if name == "mine":
            back = [B("🏁 انجام‌شده‌ها", callback_data="m:list:minedone:0"), home]
        elif name == "minedone":
            back = [B("« تسک‌های من", callback_data="m:list:mine:0")]
        else:
            back = [B("« همه تسک‌ها", callback_data="m:all")]
    else:  # "u<id>": open tasks of one person, from the admin panel
        params["uid"] = int(name[1:])
        _, where, order = LISTS["mine"]
        where += f" AND {SHARED}"
        title = f"📋 تسک‌های <b>{person(params['uid'], link=False)}</b>"
        back = [B("« کاربر", callback_data=f"u:view:{params['uid']}")]
    total = db.q_one(f"SELECT COUNT(*) AS n FROM v2_tasks WHERE {where}", params)["n"]
    page = max(0, min(page, (total - 1) // PAGE)) if total else 0
    tasks = db.q_all(f"SELECT * FROM v2_tasks WHERE {where} ORDER BY {order} LIMIT {PAGE} OFFSET {page * PAGE}",
                     params)
    rows = []
    for task in tasks:
        icon = "🔄" if task["status"] == "doing" else PRIORITIES[task["priority"]][0]
        who = ""
        chosen = [] if name.startswith("mine") else db.assignees(task["id"])
        if chosen:
            who = f" · {chosen[0]['name'][:12]}" + (f" +{fa(len(chosen) - 1)}" if len(chosen) > 1 else "")
        rows.append([b(f"{'🔒' if task['private'] else ''}{icon} {task['title'][:32]}{who}{short_due(task)}", "open", task["id"])])
    nav = []
    if page:
        nav.append(B("→ قبلی", callback_data=f"m:list:{name}:{page - 1}"))
    if (page + 1) * PAGE < total:
        nav.append(B("بعدی ←", callback_data=f"m:list:{name}:{page + 1}"))
    rows += [nav, back]
    hint = "روی هر تسک بزن تا باز بشه." if total else "🎉 چیزی نیست!"
    return f"{title} · {fa(total)}\n{SEP}\n{hint}", kb(rows)


def home_view(user):
    n = db.counts(user["user_id"], personal=True)
    rows = [
        [B(f"🙋 تسک‌های من ({fa(n['todo'] + n['doing'])})", callback_data="m:list:mine:0")],
        [B("➕ تسک جدید", callback_data="m:new"), B("🔒 تسک شخصی", callback_data="m:newp")],
        [B("📋 همه تسک‌ها", callback_data="m:all"), B("📊 وضعیت تیم", callback_data="m:team")],
    ]
    if is_admin(user):
        rows.append([B("👑 پنل ادمین", callback_data="u:panel")])
    return personal_report(user, "👋 سلام"), kb(rows)


def all_view():
    c = db.counts()
    free = db.q_one(f"SELECT COUNT(*) AS n FROM v2_tasks WHERE {LISTS['free'][1]}")["n"]

    def item(label, name, n=None):
        return B(label + (f" ({fa(n)})" if n is not None else ""), callback_data=f"m:list:{name}:0")

    return "📋 <b>همه تسک‌ها</b>\nکدوم رو ببینیم؟", kb([
        [item("📋 Todo", "todo", c["todo"]), item("🔄 Doing", "doing", c["doing"])],
        [item("⚠️ عقب‌افتاده", "overdue", c["overdue"]), item("🆓 بدون مسئول", "free", free)],
        [item("✅ Done", "done")], [B("« منو", callback_data="m:home")]])


# ================================================================ reports ====

def personal_report(user, greeting):
    c = db.counts(user["user_id"], personal=True)
    lines = [f"{greeting} <b>{esc(user['name'])}</b> · {fmt_jdate(today())}", SEP]
    if c["today_total"]:
        lines += [f"🎯 امروز <b>{fa(c['today_total'])}</b> تسک داری، <b>{fa(c['done_today'])}</b> تا انجام شده",
                  f"{progress_bar(c['done_today'], c['today_total'])} "
                  f"{fa(round(100 * c['done_today'] / c['today_total']))}٪"]
    else:
        lines.append("🎯 برای امروز تسکی نداری")
    lines += ["", f"\u200f📋 Todo: <b>{fa(c['todo'])}</b> \u200f· 🔄 Doing: <b>{fa(c['doing'])}</b>"]
    if c["due_today"]:
        lines.append(f"⏳ مهلت امروز: <b>{fa(c['due_today'])}</b>")
    if c["overdue"]:
        lines.append(f"⚠️ عقب‌افتاده: <b>{fa(c['overdue'])}</b>")
    return "\n".join(lines)


def team_report(title="📊 <b>وضعیت تیم</b>"):
    c = db.counts()
    free = db.q_one(f"SELECT COUNT(*) AS n FROM v2_tasks WHERE status = 'todo' AND {NOBODY}")["n"]
    lines = [
        f"{title} · {fmt_jdate(today())}", SEP,
        f"\u200f📋 Todo: <b>{fa(c['todo'])}</b> \u200f· 🔄 Doing: <b>{fa(c['doing'])}</b>",
        f"✅ انجام‌شده امروز: <b>{fa(c['done_today'])}</b>",
        f"⏳ مهلت امروز: <b>{fa(c['due_today'])}</b> · ⚠️ عقب‌افتاده: <b>{fa(c['overdue'])}</b>",
    ]
    if free:
        lines.append(f"🆓 بدون مسئول: <b>{fa(free)}</b>")
    people = []
    for user in db.active_users()[:50]:
        u = db.counts(user["user_id"])
        if u["todo"] or u["doing"] or u["done_today"]:
            late = f" · ⚠️ {fa(u['overdue'])}" if u["overdue"] else ""
            people.append(f"👤 {esc(user['name'][:40])}: ✅ {fa(u['done_today'])} · باز {fa(u['todo'] + u['doing'])}{late}")
    return "\n".join(lines + ([""] + people if people else []))


# ============================================================== quick add ====

CHECK_RE = re.compile(r"^\s*(?:[-*•]|\[\s?\])\s+(.+)$")
DATE_RE = re.compile(r"[\d۰-۹]{1,4}[/\-][\d۰-۹]{1,2}([/\-][\d۰-۹]{1,2})?|\+[\d۰-۹]{1,3}")


MENTION_RE = re.compile(r"(?<![\w@/.])@(\w+)")
BETWEEN_TAGS_RE = re.compile(r"([@#][\w\u200c]+)(?:\s*[،,]\s*|\s+و\s+)(?=[@#])")


def unknown_mentions(text):
    """@usernames in a text that belong to no active user."""
    return [f"@{name}" for name in dict.fromkeys(MENTION_RE.findall(text)) if not db.user_by_username(name)]


def parse_quick_add(text):
    """First line = title, "- item" lines = checklist, other lines = description.

    #priority, #due, dates, @user and #name are picked up from the first line and from
    later lines that consist only of such tags. A #priority or #due inside a sentence of the
    description counts too (the sentence stays as it is), and so does @user; a #name there is
    only a mention. Tags may be separated by "و" or a comma.
    """
    data = {"priority": 3, "due_date": None, "assignee_ids": []}
    in_text = []

    def take(word):
        word = word.rstrip("،,؛:.") if word.startswith(("#", "@")) else word
        bare = word.lstrip("#").lower()
        if word.startswith("#") and bare in PRIORITY_TAGS:
            data["priority"] = PRIORITY_TAGS[bare]
        elif word.startswith("#") and bare in DUE_TAGS:
            data["due_date"] = (today() + timedelta(days=DUE_TAGS[bare])).isoformat()
        elif word.startswith("#") and bare in PRIVATE_TAGS:
            pass  # counted below, wherever it is written
        elif word.startswith("@") and db.user_by_username(word):
            data["assignee_ids"].append(db.user_by_username(word)["user_id"])
        elif word.startswith("#") and db.user_by_name(word[1:]):
            data["assignee_ids"].append(db.user_by_name(word[1:])["user_id"])
        elif DATE_RE.fullmatch(word) and parse_date(word):
            data["due_date"] = parse_date(word).isoformat()
        else:
            return False
        return True

    first, *others = text.strip().splitlines() or [""]
    title = " ".join(w for w in BETWEEN_TAGS_RE.sub(r"\1 ", first).split() if not take(w))
    checklist, desc = [], []
    for line in others:
        item = CHECK_RE.match(line)
        words = BETWEEN_TAGS_RE.sub(r"\1 ", line).split()
        if item:
            checklist.append(item.group(1).strip()[:MAX_ITEM])
        elif words and all(w.startswith(("#", "@")) or DATE_RE.fullmatch(w) for w in words):
            rest = [w for w in words if not take(w)]
            if rest:
                desc.append(" ".join(rest))
        else:
            desc.append(line)
            in_text += [tag.lower() for tag in HASHTAG_RE.findall(line)]
            found = [db.user_by_username(name) for name in MENTION_RE.findall(line)]
            data["assignee_ids"] += [u["user_id"] for u in found if u]
    explicit = dict(data)
    for tag in in_text:  # tags outside a sentence win
        if tag in PRIORITY_TAGS and explicit["priority"] == 3:
            data["priority"] = PRIORITY_TAGS[tag]
        elif tag in DUE_TAGS and not explicit["due_date"]:
            data["due_date"] = (today() + timedelta(days=DUE_TAGS[tag])).isoformat()
    data["private"] = any(tag.lower() in PRIVATE_TAGS for tag in HASHTAG_RE.findall(text))
    if len(title) > MAX_TITLE:  # a long first line continues in the description
        cut = title.rfind(" ", MAX_TITLE // 2, MAX_TITLE)
        cut = cut if cut > 0 else MAX_TITLE
        desc.insert(0, title[cut:].strip())
        title = title[:cut]
    data.update(title=title, description="\n".join(desc).strip()[:MAX_DESC] or None, checklist=checklist[:MAX_ITEMS])
    return data
