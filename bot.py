import os
import re
import time
import uuid
import sqlite3
import tempfile
import threading
from collections import OrderedDict
from urllib.parse import urlparse

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
import yt_dlp
from flask import Flask
from waitress import serve

# ================= ការកំណត់ (Configuration) =================
# ហាមដាក់ Token ផ្ទាល់នៅទីនេះ! សូមកំណត់ BOT_TOKEN នៅលើ Render Environment Variables
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7737854618"))
CREATOR_USERNAME = os.environ.get("CREATOR_USERNAME", "nhorsokea").lstrip("@")

if not BOT_TOKEN:
    raise ValueError("រកមិនឃើញ BOT_TOKEN! សូមកំណត់ BOT_TOKEN នៅក្នុង Environment Variables។")

CREATOR_MD = f"👨‍💻 *អ្នកបង្កើត Bot:* [@{CREATOR_USERNAME}](https://t.me/{CREATOR_USERNAME})"
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB (ដែនកំណត់ Telegram Bot API)
DB_PATH = "bot_data.db"
START_TIME = time.time()

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
app = Flask(__name__)

# រក្សាទុក Link បណ្តោះអាសន្នសម្រាប់ Inline Button (Callback data មានដែនកំណត់ 64 bytes)
pending_lock = threading.Lock()
PENDING_URLS = OrderedDict()
MAX_PENDING = 500

# ================= មូលដ្ឋានទិន្នន័យ (SQLite) =================
db_lock = threading.Lock()


def init_db():
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at INTEGER
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                key TEXT PRIMARY KEY,
                value INTEGER DEFAULT 0
            )
        """)
        cur.execute("INSERT OR IGNORE INTO stats (key, value) VALUES ('video_downloads', 0)")
        cur.execute("INSERT OR IGNORE INTO stats (key, value) VALUES ('music_downloads', 0)")
        conn.commit()


def save_user(user):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO users (user_id, username, first_name, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
        """, (user.id, user.username or "", user.first_name or "", int(time.time())))
        conn.commit()


def increment_stat(key: str):
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE stats SET value = value + 1 WHERE key = ?", (key,))
        conn.commit()


def get_stats():
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM users")
        total_users = cur.fetchone()[0]
        cur.execute("SELECT key, value FROM stats")
        data = dict(cur.fetchall())
    return total_users, data.get("video_downloads", 0), data.get("music_downloads", 0)


def get_all_user_ids():
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users")
        return [row[0] for row in cur.fetchall()]


# ================= មុខងារជំនួយ (Helpers) =================
URL_REGEX = re.compile(r"https?://[^\s]+")


def extract_tiktok_url(text: str):
    if not text:
        return None
    for url in URL_REGEX.findall(text):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme in ("http", "https") and (
            host == "tiktok.com" or host.endswith(".tiktok.com")
        ):
            return url
    return None


def escape_md(text: str) -> str:
    if not text:
        return ""
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def format_uptime(seconds: int) -> str:
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{days}d {hours}h {minutes}m {secs}s"


def store_url(url: str) -> str:
    short_id = uuid.uuid4().hex[:8]
    with pending_lock:
        PENDING_URLS[short_id] = url
        if len(PENDING_URLS) > MAX_PENDING:
            PENDING_URLS.popitem(last=False)
    return short_id


def get_url(short_id: str):
    with pending_lock:
        return PENDING_URLS.get(short_id)


def download_tiktok(url: str, mode: str, tmpdir: str):
    if mode == "video":
        ydl_opts = {
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/best",
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "max_filesize": MAX_FILE_SIZE,
        }
        expected_ext = ".mp4"
    else:
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        expected_ext = ".mp3"

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    files = os.listdir(tmpdir)
    file_path = None
    for f in files:
        if f.endswith(expected_ext):
            file_path = os.path.join(tmpdir, f)
            break
    if not file_path and files:
        file_path = os.path.join(tmpdir, files[0])

    title = (info.get("title") or "TikTok Media")[:100]
    uploader = info.get("uploader") or info.get("creator") or "TikTok"
    return file_path, title, uploader


