"""Everything that is rendered: task cards, lists, reports and their keyboards."""

import re
from datetime import date, timedelta

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup

import db
from util import (
    DUE_TAGS, esc, fa, fmt_duration, fmt_jdate, fmt_jdt, parse_date, progress_bar, to_local, today, visible_len,
)

STATUS_LABEL = {"todo": "📋 Todo", "doing": "🔄 Doing", "done": "✅ Done", "deleted": "🗑 حذف‌شده"}
PRIORITIES = {1: ("🔴", "فوری"), 2: ("🟠", "بالا"), 3: ("🟡", "متوسط"), 4: ("🟢", "کم")}
PRIORITY_TAGS = {
    "فوری": 1, "urgent": 1, "بالا": 2, "مهم": 2, "high": 2,
    "متوسط": 3, "medium": 3, "کم": 4, "low": 4,
}
MAX_TITLE, MAX_DESC, MAX_ITEM, MAX_ITEMS, MAX_NOTE = 200, 4000, 100, 20, 300
TG_TEXT = 4096
PAGE = 8
SEP = "━━━━━━━━━━━━━━"


def kb(rows):
    return InlineKeyboardMarkup([row for row in rows if row])


def person(user_id, link=True):
    if user_id == 0:  # changes made in the web panel
        return "پنل وب"
    user = db.get_user(user_id) if user_id else None
    if not user:
        return "—"
    name = esc(user["name"])
    return f'<a href="tg://user?id={user_id}">{name}</a>' if link else name


def is_admin(user):
    return user["role"] == "admin"


def can_manage(task, user):
    return is_admin(user) or task["assignee_id"] == user["user_id"]


def can_assign(task, user):
    """The creator may also pick someone while the task has no assignee yet."""
    return can_manage(task, user) or (task["assignee_id"] is None and task["creator_id"] == user["user_id"])


# ================================================================== cards ====

def due_label(task):
    due = date.fromisoformat(task["due_date"])
    label = fmt_jdate(due)
    if task["status"] == "done":
        late = to_local(task["completed_at"]).date() > due
        return label + (" · 🐢 با تأخیر" if late else " · 👌 به‌موقع")
    if task["status"] == "deleted":
        return label
    delta = (due - today()).days
    if delta < 0:
        return f"{label} · ⚠️ <b>{fa(-delta)} روز گذشته</b>"
    return label + " · " + {0: "⏳ <b>امروز</b>", 1: "فردا"}.get(delta, f"{fa(delta)} روز مانده")


def card_text(task):
    """HTML of a task card."""
    tid, status = task["id"], task["status"]
    checklist = db.q_all("SELECT * FROM v2_checklist WHERE task_id = ? ORDER BY id", (tid,))
    notes = db.q_all("SELECT * FROM v2_notes WHERE task_id = ? ORDER BY id DESC", (tid,))
    files = db.q_one("SELECT COUNT(*) AS n FROM v2_files WHERE task_id = ?", (tid,))["n"]

    title = f"<b>{esc(task['title'])}</b>"
    if status == "done":
        title = f"✅ <s>{title}</s>"
    elif status == "deleted":
        title = f"🗑 <s>{title}</s>"

    tail = []
    if checklist:
        done = sum(1 for i in checklist if i["done"])
        tail += ["", f"{progress_bar(done, len(checklist))} {fa(done)}/{fa(len(checklist))}"]
        tail += [f"✅ <s>{esc(i['text'])}</s>" if i["done"] else f"⬜ {esc(i['text'])}" for i in checklist]
    icon, name = PRIORITIES[task["priority"]]
    tail += ["", f"{icon} {name}"]
    if task["due_date"]:
        tail.append(f"📅 {due_label(task)}")
    tail.append(f"👤 {person(task['assignee_id'])}" if task["assignee_id"] else "👤 بدون مسئول")
    line = STATUS_LABEL[status]
    if status == "done":
        line += f" · {fmt_jdt(task['completed_at'])}"
        if task["started_at"]:
            line += f" · ⏱ {fmt_duration(task['started_at'], task['completed_at'])}"
    tail.append(line)
    if files or notes:
        tail.append("")
    if files:
        tail.append(f"📎 {fa(files)} پیوست")
    for note in notes[:3][::-1]:
        text = note["text"][:120] + ("…" if len(note["text"]) > 120 else "")
        tail.append(f"💬 {person(note['user_id'], link=False)}: {esc(text)}")
    tail += ["", f"<code>#{tid}</code> · ثبت: {person(task['creator_id'], link=False)} · {fmt_jdt(task['created_at'])}"]

    desc = task["description"]
    if not desc:
        return "\n".join([title] + tail)
    room = TG_TEXT - visible_len("\n".join([title, "", ""] + tail))
    if visible_len(esc(desc)) > room:
        short = desc[:max(room - 1, 0)]
        while short and visible_len(esc(short)) > room - 1:
            short = short[:-20]
        desc = short + "…"
    return "\n".join([title, "", esc(desc)] + tail)


