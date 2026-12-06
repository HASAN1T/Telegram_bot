
import os
import re
import asyncio
import tempfile
import mimetypes
from yt_dlp.networking.impersonate import ImpersonateTarget
from pathlib import Path
from urllib.parse import urlparse, urljoin
from ipaddress import ip_address
import requests
from urllib.parse import urlparse

import requests
import yt_dlp

from dotenv import load_dotenv
from playwright.async_api import async_playwright

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
BOT_MODE = os.getenv("BOT_MODE", "polling")

MAX_FILE_SIZE = 45 * 1024 * 1024
DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "media_bot"

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------
# URL validation
# --------------------------------------------------

def valid_url(url):
    try:
        parsed = urlparse(url)

        if parsed.scheme not in ("http", "https"):
            return False

        if not parsed.hostname:
            return False

        host = parsed.hostname.lower()

        if host in ("localhost",):
            return False

        try:
            ip = ip_address(host)
            if not ip.is_global:
                return False
        except ValueError:
            pass

        return True

    except Exception:
        return False


# --------------------------------------------------
# yt-dlp options
# --------------------------------------------------

def get_ydl_options(download=False, audio=False):

    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "impersonate": ImpersonateTarget.from_str("chrome"),
        "socket_timeout": 30,
    }

    if not download:
        options["skip_download"] = True

    else:
        options["outtmpl"] = str(
            DOWNLOAD_DIR / "%(title).100s_%(id)s.%(ext)s"
        )

        options["max_filesize"] = MAX_FILE_SIZE

        if audio:
            options["format"] = "bestaudio/best"

            options["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }]

        else:
            options["format"] = (
                "best[ext=mp4]/bestvideo+bestaudio/best"
            )

            options["merge_output_format"] = "mp4"

    return options


# --------------------------------------------------
# Analyze media
# --------------------------------------------------

def analyze_media(url):

    options = get_ydl_options(download=False)

    with yt_dlp.YoutubeDL(options) as ydl:

        info = ydl.extract_info(url, download=False)

        if not info:
            raise ValueError("تعذر استخراج معلومات الرابط")

        formats = info.get("formats", [])

        has_audio = any(
            f.get("acodec") not in (None, "none")
            for f in formats
        )

        has_video = any(
            f.get("vcodec") not in (None, "none")
            for f in formats
        )

        return {
            "title": info.get("title", "Media"),
            "duration": info.get("duration"),
            "has_audio": has_audio,
            "has_video": has_video,
        }


# --------------------------------------------------
# Download media
# --------------------------------------------------

def download_media(url, media_type):

    options = get_ydl_options(
        download=True,
        audio=(media_type == "audio"),
    )

    with yt_dlp.YoutubeDL(options) as ydl:

        info = ydl.extract_info(url, download=True)

        if not info:
            raise ValueError("فشل التنزيل")

        candidates = []

        for item in DOWNLOAD_DIR.iterdir():
            if item.is_file():
                if media_type == "audio":
                    if item.suffix.lower() == ".mp3":
                        candidates.append(item)
                else:
                    if item.suffix.lower() in (
                        ".mp4", ".mkv", ".webm", ".mov"
                    ):
                        candidates.append(item)

        if not candidates:
            raise FileNotFoundError(
                "لم يتم العثور على الملف الناتج"
            )

        latest = max(
            candidates,
            key=lambda p: p.stat().st_mtime
        )

        if latest.stat().st_size > MAX_FILE_SIZE:
            latest.unlink(missing_ok=True)
            raise ValueError("حجم الملف أكبر من الحد المسموح")

        return str(latest)


# --------------------------------------------------
# Direct download
# --------------------------------------------------

def download_direct(url):

    response = requests.get(
        url,
        timeout=30,
        stream=True,
        headers={"User-Agent": "Mozilla/5.0"},
        allow_redirects=True,
    )

    response.raise_for_status()

    content_type = response.headers.get(
        "Content-Type", ""
    ).lower()

    if not (
        content_type.startswith("http://", "https://")
        or "application/pdf" in content_type
    ):
        response.close()
        raise ValueError("الرابط ليس صورة أو PDF مباشراً")

    suffix = mimetypes.guess_extension(
        content_type.split(";")[0]
    ) or ".bin"

    path = DOWNLOAD_DIR / (
        next(tempfile._get_candidate_names()) + suffix
    )

    size = 0

    try:
        with open(path, "wb") as file:

            for chunk in response.iter_content(1024 * 64):

                if not chunk:
                    continue

                size += len(chunk)

                if size > MAX_FILE_SIZE:
                    raise ValueError("الملف أكبر من الحد المسموح")

                file.write(chunk)

        return str(path)

    except Exception:
        path.unlink(missing_ok=True)
        raise

    finally:
        response.close()


# --------------------------------------------------
# Extract images and PDFs from page
# --------------------------------------------------

async def extract_media_from_page(url):

    images = []
    pdfs = []

    async with async_playwright() as p:

        browser = await p.chromium.launch(
            headless=True
        )

        page = await browser.new_page()

        try:
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=45000,
            )

            await page.wait_for_timeout(2000)

            data = await page.evaluate("""
                () => {
                    const images = [...document.images].map(img => ({
                        src: img.currentSrc || img.src,
                        lazy: img.dataset.src ||
                              img.dataset.lazySrc ||
                              img.dataset.original
                    }));

                    const links = [...document.querySelectorAll('a')]
                        .map(a => a.href);

                    return {
                        images,
                        links,
                        og: document.querySelector(
                            'meta[property="og:image"]'
                        )?.content,
                    };
                }
            """)

            base = page.url

            for item in data["images"]:

                for value in (item["src"], item["lazy"]):

                    if value:
                        full = urljoin(base, value)

                        if urlparse(full).scheme in ("http//", "https//"):
                            images.append(full)

            if data.get("og"):
                images.append(urljoin(base, data["og"]))

            for link in data["links"]:

                if link.lower().split("?")[0].endswith(".pdf"):
                    pdfs.append(link)

        finally:
            await browser.close()

    return list(dict.fromkeys(images)), list(dict.fromkeys(pdfs))


