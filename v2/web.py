"""Web admin panel. Runs inside the bot process, so every change reaches Telegram immediately."""

import asyncio
import hmac
import logging
import os
import secrets
import time
from datetime import date
from html import escape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from aiohttp import web

import cards
import db
from util import EN_DIGITS, fa, fmt_jdate, parse_date, today

logger = logging.getLogger("taskbot.web")

PASSWORD = os.environ.get("PANEL_PASSWORD", "")
HOST = os.environ.get("PANEL_HOST") or "127.0.0.1"
PORT = int(os.environ.get("PANEL_PORT") or 8080) if HOST != "0.0.0.0" else 8080  # fixed inside Docker
SESSION_SECONDS = 24 * 3600
PANEL = {"user_id": 0}  # actor recorded for changes made here
PAGE = 30
BOARD_LIMIT = 15  # cards per board column
CTX = web.AppKey("ctx", object)
BOT = web.AppKey("bot", object)
SESSIONS = web.AppKey("sessions", dict)
LOGIN_LOCK = web.AppKey("login_lock", asyncio.Lock)
_runner = None

FILTERS = {"board": "برد", "overdue": "عقب‌افتاده", "free": "بدون مسئول", "todo": "Todo", "doing": "Doing", "done": "Done",
           "personal": "🔒 شخصی"}
# users' own tasks: shown here only, read-only, and counted nowhere else
PERSONAL = ("", "private = 1 AND status <> 'deleted'", "creator_id, status DESC, priority, id")
STAGES = {"todo": "Todo", "doing": "Doing", "done": "Done"}
STEPS = {"todo": [("start", "شروع"), ("done", "انجام شد")],
         "doing": [("done", "انجام شد"), ("back", "برگشت به Todo")], "done": [("reopen", "بازگشایی")]}

STATIC = Path(__file__).with_name("static")
CSS_VERSION = int((STATIC / "panel.css").stat().st_mtime)
ICONS = {
    "logo": '<path d="M12 3 4 7v10l8 4 8-4V7z"/><path d="m8.5 12 2.5 2.5 4.5-5"/>',
    "home": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/>'
            '<rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "tasks": '<rect x="3" y="4" width="5" height="16" rx="1.5"/><rect x="10" y="4" width="5" height="11" rx="1.5"/>'
             '<rect x="17" y="4" width="4" height="7" rx="1.5"/>',
    "users": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.5-4 3-6 6.500-6s6 2 6.500 6"/><path d="M16 5a3.500 3.500 0 0 1 0 6.500M18 14.500c2 .8 3.200 2.700 3.500 5.500"/>',
    "exit": '<path d="M14 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h8"/><path d="m17 8 4 4-4 4M21 12H10"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "send": '<path d="M21 3 10 14M21 3l-7 18-4-7-7-4z"/>',
    "sync": '<path d="M20 11A8 8 0 0 0 5.500 7L3 9.500M3 4v5.500h5.500M4 13a8 8 0 0 0 14.500 4l2.500-2.500M21 20v-5.500h-5.500"/>',
}


def e(value):
    return escape(str(value if value is not None else ""), quote=True)


def icon(name):
    return f'<svg viewBox="0 0 24 24" aria-hidden="true">{ICONS[name]}</svg>'


def avatar(user_id, small=False):
    size = " s" if small else ""
    user = db.get_user(user_id) if user_id else None
    if not user:
        return f'<span class="avatar none{size}" aria-hidden="true">؟</span>'
    return f'<span class="avatar c{user_id % 4}{size}" aria-hidden="true">{e(user["name"][:1])}</span>'


def ltr(text):
    """Commands, ids and @names keep their order inside Persian text."""
    return f'<bdi dir="ltr">{e(text)}</bdi>'