def b(label, action, tid, *args):
    return B(label, callback_data=":".join(["t", action, str(tid), *map(str, args)]))


def status_row(task):
    t = task["id"]
    if task["status"] == "todo":
        row = [b("▶️ انجام میدم", "start", t)]
        return row + [b("✅ انجام شد", "done", t)] if task["assignee_id"] else row
    if task["status"] == "doing":
        return [b("✅ انجام شد", "done", t), b("↩️ برگشت به Todo", "back", t)]
    return [b("🔄 بازگشایی", "reopen", t)]


def team_kb(task, bot_username):
    """Buttons on the shared card; the rest of the management happens in private chat."""
    t = task["id"]
    more = [B("⚙️ مدیریت و جزئیات", url=f"https://t.me/{bot_username}?start=t{t}")]
    assign = [b("👤 تعیین مسئول", "asg", t)] if task["status"] != "done" and not task["assignee_id"] else []
    return kb([status_row(task), assign, more])


def private_kb(task, user):
    """Card buttons in private chat, limited to what this user may do."""
    t, rows = task["id"], []
    if task["status"] == "deleted":
        return kb([[B("« منو", callback_data="m:home")]])
    if can_manage(task, user) or task["assignee_id"] is None:
        rows.append(status_row(task))
    if task["status"] != "done" and task["assignee_id"] is None and can_assign(task, user):
        rows.append([b("👤 تعیین مسئول", "asg", t)])
    tools = [b("💬 یادداشت / فایل", "note", t)]
    if can_manage(task, user) and (task["status"] != "done" or is_admin(user)):
        tools.insert(0, b("✏️ ویرایش", "edit", t))
    rows.append(tools)
    reading = []
    if db.q_one("SELECT id FROM v2_files WHERE task_id = ? LIMIT 1", (t,)):
        reading.append(b("📎 پیوست‌ها", "files", t))
    if task["description"] and esc(task["description"]) not in card_text(task):
        reading.append(b("📄 متن کامل", "full", t))
    rows.append(reading)
    return kb(rows + [[B("« تسک‌های من", callback_data="m:list:mine:0"), B("🏠 منو", callback_data="m:home")]])


def edit_kb(task, user):
    t, rows = task["id"], []
    if task["status"] != "done":
        rows = [
            [b("👤 مسئول", "asg", t), b("📅 مهلت", "due", t), b("🔺 اولویت", "pri", t)],
            [b("✏️ عنوان", "title", t), b("📝 توضیحات", "desc", t), b("☑️ چک‌لیست", "chk", t)],
        ]
    if is_admin(user):
        rows.append([b("🗑 حذف تسک", "del", t)])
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
    """Team members two per row; in private chat the user comes first as "me"."""
    people = sorted(db.active_users()[:90], key=lambda u: u["user_id"] != me)
    buttons = [b(("✓ " if u["user_id"] == task["assignee_id"] else "")
                 + ("🙋 خودم" if u["user_id"] == me else u["name"][:24]), action, task["id"], u["user_id"])
               for u in people]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def assign_kb(task, me=None):
    return kb(assign_buttons(task, "setasg", me) + [[b("« بازگشت", "open", task["id"])]])


def wizard_view(task, user):
    """What to show after creating a task: the next open question, all in the same message."""
    t, text = task["id"], card_text(task)

    def ask(question):
        # drop the card if both do not fit in one message
        full = f"{text}\n\n👇 <b>{question}</b>"
        return full if visible_len(full) <= TG_TEXT else f"<b>{esc(task['title'])}</b>\n\n👇 <b>{question}</b>"

    if task["assignee_id"] is None:
        return ask("مسئول این تسک کیه؟"), kb(assign_buttons(task, "wasg", user["user_id"])
                                              + [[b("⏭ فعلاً بدون مسئول", "wasg", t, "none")]])
    if task["due_date"] is None:
        return ask("مهلتش تا کیه؟"), kb(due_buttons(t, "wdue") + [[b("⏭ بدون مهلت", "wdue", t, "none")]])
    return text, private_kb(task, user)


