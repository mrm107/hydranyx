# ربات تسک منیجر — نسخه Vercel

همان ربات `team_task_bot.py`، ولی با **Webhook** (به‌جای polling) و دیتابیس آنلاین **Turso** (به‌جای فایل SQLite).

```
vercel/
├── api/webhook.py   ← تلگرام هر پیام رو اینجا می‌فرسته
├── api/cron.py      ← گزارش روزانه (Vercel Cron)
├── api/setup.py     ← یک بار بعد از هر دیپلوی: ساخت جدول‌ها + ثبت webhook
├── taskbot_core.py  ← منطق ربات
├── vercel.json      ← تنظیمات Cron و زمان اجرا
└── requirements.txt
```

## ۱. ساخت دیتابیس Turso (رایگان)
1. در https://turso.tech ثبت‌نام کن ← **Create Database**.
2. از صفحه دیتابیس دو مقدار رو بردار:
   - **Database URL** — مثل `libsql://taskbot-xxx.turso.io`
   - **Auth Token** — با دکمه Create Token

## ۲. دیپلوی روی Vercel
1. پوشه پروژه رو روی گیت‌هاب بذار (Private).
2. در Vercel: **Add New → Project** ← ریپو رو انتخاب کن.
3. **Root Directory** رو بذار روی `vercel`.
4. در **Environment Variables**:

| نام | مقدار |
|---|---|
| `BOT_TOKEN` | توکن ربات از BotFather |
| `TURSO_DATABASE_URL` | آدرس دیتابیس Turso |
| `TURSO_AUTH_TOKEN` | توکن Turso |
| `WEBHOOK_SECRET` | یه رمز دلخواه، فقط حروف انگلیسی/عدد/`_`/`-` (مثلاً `my_secret_2026`) |
| `CRON_SECRET` | یه رمز دلخواه دیگه (برای امن کردن گزارش روزانه) |

5. **Deploy**.

## ۳. فعال‌سازی (یک بار، و بعد از هر تغییر دامنه)
آدرس زیر رو در مرورگر باز کن:
```
https://<پروژه‌ت>.vercel.app/api/setup?key=<WEBHOOK_SECRET>
```
باید چیزی شبیه این ببینی:
```json
{ "ok": true, "bot": "hydranyx_bot", "webhook": "https://.../api/webhook", "last_error": null }
```
تمام! حالا توی گروه `/setup` بزن (مثل قبل).

## نکته‌ها
- **ربات polling رو خاموش کن.** وقتی webhook فعاله، `team_task_bot.py` کار نمی‌کنه (خطای Conflict). برای برگشت به polling: `https://api.telegram.org/bot<TOKEN>/deleteWebhook`
- **گزارش روزانه** ساعت ۹:۰۰ تهران اجرا میشه (`30 5 * * *` به وقت UTC در `vercel.json`).
- **تسک‌های قدیمی** (فایل `team_tasks.sqlite3`) خودکار منتقل نمیشن؛ با `turso db shell` یا ایمپورت فایل SQLite در داشبورد Turso می‌شه منتقلشون کرد.
- اگه ربات جواب نداد: Vercel ← پروژه ← **Logs**، و دوباره `/api/setup` رو باز کن و `last_error` رو ببین.
