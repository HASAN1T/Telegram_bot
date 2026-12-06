import logging
import os
import tempfile
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
import yt_dlp
import requests

# ============================================================
# الإعدادات الأساسية
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("❌ BOT_TOKEN غير موجود. أضفه إلى متغيرات البيئة.")

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 ميجابايت (حد Telegram)
REQUEST_TIMEOUT = 20              # ثانية

# ============================================================
# التسجيل
# ============================================================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============================================================
# تحديد مسار FFmpeg (للملفات المدمجة في bin/)
# ============================================================
FFMPEG_DIR = os.path.join(os.path.dirname(__file__), "bin")

# ============================================================
# دوال مساعدة
# ============================================================
def get_media_type(url: str) -> str | None:
    """تحديد نوع الملف من امتداد الرابط."""
    url_lower = url.lower().split("?")[0]  # تجاهل معاملات الاستعلام
    if url_lower.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
        return "image"
    if url_lower.endswith(".pdf"):
        return "pdf"
    return None


def is_valid_url(url: str) -> bool:
    """التحقق من صحة الرابط."""
    return url.startswith(("http://", "https://"))


# ============================================================
# معالج /start
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "مرحباً! 👋\n\n"
        "أرسل لي رابطًا لتنزيله:\n"
        "• 🎥 فيديو (YouTube, TikTok, Instagram, Facebook...)\n"
        "• 🎵 صوت (MP3)\n"
        "• 🖼️ صورة مباشرة (.jpg, .png...)\n"
        "• 📄 ملف PDF مباشر"
    )


# ============================================================
# معالج الرسائل النصية (الروابط)
# ============================================================
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = update.message.text.strip()

    if not is_valid_url(url):
        await update.message.reply_text("⚠️ يرجى إرسال رابط صحيح يبدأ بـ http:// أو https://")
        return

    media_type = get_media_type(url)

    # --- صورة مباشرة ---
    if media_type == "image":
        await _handle_direct_image(update, url)
        return

    # --- PDF مباشر ---
    if media_type == "pdf":
        await _handle_direct_pdf(update, url)
        return

    # --- فيديو/صوت عبر yt-dlp ---
    await _handle_media_link(update, context, url)


async def _handle_direct_image(update: Update, url: str) -> None:
    """تنزيل وإرسال صورة مباشرة."""
    try:
        await update.message.reply_text("⏳ جارٍ تنزيل الصورة...")
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()

        if len(resp.content) > MAX_FILE_SIZE:
            await update.message.reply_text("⚠️ الصورة كبيرة جدًا (أكثر من 50 ميجابايت).")
            return

        await update.message.reply_photo(photo=resp.content)
    except Exception as exc:
        logger.exception("Image download failed")
        await update.message.reply_text(f"❌ فشل التنزيل: {str(exc)[:200]}")


async def _handle_direct_pdf(update: Update, url: str) -> None:
    """تنزيل وإرسال PDF مباشر."""
    try:
        await update.message.reply_text("⏳ جارٍ تنزيل ملف PDF...")
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()

        if len(resp.content) > MAX_FILE_SIZE:
            await update.message.reply_text("⚠️ الملف كبير جدًا (أكثر من 50 ميجابايت).")
            return

        await update.message.reply_document(
            document=resp.content,
            filename=Path(url).name or "document.pdf",
        )
    except Exception as exc:
        logger.exception("PDF download failed")
        await update.message.reply_text(f"❌ فشل التنزيل: {str(exc)[:200]}")


