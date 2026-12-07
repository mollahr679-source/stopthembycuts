import asyncio
import json
import os
import uuid
from upstash_redis import Redis
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from recorder_runner import start_recording

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
redis = Redis(
    url=os.environ["UPSTASH_REDIS_REST_URL"],
    token=os.environ["UPSTASH_REDIS_REST_TOKEN"],
)


def is_authorized(user_id: int) -> bool:
    return not ADMIN_IDS or user_id in ADMIN_IDS


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        return
    msg = (
        "🏏 <b>লাইভ ক্রিকেট রেকর্ডার বট</b>\n\n"
        "<b>কমান্ডসমূহ:</b>\n"
        "• <code>/rec hls | Match_Title | https://link.m3u8 | key_or_none</code>\n"
        "• <code>/rec dash | Match_Title | https://link.mpd | kid:key</code>\n"
        "• <code>/status &lt;task_id&gt;</code>\n"
        "• <code>/stop &lt;task_id&gt;</code>"
    )
    await update.message.reply_html(msg)


async def rec_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id):
        return
    raw_text = update.message.text.partition(" ")[2].strip()
    parts = [p.strip() for p in raw_text.split("|")]
    if len(parts) < 3:
        await update.message.reply_html(
            "❌ সঠিক নিয়ম: <code>/rec hls | Match_Title | stream_url | drm_key(ঐচ্ছিক)</code>"
        )
        return

    mode = parts[0].lower()
    title = parts[1]
    url = parts[2]
    drm_key = parts[3] if len(parts) >= 4 and parts[3] else "none"
    task_id = f"match_{uuid.uuid4().hex[:8]}"

    start_recording(task_id=task_id, stream_url=url, drm_key=drm_key, title=title, mode=mode)

    status_msg = await update.message.reply_html(
        f"🚀 <b>রেকর্ডিং শুরু হয়েছে!</b>\n"
        f"<b>টাইটেল:</b> <code>{title}</code>\n"
        f"<b>মোড:</b> <code>{mode.upper()}</code>\n"
        f"<b>টাস্ক আইডি:</b> <code>{task_id}</code>"
    )

    for _ in range(2000):
        await asyncio.sleep(15)
        raw = redis.get(f"task:{task_id}")
        if not raw:
            continue
        data = json.loads(raw) if isinstance(raw, str) else raw
        st = data.get("status", "unknown")
        info = (
            f"🏏 <b>{title}</b> (<code>{task_id}</code>)\n"
            f"<b>স্ট্যাটাস:</b> {st}\n"
            f"<b>বার্তা:</b> {data.get('message', '')}\n"
            f"<b>সাইজ:</b> {data.get('size_mb', 0)} MB | <b>স্পিড:</b> {data.get('speed', '0 MB/s')}\n"
            f"<b>সময়:</b> {data.get('elapsed', 0)}s"
        )
        try:
            await status_msg.edit_text(info, parse_mode="HTML")
        except Exception:
            pass

        if st in ("done", "error", "safe_time_reached"):
            break


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id) or not context.args:
        return
    task_id = context.args[0].strip()
    raw = redis.get(f"task:{task_id}")
    if not raw:
        await update.message.reply_text("Redis-এ এই টাস্কটি পাওয়া যায়নি।")
        return
    await update.message.reply_html(
        f"<pre>{raw if isinstance(raw, str) else json.dumps(raw, indent=2)}</pre>"
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update.effective_user.id) or not context.args:
        return
    task_id = context.args[0].strip()
    redis.set(f"cmd:{task_id}", "stop")
    await update.message.reply_html(f"⏹ <code>{task_id}</code> টাস্ক বন্ধ করার সিগন্যাল পাঠানো হয়েছে।")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("rec", rec_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
