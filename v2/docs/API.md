# API

همهٔ مسیرها جز `/healthz` و `/` این هدر را می‌خواهند: `Authorization: Bearer <API_TOKEN>`

پاسخ‌ها JSON هستند و خطا همیشه `{"error":"..."}` است.

| متد | مسیر | کار | پاسخ |
|---|---|---|---|
| GET | `/healthz` | سالم بودن سرور | `{ok}` |
| GET | `/check` | درستی توکن | `{ok}` |
| GET | `/login` | وضعیت حساب Codex | `{state, url?, code?, error?}` |
| POST | `/login` | شروع ورود | مثل بالا |
| POST | `/logout` | خروج از حساب | `{state}` |
| POST | `/chat` | ارسال پیام | `{answer, threadId, model, audio?}` |
| GET | `/threads?cursor=` | لیست گفت‌وگوها (۲۵تایی) | `{threads:[{id,title,createdAt,updatedAt}], nextCursor}` |
| GET | `/threads/:id` | پیام‌های یک گفت‌وگو | `{id,title,createdAt,updatedAt,generating,messages}` |
| DELETE | `/threads/:id` | حذف گفت‌وگو | `{ok}` |

`state` یکی از `signed-in`، `signed-out`، `pending` و `failed` است. در `pending` هر ۳ ثانیه `GET /login` را بزنید.

هر پیام: `{id, role: "user"|"assistant", content, attachments: [{type: "image"|"audio"|"file", name?}]}`.
خود فایل‌ها در تاریخچه برگردانده نمی‌شوند. `id` پیام‌ها را به‌تنهایی کلید یکتا فرض نکنید.

## POST /chat
`multipart/form-data` با این فیلدها (حداقل یکی از چهار فیلد اول):

| فیلد | توضیح |
|---|---|
| `message` | متن |
| `audio` | یک فایل wav، mp3، m4a، webm یا ogg |
| `image` | png، jpg، webp، gif؛ قابل تکرار |
| `file` | فایل متنی UTF-8؛ قابل تکرار، مجموعاً تا ۲۰۰ کیلوبایت |
| `threadId` | برای ادامهٔ گفت‌وگو؛ اگر نباشد گفت‌وگوی جدید ساخته می‌شود |

مجموع عکس و فایل حداکثر ۱۰ عدد و کل درخواست حداکثر ۲۵ مگابایت. برای متن تنها، JSON هم قبول است: `{"message","threadId"}`.

### جواب تدریجی
با هدر `Accept: application/x-ndjson` هر خط یک JSON است:

```
{"type":"start","threadId":"...","model":"..."}
{"type":"delta","itemId":"...","text":"..."}
{"type":"done","answer":"...","threadId":"...","model":"..."}
{"type":"error","error":"..."}
```

در پایان `answer` را جایگزین متن تدریجی کنید. قطع کردن درخواست (`AbortController`) تولید جواب را متوقف می‌کند.

```js
const form = new FormData();
form.append("message", text);
if (image) form.append("image", image);
if (threadId) form.append("threadId", threadId);
const res = await fetch(`${API}/chat`, {
  method: "POST",
  headers: { Authorization: `Bearer ${token}`, Accept: "application/x-ndjson" },
  body: form, // Do not set Content-Type yourself.
  signal: controller.signal,
});
if (!res.ok) throw new Error((await res.json()).error);
const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
let buffer = "";
for (;;) {
  const { done, value } = await reader.read();
  if (done) break;
  buffer += value;
  const lines = buffer.split("\n");
  buffer = lines.pop();
  for (const line of lines) if (line) onEvent(JSON.parse(line));
}
```

## کدهای خطا
`400` ورودی نادرست، `401` توکن، `404` پیدا نشد، `409` گفت‌وگو مشغول است، `413` حجم زیاد، `415` فرمت پشتیبانی نمی‌شود، `429` ظرفیت پر است، `502` خطای Codex، `504` طول کشیدن جواب.

## امنیت
این API یک توکن مشترک دارد و کاربر جدا نمی‌شناسد: هر کسی توکن را داشته باشد همهٔ گفت‌وگوها را می‌بیند
و می‌تواند به اطلاعات ورود حساب Codex برسد. توکن را داخل کد فرانت نگذارید. برای کاربران عمومی،
فرانت باید با بک‌اند شما حرف بزند و بک‌اند با این API.