async def _handle_media_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    """استخراج معلومات الفيديو وعرض خيارات التنزيل."""
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)

        has_audio = info.get("acodec") not in (None, "none")
        keyboard = [[InlineKeyboardButton("🎥 فيديو", callback_data="video")]]
        if has_audio:
            keyboard[0].append(InlineKeyboardButton("🎵 صوت", callback_data="audio"))

        context.user_data["url"] = url
        await update.message.reply_text(
            "اختر التنسيق:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as exc:
        logger.exception("Media info extraction failed")
        await update.message.reply_text(f"❌ الرابط غير مدعوم أو غير صالح: {str(exc)[:150]}")


# ============================================================
# معالج الأزرار (تنزيل الفيديو/الصوت)
# ============================================================
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    choice = query.data
    url = context.user_data.get("url")

    if not url:
        await query.edit_message_text("⚠️ انتهت الجلسة. أرسل رابطًا جديدًا.")
        return

    await query.edit_message_text("⏳ جارٍ التنزيل... قد يستغرق ذلك دقيقة.")

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            ydl_opts = {
                "outtmpl": os.path.join(temp_dir, "%(title).50s.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "ffmpeg_location": FFMPEG_DIR,
            }

            if choice == "audio":
                ydl_opts.update({
                    "format": "bestaudio/best",
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }],
                })
            else:
                ydl_opts.update({
                    "format": "best[height<=720]",
                    "merge_output_format": "mp4",
                })

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                file_path = Path(ydl.prepare_filename(info))

                if choice == "audio":
                    file_path = file_path.with_suffix(".mp3")

            if not file_path.exists():
                raise FileNotFoundError("لم يتم إنشاء الملف بعد التنزيل.")

            file_size = file_path.stat().st_size
            if file_size > MAX_FILE_SIZE:
                await query.edit_message_text("⚠️ الملف كبير جدًا (أكثر من 50 ميجابايت).")
                return

            # إرسال الملف إلى Telegram
            await query.edit_message_text("✅ اكتمل التنزيل، جارٍ الإرسال إلى Telegram...")

            with file_path.open("rb") as media_file:
                if choice == "audio":
                    await query.message.reply_audio(
                        audio=media_file,
                        filename=file_path.name,
                        title=file_path.stem[:64],
                    )
                else:
                    await query.message.reply_video(
                        video=media_file,
                        filename=file_path.name,
                        supports_streaming=True,
                    )

            await query.edit_message_text("🎉 تم إرسال الملف بنجاح!")

    except Exception as exc:
        logger.exception("Media download failed")
        await query.edit_message_text(f"❌ فشل التنزيل: {str(exc)[:250]}")


# ============================================================
# دالة التشغيل الرئيسية (Webhook / Polling)
# ============================================================
def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))
import logging
import os
import tempfile
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
import yt_dlp
import requests

# ============================================================
# الإعدادات الأساسية
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("❌ BOT_TOKEN غير موجود. أضفه إلى متغيرات البيئة.")

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 ميجابايت (حد Telegram)
REQUEST_TIMEOUT = 20              # ثانية

# ============================================================
# التسجيل
# ============================================================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============================================================
# تحديد مسار FFmpeg (للملفات المدمجة في bin/)
# ============================================================
FFMPEG_DIR = os.path.join(os.path.dirname(__file__), "bin")

# ============================================================
# دوال مساعدة
# ============================================================
def get_media_type(url: str) -> str | None:
    """تحديد نوع الملف من امتداد الرابط."""
    url_lower = url.lower().split("?")[0]  # تجاهل معاملات الاستعلام
    if url_lower.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
        return "image"
    if url_lower.endswith(".pdf"):
        return "pdf"
    return None


def is_valid_url(url: str) -> bool:
    """التحقق من صحة الرابط."""
    return url.startswith(("http://", "https://"))


# ============================================================
# معالج /start
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "مرحباً! 👋\n\n"
        "أرسل لي رابطًا لتنزيله:\n"
        "• 🎥 فيديو (YouTube, TikTok, Instagram, Facebook...)\n"
        "• 🎵 صوت (MP3)\n"
        "• 🖼️ صورة مباشرة (.jpg, .png...)\n"
        "• 📄 ملف PDF مباشر"
    )


# ============================================================
# معالج الرسائل النصية (الروابط)
# ============================================================
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = update.message.text.strip()

    if not is_valid_url(url):
        await update.message.reply_text("⚠️ يرجى إرسال رابط صحيح يبدأ بـ http:// أو https://")
        return

    media_type = get_media_type(url)

    # --- صورة مباشرة ---
    if media_type == "image":
        await _handle_direct_image(update, url)
        return

    # --- PDF مباشر ---
    if media_type == "pdf":
        await _handle_direct_pdf(update, url)
        return

    # --- فيديو/صوت عبر yt-dlp ---
    await _handle_media_link(update, context, url)


async def _handle_direct_image(update: Update, url: str) -> None:
    """تنزيل وإرسال صورة مباشرة."""
    try:
        await update.message.reply_text("⏳ جارٍ تنزيل الصورة...")
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()

        if len(resp.content) > MAX_FILE_SIZE:
            await update.message.reply_text("⚠️ الصورة كبيرة جدًا (أكثر من 50 ميجابايت).")
            return

        await update.message.reply_photo(photo=resp.content)
    except Exception as exc:
        logger.exception("Image download failed")
        await update.message.reply_text(f"❌ فشل التنزيل: {str(exc)[:200]}")