def due_badge(task):
    if not task["due_date"] or task["status"] == "done":
        return ""
    delta = (date.fromisoformat(task["due_date"]) - today()).days
    if delta < 0:
        return f'<span class="badge bad">{fa(-delta)} روز تأخیر</span>'
    label = {0: "مهلت: امروز", 1: "مهلت: فردا"}.get(delta, f"{fa(delta)} روز مانده")
    return f'<span class="badge {"todo" if delta == 0 else ""}">{label}</span>'


def bar(part, total):
    return f'<div class="bar"><i style="width:{round(100 * part / total) if total else 0}%"></i></div>'


def document(title, content):
    return web.Response(content_type="text/html", text=(
        '<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{e(title)} · پنل تسک</title><link rel="stylesheet" href="/static/panel.css?v={CSS_VERSION}">'
        f"</head><body>{content}</body></html>"))


def page(title, body, request, active, side=""):
    """Signed-in layout: navigation, page title (side = what sits next to it), content."""
    pending = db.q_one("SELECT COUNT(*) AS n FROM v2_users WHERE status = 'pending'")["n"]
    links = ""
    for key, url, label in (("home", "/", "داشبورد"), ("tasks", "/tasks", "تسک‌ها"), ("users", "/users", "کاربران")):
        badge = f'<span class="badge todo">{fa(pending)}</span>' if key == "users" and pending else ""
        current = ' class="on" aria-current="page"' if key == active else ""
        links += f'<a href="{url}"{current}>{icon(key)}{label}{badge}</a>'
    msg = request.query.get("msg")
    toast = f'<div class="toast" role="status">{e(msg)}</div>' if msg else ""
    return document(title, f"""<div class="shell"><nav class="side"><div class="brand">{icon("logo")}تسک منیجر</div>{links}
        <form method="post" action="/logout"><button>{icon("exit")}خروج</button></form></nav>
        <main><div class="head"><h1>{e(title)}</h1>{side}</div>{toast}{body}</main></div>""")


def back(path, msg):
    return web.HTTPSeeOther(f"{path}{'&' if '?' in path else '?'}msg={quote(msg)}")


def options(pairs, selected=None):
    return "".join(f'<option value="{e(v)}"{" selected" if str(v) == str(selected) else ""}>{e(label)}</option>'
                   for v, label in pairs)


# ================================================================ security ====

@web.middleware
async def guard(request, handler):
    if request.method == "POST":
        origin = request.headers.get("Origin", "")
        if urlsplit(origin).netloc != request.host:  # a form on another site
            raise web.HTTPForbidden(text="Bad origin")
    if request.path != "/login" and not request.path.startswith("/static/"):
        expires = request.app[SESSIONS].get(request.cookies.get("panel", ""), 0)
        if expires < time.time():
            raise web.HTTPSeeOther("/login")
    return await handler(request)


async def headers(request, response):
    response.headers.update({
        "Content-Security-Policy": "default-src 'none'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
                                   "form-action 'self'; "
                                   "frame-ancestors 'none'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
        "Cache-Control": "max-age=86400" if request.path.startswith("/static/") else "no-store"})


async def login_page(request, error=""):
    alert = f'<p class="error" role="alert">{e(error)}</p>' if error else ""
    return document("ورود", f"""<div class="login"><div class="panel"><div class="brand">{icon("logo")}تسک منیجر</div>
        <form method="post" action="/login"><label>رمز پنل<input type="password" name="password"
        autocomplete="current-password" required autofocus></label>{alert}
        <button class="btn main">ورود</button></form></div></div>""")


async def login(request):
    given = str((await request.post()).get("password", ""))
    async with request.app[LOGIN_LOCK]:  # one attempt at a time, and a wrong one costs a second
        if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
            logger.warning("Wrong panel password from %s", request.remote)
            await asyncio.sleep(1)
            return await login_page(request, "رمز اشتباهه.")
    sessions, now = request.app[SESSIONS], time.time()
    for old in [k for k, expires in sessions.items() if expires < now]:
        del sessions[old]
    token = secrets.token_urlsafe(32)
    sessions[token] = now + SESSION_SECONDS
    response = web.HTTPSeeOther("/")
    response.set_cookie("panel", token, max_age=SESSION_SECONDS, httponly=True, samesite="Strict",
                        secure=urlsplit(request.headers["Origin"]).scheme == "https")
    return response