def checklist_kb(task):
    t = task["id"]
    items = db.q_all("SELECT * FROM v2_checklist WHERE task_id = ? ORDER BY id", (t,))
    rows = [[b(("✅ " if i["done"] else "⬜ ") + i["text"][:40], "chktog", t, i["id"])] for i in items]
    tools = [b("➕ افزودن", "chkadd", t)]
    if any(i["done"] for i in items):
        tools.append(b("🧹 حذف تیک‌خورده‌ها", "chkclean", t))
    return kb(rows + [tools, [b("« بازگشت", "open", t)]])


# ================================================================== lists ====

LISTS = {
    "mine": ("🙋 <b>تسک‌های من</b>", "status IN ('todo','doing') AND assignee_id = :uid",
             "status, priority, COALESCE(due_date,'9999'), id"),
    "minedone": ("🏁 <b>انجام‌شده‌های من</b>", "status = 'done' AND assignee_id = :uid", "completed_at DESC"),
    "todo": ("📋 <b>Todo</b>", "status = 'todo'", "priority, COALESCE(due_date,'9999'), id"),
    "doing": ("🔄 <b>Doing</b>", "status = 'doing'", "priority, COALESCE(due_date,'9999'), id"),
    "done": ("✅ <b>Done</b>", "status = 'done'", "completed_at DESC"),
    "overdue": ("⚠️ <b>عقب‌افتاده</b>", "status IN ('todo','doing') AND due_date < :today", "due_date, priority, id"),
    "free": ("🆓 <b>بدون مسئول</b>", "status IN ('todo','doing') AND assignee_id IS NULL", "priority, id"),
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
        if not name.startswith("mine") and task["assignee_id"]:
            who = f" · {db.get_user(task['assignee_id'])['name'][:12]}"
        rows.append([b(f"{icon} {task['title'][:32]}{who}{short_due(task)}", "open", task["id"])])
    nav = []
    if page:
        nav.append(B("→ قبلی", callback_data=f"m:list:{name}:{page - 1}"))
    if (page + 1) * PAGE < total:
        nav.append(B("بعدی ←", callback_data=f"m:list:{name}:{page + 1}"))
    rows += [nav, back]
    hint = "روی هر تسک بزن تا باز بشه." if total else "🎉 چیزی نیست!"
    return f"{title} · {fa(total)}\n{SEP}\n{hint}", kb(rows)


def home_view(user):
    n = db.counts(user["user_id"])
    rows = [
        [B(f"🙋 تسک‌های من ({fa(n['todo'] + n['doing'])})", callback_data="m:list:mine:0")],
        [B("➕ تسک جدید", callback_data="m:new")],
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
    c = db.counts(user["user_id"])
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
    free = db.q_one("SELECT COUNT(*) AS n FROM v2_tasks WHERE status = 'todo' AND assignee_id IS NULL")["n"]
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


def parse_quick_add(text):
    """First line = title, "- item" lines = checklist, other lines = description.

    #priority, #due, dates and @user are picked up from the first line and from
    later lines that consist only of such tags.
    """
    data = {"priority": 3, "due_date": None, "assignee_id": None}

    def take(word):
        bare = word.lstrip("#").lower()
        if word.startswith("#") and bare in PRIORITY_TAGS:
            data["priority"] = PRIORITY_TAGS[bare]
        elif word.startswith("#") and bare in DUE_TAGS:
            data["due_date"] = (today() + timedelta(days=DUE_TAGS[bare])).isoformat()
        elif word.startswith("@") and db.user_by_username(word):
            data["assignee_id"] = db.user_by_username(word)["user_id"]
        elif DATE_RE.fullmatch(word) and parse_date(word):
            data["due_date"] = parse_date(word).isoformat()
        else:
            return False
        return True

    first, *others = text.strip().splitlines() or [""]
    title = " ".join(w for w in first.split() if not take(w))
    checklist, desc = [], []
    for line in others:
        item = CHECK_RE.match(line)
        words = line.split()
        if item:
            checklist.append(item.group(1).strip()[:MAX_ITEM])
        elif words and all(w.startswith(("#", "@")) or DATE_RE.fullmatch(w) for w in words):
            rest = [w for w in words if not take(w)]
            if rest:
                desc.append(" ".join(rest))
        else:
            desc.append(line)
    if len(title) > MAX_TITLE:  # a long first line continues in the description
        cut = title.rfind(" ", MAX_TITLE // 2, MAX_TITLE)
        cut = cut if cut > 0 else MAX_TITLE
        desc.insert(0, title[cut:].strip())
        title = title[:cut]
    data.update(title=title, description="\n".join(desc).strip()[:MAX_DESC] or None, checklist=checklist[:MAX_ITEMS])
    return data
