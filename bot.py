import logging
import mimetypes
import os
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yt_dlp
from dotenv import load_dotenv
from playwright.async_api import async_playwright
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# TikTok / Instagram / Facebook compatibility used in the last working version.
from yt_dlp.networking.impersonate import ImpersonateTarget


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE", str(50 * 1024 * 1024)))
MAX_IMAGES_PER_PAGE = 10
MAX_PDFS_PER_PAGE = 5

USER_DATA = {}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
PDF_EXTENSION = ".pdf"


def get_media_type(url: str):
    """Detect direct image/PDF URLs, including URLs with query strings."""
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix.lower()

    if suffix in IMAGE_EXTENSIONS:
        return "image"
    if suffix == PDF_EXTENSION:
        return "pdf"
    return None


def get_ydl_options():
    """Shared yt-dlp options for extraction and downloading."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "impersonate": ImpersonateTarget.from_str("chrome"),
    }


async def extract_media_from_page(url: str, timeout: int = 20):
    """Extract ordinary image and PDF links from a public webpage."""
    media = {"images": [], "pdfs": []}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )
        try:
            page = await browser.new_page()
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=timeout * 1000,
            )
            await page.wait_for_timeout(2500)

            image_items = await page.locator("img").evaluate_all(
                """elements => elements.map(el => ({
                    src: el.getAttribute('src'),
                    dataSrc: el.getAttribute('data-src'),
                    srcset: el.getAttribute('srcset')
                }))"""
            )

            for item in image_items:
                candidate = item.get("src") or item.get("dataSrc")
                if candidate:
                    full_url = urljoin(url, candidate.strip())
                    if get_media_type(full_url) == "image":
                        media["images"].append(full_url)

            pdf_items = await page.locator("a[href]").evaluate_all(
                """elements => elements.map(el => el.getAttribute('href'))"""
            )
            for href in pdf_items:
                if href:
                    full_url = urljoin(url, href.strip())
                    if urlparse(full_url).path.lower().endswith(PDF_EXTENSION):
                        media["pdfs"].append(full_url)

        finally:
            await browser.close()

    media["images"] = list(dict.fromkeys(media["images"]))[:MAX_IMAGES_PER_PAGE]
    media["pdfs"] = list(dict.fromkeys(media["pdfs"]))[:MAX_PDFS_PER_PAGE]
    return media


def download_direct_file(url: str):
    """Download a direct image/PDF with a size limit."""
    response = requests.get(url, timeout=(15, 45), stream=True)
    response.raise_for_status()

    content_length = response.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_FILE_SIZE:
        raise ValueError("الملف أكبر من الحد المسموح (50 ميجابايت).")

    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_FILE_SIZE:
            raise ValueError("الملف أكبر من الحد المسموح (50 ميجابايت).")
        chunks.append(chunk)

    return b"".join(chunks), response.headers.get("Content-Type", "")


def safe_filename_from_url(url: str, fallback: str):
    name = Path(urlparse(url).path).name
    return name if name else fallback


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "مرحباً! أرسل رابطاً عاماً للمحتوى الذي تملك حق تنزيله:\n"
        "• فيديو من TikTok أو Instagram أو Facebook أو أي موقع يدعمه yt-dlp\n"
        "• رابط صورة مباشر (JPG / PNG / WEBP / GIF)\n"
        "• رابط PDF مباشر\n"
        "• أو رابط صفحة ويب لاستخراج الصور وملفات PDF الموجودة فيها"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    url = update.message.text.strip()
    user_id = update.effective_user.id

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        await update.message.reply_text("أرسل رابطاً صحيحاً يبدأ بـ http:// أو https://")
        return

    status = await update.message.reply_text("جارٍ تحليل الرابط...")

    # 1) Direct image or PDF URL
    media_type = get_media_type(url)
    if media_type in ("image", "pdf"):
        try:
            await status.edit_text("جارٍ تنزيل الملف المباشر...")
            content, content_type = download_direct_file(url)

            if media_type == "image":
                await update.message.reply_photo(photo=content)
            else:
                filename = safe_filename_from_url(url, "document.pdf")
                if not filename.lower().endswith(".pdf"):
                    filename = "document.pdf"
                await update.message.reply_document(
                    document=content,
                    filename=filename,
                )
            await status.delete()
        except Exception as exc:
            await status.edit_text(f"فشل تنزيل الملف: {str(exc)[:250]}")
        return

    # 2) Try a supported video/audio platform using yt-dlp
    try:
        options = get_ydl_options()
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)

        if info:
            USER_DATA[user_id] = {"last_url": url}
            keyboard = [[InlineKeyboardButton("🎥 تنزيل الفيديو", callback_data="video")]]

            # Most supported social-media posts provide audio with the video.
            if info.get("acodec") != "none" or info.get("vcodec") != "none":
                keyboard[0].append(
                    InlineKeyboardButton("🎵 تنزيل الصوت MP3", callback_data="audio")
                )

            await status.edit_text(
                "تم التعرف على المحتوى. اختر ما تريد تنزيله:",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
            return
    except Exception as exc:
        logger.info("yt-dlp could not process URL as media; trying webpage extraction: %s", exc)

    # 3) If not a yt-dlp media URL, inspect webpage for images/PDFs
    try:
        await status.edit_text("جارٍ فحص الصفحة للعثور على الصور وملفات PDF...")
        media = await extract_media_from_page(url)
        images = media["images"]
        pdfs = media["pdfs"]

        if not images and not pdfs:
            await status.edit_text("لم أجد صوراً أو ملفات PDF قابلة للاستخراج في هذه الصفحة.")
            return

        USER_DATA[user_id] = {
            "last_url": url,
            "extracted_images": images,
            "extracted_pdfs": pdfs,
        }

        buttons = []
        for index in range(len(pdfs)):
            buttons.append([
                InlineKeyboardButton(f"📄 تنزيل PDF {index + 1}", callback_data=f"pdf_{index}")
            ])
        for index in range(min(len(images), 5)):
            buttons.append([
                InlineKeyboardButton(f"🖼️ تنزيل الصورة {index + 1}", callback_data=f"img_{index}")
            ])

        await status.edit_text(
            f"عُثر على {len(images)} صورة و{len(pdfs)} ملف PDF. اختر الملف:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except Exception as exc:
        logger.exception("Page extraction failed")
        await status.edit_text(f"تعذر فحص الصفحة: {str(exc)[:250]}")


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data
    user_data = USER_DATA.get(user_id)

    if not user_data:
        await query.edit_message_text("انتهت الجلسة. أرسل الرابط مرة أخرى.")
        return

    # PDF from webpage
    if data.startswith("pdf_"):
        try:
            index = int(data.split("_", 1)[1])
            pdf_url = user_data["extracted_pdfs"][index]
            await query.edit_message_text("جارٍ تنزيل ملف PDF...")
            content, _ = download_direct_file(pdf_url)
            await query.message.reply_document(
                document=content,
                filename=safe_filename_from_url(pdf_url, "document.pdf"),
            )
            await query.edit_message_text("تم إرسال ملف PDF.")
        except Exception as exc:
            await query.edit_message_text(f"فشل تنزيل PDF: {str(exc)[:200]}")
        return

    # Image from webpage
    if data.startswith("img_"):
        try:
            index = int(data.split("_", 1)[1])
            image_url = user_data["extracted_images"][index]
            await query.edit_message_text("جارٍ تنزيل الصورة...")
            content, _ = download_direct_file(image_url)
            await query.message.reply_photo(photo=content)
            await query.edit_message_text("تم إرسال الصورة.")
        except Exception as exc:
            await query.edit_message_text(f"فشل تنزيل الصورة: {str(exc)[:200]}")
        return

    # Video or MP3 from yt-dlp
    if data not in ("audio", "video"):
        await query.edit_message_text("طلب غير معروف. أرسل الرابط مجدداً.")
        return

    url = user_data["last_url"]
    await query.edit_message_text("جارٍ تنزيل المحتوى، يرجى الانتظار...")

    try:
        with tempfile.TemporaryDirectory(prefix="media_bot_") as temp_dir:
            ydl_opts = get_ydl_options()
            ydl_opts["outtmpl"] = str(Path(temp_dir) / "%(title).50s.%(ext)s")

            if data == "audio":
                ydl_opts.update({
                    "format": "bestaudio/best",
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "128",
                    }],
                })
            else:
                ydl_opts.update({
                    "format": "bestvideo+bestaudio/best",
                    "merge_output_format": "mp4",
                })

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.extract_info(url, download=True)

            files = [
                path for path in Path(temp_dir).iterdir()
                if path.is_file() and not path.name.endswith((".part", ".ytdl"))
            ]
            if data == "audio":
                files = [path for path in files if path.suffix.lower() == ".mp3"]

            if not files:
                raise FileNotFoundError("لم يتم العثور على الملف الناتج بعد التنزيل.")

            file_path = max(files, key=lambda path: path.stat().st_size)

            if file_path.stat().st_size > MAX_FILE_SIZE:
                await query.edit_message_text("الملف أكبر من 50 ميجابايت، ولا يمكن إرساله عبر هذا البوت.")
                return

            await query.edit_message_text("اكتمل التنزيل، جارٍ إرسال الملف إلى Telegram...")
            with file_path.open("rb") as media_file:
                if data == "audio":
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

        await query.edit_message_text("تم إرسال الملف بنجاح.")
    except Exception as exc:
        logger.exception("Media download failed")
        await query.edit_message_text(f"فشل التنزيل: {str(exc)[:250]}")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN غير موجود. أضفه إلى ملف .env أو متغيرات البيئة.")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))

    # Render compatibility: if RENDER_EXTERNAL_URL exists, use webhook; otherwise polling.
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if external_url:
        external_url = external_url.removesuffix("/")
        webhook_path = BOT_TOKEN
        webhook_url = f"{external_url}/{webhook_path}"
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "8000")),
            url_path=webhook_path,
            webhook_url=webhook_url,
        )
    else:
        app.run_polling()


if __name__ == "__main__":
    main()