async def logout(request):
    request.app[SESSIONS].pop(request.cookies.get("panel", ""), None)
    return web.HTTPSeeOther("/login")


# =============================================================== dashboard ====

async def home(request):
    c = db.counts()
    bot, tg = request.app[BOT], request.app[CTX].bot
    team, archive = await asyncio.gather(bot.group_link(tg, "team_chat", "topic_todo"),
                                         bot.group_link(tg, "log_chat", "topic_log"))
    stats = "".join(f'<a href="/tasks?f={key}" class="{css}">{label}<b class="num">{fa(n)}</b></a>'
                    for key, label, n, css in (
                        ("todo", "Todo", c["todo"], ""), ("doing", "Doing", c["doing"], ""),
                        ("board", "مهلت امروز", c["due_today"], ""),
                        ("overdue", "عقب‌افتاده", c["overdue"], "alert" if c["overdue"] else "")))
    people = ""
    for user in db.active_users():
        u = db.counts(user["user_id"])
        late = f'<span class="badge bad">{fa(u["overdue"])} عقب‌افتاده</span>' if u["overdue"] else ""
        today_line = (f"امروز {fa(u['done_today'])} از {fa(u['today_total'])} انجام شده" if u["today_total"]
                      else "برای امروز تسکی نداره")
        people += f"""<div class="row">{avatar(user["user_id"])}<div class="grow"><b>{e(user["name"])}</b>
            <div class="muted">{today_line}</div></div>
            {bar(u["done_today"], u["today_total"])}{late}<span class="badge">{fa(u["todo"] + u["doing"])} باز</span></div>"""
    groups = "".join(f"""<div class="row"><div class="grow"><b>{name}</b><div class="muted">{hint}</div></div>
        <span>{f"<bdi>{link}</bdi>" if link else f"وصل نیست؛ توی گروه {ltr(command)} بزن"}</span></div>""" for name, hint, link, command in (
            ("گروه تیم", "محل مدیریت تسک‌ها", team, "/setup_team"),
            ("گروه آرشیو", "فقط لیست تسک‌ها", archive, "/setup_archive")))
    return page("داشبورد", f"""<div class="stack"><section class="panel today"><div>
        <div class="muted">انجام‌شده امروز</div><div class="big num">{fa(c["done_today"])}
        <span class="muted">از {fa(c["today_total"])} تسک</span></div>{bar(c["done_today"], c["today_total"])}</div>
        <div class="stats">{stats}</div></section>
        <div class="cols"><section class="panel"><h2>افراد</h2>
        {people or '<p class="empty">هنوز کاربری نیست. از صفحه کاربران اضافه کن.</p>'}</section>
        <section class="panel"><h2>گروه‌ها</h2>{groups}<form method="post" action="/run" class="acts">
        <button class="btn" name="do" value="digest">{icon("send")}ارسال گزارش</button>
        <button class="btn" name="do" value="sync">{icon("sync")}همگام‌سازی کارت‌ها</button></form></section></div></div>""",
                request, "home", f'<span class="muted">{fmt_jdate(today())}</span>')


async def run(request):
    bot, ctx = request.app[BOT], request.app[CTX]
    if (await request.post()).get("do") == "digest":
        ctx.application.create_task(bot.send_digest(ctx.bot))
        raise back("/", "گزارش داره ارسال میشه.")
    ctx.application.create_task(bot.sync_all(ctx.bot, "'todo','doing'"))
    raise back("/", "همگام‌سازی شروع شد.")


# =================================================================== users ====

