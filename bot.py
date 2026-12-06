import os
import re
import asyncio
import tempfile
import mimetypes
import traceback

from pathlib import Path
from urllib.parse import urlparse, urljoin
from ipaddress import ip_address

import requests
import yt_dlp

from dotenv import load_dotenv
from yt_dlp.networking.impersonate import ImpersonateTarget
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


# --------------------------------------------------
# Environment
# --------------------------------------------------

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "telegram-webhook").strip()

PORT = int(os.getenv("PORT", "10000"))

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

        if host == "localhost":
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

def get_ydl_options(
    download=False,
    audio=False,
    output_dir=None
):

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

        folder = output_dir or DOWNLOAD_DIR

        options["outtmpl"] = str(
            folder / "%(title).100s_%(id)s.%(ext)s"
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

        formats = info.get("formats") or [info]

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

    # مجلد مستقل لكل عملية تنزيل
    job_dir = Path(
        tempfile.mkdtemp(
            prefix="job_",
            dir=DOWNLOAD_DIR
        )
    )

    try:

        options = get_ydl_options(
            download=True,
            audio=(media_type == "audio"),
            output_dir=job_dir,
        )

        with yt_dlp.YoutubeDL(options) as ydl:

            info = ydl.extract_info(url, download=True)

            if not info:
                raise ValueError("فشل التنزيل")

        if media_type == "audio":

            extensions = (".mp3",)

        else:

            extensions = (
                ".mp4",
                ".mkv",
                ".webm",
                ".mov",
            )

        candidates = [
            item
            for item in job_dir.iterdir()
            if item.is_file()
            and item.suffix.lower() in extensions
        ]

        if not candidates:

            raise FileNotFoundError(
                "لم يتم العثور على الملف الناتج"
            )

        latest = max(
            candidates,
            key=lambda p: p.stat().st_mtime
        )

        if latest.stat().st_size > MAX_FILE_SIZE:

            raise ValueError(
                "حجم الملف أكبر من الحد المسموح"
            )

        return str(latest)

    except Exception:

        for item in job_dir.iterdir():
            if item.is_file():
                item.unlink(missing_ok=True)

        job_dir.rmdir()

        raise


# --------------------------------------------------
# Direct download
# --------------------------------------------------

def download_direct(url):

    if not valid_url(url):
        raise ValueError("الرابط غير صالح")

    response = requests.get(
        url,
        timeout=30,
        stream=True,
        headers={
            "User-Agent": "Mozilla/5.0"
        },
        allow_redirects=True,
    )

    try:

        response.raise_for_status()

        # التحقق من الرابط النهائي بعد التحويل
        if not valid_url(response.url):
            raise ValueError("وجهة التحويل غير صالحة")

        content_type = response.headers.get(
            "Content-Type", ""
        ).lower().split(";")[0].strip()

        if not (
            content_type.startswith("image/")
            or content_type == "application/pdf"
        ):

            raise ValueError(
                "الرابط ليس صورة أو PDF مباشراً"
            )

        suffix = mimetypes.guess_extension(
            content_type
        ) or ".bin"

        if suffix == ".jpe":
            suffix = ".jpg"

        fd, filename = tempfile.mkstemp(
            suffix=suffix,
            dir=DOWNLOAD_DIR
        )

        os.close(fd)

        path = Path(filename)

        size = 0

        try:

            with open(path, "wb") as file:

                for chunk in response.iter_content(
                    chunk_size=1024 * 64
                ):

                    if not chunk:
                        continue

                    size += len(chunk)

                    if size > MAX_FILE_SIZE:

                        raise ValueError(
                            "الملف أكبر من الحد المسموح"
                        )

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

                for value in (
                    item["src"],
                    item["lazy"]
                ):

                    if value:

                        full = urljoin(base, value)

                        if valid_url(full):
                            images.append(full)

            if data.get("og"):

                full = urljoin(
                    base,
                    data["og"]
                )

                if valid_url(full):
                    images.append(full)

            for link in data["links"]:

                if (
                    urlparse(link).path.lower().endswith(".pdf")
                    and valid_url(link)
                ):

                    pdfs.append(link)

        finally:

            await browser.close()

    return (
        list(dict.fromkeys(images)),
        list(dict.fromkeys(pdfs))
    )


# --------------------------------------------------
# Telegram start
# --------------------------------------------------

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    await update.message.reply_text(
        "مرحباً بك في بوت تنزيل الوسائط.\n\n"
        "أرسل رابط فيديو أو صوت أو صفحة تحتوي على صور."
    )


# --------------------------------------------------
# Direct image detection
# --------------------------------------------------

IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
)


def is_direct_image_url(url: str) -> bool:

    path = urlparse(url.lower()).path

    return any(
        path.endswith(ext)
        for ext in IMAGE_EXTENSIONS
    )


# --------------------------------------------------
# Receive URL
# --------------------------------------------------