# ================= Telegram Handlers =================
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    save_user(message.from_user)
    name = escape_md(message.from_user.first_name or "មិត្តភក្តិ")
    text = (
        f"👋 សួស្តី *{name}*!\n\n"
        "🎬 ខ្ញុំជា Bot សម្រាប់ទាញយក *Video* និង *Music* ពី *TikTok*។\n\n"
        "📌 *របៀបប្រើប្រាស់៖*\n"
        "គ្រាន់តែផ្ញើ Link TikTok មកខ្ញុំ រួចចុចជ្រើសរើស *Video* ឬ *Music*។\n\n"
        f"{CREATOR_MD}"
    )
    bot.reply_to(message, text, parse_mode="Markdown", disable_web_page_preview=True)


@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "⛔ អ្នកមិនមានសិទ្ធិប្រើ Command នេះទេ!")
        return

    total_users, video_dl, music_dl = get_stats()
    uptime = format_uptime(int(time.time() - START_TIME))
    text = (
        "📊 *ស្ថិតិរបស់ Bot (Bot Statistics)*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 អ្នកប្រើប្រាស់សរុប: `{total_users}` នាក់\n"
        f"🎬 ទាញយក Video សរុប: `{video_dl}` ដង\n"
        f"🎵 ទាញយក Music សរុប: `{music_dl}` ដង\n"
        f"⏱️ ដំណើរការបាន: `{uptime}`\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{CREATOR_MD}"
    )
    bot.reply_to(message, text, parse_mode="Markdown", disable_web_page_preview=True)


@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(message):
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "⛔ អ្នកមិនមានសិទ្ធិប្រើ Command នេះទេ!")
        return

    broadcast_text = message.text.partition(" ")[2].strip()
    reply_msg = message.reply_to_message

    if not broadcast_text and not reply_msg:
        bot.reply_to(
            message,
            "📢 *របៀបប្រើ Broadcast៖*\n"
            "1. វាយ `/broadcast សារដែលចង់ផ្ញើ`\n"
            "2. ឬ *Reply* លើសារ (រូបភាព/វីដេអូ/អក្សរ) រួចវាយ `/broadcast`",
            parse_mode="Markdown"
        )
        return

    user_ids = get_all_user_ids()
    status_msg = bot.reply_to(
        message,
        f"⏳ កំពុងផ្ញើសារ Broadcast ទៅកាន់អ្នកប្រើប្រាស់ `{len(user_ids)}` នាក់...",
        parse_mode="Markdown"
    )

    success, failed = 0, 0
    for uid in user_ids:
        try:
            if reply_msg:
                bot.copy_message(
                    chat_id=uid,
                    from_chat_id=message.chat.id,
                    message_id=reply_msg.message_id
                )
            else:
                bot.send_message(uid, broadcast_text)
            success += 1
        except (ApiTelegramException, Exception):
            failed += 1
        time.sleep(0.05)  # ការពារ Rate Limit របស់ Telegram

    summary = (
        "✅ *ការផ្ញើ Broadcast បានបញ្ចប់!*\n"
        f"• សរុប: `{len(user_ids)}`\n"
        f"• ជោគជ័យ: `{success}`\n"
        f"• បរាជ័យ: `{failed}`\n\n"
        f"{CREATOR_MD}"
    )
    bot.edit_message_text(
        summary,
        message.chat.id,
        status_msg.message_id,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


@bot.message_handler(func=lambda m: True, content_types=["text"])
def handle_link(message):
    save_user(message.from_user)
    url = extract_tiktok_url(message.text)

    if not url:
        bot.reply_to(
            message,
            f"⚠️ សូមផ្ញើ Link របស់ *TikTok* ដែលត្រឹមត្រូវ!\n\n{CREATOR_MD}",
            parse_mode="Markdown",
            disable_web_page_preview=True
        )
        return

    short_id = store_url(url)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("🎬 ទាញយក Video", callback_data=f"dl:video:{short_id}"),
        types.InlineKeyboardButton("🎵 ទាញយក Music", callback_data=f"dl:music:{short_id}")
    )

    bot.reply_to(
        message,
        f"🔗 បានទទួល Link TikTok!\nសូមជ្រើសរើសប្រភេទដែលអ្នកចង់ទាញយក៖\n\n{CREATOR_MD}",
        reply_markup=markup,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("dl:"))