async def users(request):
    bot, rows = request.app[BOT], ""
    everyone = db.q_all("SELECT * FROM v2_users ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 "
                        "ELSE 2 END, role, name")
    for u in everyone:
        uid, active = u["user_id"], u["status"] == "active"
        state = {"pending": ("todo", "منتظر تأیید"), "blocked": ("bad", "بدون دسترسی")}.get(
            u["status"], ("brand-b", "ادمین") if cards.is_admin(u) else ("", "عضو"))
        buttons = []
        if uid in bot.ADMIN_IDS and active:
            state = ("brand-b", "ادمین ثابت")
        else:
            if not active or cards.is_admin(u):
                buttons.append(("member", "تبدیل به عضو" if active else "تأیید به عنوان عضو", "" if active else "main"))
            if not active or not cards.is_admin(u):
                buttons.append(("admin", "ادمین کن", ""))
            if u["status"] != "blocked":
                buttons.append(("block", "حذف دسترسی" if active else "رد", "danger"))
        forms = "".join(f'<button name="do" value="{a}" class="btn {css}">{label}</button>' for a, label, css in buttons)
        at = f"@{u['username']} · " if u["username"] else ""
        rows += f"""<div class="row">{avatar(uid)}<div class="grow"><b>{cards.person(uid)}</b>
            <div class="muted num">{ltr(f"{at}{uid}")}</div></div><span class="badge {state[0]}">{state[1]}</span>
            <form method="post" action="/users/{uid}" class="acts">{forms}</form>
            <details class="rename"><summary>تغییر اسم</summary><form method="post" action="/users/{uid}" class="form">
            <label>اسم توی تسک‌ها<input name="name" maxlength="60" value="{e(u["name"])}"
            placeholder="خالی = اسم تلگرامش"></label>
            <button class="btn main" name="do" value="rename">ذخیره</button></form></details></div>"""
    return page("کاربران", f"""<div class="stack"><section class="panel"><h2>افزودن کاربر</h2>
        <form method="post" action="/users" class="form">
        <label>آیدی عددی<input name="user_id" inputmode="numeric" pattern="[0-9]+" dir="ltr" required></label>
        <label>نام<input name="name" maxlength="60" required></label>
        <label>نقش<select name="role">{options([("member", "عضو"), ("admin", "ادمین")])}</select></label>
        <button class="btn main">{icon("plus")}افزودن</button></form>
        <p class="muted">اسمی که اینجا می‌ذاری توی تسک‌ها میاد و با {ltr("#")}اسم میشه توی متن تسک صداش زد (فاصله = {ltr("_")}).
        هر کس آیدیش رو با {ltr("/id")} از بات می‌گیره. برای گرفتن پیام، خودش هم باید یک بار به بات {ltr("/start")} بده.</p>
        </section><section class="panel"><h2>همه کاربران</h2>{rows or '<p class="empty">هنوز کاربری نیست.</p>'}
        </section></div>""", request, "users")


async def add_user(request):
    form = await request.post()
    raw, name, role = form.get("user_id", "").strip(), " ".join(form.get("name", "").split())[:60], form.get("role")
    if not (raw.isascii() and raw.isdigit() and 0 < int(raw) < 2 ** 52) or not name or role not in ("member", "admin"):
        raise back("/users", "آیدی یا نام درست نیست. آیدی فقط عدده.")
    uid = int(raw)
    known = db.get_user(uid)
    if known and known["status"] == "active":
        raise back("/users", "این کاربر از قبل فعاله؛ نقشش رو از لیست عوض کن.")
    if known:
        await request.app[BOT].set_access(request.app[CTX].bot, known, role)
    else:
        db.save_user(uid, "active", role=role)
    problem = await request.app[BOT].rename_user(request.app[CTX], uid, name)
    if problem:
        raise back("/users", f"کاربر {uid} اضافه شد، ولی اسمش ثبت نشد: {problem}")
    raise back("/users", f"{name} اضافه شد.")


