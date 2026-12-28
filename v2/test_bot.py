"""End-to-end tests: real handlers against a fake Telegram server.  Run: python -m unittest"""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import timedelta

_tmp = tempfile.TemporaryDirectory()
os.environ.update(TASK_BOT_DB=os.path.join(_tmp.name, "t.sqlite3"), ADMIN_IDS="1", BOT_TOKEN="1:x", PANEL_PASSWORD="correct horse battery", DATABASE_URL=os.environ.get("TEST_DATABASE_URL", ""))

from aiohttp import web as aioweb  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from yarl import URL  # noqa: E402
from telegram import Update  # noqa: E402
from telegram.ext import Application  # noqa: E402
from telegram.request import BaseRequest  # noqa: E402

import bot  # noqa: E402
import cards  # noqa: E402
import db  # noqa: E402
import voice  # noqa: E402
import web  # noqa: E402
from util import fmt_jdate, today, visible_len  # noqa: E402

TEAM, LOG = -1001, -1002
NAMES = {1: "Admin", 2: "Ali", 3: "Sara", 9: "Stranger"}


def dm_card(tid):
    """The private card of a task that has only one."""
    found = db.private_cards(tid)
    assert len(found) < 2
    return found[0] if found else None


def owner(tid):
    ids = db.assignee_ids(tid)
    assert len(ids) < 2
    return min(ids, default=None)


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.messages, self.calls, self.next_id, self.undeletable = {}, [], 100, False
        self.lost = set()

    read_timeout = 5

    async def initialize(self): pass

    async def shutdown(self): pass

    async def do_request(self, url, method, request_data=None, **kw):
        name = url.rsplit("/", 1)[1]
        if "/file/" in url:
            return 200, b"OggS-voice"
        p = dict(request_data.parameters) if request_data else {}
        self.calls.append((name, p))
        code, body = self.answer(name, p)
        return code, json.dumps({"ok": code == 200, **({"result": body} if code == 200 else
                                 {"error_code": code, "description": body})}).encode()

    def answer(self, name, p):
        chat, mid = p.get("chat_id"), p.get("message_id")
        if name == "getMe":
            return 200, {"id": 1000, "is_bot": True, "first_name": "b", "username": "tbot"}
        if name == "getFile":
            return 200, {"file_id": p["file_id"], "file_unique_id": "u", "file_path": "voice/1.oga"}
        if name == "getChat":
            if chat in self.lost:
                return 400, "Bad Request: chat not found"
            return 200, {"id": chat, "type": "supergroup", "title": f"Group <{chat}>", "accent_color_id": 1,
                         "max_reaction_count": 1, "accepted_gift_types": dict.fromkeys(
                             ("unlimited_gifts", "limited_gifts", "unique_gifts", "premium_subscription",
                              "gifts_from_channels"), False)}
        if name == "getChatMember":
            rights = ("can_be_edited can_manage_chat can_delete_messages can_manage_video_chats can_restrict_members "
                      "can_promote_members can_change_info can_invite_users can_post_stories can_edit_stories "
                      "can_delete_stories can_manage_topics is_anonymous").split()
            return 200, {"status": "administrator", "user": {"id": 1000, "is_bot": True, "first_name": "b"},
                         **dict.fromkeys(rights, True)}
        if name == "createForumTopic":
            self.next_id += 1
            return 200, {"message_thread_id": self.next_id, "name": p["name"], "icon_color": 1}
        text = p.get("caption", p.get("text"))
        if name == "editMessageMedia":
            text = p["media"].get("caption")
        if name.startswith(("send", "edit")) and text:
            is_text = name in ("sendMessage", "editMessageText")
            assert visible_len(text) <= (4096 if is_text else 1024), f"{name}: too long"
        if name.startswith("editMessage"):
            msg = self.messages.get((chat, mid))
            if not msg:
                return 400, "Bad Request: message to edit not found"
            if name == "editMessageText" and msg.get("media"):
                return 400, "Bad Request: there is no text in the message to edit"
            if name == "editMessageCaption" and not msg.get("media"):
                return 400, "Bad Request: there is no caption in the message to edit"
            media = p["media"]["media"] if name == "editMessageMedia" else msg.get("media")
            new = {"text": text or msg["text"], "kb": p.get("reply_markup"), "media": media}
            if new == {k: msg.get(k) for k in new}:
                return 400, "Bad Request: message is not modified"
            msg.update(new)
            return 200, self.message(chat, mid)
        if name == "deleteMessage":
            if self.undeletable:
                return 400, "Bad Request: message can't be deleted"
            return (200, True) if self.messages.pop((chat, mid), None) else (400, "message to delete not found")
        if name.startswith("send"):
            self.next_id += 1
            self.messages[(chat, self.next_id)] = {
                "text": text or name, "media": p.get(name[4:].lower()), "kb": p.get("reply_markup"), "thread": p.get("message_thread_id")}
            return 200, self.message(chat, self.next_id)
        return 200, True

    @staticmethod
    def message(chat, mid):
        return {"message_id": mid, "date": 1, "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"}}

    def texts(self, chat):
        return [m["text"] for (c, _), m in self.messages.items() if c == chat]


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.init_db()
        for t in "settings users tasks assignees checklist notes files events cards prompts drafts".split():
            db.q_exec(f"DELETE FROM v2_{t}")
        bot.prepare_db()
        for uid, name in ((2, "Ali"), (3, "Sara")):
            db.save_user(uid, "active", name=name, username=name.lower())
        self.tg = FakeTelegram()
        self.app = Application.builder().token("1:x").request(self.tg).get_updates_request(FakeTelegram()).build()
        bot.add_handlers(self.app)
        self.errors = []

        async def fail(_, context):
            self.errors.append(context.error)
        self.app.add_error_handler(fail)
        await self.app.initialize()
        self.n = 5000

    async def asyncTearDown(self):
        await self.app.shutdown()
        self.assertEqual(self.errors, [])

    async def push(self, data):
        self.n += 1
        await self.app.process_update(Update.de_json({"update_id": self.n, **data}, self.app.bot))
        others = asyncio.all_tasks() - {asyncio.current_task()}
        if others:
            await asyncio.wait(others, timeout=5)

    @staticmethod
    def user(uid):
        return {"id": uid, "is_bot": False, "first_name": NAMES[uid], "username": NAMES[uid].lower()}

    @staticmethod
    def chat(cid):
        return {"id": cid, "type": "private"} if cid > 0 else {
            "id": cid, "type": "supergroup", "title": "g", "is_forum": True}

    async def say(self, uid, text, chat=None, thread=None, **extra):
        self.n += 1
        msg = {"message_id": self.n, "date": 1, "chat": self.chat(chat or uid), "from": self.user(uid), **extra}
        if text:
            msg["text"] = text
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if thread:
            msg.update(message_thread_id=thread, is_topic_message=True)
        self.tg.messages[(msg["chat"]["id"], self.n)] = {"text": text, "kb": None, "thread": thread}
        await self.push({"message": msg})

    async def press(self, uid, data, chat=None, mid=None):
        chat = chat or uid
        if mid is None:
            mid = (await self.app.bot.send_message(chat, "x")).message_id
        await self.push({"callback_query": {
            "id": "1", "chat_instance": "1", "data": data, "from": self.user(uid),
            "message": {"message_id": mid, "date": 1, "chat": self.chat(chat), "text": "x"}}})
        return [p.get("text") for n, p in self.tg.calls if n == "answerCallbackQuery"][-1]

    async def setup_groups(self):
        await self.say(1, "/setup_team", TEAM)
        await self.say(1, "/setup_archive", LOG)

    async def make(self, text="Login #فوری @ali #فردا\nbody\n- one\n- two", uid=1):
        await self.say(uid, text, TEAM, db.get_setting("topic_create"))
        return db.q_one("SELECT * FROM v2_tasks ORDER BY id DESC LIMIT 1")

    def card(self, task, kind):
        c = dm_card(task["id"]) if kind == "dm" else db.get_card(task["id"], kind)
        return c and self.tg.messages[(c["chat_id"], c["message_id"])]

    async def test_full_flow(self):
        await self.setup_groups()
        self.assertIn("closeForumTopic", [n for n, _ in self.tg.calls])
        task = await self.make()
        self.assertEqual((task["title"], task["priority"], owner(task["id"]), task["description"]),
                         ("Login", 1, 2, "body"))
        self.assertEqual(task["due_date"], (today() + timedelta(days=1)).isoformat())
        self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_todo"))
        self.assertIsNone(self.card(task, "log")["kb"])
        self.assertIn("Login", self.card(task, "dm")["text"])
        log_id = db.get_card(task["id"], "log")["message_id"]

        old = db.get_card(task["id"], "team")["message_id"]
        self.assertIn("فقط خودش یا ادمین", await self.press(3, f"t:start:{task['id']}", TEAM, old))
        self.assertEqual(db.get_task(task["id"])["status"], "todo")
        await self.press(2, f"t:start:{task['id']}", TEAM, old)
        self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_doing"))
        self.assertNotIn((TEAM, old), self.tg.messages)
        self.assertIn("Doing", self.card(task, "dm")["text"])

        await self.press(2, f"t:done:{task['id']}", mid=dm_card(task["id"])["message_id"])
        self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_done"))
        self.assertEqual(db.get_card(task["id"], "log")["message_id"], log_id)  # edited in place
        self.assertIn("✅ <s><b>Login", self.card(task, "log")["text"])
        self.assertNotIn("تاریخچه", self.card(task, "log")["text"])
        self.assertTrue(any("انجام داد" in t for t in self.tg.texts(1)))  # creator is told

    async def test_strangers(self):
        await self.setup_groups()
        await self.say(9, "hack", TEAM, db.get_setting("topic_create"))
        await self.say(9, "/new hack", TEAM)
        self.assertEqual(db.q_all("SELECT * FROM v2_tasks"), [])
        await self.say(9, "/start")
        await self.say(9, "/start")
        self.assertEqual(sum("درخواست دسترسی" in t for t in self.tg.texts(1)), 1)
        self.assertIn("ادمین", await self.press(2, "u:admin:9"))
        self.assertIsNone(db.active_user(9))
        await self.press(1, "u:member:9")
        self.assertEqual(db.active_user(9)["role"], "member")
        await self.press(1, "u:block:1")
        self.assertEqual(db.active_user(1)["role"], "admin")
        await self.press(1, "u:block:9")
        self.assertIn("تعریف‌شده", await self.press(9, "t:open:1"))

    async def test_admin_manages_and_delete_stays_in_archive(self):
        await self.setup_groups()
        task = await self.make()
        tid = task["id"]
        await self.press(2, f"t:delyes:{tid}")
        self.assertEqual(db.get_task(tid)["status"], "todo")
        self.assertIn("حداقل", await self.press(1, f"t:setasg:{tid}:2"))
        await self.press(1, f"t:setasg:{tid}:3")
        await self.press(1, f"t:setasg:{tid}:2")
        self.assertEqual(dm_card(tid)["chat_id"], 3)
        await self.press(1, f"t:start:{tid}")
        self.assertEqual(owner(tid), 3)
        await self.press(1, f"t:delyes:{tid}")
        self.assertIsNone(db.get_card(tid, "team"))
        self.assertIn("🗑", self.card(task, "log")["text"])

    async def test_ways_to_mention_assignees(self):
        await self.setup_groups()
        for text, title, desc in (("T\n@ali @sara", "T", None), ("T\n@ali و @sara", "T", None),
                                  ("T\n@ali، @Sara.", "T", None), ("T @ali و #sara", "T", None),
                                  ("T\nبا @ali و @sara چک شه", "T", "با @ali و @sara چک شه")):
            task = await self.make(text)
            self.assertEqual(db.assignee_ids(task["id"]), {2, 3}, text)
            self.assertEqual((task["title"], task["description"]), (title, desc))
        self.assertFalse(any("نشناختم" in t for t in self.tg.texts(1)))
        await self.make("Unknown\n@nobody mail a@b.com")
        self.assertIn("مسئول نشدن: @nobody\n", self.tg.texts(1)[-1])
        # people without a username: only the entity tells who it is (offsets count UTF-16 units)
        db.set_name(3, "سارا محمدی")
        who = {"id": 3, "is_bot": False, "first_name": "S"}
        for text, offset in (("🎉 T\nSS", 5), ("🎉 T\nSS check", 5)):
            await self.say(1, text, TEAM, db.get_setting("topic_create"),
                           entities=[{"type": "text_mention", "offset": offset, "length": 2, "user": who}])
            task = db.q_one("SELECT * FROM v2_tasks ORDER BY id DESC LIMIT 1")
            self.assertEqual((task["title"], db.assignee_ids(task["id"])), ("🎉 T", {3}))
        self.assertEqual(task["description"], "#سارا_محمدی check")

    async def test_several_assignees(self):
        await self.setup_groups()
        task = await self.make("Both @ali #Sara")
        tid = task["id"]
        self.assertEqual(db.assignee_ids(tid), {2, 3})
        self.assertRegex(self.card(task, "team")["text"], "👥 .*Ali.*، .*Sara")
        mids = {c["chat_id"]: c["message_id"] for c in db.private_cards(tid)}
        self.assertEqual(set(mids), {2, 3})
        for uid in (2, 3):
            self.assertEqual(db.counts(uid)["todo"], 1)
        await self.press(3, f"t:start:{tid}", mid=mids[3])
        self.assertIn("Doing", self.tg.messages[(2, mids[2])]["text"])  # the other copy follows
        await self.press(3, f"t:setasg:{tid}:2", mid=mids[3])
        self.assertEqual(db.assignee_ids(tid), {3})
        self.assertIn("دیگه به تو سپرده نیست", self.tg.messages[(2, mids[2])]["text"])
        await self.press(2, f"t:done:{tid}")
        self.assertEqual(db.get_task(tid)["status"], "doing")
        await self.press(3, f"t:done:{tid}", mid=mids[3])
        self.assertEqual(db.get_task(tid)["status"], "done")

    async def test_creator_deletes_own_task(self):
        await self.setup_groups()
        task = await self.make("Mine @ali", uid=3)
        tid = task["id"]
        self.assertNotIn("t:del:", str(self.card(task, "dm")["kb"]))  # assignee, not the creator
        self.assertIn("فقط سازنده", await self.press(2, f"t:delyes:{tid}"))
        self.assertEqual(db.get_task(tid)["status"], "todo")
        await self.say(3, f"/start t{tid}")
        self.assertIn(f"t:del:{tid}", self.last_kb(3))
        await self.press(3, f"t:del:{tid}")
        self.assertEqual(db.get_task(tid)["status"], "todo")  # asks first
        await self.press(3, f"t:delyes:{tid}")
        self.assertEqual(db.get_task(tid)["status"], "deleted")
        self.assertIsNone(db.get_card(tid, "team"))
        self.assertIn("🗑", self.card(task, "log")["text"])

    async def test_deleted_or_undeletable_cards(self):
        await self.setup_groups()
        task = await self.make()
        card = db.get_card(task["id"], "log")
        del self.tg.messages[(LOG, card["message_id"])]
        await bot.nightly_job(self.app)
        self.assertIn("Login", self.card(task, "log")["text"])
        old = db.get_card(task["id"], "team")["message_id"]
        self.tg.undeletable = True
        await self.press(2, f"t:start:{task['id']}", TEAM, old)
        self.assertIn("منتقل شد", self.tg.messages[(TEAM, old)]["text"])
        self.assertIsNone(self.tg.messages[(TEAM, old)]["kb"])

    async def test_unassigned(self):
        await self.setup_groups()
        task = await self.make("free", uid=2)
        tid = task["id"]
        await self.press(3, f"t:setasg:{tid}:3")
        self.assertIsNone(owner(tid))
        await self.press(3, f"t:start:{tid}", TEAM)
        await self.press(2, f"t:start:{tid}", TEAM)
        self.assertEqual(owner(tid), 3)

    async def test_private_editing(self):
        await self.setup_groups()
        await self.press(2, "m:new")
        await self.say(2, "from pv")
        tid = db.q_one("SELECT id FROM v2_tasks")["id"]
        await self.press(2, f"t:setasg:{tid}:2")
        for action, text in (("title", "new title"), ("desc", "d" * 4000), ("chkadd", "a" * 90 + "\nb"), ("duetext", "+5"),
                             ("note", "hello")):
            await self.press(2, f"t:{action}:{tid}")
            await self.say(2, text)
        task = db.get_task(tid)
        self.assertEqual((task["title"], task["due_date"]), ("new title", (today() + timedelta(days=5)).isoformat()))
        self.assertLessEqual(visible_len(self.card(task, "log")["text"]), 4096)
        self.assertIn("t:full:", self.last_kb(2))
        self.assertIn("\n\u200f📋 Todo\n", self.card(task, "team")["text"])  # right-aligned
        self.assertIn("hello", self.card(task, "team")["text"])
        item = db.q_one("SELECT id FROM v2_checklist")["id"]
        await self.press(2, f"t:chktog:{tid}:{item}")
        await self.press(3, f"t:title:{tid}")
        self.assertIsNone(db.get_state(3))
        for data in ("edit", "pri", "setpri", "due", "asg", "chk", "chkclean", "open", "files", "full", "del"):
            await self.press(1, f"t:{data}:{tid}" + (":1" if data == "setpri" else ""))
        for name in cards.LISTS:
            await self.press(1, f"m:list:{name}:0")
        for data in ("m:home", "m:all", "m:team", "u:list", "u:view:2"):
            await self.press(1, data)
        for cmd in (f"/start t{tid}", "/users", "/mytasks", "/board", "/help", "/cancel", "/id", "/adduser 77 Reza"):
            await self.say(1, cmd)
        self.assertEqual(db.active_user(77)["name"], "Reza")

    async def test_new_task_is_one_message(self):
        await self.setup_groups()
        menu = (await self.app.bot.send_message(1, "menu")).message_id

        def chat():
            return {mid: m for (c, mid), m in self.tg.messages.items() if c == 1}

        await self.press(1, "m:new", mid=menu)
        self.assertIn("تسک جدید", chat()[menu]["text"])
        await self.say(1, "from pv")
        tid = db.q_one("SELECT id FROM v2_tasks")["id"]
        self.assertIn("مسئول این تسک کیه", chat()[menu]["text"])
        await self.press(1, f"t:wasg:{tid}:2", mid=menu)
        self.assertIn("مسئول این تسک کیه", chat()[menu]["text"])  # more people can be chosen
        await self.press(1, f"t:wasg:{tid}:next", mid=menu)
        self.assertIn("مهلتش تا کیه", chat()[menu]["text"])
        await self.press(1, f"t:wdue:{tid}:1", mid=menu)
        self.assertNotIn("👇", chat()[menu]["text"])
        task = db.get_task(tid)
        self.assertEqual((owner(task["id"]), task["due_date"]), (2, (today() + timedelta(days=1)).isoformat()))
        self.assertIn(f"📅 {fmt_jdate(today() + timedelta(days=1))}\n", self.card(task, "dm")["text"])
        # a wrong answer keeps the question open, in the same message
        await self.press(1, f"t:duetext:{tid}", mid=menu)
        await self.say(1, "blah")
        self.assertIn("نفهمیدم", chat()[menu]["text"])
        await self.say(1, "+9")
        self.assertEqual(db.get_task(tid)["due_date"], (today() + timedelta(days=9)).isoformat())
        await self.press(1, f"t:title:{tid}", mid=menu)
        await self.press(1, f"t:open:{tid}", mid=menu)
        self.assertIsNone(db.get_state(1))
        self.assertEqual(list(chat()), [menu])  # nothing left behind
        # plain text offers to become a task; skipping the assignee leaves it unassigned
        await self.say(1, "plain idea")
        self.assertIn("بسازم", self.tg.texts(1)[-1])
        self.n += 1
        await self.push({"callback_query": {
            "id": "1", "chat_instance": "1", "data": "m:make", "from": self.user(1),
            "message": {"message_id": menu, "date": 1, "chat": self.chat(1), "text": "x", "reply_to_message": {
                "message_id": 1, "date": 1, "chat": self.chat(1), "text": "plain idea"}}}})
        idea = db.q_one("SELECT * FROM v2_tasks ORDER BY id DESC LIMIT 1")
        self.assertEqual(idea["title"], "plain idea")
        await self.press(1, f"t:wasg:{idea['id']}:none", mid=menu)
        self.assertNotIn("👇", chat()[menu]["text"])

    async def ai_server(self):
        """A stand-in for the server in docs/API.md. Put its next answers in ai.answers (an int = HTTP error)."""
        ai = type("AI", (), {"answers": [], "asked": [], "deleted": []})()

        async def chat(request):
            self.assertEqual(request.headers["Authorization"], "Bearer secret")
            form = await request.post()
            audio = form.get("audio")
            ai.asked.append((form["message"], audio and (audio.filename, audio.file.read())))
            answer = ai.answers.pop(0)
            if isinstance(answer, int):
                return aioweb.json_response({"error": "x"}, status=answer)
            text = answer if isinstance(answer, str) else "```json\n" + json.dumps(answer) + "\n```"
            last = {"type": "error", "error": "x"} if answer == "error" else {"type": "done", "answer": text, "threadId": "T"}
            return aioweb.Response(text="".join(json.dumps(e) + "\n" for e in (
                {"type": "start", "threadId": "T"}, {"type": "delta", "text": "{"}, last)))

        async def delete(request):
            ai.deleted.append(request.match_info["id"])
            return aioweb.json_response({"ok": True})

        app = aioweb.Application()
        app.add_routes([aioweb.post("/chat", chat), aioweb.delete("/threads/{id}", delete)])
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        old = voice.API_URL, voice.API_TOKEN
        voice.API_URL, voice.API_TOKEN = str(server.make_url("")).rstrip("/"), "secret"
        self.addCleanup(lambda: (setattr(voice, "API_URL", old[0]), setattr(voice, "API_TOKEN", old[1])))
        return ai

    VOICE = {"file_id": "v", "file_unique_id": "v", "duration": 1}

    def newest(self, chat):
        return [mid for c, mid in self.tg.messages if c == chat][-1]

    async def test_voice_becomes_a_task_after_confirmation(self):
        await self.setup_groups()
        ai = await self.ai_server()
        ai.answers = [{"transcript": "فیچر <stt>", "title": "بالا آوردن STT", "priority": "urgent", "due": "+3",
                       "assignees": [{"said": "Ali", "ids": [2]}, {"said": "رضا", "ids": []}], "checklist": ["a"]}]
        await self.say(1, None, voice=self.VOICE)
        mid = self.newest(1)
        shown = self.tg.messages[(1, mid)]
        did = db.q_one("SELECT id FROM v2_drafts")["id"]
        self.assertEqual(ai.asked[0][1], ("voice.ogg", b"OggS-voice"))
        self.assertIn("2: Ali (@ali)", ai.asked[0][0])
        self.assertEqual(ai.deleted, ["T"])
        for part in ("بالا آوردن STT", "فوری", fmt_jdate(today() + timedelta(days=3)), "«رضا»", "&lt;stt&gt;"):
            self.assertIn(part, shown["text"])
        # an unknown name has to be settled first, and nobody else can use the preview
        self.assertNotIn("v:make", str(shown["kb"]))
        await self.press(1, f"v:make:{did}", mid=mid)
        await self.press(2, f"v:pick:{did}:2")
        self.assertIsNone(db.q_one("SELECT * FROM v2_tasks"))
        self.assertEqual(self.tg.texts(2), ["x"])
        await self.press(1, f"v:pick:{did}:3", mid=mid)
        self.assertIn("v:make", str(shown["kb"]))
        # correction in text; a failed one keeps the draft
        ai.answers = [502, {"title": "STT", "priority": "low", "due": "+5", "assignees": [
            {"said": "Ali", "ids": [2]}, {"said": "Sara", "ids": [3]}], "checklist": []}]
        for expected in ("❌", "کم"):
            await self.press(1, f"v:fix:{did}", mid=mid)
            self.assertIn("چی عوض بشه", shown["text"])
            await self.say(1, "مهلتش ۵ روز")
            self.assertIn(expected, shown["text"])
        self.assertIn("بالا آوردن STT", ai.asked[-1][0])
        self.assertIn("فیچر", shown["text"])  # still the original transcript
        await self.press(1, f"v:make:{did}", mid=mid)
        await self.press(1, f"v:make:{did}", mid=mid)
        task, = db.q_all("SELECT * FROM v2_tasks")
        self.assertEqual((task["title"], task["priority"], task["due_date"]),
                         ("STT", 4, (today() + timedelta(days=5)).isoformat()))
        self.assertEqual(db.assignee_ids(task["id"]), {2, 3})
        self.assertTrue(any("به تو سپرد" in t for t in self.tg.texts(2)))
        self.assertIsNone(db.get_state(1))

    async def test_voice_failures(self):
        ai = await self.ai_server()
        ai.answers = [429, "error", "sorry, no", {"title": "", "transcript": "سلام"}]
        for expected in ("شلوغه", "خطا داد", "قابل فهم نبود", "«سلام»"):
            await self.say(2, None, voice=self.VOICE)
            shown = self.tg.messages[(2, self.newest(2))]
            self.assertIn(expected, shown["text"])
            self.assertIn("v:retry:0", str(shown["kb"]))
        self.assertEqual(len(ai.deleted), 3)  # also after a failed answer
        ai.answers = [{"title": "x"}]  # answering the "new task" question
        menu = (await self.app.bot.send_message(2, "menu")).message_id
        await self.press(2, "m:new", mid=menu)
        await self.say(2, None, voice=self.VOICE)
        self.assertNotIn((2, menu), self.tg.messages)
        self.assertIsNone(db.get_state(2))
        did = db.q_one("SELECT id FROM v2_drafts")["id"]
        await self.press(2, f"v:cancel:{did}", mid=self.newest(2))
        self.assertIsNone(db.q_one("SELECT * FROM v2_drafts"))
        self.assertIsNone(db.q_one("SELECT * FROM v2_tasks"))
        voice.API_URL = ""  # not configured: a voice is an attachment, as before
        await self.say(2, None, voice=self.VOICE)
        self.assertIn("بسازم", self.tg.texts(2)[-1])

    async def test_voice_answers_are_checked(self):
        db.save_user(4, "active", name="علی رضایی")
        db.save_user(5, "active", name="علي کریمی")
        members = db.active_users()
        number = {u["user_id"]: n for n, u in enumerate(members, 1)}

        def people(said, *ids, old=None):
            d = voice.parse_answer(json.dumps({"title": "t", "assignees": [{"said": said, "ids": list(ids)}]}), members, old)
            return d["assignee_ids"], [sorted(p["ids"]) for p in d["unresolved"]]

        self.assertEqual(people("آقای علی", number[4]), ([], [[4, 5]]))  # the AI picked one of two
        self.assertEqual(people("علی رضایی", number[4], number[5]), ([4], []))
        self.assertEqual(people("علی", number[5], old={"assignee_ids": [5], "transcript": ""}), ([5], []))
        self.assertEqual(people("من", number[1]), ([1], []))
        self.assertEqual(people("کسی", 99, 0, -1, "2", True), ([], [[]]))
        draft = voice.parse_answer('{"title": ["x"], "title": "a", "due": "someday", "priority": 9, "assignees": 5}', members)
        self.assertEqual((draft["due_date"], draft["bad_due"], draft["priority"]), (None, "someday", 3))
        big = voice.parse_answer(json.dumps({"title": "ت" * 999, "description": "و" * 9999, "transcript": "ص" * 9999,
                                             "checklist": ["چ" * 999] * 99, "assignees": [
                                                 {"said": "ن" * 99, "ids": []}] * 99}), members)
        self.assertLess(visible_len(cards.draft_view(1, big, db.get_user(1))[0]), 4096)

    async def test_personal_tasks_stay_private(self):
        await self.setup_groups()
        menu = (await self.app.bot.send_message(2, "menu")).message_id
        before = {k for k in self.tg.messages if k[0] in (TEAM, LOG)}
        # three ways to write one: the button, the tag in private chat, the tag in the group
        await self.press(2, "m:newp", mid=menu)
        await self.say(2, "Secret one @sara #امروز")
        await self.say(2, "/new Secret two #شخصی")
        await self.make("Secret three\nabout #شخصی things", uid=2)
        found = db.q_all("SELECT * FROM v2_tasks ORDER BY id")
        self.assertEqual([(t["private"], db.assignee_ids(t["id"])) for t in found], [(1, {2})] * 3)
        self.assertEqual(found[1]["title"], "Secret two")
        tid = found[0]["id"]
        self.assertIn("🔒 شخصی", self.tg.messages[(2, menu)]["text"])
        self.assertTrue(any("Secret three" in t for t in self.tg.texts(2)))
        await bot.sync_all(self.app.bot, "'todo','doing'")
        self.assertEqual({k for k in self.tg.messages if k[0] in (TEAM, LOG)}, before)
        self.assertFalse(any("Secret" in t for chat in (1, 3) for t in self.tg.texts(chat)))
        # not even an admin can open or change it, and no number gives it away
        for uid in (1, 3):
            for action in ("open", "full", "note", "done", "setpri", "delyes", "setasg"):
                self.assertIn("حذف شده", await self.press(uid, f"t:{action}:{tid}:1"))
            await self.say(uid, f"/start t{tid}")
            self.assertNotIn("Secret", self.tg.texts(uid)[-1])
            for name in (*cards.LISTS, "u2"):
                self.assertNotIn("Secret", str(cards.list_view(name, 0, db.get_user(uid))[1]))
        self.assertEqual((db.counts()["todo"], db.counts(2)["todo"], db.counts(2, personal=True)["todo"]), (0, 0, 3))
        self.assertNotIn("Ali", cards.team_report())
        # the owner works with it as usual, except for giving it to somebody
        self.assertIn("Secret one", str(cards.list_view("mine", 0, db.get_user(2))[1]))
        self.assertNotIn("t:asg", str(cards.edit_kb(found[0], db.get_user(2)).to_json()))
        await self.press(2, f"t:setasg:{tid}:3", mid=menu)
        self.assertEqual(db.assignee_ids(tid), {2})
        await bot.evening_job(self.app)
        self.assertTrue(any("جمع‌بندی" in t for t in self.tg.texts(2)))
        await self.press(2, f"t:done:{tid}", mid=menu)
        self.assertEqual(db.get_task(tid)["status"], "done")
        # the web panel shows it, read-only
        async with TestClient(TestServer(web.build(self.app, bot))) as client:
            site = str(client.make_url("")).rstrip("/")
            await client.post("/login", data={"password": "correct horse battery"}, headers={"Origin": site})
            self.assertIn("Secret one", await (await client.get("/tasks?f=personal")).text())
            for tab in ("board", "todo", "done", "free", "overdue"):
                self.assertNotIn("Secret", await (await client.get(f"/tasks?f={tab}")).text())
            await client.post(f"/tasks/{tid}", data={"do": "delete"}, headers={"Origin": site})
            self.assertEqual(db.get_task(tid)["status"], "done")
            await client.post("/tasks", data={"text": "x #شخصی", "priority": "3"}, headers={"Origin": site})
            self.assertEqual(db.q_one("SELECT COUNT(*) AS n FROM v2_tasks")["n"], 3)
        await self.press(2, f"t:delyes:{tid}", mid=menu)
        self.assertIsNone(db.get_task(tid))
        self.assertIsNone(db.q_one("SELECT * FROM v2_events WHERE task_id = ?", (tid,)))
        self.assertIn("سلام", self.tg.messages[(2, menu)]["text"])

    async def test_personal_task_by_voice(self):
        await self.setup_groups()
        ai = await self.ai_server()
        before = {k for k in self.tg.messages if k[0] in (TEAM, LOG)}
        ai.answers = [{"title": "Secret", "private": True, "assignees": [{"said": "رضا", "ids": []}]},
                      {"title": "Secret 2", "private": False}]
        await self.say(2, None, voice=self.VOICE)
        mid, did = self.newest(2), db.q_one("SELECT id FROM v2_drafts")["id"]
        shown = self.tg.messages[(2, mid)]
        self.assertIn("🔒", shown["text"])
        await self.press(2, f"v:fix:{did}", mid=mid)
        await self.say(2, "عنوانش رو عوض کن")
        self.assertTrue(db.get_draft(did, 2)["private"])  # a correction doesn't publish it
        for private in (False, True):
            await self.press(2, f"v:priv:{did}", mid=mid)
            self.assertEqual(db.get_draft(did, 2)["private"], private)
        await self.press(2, f"v:make:{did}", mid=mid)
        task = db.q_one("SELECT * FROM v2_tasks")
        self.assertEqual((task["title"], task["private"], db.assignee_ids(task["id"])), ("Secret 2", 1, {2}))
        # the personal button counts even if the AI doesn't notice, and survives an error
        ai.answers = [502, {"title": "Secret 3"}]
        await self.press(2, "m:newp", mid=mid)
        await self.say(2, None, voice=self.VOICE)
        kb = str(self.tg.messages[(2, self.newest(2))]["kb"])
        self.assertIn("v:retry:1", kb)
        self.assertIn("m:makep", kb)
        await self.press(2, "m:newp")
        await self.say(2, None, voice=self.VOICE)
        self.assertTrue(db.get_draft(db.q_one("SELECT id FROM v2_drafts")["id"], 2)["private"])
        self.assertEqual({k for k in self.tg.messages if k[0] in (TEAM, LOG)}, before)

    def last_kb(self, chat):
        return str([m["kb"] for (c, _), m in self.tg.messages.items() if c == chat][-1])

    async def test_album_and_reply(self):
        await self.setup_groups()
        photo = [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]
        thread = db.get_setting("topic_create")
        await self.say(1, None, TEAM, thread, photo=photo, media_group_id="g", caption="Pics @ali")
        await self.say(1, None, TEAM, thread, photo=photo, media_group_id="g")
        tasks = db.q_all("SELECT * FROM v2_tasks")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(db.q_one("SELECT COUNT(*) AS n FROM v2_files")["n"], 2)
        mid = db.get_card(tasks[0]["id"], "team")["message_id"]
        await self.say(3, "a note", TEAM, thread=db.get_setting("topic_todo"),
                       reply_to_message={"message_id": mid, "date": 1, "chat": self.chat(TEAM)})
        self.assertIn("a note", self.card(tasks[0], "team")["text"])
        self.assertNotIn("تصویر", self.card(tasks[0], "team")["text"])
        self.assertNotIn("📎", self.card(tasks[0], "team")["text"])

    @staticmethod
    def photo(fid):
        return [{"file_id": fid, "file_unique_id": fid, "width": 1, "height": 1}]

    @staticmethod
    def doc(fid, name):
        return {"file_id": fid, "file_unique_id": fid, "file_name": name}

    async def reply(self, uid, task, text=None, **extra):
        mid = db.get_card(task["id"], "team")["message_id"]
        await self.say(uid, text, TEAM, thread=db.get_setting("topic_todo"),
                       reply_to_message={"message_id": mid, "date": 1, "chat": self.chat(TEAM)}, **extra)

    async def test_images_and_first_file_are_in_the_card(self):
        await self.setup_groups()
        task = await self.make("Pics @ali\n" + "متن " * 900)
        tid, first_id = task["id"], db.get_card(task["id"], "team")["message_id"]
        self.assertIsNone(self.card(task, "team")["media"])
        # the first file is shown in the card, which stays the same message
        await self.reply(1, task, document=self.doc("d1", "a<b>.pdf"))
        for kind in ("team", "log", "dm"):
            self.assertEqual(self.card(task, kind)["media"], "d1")
        self.assertEqual(db.get_card(tid, "team")["message_id"], first_id)
        self.assertNotIn("t:files", str(self.card(task, "dm")["kb"]))
        self.assertIn("t:full", str(self.card(task, "dm")["kb"]))
        # images take the place of the file, which becomes an attachment named on the card
        for fid in ("p1", "p2"):
            await self.reply(1, task, photo=self.photo(fid))
        card = self.card(task, "team")
        self.assertEqual(card["media"], "p1")
        self.assertIn("📎 a&lt;b&gt;.pdf", card["text"])
        dm = dm_card(tid)["message_id"]
        await self.press(3, f"t:img:{tid}:1", TEAM, first_id)
        self.assertEqual(self.card(task, "team")["media"], "p2")
        await self.press(2, f"t:img:{tid}:1", mid=dm)
        self.assertEqual(self.card(task, "dm")["media"], "p2")
        self.assertIn("۲ از ۲", json.dumps(self.card(task, "dm")["kb"], ensure_ascii=False))
        self.tg.calls.clear()
        await self.press(2, f"t:files:{tid}", mid=dm)
        self.assertEqual([p["document"] for n, p in self.tg.calls if n == "sendDocument"], ["d1"])
        self.assertNotIn("sendPhoto", [n for n, _ in self.tg.calls])
        # a prompt keeps the image; moving to another topic too; a menu replaces the message
        await self.press(2, f"t:title:{tid}", mid=dm)
        self.assertIn("عنوان جدید", self.tg.messages[(2, dm)]["text"])
        await self.say(2, "New title")
        self.assertIn("New title", self.tg.messages[(2, dm)]["text"])
        await self.press(2, f"t:start:{tid}", mid=dm)
        self.assertEqual(self.card(task, "team")["media"], "p1")
        self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_doing"))
        await self.press(2, "m:home", mid=dm)
        self.assertNotIn((2, dm), self.tg.messages)
        self.assertIn("سلام", self.tg.texts(2)[-1])

    async def test_voice_card_and_long_checklist(self):
        await self.setup_groups()
        task = await self.make("V @ali\n" + "\n".join("- " + "x" * 95 for _ in range(20)))
        await self.reply(1, task, voice={"file_id": "v", "file_unique_id": "v", "duration": 1})
        for kind in ("team", "log", "dm"):  # text can't be edited into a voice message -> replaced
            self.assertEqual(self.card(task, kind)["media"], "v")
        self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_todo"))
        self.assertEqual(sum("V" in t for t in self.tg.texts(TEAM)), 1)
        self.assertIn("آیتم دیگه", self.card(task, "team")["text"])

    async def test_new_task_with_photo_in_private(self):
        await self.setup_groups()
        menu = (await self.app.bot.send_message(1, "menu")).message_id
        await self.press(1, "m:new", mid=menu)
        await self.say(1, None, photo=self.photo("p"), caption="From pv")
        tid = db.q_one("SELECT id FROM v2_tasks")["id"]
        self.assertEqual(self.tg.messages[(1, menu)]["media"], "p")
        self.assertIn("مسئول این تسک کیه", self.tg.messages[(1, menu)]["text"])
        await self.press(1, f"t:wasg:{tid}:2", mid=menu)
        self.assertEqual(self.card({"id": tid}, "dm")["media"], "p")
        await self.say(1, f"/start t{tid}")

    async def test_names_and_hashtags(self):
        await self.setup_groups()
        await self.make("T @ali")
        task = db.q_one("SELECT * FROM v2_tasks")
        await self.press(1, "u:view:2")
        mid = max(m for c, m in self.tg.messages if c == 1)
        await self.press(1, "u:rename:2", mid=mid)
        await self.say(1, "sara")  # taken
        self.assertIn("همین اسم", self.tg.messages[(1, mid)]["text"])
        await self.say(1, "علی رضایی")
        self.assertIn("علی رضایی", self.tg.messages[(1, mid)]["text"])
        self.assertIsNone(db.get_state(1))
        self.assertIn(">علی رضایی</a>", self.card(task, "team")["text"])
        await self.say(2, "/start")  # the Telegram name must not come back
        self.assertEqual(db.get_user(2)["name"], "علی رضایی")
        await self.press(2, "u:rename:1")
        self.assertIsNone(db.get_state(2))

        task = await self.make("Title #علي_رضايي\nwith #Sara today #فوری #فردا & #other")
        self.assertEqual((task["title"], owner(task["id"]), task["priority"]), ("Title", 2, 1))
        self.assertEqual(task["due_date"], (today() + timedelta(days=1)).isoformat())
        text = self.card(task, "team")["text"]
        self.assertIn('with <a href="https://t.me/sara">Sara</a> today #فوری #فردا &amp; #other', text)
        self.assertNotIn("ثبت:", text)
        self.assertNotIn("👤", self.card(await self.make("nobody"), "team")["text"])
        self.assertEqual((await self.make("x #کم\nnow #فوری"))["priority"], 4)

    def test_old_database_is_upgraded(self):
        if db.USE_PG:
            self.skipTest("SQLite only")
        path, db.DB_PATH = db.DB_PATH, os.path.join(_tmp.name, "old.sqlite3")
        try:
            db.q_exec("CREATE TABLE v2_users (user_id INTEGER PRIMARY KEY, username TEXT, name TEXT NOT NULL, "
                      "role TEXT NOT NULL DEFAULT 'member', status TEXT NOT NULL DEFAULT 'pending')")
            db.q_exec("CREATE TABLE v2_files (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, "
                      "kind TEXT NOT NULL, file_id TEXT NOT NULL)")
            db.q_exec("INSERT INTO v2_users (user_id, name) VALUES (5, 'Old')")
            for ddl in db.SCHEMA.split(";"):
                if "v2_tasks" in ddl or "v2_cards" in ddl:
                    db.q_exec(ddl)
            db.q_exec("INSERT INTO v2_tasks (title, creator_id, assignee_id, created_at) VALUES ('t', 5, 5, 'x')")
            db.save_card(1, "dm", 5, None, 77)
            db.init_db()
            db.init_db()
            self.assertEqual((db.get_user(5)["name"], db.get_user(5)["custom_name"]), ("Old", 0))
            self.assertEqual(db.files_of(1), [])
            self.assertEqual(db.assignee_ids(1), {5})
            self.assertEqual(db.get_card(1, "dm:5")["message_id"], 77)
        finally:
            db.DB_PATH = path

    async def test_admin_panel(self):
        await self.setup_groups()
        await self.make("Panel task @ali")
        await self.say(1, "/panel")
        self.assertIn("پنل ادمین", self.tg.texts(1)[-1])
        self.assertIn("Group &lt;-1001&gt;", self.tg.texts(1)[-1])
        await self.press(1, "u:panel")
        await self.press(1, "m:list:u2:0")
        self.assertIn("Panel task", self.last_kb(1))
        await self.press(1, "u:digest")
        await self.press(1, "u:sync")
        self.assertTrue(any("گزارش روزانه" in t for t in self.tg.texts(TEAM)))
        await self.say(2, "/panel")
        self.assertNotIn("پنل ادمین", self.tg.texts(2)[-1])
        self.assertIn("ادمین", await self.press(2, "u:digest"))

    async def test_web_panel(self):
        await self.setup_groups()
        async with TestClient(TestServer(web.build(self.app, bot))) as client:
            origin = {"Origin": f"http://{client.host}:{client.port}"}

            async def post(path, headers=origin, **data):
                r = await client.post(path, data=data, headers=headers)
                await asyncio.sleep(0.05)
                return r.status, await r.text()

            self.assertEqual((await client.get("/static/panel.css")).status, 200)
            for path in ("/static/%2e%2e/bot.py", "/static/..%2fbot.py", "/static//etc/passwd"):
                r = await client.get(URL(path, encoded=True), allow_redirects=False)
                self.assertNotEqual(r.status, 200)
            for path in ("/", "/users", "/tasks"):
                self.assertEqual((await client.get(path)).url.path, "/login")
            await post("/users", user_id="50", name="x", role="admin")
            self.assertIsNone(db.get_user(50))
            self.assertIn("اشتباهه", (await post("/login", password="nope"))[1])
            r = await client.post("/login", data={"password": web.PASSWORD}, headers=origin, allow_redirects=False)
            for flag in ("HttpOnly", "SameSite=Strict"):
                self.assertIn(flag, r.headers["Set-Cookie"])
            # requests of a logged-in browser coming from another site
            for bad in ({}, {"Origin": "http://evil.example"}):
                self.assertEqual((await post("/users", bad, user_id="50", name="x", role="admin"))[0], 403)

            _, body = await post("/users", user_id="50", name='<script>"x', role="admin")
            self.assertEqual(db.active_user(50)["role"], "admin")
            self.assertNotIn("<script>", body)
            await post("/users/50", do="rename", name="Fifty")
            self.assertEqual(db.get_user(50)["name"], "Fifty")
            self.assertIn("همین اسم", (await post("/users/50", do="rename", name="ALI"))[1])
            await post("/users/50", do="member")
            self.assertEqual(db.active_user(50)["role"], "member")
            await post("/users/50", do="block")
            self.assertIsNone(db.active_user(50))
            await post("/users/1", do="block")
            self.assertEqual(db.active_user(1)["role"], "admin")
            await post("/users", user_id="abc", name="x", role="admin")

            await post("/tasks", text="Web task #فوری\n- item", assignee="", priority="3", due="فردا")
            task = db.q_one("SELECT * FROM v2_tasks")
            tid = task["id"]
            self.assertEqual((task["title"], task["priority"]), ("Web task", 1))
            await post(f"/tasks/{tid}", do="start")
            self.assertEqual(db.get_task(tid)["status"], "todo")  # nobody to start it
            await post(f"/tasks/{tid}", do="save", assignee="2", priority="2", due="")
            self.assertIn("پنل وب", self.tg.texts(2)[0])
            self.assertIsNone(db.get_task(tid)["due_date"])
            await post(f"/tasks/{tid}", do="save", assignee=["2", "3"], priority="2", due="")
            self.assertEqual(db.assignee_ids(tid), {2, 3})
            await post(f"/tasks/{tid}", do="save", priority="2", due="")
            self.assertEqual(db.assignee_ids(tid), {2, 3})
            await post(f"/tasks/{tid}", do="save", assignee="2", priority="2", due="")
            await post(f"/tasks/{tid}", do="save", assignee="50", priority="2", due="")
            self.assertEqual(owner(tid), 2)
            self.assertIn("Web task", (await post(f"/tasks/{tid}", do="start"))[1] +
                          await (await client.get("/tasks?f=doing")).text())
            await post(f"/tasks/{tid}", do="done")
            self.assertEqual(self.card(task, "team")["thread"], db.get_setting("topic_done"))
            for path in ("/", "/users", *(f"/tasks?f={f}" for f in web.FILTERS)):
                self.assertEqual((await client.get(path)).status, 200)
            await post(f"/tasks/{tid}", do="delete")
            self.assertIn("🗑", self.card(task, "log")["text"])
            self.assertIn("Group &lt;-1002&gt;", await (await client.get("/")).text())
            self.tg.lost.add(LOG)
            self.assertIn("دسترسی نداره", await (await client.get("/")).text())
            await post("/run", do="digest")
            await post("/logout")
            self.assertEqual((await client.get("/")).url.path, "/login")

    async def test_reminders(self):
        await self.setup_groups()
        for text in ("a @ali #امروز", "b @ali #امروز", "c @ali #هفته"):
            task = await self.make(text)
        first = db.q_one("SELECT MIN(id) AS i FROM v2_tasks")["i"]
        await self.press(2, f"t:done:{first}")
        await bot.morning_job(self.app)
        await bot.evening_job(self.app)
        report = self.tg.texts(2)[-1]
        self.assertIn("امروز <b>۲</b> تسک داری، <b>۱</b> تا انجام شده", report)
        self.assertFalse(any("تسک داری" in t for t in self.tg.texts(3)))  # nothing to do, no noise
        for group in (TEAM, LOG):
            self.assertTrue(any("گزارش روزانه" in t for t in self.tg.texts(group)))


if __name__ == "__main__":
    unittest.main()