def handle_download(call):
    save_user(call.from_user)
    parts = call.data.split(":")
    if len(parts) != 3:
        bot.answer_callback_query(call.id, "ទិន្នន័យមិនត្រឹមត្រូវ!")
        return

    _, mode, short_id = parts
    url = get_url(short_id)

    if not url:
        bot.answer_callback_query(call.id, "Link ផុតកំណត់ហើយ សូមផ្ញើម្តងទៀត!", show_alert=True)
        return

    label = "Video" if mode == "video" else "Music (MP3)"
    bot.answer_callback_query(call.id, f"កំពុងទាញយក {label}...")

    status_msg = bot.send_message(
        call.message.chat.id,
        f"⏳ កំពុងទាញយក *{label}* ពី TikTok... សូមរង់ចាំបន្តិច!",
        parse_mode="Markdown"
    )

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path, title, uploader = download_tiktok(url, mode, tmpdir)

            if not file_path or not os.path.exists(file_path):
                raise RuntimeError("Download failed")

            if os.path.getsize(file_path) > MAX_FILE_SIZE:
                bot.edit_message_text(
                    f"❌ File មានទំហំធំជាង 50MB មិនអាចផ្ញើតាម Telegram Bot បានទេ!\n\n{CREATOR_MD}",
                    call.message.chat.id,
                    status_msg.message_id,
                    parse_mode="Markdown",
                    disable_web_page_preview=True
                )
                return

            caption = (
                f"📌 *ចំណងជើង:* {escape_md(title)}\n"
                f"👤 *ម្ចាស់វីដេអូ:* {escape_md(uploader)}\n\n"
                f"{CREATOR_MD}"
            )

            with open(file_path, "rb") as media:
                if mode == "video":
                    bot.send_chat_action(call.message.chat.id, "upload_video")
                    bot.send_video(
                        call.message.chat.id,
                        media,
                        caption=caption,
                        parse_mode="Markdown",
                        supports_streaming=True,
                        timeout=120
                    )
                    increment_stat("video_downloads")
                else:
                    bot.send_chat_action(call.message.chat.id, "upload_audio")
                    bot.send_audio(
                        call.message.chat.id,
                        media,
                        caption=caption,
                        parse_mode="Markdown",
                        title=title,
                        performer=uploader,
                        timeout=120
                    )
                    increment_stat("music_downloads")

            try:
                bot.delete_message(call.message.chat.id, status_msg.message_id)
            except Exception:
                pass

    except Exception as e:
        print(f"Download error: {e}")
        bot.edit_message_text(
            f"❌ មិនអាចទាញយកបានទេ! សូមពិនិត្យមើល Link (អាចជាវីដេអូ Private ឬ Link ខូច) រួចសាកម្តងទៀត។\n\n{CREATOR_MD}",
            call.message.chat.id,
            status_msg.message_id,
            parse_mode="Markdown",
            disable_web_page_preview=True
        )


# ================= Web Server សម្រាប់ Render & UptimeRobot =================
@app.route("/", methods=["GET", "HEAD"])
def health_check():
    return "TikTok Telegram Bot is running 24/7!", 200


def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    serve(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    init_db()

    web_thread = threading.Thread(target=run_web_server, daemon=True)
    web_thread.start()

    print("Bot is running...")
    bot.remove_webhook()
    bot.infinity_polling(skip_pending=True, timeout=60, long_polling_timeout=60)