async def change_user(request):
    form = await request.post()
    target, action = db.get_user(int(request.match_info["id"])), form.get("do")
    if not target or action not in ("member", "admin", "block", "rename"):
        raise web.HTTPNotFound()
    if action == "rename":
        problem = await request.app[BOT].rename_user(request.app[CTX], target["user_id"], form.get("name", ""))
        raise back("/users", problem or "اسم ثبت شد؛ کارت تسک‌های باز هم به‌روز میشن.")
    if not await request.app[BOT].set_access(request.app[CTX].bot, target, action):
        raise back("/users", "این ادمین ثابته؛ فقط از ADMIN_IDS میشه برش داشت.")
    msg = "ثبت شد."
    c = db.counts(target["user_id"])
    if action == "block" and c["todo"] + c["doing"]:
        msg = f"دسترسی برداشته شد. {fa(c['todo'] + c['doing'])} تسک باز هنوز به اسمشه؛ مسئولشون رو عوض کن."
    raise back("/users", msg)


# =================================================================== tasks ====

def task_fields(task=None):
    chosen = db.assignees(task["id"]) if task else []
    ids = {u["user_id"] for u in chosen}
    people = [u for u in chosen if u["status"] != "active"] + list(db.active_users())  # blocked ones may still hold it
    boxes = "".join(f"""<label class="pick"><input type="checkbox" name="assignee" value="{u["user_id"]}"
        {"checked" if u["user_id"] in ids else ""}>{e(u["name"])}{"" if u["status"] == "active" else " 🚫"}</label>"""
                    for u in people)
    due = fmt_jdate_en(task["due_date"]) if task and task["due_date"] else ""
    return f"""<fieldset><legend>مسئول‌ها</legend>{boxes}</fieldset>
        <label>اولویت<select name="priority">{options([(p, f"{i} {n}") for p, (i, n) in cards.PRIORITIES.items()],
                                                   task["priority"] if task else 3)}</select></label>
        <label>مهلت<input name="due" value="{e(due)}" placeholder="1405/10/25 یا فردا" size="14"></label>"""


def fmt_jdate_en(iso):
    return fmt_jdate(date.fromisoformat(iso)).translate(EN_DIGITS)


def read_fields(form, path, current=()):
    """Validated assignees / priority / due date of a task form."""
    raw, due_text, priority = form.getall("assignee", []), form.get("due", "").strip(), form.get("priority", "")
    chosen = {int(x) for x in raw if x.isascii() and x.isdigit() and len(x) < 17}
    if any(uid not in current and not db.active_user(uid) for uid in chosen):
        raise back(path, "این کاربر فعال نیست.")
    due = parse_date(due_text) if due_text else None
    if due_text and not due:
        raise back(path, "تاریخ رو نفهمیدم. مثال: 1405/10/25 یا +5 یا فردا")
    if priority not in ("1", "2", "3", "4"):
        raise web.HTTPBadRequest()
    return {"assignee_ids": chosen, "priority": int(priority), "due_date": due.isoformat() if due else None}


def task_card(task, name):
    tid, status, path = task["id"], task["status"], f'/tasks/{task["id"]}?f={name}'
    tags = f'<span class="badge pri p{task["priority"]}">{cards.PRIORITIES[task["priority"]][1]}</span>{due_badge(task)}'
    if name not in ("board", *STAGES):
        tags += f'<span class="badge {status}">{STAGES[status]}</span>'
    if task["private"]:
        tags += '<span class="badge">🔒 شخصی</span>'
    steps = "".join(f'<button class="btn {"main" if i == 0 and status != "done" else ""}" name="do" value="{action}">{text}</button>'
                    for i, (action, text) in enumerate(STEPS[status])) if db.assignee_ids(tid) and not task["private"] else ""
    steps = f'<form method="post" action="{path}" class="acts">{steps}</form>' if steps else ""
    edit = f"""<form method="post" action="{path}" class="form">{task_fields(task)}
        <button class="btn main" name="do" value="save">ذخیره</button></form>""" if status != "done" else ""
    desc = f'<p class="muted desc">{cards.rich(task["description"][:400])}</p>' if task["description"] else ""
    who = cards.people(task) or "بدون مسئول"
    faces = "".join(avatar(u["user_id"], small=True) for u in db.assignees(tid)) or avatar(None, small=True)
    tools = "" if task["private"] else f"""<details><summary>{"ویرایش و حذف" if edit else "حذف"}</summary>{edit}
        <form method="post" action="{path}" class="acts"><button class="btn danger" name="do" value="delete">حذف تسک {ltr(f"#{tid}")}</button>
        </form></details>"""
    return f"""<article class="task {"closed" if status == "done" else ""}"><div class="tag-row">{tags}
        <span class="muted num">{ltr(f"#{tid}")}</span></div><h3>{e(task["title"])}</h3>{desc}
        <div class="who">{faces}<span>{who}</span></div>{steps}
        {tools}</article>"""