async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if not update.message or not update.message.text:
        return

    url = update.message.text.strip()

    if not valid_url(url):

        await update.message.reply_text(
            "الرابط غير صالح."
        )

        return

    await update.message.reply_text(
        "جارٍ تحليل الرابط..."
    )

    # الحالة 1: صورة مباشرة
    if is_direct_image_url(url):

        await update.message.reply_text(
            "جارٍ تنزيل الصورة..."
        )

        try:

            path = await asyncio.to_thread(
                download_direct,
                url
            )

            await send_file(update, path)

            return

        except Exception as error:

            print(
                "Image download error:",
                repr(error)
            )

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

        context.user_data["url"] = url

        buttons = []

        media_buttons = []

        if info["has_audio"]:

            media_buttons.append(
                InlineKeyboardButton(
                    "تنزيل الصوت MP3",
                    callback_data="audio"
                )
            )

        if info["has_video"]:

            media_buttons.append(
                InlineKeyboardButton(
                    "تنزيل الفيديو",
                    callback_data="video"
                )
            )

        if media_buttons:
            buttons.append(media_buttons)

        buttons.append([
            InlineKeyboardButton(
                "استخراج الصور وPDF",
                callback_data="page"
            )
        ])

        keyboard = InlineKeyboardMarkup(buttons)

        await update.message.reply_text(

            f"العنوان: {info['title']}\n\n"

            f"الصوت: "
            f"{'متوفر' if info['has_audio'] else 'غير متوفر'}\n"

            f"الفيديو: "
            f"{'متوفر' if info['has_video'] else 'غير متوفر'}",

            reply_markup=keyboard,
        )

    except Exception as error:

        print("========= ERROR ==========")
        traceback.print_exc()
        print("==========================")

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

            print(
                "Direct fallback error:",
                repr(direct_error)
            )

            await update.message.reply_text(
                "لم أتمكن من استخراج وسائط من هذا الرابط."
            )


# --------------------------------------------------
# Send file
# --------------------------------------------------

async def send_file(update, path):

    path = Path(path)

    try:

        with open(path, "rb") as file:

            suffix = path.suffix.lower()

            if suffix == ".mp3":

                await update.effective_message.reply_audio(
                    audio=file
                )

            elif suffix in (
                ".mp4",
                ".mkv",
                ".webm",
                ".mov",
            ):

                await update.effective_message.reply_video(
                    video=file
                )

            else:

                await update.effective_message.reply_document(
                    document=file
                )

    finally:

        path.unlink(missing_ok=True)

        # حذف مجلد المهمة إن كان فارغاً
        if (
            path.parent != DOWNLOAD_DIR
            and path.parent.name.startswith("job_")
        ):

            try:
                path.parent.rmdir()
            except OSError:
                pass


# --------------------------------------------------
# Button handler
# --------------------------------------------------

async def button_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    query = update.callback_query

    await query.answer()

    url = context.user_data.get("url")

    if not url:

        await query.message.reply_text(
            "انتهت صلاحية الرابط. أرسله مرة أخرى."
        )

        return

    choice = query.data

    await query.message.reply_text(
        "بدأت عملية التنزيل..."
    )

    try:

        if choice in ("audio", "video"):

            file_path = await asyncio.to_thread(
                download_media,
                url,
                choice,
            )

            await send_file(
                update,
                file_path
            )

        elif choice == "page":

            images, pdfs = await extract_media_from_page(
                url
            )

            results = list(
                dict.fromkeys(images + pdfs)
            )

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

                    await send_file(
                        update,
                        path
                    )

                except Exception as error:

                    print(
                        "Page media error:",
                        repr(error)
                    )

                    continue

    except Exception as error:

        print(
            "DOWNLOAD ERROR:",
            repr(error)
        )

        traceback.print_exc()

        await query.message.reply_text(
            f"حدث خطأ أثناء التنزيل:\n{str(error)[:700]}"
        )


# --------------------------------------------------
# Main / Webhook
# --------------------------------------------------

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "لم يتم العثور على BOT_TOKEN في متغيرات البيئة"
        )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_message
        )
    )

    app.add_handler(
        CallbackQueryHandler(button_handler)
    )

    # Render Webhook
    if RENDER_EXTERNAL_URL:

        if not WEBHOOK_SECRET:

            raise RuntimeError(
                "يجب إضافة WEBHOOK_SECRET في Render Environment"
            )

        if not RENDER_EXTERNAL_URL.startswith("https://"):

            raise RuntimeError(
                "RENDER_EXTERNAL_URL يجب أن يبدأ بـ https://"
            )

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{1,256}",
            WEBHOOK_SECRET
        ):

            raise RuntimeError(
                "WEBHOOK_SECRET يحتوي على أحرف غير مسموحة"
            )

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{1,256}",
            WEBHOOK_PATH
        ):

            raise RuntimeError(
                "WEBHOOK_PATH غير صالح"
            )

        webhook_url = (
            RENDER_EXTERNAL_URL.rstrip("/")
            + "/"
            + WEBHOOK_PATH
        )

        print("Starting Telegram Webhook...")
        print("Webhook host:", urlparse(webhook_url).netloc)
        print("Listening port:", PORT)

        app.run_webhook(

            listen="0.0.0.0",

            port=PORT,

            url_path=WEBHOOK_PATH,

            webhook_url=webhook_url,

            secret_token=WEBHOOK_SECRET,

            drop_pending_updates=False,
        )

    else:

        print("Starting Telegram Polling...")

        app.run_polling()


if __name__ == "__main__":
    main()
