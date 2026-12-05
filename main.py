import logging
import os
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters
import yt_dlp
import tempfile

# --- الإعدادات ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("❌ ERROR: BOT_TOKEN is missing. Set it in Environment Variables.")

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB

# --- التسجيل ---
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- المعالجات ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("مرحباً! أرسل رابط فيديو أو صوت لتنزيله.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    if not url.startswith(("http://", "https://")):
        await update.message.reply_text("يرجى إرسال رابط صحيح.")
        return

    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'noplaylist': True}) as ydl:
            info = ydl.extract_info(url, download=False)
        
        has_audio = info.get('acodec') != 'none'
        keyboard = [[InlineKeyboardButton("🎥 فيديو", callback_data="video")]]
        if has_audio:
            keyboard[0].append(InlineKeyboardButton("🎵 صوت", callback_data="audio"))
        
        context.user_data['url'] = url
        await update.message.reply_text(
            "اختر التنسيق:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception as e:
        await update.message.reply_text(f"رابط غير صالح أو غير مدعوم: {str(e)[:150]}")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    data = query.data
    url = context.user_data.get('url')
    
    if not url:
        await query.edit_message_text("انتهت الجلسة. أرسل رابطًا جديدًا.")
        return

    await query.edit_message_text("⏳ جارٍ التنزيل... قد يستغرق ذلك دقيقة.")

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            ydl_opts = {
                'outtmpl': os.path.join(temp_dir, '%(title).50s.%(ext)s'),
                'noplaylist': True,
                'quiet': True,
                'no_warnings': True,
            }

            if data == "audio":
                ydl_opts.update({
                    'format': 'bestaudio/best',
                    'postprocessors': [{
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': 'mp3',
                        'preferredquality': '192',
                    }],
                })
            else:
                ydl_opts.update({
                    'format': 'best[height<=720]',
                    'merge_output_format': 'mp4',
                })

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
                # الحصول على مسار الملف النهائي
                info = ydl.extract_info(url, download=False)
                file_path = Path(ydl.prepare_filename(info))
                
                # تعديل الامتداد إذا كان صوت
                if data == "audio":
                    file_path = file_path.with_suffix('.mp3')

            if not file_path.exists():
                raise FileNotFoundError("لم يتم إنشاء الملف.")

            if file_path.stat().st_size > MAX_FILE_SIZE:
                await query.edit_message_text("الملف كبير جدًا (>50 ميجابايت).")
                return

            await query.edit_message_text("✅ اكتمل التنزيل، جارٍ الإرسال...")
            
            # إرسال الملف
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

            await query.edit_message_text("🎉 تم إرسال الملف بنجاح!")

    except Exception as exc:
        logger.exception("Media download failed")
        await query.edit_message_text(f"❌ فشل التنزيل: {str(exc)[:250]}")

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))

    # Render compatibility
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    
    if external_url:
        # تنظيف الرابط
        external_url = external_url.removesuffix("/")
        webhook_path = BOT_TOKEN  # استخدام التوكن كـ path لأمان إضافي
        webhook_url = f"{external_url}/{webhook_path}"
        
        logger.info(f"🚀 Starting Webhook on: {webhook_url}")
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", "8000")),
            url_path=webhook_path,
            webhook_url=webhook_url,
        )
    else:
        logger.info("💻 Starting Polling (Local Mode)...")
        app.run_polling()

if __name__ == "__main__":  # ✅ التصحيح هنا
    main()