async def tasks(request):
    name = request.query.get("f", "board")
    name = name if name in FILTERS else "board"
    raw = request.query.get("p", "0")
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 6 else 0

    def find(key, limit, offset=0):
        _, where, order = PERSONAL if key == "personal" else cards.LISTS[key]
        return db.q_all(f"SELECT * FROM v2_tasks WHERE {where} ORDER BY {order} LIMIT {limit} OFFSET {offset}",
                        {"today": today().isoformat()})

    tabs = "".join(f'<a href="/tasks?f={k}"{" class=on aria-current=page" if k == name else ""}>{v}</a>'
                   for k, v in FILTERS.items())
    if name == "board":
        content = ""
        for key, label in STAGES.items():
            total = db.q_one(f"SELECT COUNT(*) AS n FROM v2_tasks WHERE status = '{key}' AND {cards.SHARED}")["n"]
            found = find(key, BOARD_LIMIT)
            more = f'<a class="empty" href="/tasks?f={key}">دیدن همه {fa(total)} تسک</a>' if total > len(found) else ""
            content += f"""<section class="col"><header><h2>{label}</h2><span class="badge {key}">{fa(total)}</span></header>
                {"".join(task_card(t, name) for t in found) or '<p class="empty">خالیه</p>'}{more}</section>"""
        content = f'<div class="board">{content}</div>'
    else:
        found = find(name, PAGE + 1, number * PAGE)
        nav = f'<a href="/tasks?f={name}&amp;p={number - 1}">→ قبلی</a>' if number else ""
        nav += f'<a href="/tasks?f={name}&amp;p={number + 1}">بعدی ←</a>' if len(found) > PAGE else ""
        content = f'<div class="cards">{"".join(task_card(t, name) for t in found[:PAGE])}</div>' if found else \
            '<section class="panel"><p class="empty">تسکی توی این بخش نیست.</p></section>'
        content += f'<div class="pages">{nav}</div>'
    return page("تسک‌ها", f"""<details class="composer"><summary class="btn main">{icon("plus")}تسک جدید</summary>
        <form method="post" action="/tasks" class="form"><label class="wide">متن تسک
        <textarea name="text" maxlength="4000" required
        placeholder="خط اول عنوان، خط‌های بعدی توضیحات، خط‌هایی که با - شروع بشن چک‌لیست"></textarea></label>{task_fields()}
        <button class="btn main">ساختن تسک</button></form></details>
        <div class="tabs">{tabs}</div>{content}""", request, "tasks")


async def add_task(request):
    form = await request.post()
    if cards.PRIVATE_TAGS & {tag.lower() for tag in cards.HASHTAG_RE.findall(form.get("text", ""))}:
        raise back("/tasks", "تسک شخصی رو فقط خود کاربر توی pv بات می‌تونه بسازه.")
    # what is typed in the text (#فوری @ali) still counts for fields left at their default
    fields = {k: v for k, v in read_fields(form, "/tasks").items()
              if v and not (k == "priority" and v == 3)}
    tid = await request.app[BOT].create_task(request.app[CTX], PANEL, form.get("text", ""), **fields)
    raise back("/tasks", f"تسک #{tid} ساخته شد." if tid else "عنوان تسک خالیه.")