async def _handle_direct_pdf(update: Update, url: str) -> None:
    """تنزيل وإرسال PDF مباشر."""
    try:
        await update.message.reply_text("⏳ جارٍ تنزيل ملف PDF...")
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()

        if len(resp.content) > MAX_FILE_SIZE:
            await update.message.reply_text("⚠️ الملف كبير جدًا (أكثر من 50 ميجابايت).")
            return

        await update.message.reply_document(
            document=resp.content,
            filename=Path(url).name or "document.pdf",
        )
    except Exception as exc:
        logger.exception("PDF download failed")
        await update.message.reply_text(f"❌ فشل التنزيل: {str(exc)[:200]}")


async def _handle_media_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    """استخراج معلومات الفيديو وعرض خيارات التنزيل."""
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)

        has_audio = info.get("acodec") not in (None, "none")
        keyboard = [[InlineKeyboardButton("🎥 فيديو", callback_data="video")]]
        if has_audio:
            keyboard[0].append(InlineKeyboardButton("🎵 صوت", callback_data="audio"))

        context.user_data["url"] = url
        await update.message.reply_text(
            "اختر التنسيق:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as exc:
        logger.exception("Media info extraction failed")
        await update.message.reply_text(f"❌ الرابط غير مدعوم أو غير صالح: {str(exc)[:150]}")


# ============================================================
# معالج الأزرار (تنزيل الفيديو/الصوت)
# ============================================================
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    choice = query.data
    url = context.user_data.get("url")

    if not url:
        await query.edit_message_text("⚠️ انتهت الجلسة. أرسل رابطًا جديدًا.")
        return

    await query.edit_message_text("⏳ جارٍ التنزيل... قد يستغرق ذلك دقيقة.")

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            ydl_opts = {
                "outtmpl": os.path.join(temp_dir, "%(title).50s.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "ffmpeg_location": FFMPEG_DIR,
            }

            if choice == "audio":
                ydl_opts.update({
                    "format": "bestaudio/best",
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }],
                })
            else:
                ydl_opts.update({
                    "format": "best[height<=720]",
                    "merge_output_format": "mp4",
                })

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                file_path = Path(ydl.prepare_filename(info))

                if choice == "audio":
                    file_path = file_path.with_suffix(".mp3")

            if not file_path.exists():
                raise FileNotFoundError("لم يتم إنشاء الملف بعد التنزيل.")

            file_size = file_path.stat().st_size
            if file_size > MAX_FILE_SIZE:
                await query.edit_message_text("⚠️ الملف كبير جدًا (أكثر من 50 ميجابايت).")
                return

            # إرسال الملف إلى Telegram
            await query.edit_message_text("✅ اكتمل التنزيل، جارٍ الإرسال إلى Telegram...")

            with file_path.open("rb") as media_file:
                if choice == "audio":
                    await query.message.reply_audio(
                        audio=media_file,
                        filename=file_path.name,
                        title=file_path.stem[:64],
                    )
                else:
                    await query.message.reply_video(
                        video=media_file,
                        filename=file_path.name,
                        supports_streaming=True,
                    )

            await query.edit_message_text("🎉 تم إرسال الملف بنجاح!")

    except Exception as exc:
        logger.exception("Media download failed")
        await query.edit_message_text(f"❌ فشل التنزيل: {str(exc)[:250]}")


# ============================================================
# دالة التشغيل الرئيسية (Webhook / Polling)
# ============================================================
def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))

    # التوافق مع Render: Webhook إذا كان RENDER_EXTERNAL_URL موجودًا
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()

    if external_url:
        external_url = external_url.removesuffix("/")
        webhook_path = BOT_TOKEN  # استخدام التوكن كـ path لأمان إضافي
        webhook_url = f"{external_url}/{webhook_path}"

        logger.info(f"🚀 Starting Webhook on: {external_url}/<TOKEN>")
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "8000")),
            url_path=webhook_path,
            webhook_url=webhook_url,
        )
    else:
        logger.info("💻 Starting Polling (Local Mode)...")
        app.run_polling()


# ============================================================
# نقطة الدخول
# ============================================================
if __name__ == "__main__":
    main()
