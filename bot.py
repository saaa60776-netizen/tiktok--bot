import io
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from urllib.parse import urlparse

import requests
import telebot
import yt_dlp
from flask import Flask
from PIL import Image, ImageOps
from telebot import types
from waitress import serve


# =========================================================
# Configuration
# =========================================================

# កុំដាក់ Bot Token ផ្ទាល់ក្នុងកូដ
# សូមកំណត់ BOT_TOKEN ក្នុង Environment Variables
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7737854618"))
CREATOR_USERNAME = os.environ.get(
    "CREATOR_USERNAME",
    "nhorsokea"
).lstrip("@")

if not BOT_TOKEN:
    raise RuntimeError(
        "រកមិនឃើញ BOT_TOKEN! "
        "សូមកំណត់ BOT_TOKEN ក្នុង Environment Variables។"
    )

CREATOR_MD = (
    f"👨‍💻 *អ្នកបង្កើត Bot:* "
    f"[@{CREATOR_USERNAME}](https://t.me/{CREATOR_USERNAME})"
)

# ដែនកំណត់សម្រាប់ Video/Audio តាម Telegram Bot API ធម្មតា
MAX_MEDIA_FILE_SIZE = 50 * 1024 * 1024  # 50 MB

# ដែនកំណត់រូបភាពដែលទាញពី API មុនពេលបំប្លែង
MAX_SOURCE_PHOTO_SIZE = 25 * 1024 * 1024  # 25 MB

DB_PATH = os.environ.get("DB_PATH", "bot_data.db")
START_TIME = time.time()

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
app = Flask(__name__)

# រក្សាទុក TikTok URL បណ្តោះអាសន្នសម្រាប់ Inline Button
pending_lock = threading.Lock()
PENDING_URLS = OrderedDict()
MAX_PENDING_URLS = 500

# ការពារ Database កុំឱ្យសរសេរជាន់គ្នាក្នុង Thread ផ្សេងៗ
db_lock = threading.Lock()


# =========================================================
# Database
# =========================================================