# --------------------------------------------------
# Telegram start
# --------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "مرحباً بك في بوت تنزيل الوسائط.\n\n"
        "أرسل رابط فيديو أو صوت أو صفحة تحتوي على صور."
    )


# --------------------------------------------------
# Receive URL
# --------------------------------------------------

IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif"
)
def is_direct_image_url(url: str) -> bool:
    path = urlparse(url.lower()).path

    return any(
        path.endswith(ext)
        for ext in IMAGE_EXTENSIONS
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    
    url = update.message.text.strip()

    if not valid_url(url):
        await update.message.reply_text("الرابط غير صالح.")
        return

    await update.message.reply_text("جارٍ تحليل الرابط...")

    # الحالة 1: صورة مباشرة
    if is_direct_image_url(url):

        await update.message.reply_text("جارٍ تنزيل الصورة...")

        try:
            resp = await asyncio.to_thread(
                requests.get,
                url,
                timeout=20
            )

            resp.raise_for_status()

            if len(resp.content) > MAX_FILE_SIZE:
                await update.message.reply_text(
                    "الصورة كبيرة جداً."
                )
                return

            await update.message.reply_photo(
                photo=resp.content
            )
            return

        except Exception as error:
            print("Image download error:", error)

            await update.message.reply_text(
                f"فشل تنزيل الصورة: {str(error)[:500]}"
            )
            return

    # الحالة 2: تحليل الفيديو والصوت
    try:

        info = await asyncio.to_thread(
            analyze_media,
            url
        )

        keyboard = InlineKeyboardMarkup([

            [
                InlineKeyboardButton(
                    "تنزيل الصوت MP3",
                    callback_data="audio"
                ),
                InlineKeyboardButton(
                    "تنزيل الفيديو",
                    callback_data="video"
                ),
            ],

            [
                InlineKeyboardButton(
                    "استخراج الصور وPDF",
                    callback_data="page"
                )
            ]

        ])

        context.user_data["url"] = url

        await update.message.reply_text(
            f"العنوان: {info['title']}\n\n"
            f"الصوت: {'متوفر' if info['has_audio'] else 'غير متوفر'}\n"
            f"الفيديو: {'متوفر' if info['has_video'] else 'غير متوفر'}",
            reply_markup=keyboard,
        )

    except Exception as error:

        print("========= ERROR ==========")
        import traceback
        traceback.print_exc()
        print("============================")

        await update.message.reply_text(
            f"فشل تحليل الرابط:\n{str(error)[:700]}"
        )

        # محاولة التنزيل المباشر عند فشل التحليل
        try:
            path = await asyncio.to_thread(
                download_direct,
                url
            )

            await send_file(update, path)

        except Exception as direct_error:
            print("Direct fallback error:", direct_error)

            await update.message.reply_text(
                "لم أتمكن من استخراج وسائط من هذا الرابط."
            )

# --------------------------------------------------
# Send file
# --------------------------------------------------

async def send_file(update, path):

    try:

        with open(path, "rb") as file:

            if path.lower().endswith(".mp3"):
                await update.effective_message.reply_audio(
                    audio=file
                )

            elif path.lower().endswith(
                (".mp4", ".mkv", ".webm", ".mov")
            ):
                await update.effective_message.reply_video(
                    video=file
                )

            else:
                await update.effective_message.reply_document(
                    document=file
                )

    finally:
        Path(path).unlink(missing_ok=True)


# --------------------------------------------------
# Button handler
# --------------------------------------------------

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query

    await query.answer()

    url = context.user_data.get("url")

    if not url:
        await query.message.reply_text(
            "انتهت صلاحية الرابط. أرسله مرة أخرى."
        )
        return

    choice = query.data

    await query.message.reply_text("بدأت عملية التنزيل...")

    try:

        if choice in ("audio", "video"):

            media_type = choice

            file_path = await asyncio.to_thread(
                download_media,
                url,
                media_type,
            )

            await send_file(update, file_path)

        elif choice == "page":

            images, pdfs = await extract_media_from_page(url)

            results = list(dict.fromkeys(images + pdfs))

            if not results:
                await query.message.reply_text(
                    "لم يتم العثور على صور أو ملفات PDF."
                )
                return

            await query.message.reply_text(
                f"عُثر على {len(results)} رابطاً للوسائط."
            )

            for media_url in results[:10]:

                try:
                    path = await asyncio.to_thread(
                        download_direct,
                        media_url
                    )

                    await send_file(update, path)

                except Exception:
                    continue

    except Exception as error:

        print("DOWNLOAD ERROR:", repr(error))

        await query.message.reply_text(
            f"حدث خطأ أثناء التنزيل:\n{str(error)[:700]}"
        )


# --------------------------------------------------
# Main
# --------------------------------------------------


# --- التشغيل ---
def main():
    # إنشاء التطبيق
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))
    
    # تشغيل كـ Webhook
    RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    
    if RENDER_EXTERNAL_URL:
        # تنظيف الرابط من أي أحرف غير مرغوب فيها
        if RENDER_EXTERNAL_URL.startswith("https://"):
            RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[8:]
        if RENDER_EXTERNAL_URL.startswith("http://"):
            RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[7:]
        if RENDER_EXTERNAL_URL.endswith("/"):
            RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[:-1]
            
        webhook_url = f"https://{RENDER_EXTERNAL_URL}/{BOT_TOKEN}"
        print(f"🔍 Final Webhook URL: {webhook_url}")
        
        # تحقق من صحة الرابط
        if " " in webhook_url:
            print("❌ ERROR: Webhook URL contains spaces!")
            return
            
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.environ.get("PORT", 8000)),
            url_path=BOT_TOKEN,
            webhook_url=webhook_url
        )
    else :       
         print("Bot is running...")
         print("✅ البوت جاهز ويدعم صفحات")
         app.run_polling()
        


if __name__ == "__main__":
    main()