async def change_task(request):
    bot, ctx, form = request.app[BOT], request.app[CTX], await request.post()
    task, action = db.get_task(int(request.match_info["id"])), form.get("do")
    name = request.query.get("f", "board")
    path = f"/tasks?f={name if name in FILTERS else 'board'}"
    if not task or task["status"] == "deleted":
        raise back(path, "این تسک حذف شده.")
    if task["private"]:
        raise back(path, "تسک شخصی اینجا فقط قابل دیدنه؛ صاحبش توی pv مدیریتش می‌کنه.")
    tid, msg = task["id"], "ثبت شد."
    if action in bot.TRANSITIONS:
        if not await bot.transition(ctx.bot, task, action, 0):
            msg = "وضعیت این تسک قبلاً عوض شده."
    elif action == "delete":
        db.q_exec("UPDATE v2_tasks SET status = 'deleted' WHERE id = ?", (tid,))
        db.add_event(tid, 0, "حذف کرد 🗑")
        msg = "حذف شد (توی آرشیو می‌مونه)."
    elif action == "save" and task["status"] != "done":
        old = db.assignee_ids(tid)
        new = read_fields(form, path, old)
        chosen = new["assignee_ids"]
        if old and not chosen:
            chosen, msg = old, "حداقل یه مسئول لازمه؛ مسئول‌ها عوض نشدن. بقیه ثبت شد."
        db.q_exec("UPDATE v2_tasks SET priority = ?, due_date = ? WHERE id = ?", (new["priority"], new["due_date"], tid))
        for uid in chosen - old:
            db.assign(tid, uid)
            db.add_event(tid, 0, f"سپرد به {db.get_user(uid)['name']}")
        for uid in old - chosen:
            db.unassign(tid, uid)
            db.add_event(tid, 0, f"از مسئول‌ها برداشت: {db.get_user(uid)['name']}")
        await bot.notify_assignees(ctx, tid, chosen - old, 0)
        if (new["priority"], new["due_date"]) != (task["priority"], task["due_date"]):
            db.add_event(tid, 0, "اولویت/مهلت رو عوض کرد")
    else:
        raise web.HTTPBadRequest()
    bot.schedule_sync(ctx, tid)
    raise back(path, msg)


# ================================================================== server ====

def build(app, bot_module):
    site = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    site[CTX] = SimpleNamespace(bot=app.bot, application=app)  # what bot.py functions need of a context
    site[BOT] = bot_module
    site[SESSIONS] = {}
    site[LOGIN_LOCK] = asyncio.Lock()
    site.on_response_prepare.append(headers)
    site.router.add_static("/static/", STATIC)
    site.add_routes([
        web.get("/login", login_page), web.post("/login", login), web.post("/logout", logout),
        web.get("/", home), web.post("/run", run),
        web.get("/users", users), web.post("/users", add_user), web.post(r"/users/{id:\d{1,16}}", change_user),
        web.get("/tasks", tasks), web.post("/tasks", add_task), web.post(r"/tasks/{id:\d{1,16}}", change_task),
    ])
    return site


async def start(app, bot_module):
    global _runner
    if not PASSWORD:
        logger.info("Web panel is off (PANEL_PASSWORD is empty)")
        return
    if len(PASSWORD) < 12:
        logger.error("Web panel is off: PANEL_PASSWORD must have at least 12 characters")
        return
    _runner = web.AppRunner(build(app, bot_module), access_log=None)
    await _runner.setup()
    try:
        await web.TCPSite(_runner, HOST, PORT).start()
    except OSError as exc:  # port in use: the bot itself must keep working
        logger.error("Web panel could not start on port %s: %s", PORT, exc)
        return
    logger.info("Web panel: http://%s:%s", "127.0.0.1" if HOST == "0.0.0.0" else HOST, PORT)


async def stop(app):
    if _runner:
        await _runner.cleanup()