@contextmanager
def db_connection():
    """បង្កើត និងបិទ SQLite Connection ដោយសុវត្ថិភាព"""
    with db_lock:
        connection = sqlite3.connect(DB_PATH, timeout=30)

        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def init_db():
    with db_connection() as connection:
        cursor = connection.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at INTEGER
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            )
        """)

        cursor.execute("""
            INSERT OR IGNORE INTO stats (key, value)
            VALUES ('video_downloads', 0)
        """)

        cursor.execute("""
            INSERT OR IGNORE INTO stats (key, value)
            VALUES ('music_downloads', 0)
        """)

        cursor.execute("""
            INSERT OR IGNORE INTO stats (key, value)
            VALUES ('photo_downloads', 0)
        """)


def save_user(user):
    """រក្សាទុក ឬ Update ព័ត៌មានអ្នកប្រើប្រាស់"""
    with db_connection() as connection:
        cursor = connection.cursor()

        cursor.execute("""
            INSERT INTO users (
                user_id,
                username,
                first_name,
                joined_at
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
        """, (
            user.id,
            user.username or "",
            user.first_name or "",
            int(time.time())
        ))


def increment_stat(key):
    allowed_keys = {
        "video_downloads",
        "music_downloads",
        "photo_downloads"
    }

    if key not in allowed_keys:
        return

    with db_connection() as connection:
        cursor = connection.cursor()
        cursor.execute("""
            UPDATE stats
            SET value = value + 1
            WHERE key = ?
        """, (key,))


def get_stats():
    with db_connection() as connection:
        cursor = connection.cursor()

        cursor.execute("SELECT COUNT(*) FROM users")
        total_users = cursor.fetchone()[0]

        cursor.execute("SELECT key, value FROM stats")
        data = dict(cursor.fetchall())

    return (
        total_users,
        data.get("video_downloads", 0),
        data.get("music_downloads", 0),
        data.get("photo_downloads", 0)
    )


def get_all_user_ids():
    with db_connection() as connection:
        cursor = connection.cursor()
        cursor.execute("SELECT user_id FROM users")
        return [row[0] for row in cursor.fetchall()]


# =========================================================
# Helper Functions
# =========================================================

URL_REGEX = re.compile(r"https?://[^\s]+")


def extract_tiktok_url(text):
    """រក និងផ្ទៀងផ្ទាត់ TikTok URL ពីសារ"""
    if not text:
        return None

    for url in URL_REGEX.findall(text):
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()

            if parsed.scheme not in ("http", "https"):
                continue

            if host == "tiktok.com" or host.endswith(".tiktok.com"):
                return url

        except Exception:
            continue

    return None


def escape_md(text):
    """
    ការពារអក្សរពិសេសកុំឱ្យខូច Telegram Markdown
    """
    if text is None:
        return ""

    text = str(text)

    for character in ("\\", "_", "*", "`", "["):
        text = text.replace(
            character,
            "\\" + character
        )

    return text


def format_uptime(seconds):
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{days}d {hours}h {minutes}m {seconds}s"


def store_pending_url(url):
    short_id = uuid.uuid4().hex[:8]

    with pending_lock:
        PENDING_URLS[short_id] = url

        if len(PENDING_URLS) > MAX_PENDING_URLS:
            PENDING_URLS.popitem(last=False)

    return short_id


def get_pending_url(short_id):
    with pending_lock:
        return PENDING_URLS.get(short_id)


# =========================================================
# TikTok Video/Music Downloader
# =========================================================

def download_tiktok_media(url, mode, tmpdir):
    """
    mode='video' -> MP4
    mode='music' -> MP3
    """
    if mode == "video":
        ydl_options = {
            "format": (
                "bv*[ext=mp4]+ba[ext=m4a]/"
                "b[ext=mp4]/"
                "best"
            ),
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(
                tmpdir,
                "%(id)s.%(ext)s"
            ),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "max_filesize": MAX_MEDIA_FILE_SIZE,
        }
        expected_extension = ".mp4"

    elif mode == "music":
        ydl_options = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(
                tmpdir,
                "%(id)s.%(ext)s"
            ),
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
        expected_extension = ".mp3"

    else:
        raise ValueError("Unsupported media mode")

    with yt_dlp.YoutubeDL(ydl_options) as ydl:
        info = ydl.extract_info(
            url,
            download=True
        )

    if not info:
        raise RuntimeError("Cannot read TikTok media information")

    files = [
        os.path.join(tmpdir, filename)
        for filename in os.listdir(tmpdir)
    ]

    expected_files = [
        path for path in files
        if path.lower().endswith(expected_extension)
    ]

    if expected_files:
        file_path = expected_files[0]
    else:
        completed_files = [
            path for path in files
            if not path.endswith((".part", ".ytdl"))
        ]
        file_path = (
            completed_files[0]
            if completed_files
            else None
        )

    title = str(
        info.get("title")
        or "TikTok Media"
    )[:100]

    uploader = str(
        info.get("uploader")
        or info.get("creator")
        or "TikTok"
    )[:100]

    return file_path, title, uploader


# =========================================================
# TikTok Photo/Slideshow Downloader
# =========================================================

def download_tiktok_photos(page_url, tmpdir):
    """
    ទាញយករូបភាពពី TikTok Photo/Slideshow
    ដោយប្រើ Public API របស់ tikwm.com
    """
    response = requests.get(
        "https://www.tikwm.com/api/",
        params={"url": page_url},
        headers={
            "User-Agent": "Mozilla/5.0"
        },
        timeout=30
    )
    response.raise_for_status()

    payload = response.json()

    if payload.get("code") not in (0, "0"):
        raise RuntimeError(
            payload.get("msg")
            or "Photo API error"
        )

    data = payload.get("data") or {}

    image_urls = [
        url.strip()
        for url in (data.get("images") or [])
        if isinstance(url, str) and url.strip()
    ]

    if not image_urls:
        raise ValueError("NOT_PHOTO_POST")

    photo_paths = []

    # TikTok Slideshow អាចមានរហូតដល់ 35 រូប
    for index, image_url in enumerate(
        image_urls[:35],
        start=1
    ):
        if image_url.startswith("//"):
            image_url = "https:" + image_url
        elif image_url.startswith("/"):
            image_url = (
                "https://www.tikwm.com"
                + image_url
            )

        image_response = requests.get(
            image_url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.tiktok.com/",
            },
            timeout=45
        )
        image_response.raise_for_status()

        content = image_response.content

        if len(content) > MAX_SOURCE_PHOTO_SIZE:
            raise ValueError("PHOTO_TOO_LARGE")

        # បំប្លែងរូបភាពទៅ JPEG
        # ដើម្បីឱ្យ Telegram ទទួលបានងាយ
        with Image.open(
            io.BytesIO(content)
        ) as source_image:
            image = ImageOps.exif_transpose(
                source_image
            )
            image.load()

            has_alpha = (
                image.mode in ("RGBA", "LA")
                or (
                    image.mode == "P"
                    and "transparency" in image.info
                )
            )

            if has_alpha:
                rgba_image = image.convert("RGBA")

                background = Image.new(
                    "RGB",
                    rgba_image.size,
                    "white"
                )

                background.paste(
                    rgba_image,
                    mask=rgba_image.getchannel("A")
                )

                image = background
            else:
                image = image.convert("RGB")

            # កាត់បន្ថយទំហំរូបភាពធំពេក
            image.thumbnail((2560, 2560))

            photo_path = os.path.join(
                tmpdir,
                f"photo_{index:02d}.jpg"
            )

            image.save(
                photo_path,
                format="JPEG",
                quality=90,
                optimize=True
            )

            photo_paths.append(photo_path)

    title = str(
        data.get("title")
        or "TikTok Photo"
    )[:100]

    author = data.get("author") or {}

    if isinstance(author, dict):
        uploader = (
            author.get("nickname")
            or author.get("unique_id")
            or "TikTok"
        )
    else:
        uploader = str(author)

    uploader = str(uploader)[:100]

    return photo_paths, title, uploader


def send_tiktok_photos(
    chat_id,
    photo_paths,
    caption
):
    """
    រូប១ផ្ញើជា Photo ធម្មតា
    រូបច្រើនផ្ញើជា Album

    Telegram អនុញ្ញាត 2-10 រូបក្នុង Media Group មួយ
    """
    if not photo_paths:
        raise ValueError("No photos to send")

    for offset in range(
        0,
        len(photo_paths),
        10
    ):
        chunk = photo_paths[offset:offset + 10]

        # ដាក់ Caption តែ Album ដំបូង
        current_caption = (
            caption
            if offset == 0
            else None
        )

        if len(chunk) == 1:
            with open(chunk[0], "rb") as photo:
                bot.send_photo(
                    chat_id,
                    photo,
                    caption=current_caption,
                    parse_mode=(
                        "Markdown"
                        if current_caption
                        else None
                    ),
                    timeout=120
                )

            continue

        with ExitStack() as stack:
            media_group = []

            for index, path in enumerate(chunk):
                photo = stack.enter_context(
                    open(path, "rb")
                )

                if index == 0 and current_caption:
                    media_group.append(
                        types.InputMediaPhoto(
                            photo,
                            caption=current_caption,
                            parse_mode="Markdown"
                        )
                    )
                else:
                    media_group.append(
                        types.InputMediaPhoto(photo)
                    )

            bot.send_media_group(
                chat_id,
                media_group,
                timeout=120
            )


# =========================================================
# Telegram Commands
# =========================================================

@bot.message_handler(commands=["start", "help"])
def command_start(message):
    save_user(message.from_user)

    first_name = escape_md(
        message.from_user.first_name
        or "មិត្តភក្តិ"
    )

    text = (
        f"👋 សួស្តី *{first_name}*!\n\n"
        "🎬 ខ្ញុំជា Bot សម្រាប់ទាញយក "
        "*Video*, *Music* និង *Photo* ពី *TikTok*។\n\n"
        "📌 *របៀបប្រើប្រាស់៖*\n"
        "1. Copy Link ពី TikTok\n"
        "2. ផ្ញើ Link នោះមកខ្ញុំ\n"
        "3. ចុចជ្រើសរើស *Video*, *Music* ឬ *Photo*\n\n"
        f"{CREATOR_MD}"
    )

    bot.reply_to(
        message,
        text,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


@bot.message_handler(commands=["stats"])
def command_stats(message):
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(
            message,
            "⛔ អ្នកមិនមានសិទ្ធិប្រើ Command នេះទេ!"
        )
        return

    (
        total_users,
        video_downloads,
        music_downloads,
        photo_downloads
    ) = get_stats()

    uptime = format_uptime(
        int(time.time() - START_TIME)
    )

    text = (
        "📊 *ស្ថិតិរបស់ Bot (Bot Statistics)*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 អ្នកប្រើប្រាស់សរុប: "
        f"`{total_users}` នាក់\n"
        f"🎬 ទាញយក Video សរុប: "
        f"`{video_downloads}` ដង\n"
        f"🎵 ទាញយក Music សរុប: "
        f"`{music_downloads}` ដង\n"
        f"🖼️ ទាញយករូបថតសរុប: "
        f"`{photo_downloads}` ដង\n"
        f"⏱️ ដំណើរការបាន: `{uptime}`\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{CREATOR_MD}"
    )

    bot.reply_to(
        message,
        text,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


@bot.message_handler(commands=["broadcast"])
def command_broadcast(message):
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(
            message,
            "⛔ អ្នកមិនមានសិទ្ធិប្រើ Command នេះទេ!"
        )
        return

    original_text = (
        message.text
        or message.caption
        or ""
    )

    text_parts = original_text.split(
        maxsplit=1
    )

    broadcast_text = (
        text_parts[1].strip()
        if len(text_parts) > 1
        else ""
    )

    reply_message = message.reply_to_message

    if not broadcast_text and not reply_message:
        instructions = (
            "📢 *របៀបប្រើ Broadcast៖*\n\n"
            "1. វាយ `/broadcast សារដែលចង់ផ្ញើ`\n"
            "2. ឬ *Reply* លើសារ រូបភាព "
            "Video ឬ File រួចវាយ `/broadcast`"
        )

        bot.reply_to(
            message,
            instructions,
            parse_mode="Markdown"
        )
        return

    user_ids = get_all_user_ids()

    status_message = bot.reply_to(
        message,
        "⏳ កំពុងផ្ញើសារ Broadcast ទៅកាន់ "
        f"អ្នកប្រើប្រាស់ `{len(user_ids)}` នាក់...",
        parse_mode="Markdown"
    )

    success_count = 0
    failed_count = 0

    for user_id in user_ids:
        try:
            if reply_message:
                bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=message.chat.id,
                    message_id=reply_message.message_id
                )
            else:
                bot.send_message(
                    user_id,
                    broadcast_text
                )

            success_count += 1

        except Exception as error:
            failed_count += 1
            print(
                f"Broadcast failed for "
                f"{user_id}: {error}"
            )

        # កាត់បន្ថយបញ្ហា Telegram Rate Limit
        time.sleep(0.05)

    summary = (
        "✅ *ការផ្ញើ Broadcast បានបញ្ចប់!*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 សរុប: `{len(user_ids)}` នាក់\n"
        f"✅ ជោគជ័យ: `{success_count}` នាក់\n"
        f"❌ បរាជ័យ: `{failed_count}` នាក់\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{CREATOR_MD}"
    )

    bot.edit_message_text(
        summary,
        message.chat.id,
        status_message.message_id,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


# =========================================================
# Receive TikTok Link
# =========================================================

@bot.message_handler(
    func=lambda message: True,
    content_types=["text"]
)
def handle_tiktok_link(message):
    save_user(message.from_user)

    url = extract_tiktok_url(message.text)

    if not url:
        bot.reply_to(
            message,
            "⚠️ សូមផ្ញើ Link របស់ *TikTok* "
            "ដែលត្រឹមត្រូវ!\n\n"
            f"{CREATOR_MD}",
            parse_mode="Markdown",
            disable_web_page_preview=True
        )
        return

    short_id = store_pending_url(url)

    video_button = types.InlineKeyboardButton(
        "🎬 ទាញយក Video",
        callback_data=f"dl:video:{short_id}"
    )

    music_button = types.InlineKeyboardButton(
        "🎵 ទាញយក Music",
        callback_data=f"dl:music:{short_id}"
    )

    photo_button = types.InlineKeyboardButton(
        "🖼️ ទាញយករូបថត",
        callback_data=f"dl:photo:{short_id}"
    )

    keyboard = types.InlineKeyboardMarkup()
    keyboard.row(
        video_button,
        music_button
    )
    keyboard.row(photo_button)

    bot.reply_to(
        message,
        "🔗 បានទទួល Link TikTok!\n"
        "សូមជ្រើសរើសប្រភេទដែលអ្នកចង់ទាញយក៖\n\n"
        "• *Video* — សម្រាប់វីដេអូ\n"
        "• *Music* — សម្រាប់បំប្លែងជា MP3\n"
        "• *Photo* — សម្រាប់ Photo/Slideshow\n\n"
        f"{CREATOR_MD}",
        reply_markup=keyboard,
        parse_mode="Markdown",
        disable_web_page_preview=True
    )


# =========================================================
# Download Button Handler
# =========================================================

@bot.callback_query_handler(
    func=lambda call: (
        call.data
        and call.data.startswith("dl:")
    )
)
def handle_download(call):
    save_user(call.from_user)

    data_parts = call.data.split(":")

    if len(data_parts) != 3:
        bot.answer_callback_query(
            call.id,
            "ទិន្នន័យមិនត្រឹមត្រូវ!"
        )
        return

    _, mode, short_id = data_parts

    url = get_pending_url(short_id)

    if not url:
        bot.answer_callback_query(
            call.id,
            "Link ផុតកំណត់ហើយ សូមផ្ញើ Link ម្តងទៀត!",
            show_alert=True
        )
        return

    if mode not in ("video", "music", "photo"):
        bot.answer_callback_query(
            call.id,
            "ប្រភេទ Download មិនត្រឹមត្រូវ!"
        )
        return

    # =====================================================
    # Photo/Slideshow
    # =====================================================

    if mode == "photo":
        bot.answer_callback_query(
            call.id,
            "កំពុងទាញយករូបថត..."
        )

        status_message = bot.send_message(
            call.message.chat.id,
            "⏳ កំពុងទាញយករូបថតពី TikTok... "
            "សូមរង់ចាំ!\n\n"
            f"{CREATOR_MD}",
            parse_mode="Markdown",
            disable_web_page_preview=True
        )

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                (
                    photo_paths,
                    title,
                    uploader
                ) = download_tiktok_photos(
                    url,
                    tmpdir
                )

                caption = (
                    f"📌 *ចំណងជើង:* "
                    f"{escape_md(title)}\n"
                    f"👤 *ម្ចាស់ផុស:* "
                    f"{escape_md(uploader)}\n"
                    f"🖼️ *ចំនួនរូប:* "
                    f"`{len(photo_paths)}`\n\n"
                    f"{CREATOR_MD}"
                )

                send_tiktok_photos(
                    call.message.chat.id,
                    photo_paths,
                    caption
                )

                # រាប់ជោគជ័យ 1 ដងក្នុង 1 Photo Post
                increment_stat(
                    "photo_downloads"
                )

            try:
                bot.delete_message(
                    call.message.chat.id,
                    status_message.message_id
                )
            except Exception:
                pass

        except Exception as error:
            print(
                f"Photo download error: {error}"
            )

            if str(error) == "NOT_PHOTO_POST":
                reason = (
                    "Link នេះមិនមែនជា TikTok "
                    "Photo/Slideshow ទេ។ "
                    "បើវាជាវីដេអូ សូមប្រើប៊ូតុង "
                    "*Video* ឬ *Music* វិញ។"
                )
            elif str(error) == "PHOTO_TOO_LARGE":
                reason = (
                    "រូបភាពមានទំហំធំពេក "
                    "មិនអាចទាញយកបានទេ។"
                )
            else:
                reason = (
                    "មិនអាចទាញយករូបថតបានទេ។ "
                    "សូមពិនិត្យថា Post ជា Public "
                    "ហើយសាកល្បងម្តងទៀត។"
                )

            bot.edit_message_text(
                f"❌ {reason}\n\n{CREATOR_MD}",
                call.message.chat.id,
                status_message.message_id,
                parse_mode="Markdown",
                disable_web_page_preview=True
            )

        return

    # =====================================================
    # Video/Music
    # =====================================================

    media_label = (
        "Video"
        if mode == "video"
        else "Music (MP3)"
    )

    bot.answer_callback_query(
        call.id,
        f"កំពុងទាញយក {media_label}..."
    )

    status_message = bot.send_message(
        call.message.chat.id,
        f"⏳ កំពុងទាញយក *{media_label}* "
        "ពី TikTok... សូមរង់ចាំ!\n\n"
        f"{CREATOR_MD}",
        parse_mode="Markdown",
        disable_web_page_preview=True
    )

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            (
                file_path,
                title,
                uploader
            ) = download_tiktok_media(
                url,
                mode,
                tmpdir
            )

            if (
                not file_path
                or not os.path.exists(file_path)
            ):
                raise RuntimeError(
                    "Downloaded file not found"
                )

            file_size = os.path.getsize(
                file_path
            )

            if file_size > MAX_MEDIA_FILE_SIZE:
                bot.edit_message_text(
                    "❌ File មានទំហំធំជាង 50MB "
                    "មិនអាចផ្ញើតាម Telegram "
                    "Bot បានទេ!\n\n"
                    f"{CREATOR_MD}",
                    call.message.chat.id,
                    status_message.message_id,
                    parse_mode="Markdown",
                    disable_web_page_preview=True
                )
                return

            caption = (
                f"📌 *ចំណងជើង:* "
                f"{escape_md(title)}\n"
                f"👤 *ម្ចាស់វីដេអូ:* "
                f"{escape_md(uploader)}\n\n"
                f"{CREATOR_MD}"
            )

            with open(file_path, "rb") as media_file:
                if mode == "video":
                    bot.send_chat_action(
                        call.message.chat.id,
                        "upload_video"
                    )

                    bot.send_video(
                        call.message.chat.id,
                        media_file,
                        caption=caption,
                        parse_mode="Markdown",
                        supports_streaming=True,
                        timeout=120
                    )

                    increment_stat(
                        "video_downloads"
                    )

                else:
                    bot.send_chat_action(
                        call.message.chat.id,
                        "upload_audio"
                    )

                    bot.send_audio(
                        call.message.chat.id,
                        media_file,
                        caption=caption,
                        parse_mode="Markdown",
                        title=title[:64],
                        performer=uploader[:64],
                        timeout=120
                    )

                    increment_stat(
                        "music_downloads"
                    )

        try:
            bot.delete_message(
                call.message.chat.id,
                status_message.message_id
            )
        except Exception:
            pass

    except Exception as error:
        print(
            f"{mode} download error: {error}"
        )

        try:
            bot.edit_message_text(
                "❌ មិនអាចទាញយកបានទេ!\n"
                "សូមពិនិត្យថា Link ជា Public "
                "និងត្រឹមត្រូវ រួចសាកល្បងម្តងទៀត។\n\n"
                f"{CREATOR_MD}",
                call.message.chat.id,
                status_message.message_id,
                parse_mode="Markdown",
                disable_web_page_preview=True
            )
        except Exception:
            pass


# =========================================================
# Web Server សម្រាប់ Render និង UptimeRobot
# =========================================================

@app.route("/", methods=["GET", "HEAD"])
def home():
    return (
        "TikTok Telegram Bot is running 24/7!",
        200
    )


@app.route("/health", methods=["GET", "HEAD"])
def health():
    return {
        "status": "ok",
        "service": "tiktok-telegram-bot"
    }, 200


def run_web_server():
    port = int(
        os.environ.get("PORT", "10000")
    )

    serve(
        app,
        host="0.0.0.0",
        port=port
    )


# =========================================================
# Start Bot
# =========================================================

if __name__ == "__main__":
    init_db()

    web_thread = threading.Thread(
        target=run_web_server,
        daemon=True
    )
    web_thread.start()

    print("Web server started.")
    print("Telegram bot is starting...")

    bot.remove_webhook()

    bot.infinity_polling(
        skip_pending=True,
        timeout=60,
        long_polling_timeout=60
    )
