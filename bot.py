import os
import asyncio
import logging
import subprocess
import tempfile
import shutil
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

# إعدادات قابلة للتعديل من Railway Variables
VIDEO_BITRATE = os.getenv("VIDEO_BITRATE", "2500k")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "128k")
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
RETRY_DELAY = max(3, int(os.getenv("RETRY_DELAY", "8")))
LOGO_WIDTH = max(40, int(os.getenv("LOGO_WIDTH", "150")))
LOGO_OPACITY = min(1.0, max(0.1, float(os.getenv("LOGO_OPACITY", "1.0"))))
OVERLAY_FONT = os.getenv("OVERLAY_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
MAX_SOURCES = max(1, int(os.getenv("MAX_SOURCES", "10")))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("moud_stream_bot")

# حالات المحادثة
WAIT_STREAM_KEY, WAIT_SOURCES, WAIT_SOURCE_HEADERS, WAIT_PERMISSION, WAIT_LOGO, WAIT_LOGO_POSITION, WAIT_LOGO_SIZE, WAIT_LOGO_OPACITY, WAIT_BOTTOM_TEXT, CONFIRM = range(10)

# تخزين عمليات البث في الذاكرة (لكل مستخدم)
active_streams: dict[int, dict] = {}

ALLOWED_SCHEMES = {
    "http", "https", "rtmp", "rtmps", "rtmpt", "rtmpe",
    "rtsp", "rtsps", "udp", "srt", "ftp", "mmsh",
}
STATIC_FILE_EXTENSIONS = {"mp4", "mkv", "mov", "webm", "avi"}


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme.lower() in ALLOWED_SCHEMES and bool(parsed.netloc)
    except Exception:
        return False


def detect_format(url: str) -> str:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix.lstrip(".")
    return suffix.upper() if suffix else "AUTO"


def parse_sources(text: str) -> tuple[list[str], list[str]]:
    """كل رابط في سطر مستقل. يعيد الروابط الصحيحة والأخطاء."""
    candidates = [line.strip() for line in text.splitlines() if line.strip()]
    valid, invalid = [], []
    for item in candidates:
        if is_valid_url(item):
            if item not in valid:
                valid.append(item)
        else:
            invalid.append(item)
    return valid[:MAX_SOURCES], invalid


def parse_headers(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError("كل هيدر يجب أن يكون بالشكل Name: value")
        name, value = line.split(":", 1)
        name, value = name.strip(), value.strip()
        if not name or any(ch.isspace() for ch in name):
            raise ValueError("اسم الهيدر غير صالح")
        if any(ch in name for ch in "\r\n:") or any(ch in value for ch in "\r\n"):
            raise ValueError("الهيدر يحتوي على محارف غير مسموحة")
        result[name] = value
    return result


def cleanup_temp_file(path: str | None) -> None:
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove temporary file: %s", path)


def build_ffmpeg_command(source: str, target: str, logo_path: str | None,
                         source_headers: dict[str, str] | None = None,
                         logo_position: str = "top_right", logo_width: int = LOGO_WIDTH,
                         logo_opacity: float = LOGO_OPACITY, bottom_text: str = "") -> list[str]:
    """Build an FFmpeg command with optional logo and static lower-third."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning"]
    source_scheme = urlparse(source).scheme.lower()
    if source_scheme in {"http", "https"}:
        cmd += ["-rw_timeout", "20000000", "-reconnect", "1",
                "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        if source_headers:
            header_block = "".join(f"{name}: {value}\r\n" for name, value in source_headers.items())
            cmd += ["-headers", header_block]
    elif source_headers:
        logger.warning("Custom HTTP headers ignored for non-HTTP source protocol: %s", source_scheme)
    ext = Path(urlparse(source).path).suffix.lower().lstrip(".")
    if ext in STATIC_FILE_EXTENSIONS:
        cmd += ["-re"]
    cmd += ["-i", source]
    if logo_path:
        cmd += ["-loop", "1", "-framerate", "25", "-i", logo_path]

    filters = []
    current = "0:v:0"
    if logo_path:
        positions = {
            "top_right": "W-w-24:24", "top_left": "24:24",
            "bottom_right": "W-w-24:H-h-24", "bottom_left": "24:H-h-24",
            "center": "(W-w)/2:(H-h)/2"
        }
        xy = positions.get(logo_position, positions["top_right"])
        filters.append(f"[1:v]format=rgba,colorchannelmixer=aa={logo_opacity:.2f},scale={logo_width}:-1[logo]")
        filters.append(f"[{current}][logo]overlay={xy}:format=auto[vlogo]")
        current = "vlogo"

    if bottom_text.strip():
        safe_text = bottom_text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%").replace(",", "\\,").replace(";", "\\;").replace("[", "\\[").replace("]", "\\]")
        filters.append(f"[{current}]drawtext=fontfile='{OVERLAY_FONT}':text='{safe_text}':fontcolor=white:fontsize=26:box=1:boxcolor=0x071A30CC:boxborderw=14:x=(w-text_w)/2:y=h-text_h-35:fix_bounds=1[vtext]")
        current = "vtext"

    if filters:
        cmd += ["-filter_complex", ";".join(filters), "-map", f"[{current}]", "-map", "0:a:0?"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
    cmd += ["-c:v", "libx264", "-preset", FFMPEG_PRESET, "-tune", "zerolatency",
            "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE, "-bufsize", "5000k",
            "-pix_fmt", "yuv420p", "-g", "50", "-c:a", "aac", "-b:a", AUDIO_BITRATE,
            "-ar", "44100", "-ac", "2", "-max_muxing_queue_size", "1024", "-f", "flv", target]
    return cmd


def start_ffmpeg(source: str, target: str, logo_path: str | None, log_path: str, settings: dict, source_headers: dict[str, str] | None = None):
    cmd = build_ffmpeg_command(source, target, logo_path, source_headers,
        settings.get("logo_position", "top_right"), settings.get("logo_width", LOGO_WIDTH),
        settings.get("logo_opacity", LOGO_OPACITY), settings.get("bottom_text", ""))
    with open(log_path, "a", encoding="utf-8", errors="replace") as log_file:
        log_file.write(f"\n\n===== {datetime.now().isoformat()} | SOURCE: {source} =====\n")
        log_file.flush()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    return proc


async def notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message: str):
    try:
        await context.bot.send_message(chat_id=chat_id, text=message)
    except Exception:
        logger.exception("Could not send Telegram notification")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎥 بوت البث المباشر إلى Facebook\n\n"
        "/stream - إعداد بث جديد\n"
        "/stop - إيقاف البث\n"
        "/status - حالة البث\n"
        "/cancel - إلغاء الإعداد الحالي\n\n"
        "استخدم قائمة الأوامر للتحكم بالبث وتغيير المصدر والشعار أثناء التشغيل."
    )


async def stream_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    current = active_streams.get(user_id)
    if current and current.get("running"):
        await update.message.reply_text("⚠️ لديك بث نشط أو تتم إعادة محاولته. أرسل /stop أولاً.")
        return ConversationHandler.END

    context.user_data.clear()
    await update.message.reply_text(
        "🔑 أرسل مفتاح البث (Stream Key) من Facebook Live Producer.\n"
        "لا تشارك هذا المفتاح مع أي شخص."
    )
    return WAIT_STREAM_KEY


async def receive_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = (update.message.text or "").strip()
    if len(key) < 6 or any(ch.isspace() for ch in key):
        await update.message.reply_text("❌ المفتاح يبدو غير صالح. أرسله مرة أخرى.")
        return WAIT_STREAM_KEY

    context.user_data["stream_key"] = key
    await update.message.reply_text(
        "🔗 أرسل روابط المصادر، رابطاً واحداً في كل سطر.\n\n"
        "يدعم FFmpeg صيغاً مثل M3U8 وTS وMPD وMP4 وMKV وFLV وRTMP.\n"
        f"الحد الأقصى: {MAX_SOURCES} روابط.\n"
        "إذا تعطل مصدر، سينتقل البوت إلى الرابط التالي تلقائياً."
    )
    return WAIT_SOURCES


async def receive_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sources, invalid = parse_sources(update.message.text or "")
    if not sources:
        await update.message.reply_text("❌ لم أجد رابطاً صالحاً. أرسل رابطاً يبدأ ببروتوكول مدعوم مثل https:// أو rtmp://.")
        return WAIT_SOURCES

    context.user_data["sources"] = sources
    context.user_data["source_headers"] = [{} for _ in sources]
    context.user_data["header_index"] = 0
    invalid_note = f"\\n\\nتم تجاهل {len(invalid)} رابط غير صالح." if invalid else ""
    await update.message.reply_text(
        f"✅ تم قبول {len(sources)} مصدر/مصادر.{invalid_note}\\n\\n"
        f"🔐 هيدرات السيرفر 1 من {len(sources)}\\n"
        "أرسل كل هيدر في سطر بصيغة Name: value، مثال:\\n"
        "User-Agent: Mozilla/5.0\\nReferer: https://example.com/\\n"
        "Origin: https://example.com\\nCookie: session=...\\n"
        "Authorization: Bearer ...\\n\\n"
        "إذا لا يحتاج هذا السيرفر هيدرات أرسل /skip_headers."
    )
    return WAIT_SOURCE_HEADERS


async def receive_source_headers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    index = context.user_data.get("header_index", 0)
    sources = context.user_data.get("sources", [])
    if index >= len(sources):
        await update.message.reply_text("❌ حدث خطأ في ترتيب السيرفرات. أرسل /cancel ثم ابدأ من جديد.")
        return ConversationHandler.END
    raw = (update.message.text or "").strip()
    try:
        headers = {} if raw == "/skip_headers" else parse_headers(raw)
    except ValueError as exc:
        await update.message.reply_text(f"❌ {exc}\nأعد إرسال هيدرات هذا السيرفر.")
        return WAIT_SOURCE_HEADERS
    context.user_data["source_headers"][index] = headers
    index += 1
    context.user_data["header_index"] = index
    if index < len(sources):
        await update.message.reply_text(
            f"✅ تم حفظ هيدرات السيرفر {index} دون عرض قيمها.\\n\\n"
            f"🔐 هيدرات السيرفر {index + 1} من {len(sources)}\\n"
            "أرسل الهيدرات بصيغة Name: value، أو /skip_headers إذا لا يحتاجها."
        )
        return WAIT_SOURCE_HEADERS
    await update.message.reply_text(
        "✅ تم إعداد هيدرات جميع السيرفرات.\n\n"
        "⚖️ أكد أن لديك إذناً قانونياً وصريحاً لإعادة بث كل مصدر وأن شروطه تسمح بذلك.\n"
        "أرسل /authorized للمتابعة أو /cancel للإلغاء."
    )
    return WAIT_PERMISSION


async def confirm_authorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["authorized"] = True
    await update.message.reply_text("🖼️ أرسل صورة الشعار أو /skip_logo.")
    return WAIT_LOGO


async def receive_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    suffix = ".jpg"
    try:
        if message.photo:
            telegram_file = await message.photo[-1].get_file()
            suffix = ".jpg"
        elif message.document and (message.document.mime_type or "").lower() in {"image/jpeg", "image/png"}:
            telegram_file = await message.document.get_file()
            suffix = ".png" if message.document.mime_type == "image/png" else ".jpg"
        else:
            await message.reply_text("❌ أرسل صورة JPG أو PNG، أو استخدم /skip_logo.")
            return WAIT_LOGO

        fd, logo_path = tempfile.mkstemp(prefix="moud_logo_", suffix=suffix)
        os.close(fd)
        await telegram_file.download_to_drive(custom_path=logo_path)
        context.user_data["logo_path"] = logo_path
        await ask_logo_position(message)
        return WAIT_LOGO_POSITION
    except Exception:
        logger.exception("Logo download failed")
        await message.reply_text("❌ تعذر تحميل الشعار. حاول إرسال صورة أخرى أو استخدم /skip_logo.")
        return WAIT_LOGO


async def skip_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["logo_path"] = None
    await ask_logo_position(update.message)
    return WAIT_LOGO_POSITION


async def ask_logo_position(message):
    await message.reply_text("📍 اختر مكان الشعار بإرسال رقم:\n1 أعلى اليمين\n2 أعلى اليسار\n3 أسفل اليمين\n4 أسفل اليسار\n5 الوسط\nأرسل 1 إلى 5. إذا لم تضف شعاراً أرسل 1 للمتابعة.")


async def receive_logo_position(update: Update, context: ContextTypes.DEFAULT_TYPE):
    choices = {"1": "top_right", "2": "top_left", "3": "bottom_right", "4": "bottom_left", "5": "center"}
    value = (update.message.text or "").strip()
    if value not in choices:
        await update.message.reply_text("❌ أرسل رقماً من 1 إلى 5.")
        return WAIT_LOGO_POSITION
    context.user_data["logo_position"] = choices[value]
    await update.message.reply_text("📏 أرسل عرض الشعار بالبكسل (مثلاً 150). الحد من 40 إلى 500.")
    return WAIT_LOGO_SIZE


async def receive_logo_size(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        width = int((update.message.text or "").strip())
        if not 40 <= width <= 500:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ أدخل رقماً صحيحاً بين 40 و500.")
        return WAIT_LOGO_SIZE
    context.user_data["logo_width"] = width
    await update.message.reply_text("🌫 أرسل شفافية الشعار من 10 إلى 100 (مثلاً 100).")
    return WAIT_LOGO_OPACITY


async def receive_logo_opacity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        opacity = int((update.message.text or "").strip())
        if not 10 <= opacity <= 100:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ أدخل نسبة بين 10 و100.")
        return WAIT_LOGO_OPACITY
    context.user_data["logo_opacity"] = opacity / 100
    await update.message.reply_text("📝 أرسل النص الثابت الذي تريد ظهوره أسفل الفيديو، أو /skip_text لتخطيه.")
    return WAIT_BOTTOM_TEXT


async def receive_bottom_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if len(text) > 180:
        await update.message.reply_text("❌ الحد الأقصى للنص الثابت 180 حرفاً.")
        return WAIT_BOTTOM_TEXT
    context.user_data["bottom_text"] = text
    await show_confirmation(update.message, context)
    return CONFIRM


async def skip_bottom_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["bottom_text"] = ""
    await show_confirmation(update.message, context)
    return CONFIRM


async def show_confirmation(message, context: ContextTypes.DEFAULT_TYPE):
    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo = "نعم" if context.user_data.get("logo_path") else "لا"
    source_lines = []
    for index, source in enumerate(sources, 1):
        source_lines.append(f"{index}. {detect_format(source)} — {source[:85]}")

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد وبدء البث", callback_data="start_stream")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_stream")],
    ])
    await message.reply_text(
        "📋 تأكيد إعداد البث\n\n"
        f"🔑 المفتاح: {key[:5]}…{key[-4:]}\n"
        f"📡 عدد المصادر: {len(sources)}\n"
        f"🖼️ إضافة شعار: {logo}\n"
        f"📍 موضع الشعار: {context.user_data.get('logo_position', 'top_right')}\n"
        f"📏 عرض الشعار: {context.user_data.get('logo_width', LOGO_WIDTH)}px\n"
        f"🌫 الشفافية: {int(context.user_data.get('logo_opacity', LOGO_OPACITY)*100)}%\n"
        f"📝 النص السفلي: {'مفعّل' if context.user_data.get('bottom_text') else 'لا'}\n"
        + "\n".join(source_lines)
        + "\n\nهل تريد بدء البث؟",
        reply_markup=keyboard,
    )


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if query.data == "cancel_stream":
        cleanup_temp_file(context.user_data.get("logo_path"))
        context.user_data.clear()
        await query.edit_message_text("❌ تم إلغاء إعداد البث.")
        return ConversationHandler.END

    if not shutil.which("ffmpeg"):
        await query.edit_message_text("❌ FFmpeg غير مثبت في Railway. ثبّته عبر Dockerfile المرفق.")
        cleanup_temp_file(context.user_data.get("logo_path"))
        return ConversationHandler.END

    if not context.user_data.get("authorized"):
        await query.edit_message_text("❌ لم يتم تأكيد إذن إعادة البث. أُلغي التشغيل.")
        cleanup_temp_file(context.user_data.get("logo_path"))
        context.user_data.clear()
        return ConversationHandler.END

    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo_path = context.user_data.get("logo_path")
    target = f"rtmps://live-api-s.facebook.com:443/rtmp/{key}"
    log_fd, log_path = tempfile.mkstemp(prefix="moud_ffmpeg_", suffix=".log")
    os.close(log_fd)

    stop_event = asyncio.Event()
    data = {
        "running": True,
        "stop_event": stop_event,
        "reconfigure_event": asyncio.Event(),
        "proc": None,
        "retired_logo_paths": [],
        "started": datetime.now(),
        "sources": sources,
        "source_headers": context.user_data.get("source_headers", [{} for _ in sources]),
        "source_index": 0,
        "current_source": None,
        "attempts": 0,
        "logo_path": logo_path,
        "settings": {k: context.user_data.get(k, default) for k, default in {
            "logo_position": "top_right", "logo_width": LOGO_WIDTH,
            "logo_opacity": LOGO_OPACITY, "bottom_text": ""
        }.items()},
        "target": target,
        "log": log_path,
        "chat_id": query.message.chat_id,
    }
    active_streams[user_id] = data

    await query.edit_message_text(
        "🚀 تم استلام الإعدادات. بدأت محاولة تشغيل البث.\n"
        "سأراقب FFmpeg وأعيد المحاولة أو أبدّل المصدر تلقائياً عند الفشل.\n\n"
        "استخدم /status لمعرفة الحالة أو /stop للإيقاف."
    )
    data["watch_task"] = asyncio.create_task(_watch_stream(user_id, data, context))
    context.user_data.clear()
    return ConversationHandler.END


async def _watch_stream(user_id: int, data: dict, context: ContextTypes.DEFAULT_TYPE):
    sources = data["sources"]
    try:
        while not data["stop_event"].is_set():
            index = data["source_index"] % len(sources)
            data["current_source"] = sources[index]
            data["attempts"] += 1
            proc = start_ffmpeg(sources[index], data["target"], data.get("logo_path"), data["log"], data.get("settings", {}), data.get("source_headers", [{} for _ in sources])[index])
            data["proc"] = proc
            wait_task = asyncio.create_task(asyncio.to_thread(proc.wait))
            change_task = asyncio.create_task(data["reconfigure_event"].wait())
            stop_task = asyncio.create_task(data["stop_event"].wait())
            done, pending = await asyncio.wait({wait_task, change_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            changed = change_task in done and data["reconfigure_event"].is_set()
            stopping = stop_task in done and data["stop_event"].is_set()
            if changed or stopping:
                if proc.poll() is None:
                    proc.terminate()
                    try: await asyncio.wait_for(wait_task, timeout=7)
                    except asyncio.TimeoutError:
                        proc.kill(); await wait_task
                code = proc.returncode
            else:
                code = await wait_task
            for task in pending: task.cancel()
            data["proc"] = None
            for old_logo in data.pop("retired_logo_paths", []): cleanup_temp_file(old_logo)
            if stopping: break
            if changed:
                data["reconfigure_event"].clear()
                await notify(context, data["chat_id"], "🔄 تم تطبيق التعديل. أُعيد اتصال FFmpeg بنفس بث فيسبوك؛ قد يحدث انقطاع قصير.")
                continue
            data["source_index"] = (index + 1) % len(sources)
            await notify(context, data["chat_id"], f"⚠️ توقف المصدر (رمز {code})، الانتقال للمصدر {data['source_index']+1}/{len(sources)} بعد {RETRY_DELAY} ثوانٍ.")
            try: await asyncio.wait_for(data["stop_event"].wait(), timeout=RETRY_DELAY)
            except asyncio.TimeoutError: pass
    except Exception:
        logger.exception("Stream watcher failed")
        await notify(context, data["chat_id"], "❌ حدث خطأ في مراقبة البث. راجع سجلات Railway.")
    finally:
        proc=data.get("proc")
        if proc and proc.poll() is None:
            try: proc.terminate(); await asyncio.to_thread(proc.wait, 7)
            except Exception:
                try: proc.kill()
                except Exception: pass
        data["proc"]=None; data["running"]=False
        cleanup_temp_file(data.get("logo_path"))
        for old_logo in data.pop("retired_logo_paths", []): cleanup_temp_file(old_logo)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.message.reply_text("ℹ️ لا يوجد بث نشط.")
        return

    data["stop_event"].set()
    proc = data.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(asyncio.to_thread(proc.wait, 8), timeout=9)
            except (subprocess.TimeoutExpired, asyncio.TimeoutError):
                proc.kill()
        except Exception:
            logger.exception("Could not stop FFmpeg")
            try:
                proc.kill()
            except Exception:
                pass

    await update.message.reply_text("🛑 تم طلب إيقاف البث. لن تتم إعادة تشغيله تلقائياً.")


async def switch_source(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get("running"):
        await update.message.reply_text("لا يوجد بث نشط."); return
    try: i=int(context.args[0])-1
    except Exception:
        await update.message.reply_text("استخدم /switch 2 للتبديل إلى السيرفر الثاني."); return
    if not 0 <= i < len(d["sources"]):
        await update.message.reply_text("رقم السيرفر غير صحيح."); return
    d["source_index"]=i; d["reconfigure_event"].set()
    await update.message.reply_text("🔄 تم طلب التبديل. سيبقى بث فيسبوك نفسه، لكن قد يحدث انقطاع قصير عند إعادة اتصال FFmpeg.")


async def replace_source(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get("running"):
        await update.message.reply_text("لا يوجد بث نشط."); return
    if len(context.args)<2:
        await update.message.reply_text("استخدم /source 1 https://example.com/live.m3u8"); return
    try: i=int(context.args[0])-1
    except ValueError:
        await update.message.reply_text("رقم السيرفر غير صحيح."); return
    url=context.args[1]
    if not 0 <= i < len(d["sources"]) or not is_valid_url(url):
        await update.message.reply_text("الرابط أو رقم السيرفر غير صالح."); return
    d["sources"][i]=url; d["source_index"]=i; d["reconfigure_event"].set()
    await update.message.reply_text("✅ تم تحديث الرابط. إذا احتاج هيدرات جديدة حدّثها قبل التبديل. قد يحدث انقطاع قصير.")


async def change_source_headers(update, context):
    d = active_streams.get(update.effective_user.id)
    if not d or not d.get("running"):
        await update.message.reply_text("لا يوجد بث نشط.")
        return
    raw = (update.message.text or "").partition(" ")[2]
    first, sep, rest = raw.partition("\n")
    if not sep or not first.strip().isdigit() or not rest.strip():
        await update.message.reply_text("أرسل الأمر هكذا، مع الهيدرات في الأسطر التالية:\n/headers 1\nUser-Agent: Mozilla/5.0\nReferer: https://example.com/")
        return
    index = int(first.strip()) - 1
    if not 0 <= index < len(d["sources"]):
        await update.message.reply_text("رقم السيرفر غير صحيح.")
        return
    try:
        d["source_headers"][index] = parse_headers(rest)
    except ValueError as exc:
        await update.message.reply_text(f"❌ {exc}")
        return
    if index == d["source_index"]:
        d["reconfigure_event"].set()
    await update.message.reply_text("✅ تم تحديث هيدرات السيرفر. إذا كان هو المصدر الحالي سيعاد اتصال FFmpeg لفترة قصيرة.")


async def set_logo_prompt(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get("running"):
        await update.message.reply_text("لا يوجد بث نشط."); return
    context.user_data["await_live_logo"]=True
    await update.message.reply_text("أرسل صورة الشعار الجديدة PNG أو JPG.")


async def live_logo_upload(update, context):
    if not context.user_data.get("await_live_logo"): return
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get("running"): return
    m=update.message
    try:
        if m.photo: f=await m.photo[-1].get_file(); ext='.jpg'
        elif m.document and (m.document.mime_type or '').lower() in {'image/jpeg','image/png'}:
            f=await m.document.get_file(); ext='.png' if m.document.mime_type=='image/png' else '.jpg'
        else:
            await m.reply_text("أرسل صورة PNG أو JPG."); return
        fd,new=tempfile.mkstemp(prefix='moud_live_logo_',suffix=ext); os.close(fd)
        await f.download_to_drive(custom_path=new)
        if d.get('logo_path'): d.setdefault('retired_logo_paths',[]).append(d['logo_path'])
        d['logo_path']=new; d['reconfigure_event'].set(); context.user_data.pop('await_live_logo',None)
        await m.reply_text("✅ تم استلام الشعار الجديد وسيُطبّق بعد إعادة اتصال قصيرة.")
    except Exception:
        logger.exception('live logo update failed'); await m.reply_text("تعذر تحديث الشعار.")


async def logo_off(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get('running'):
        await update.message.reply_text("لا يوجد بث نشط."); return
    if d.get('logo_path'): d.setdefault('retired_logo_paths',[]).append(d['logo_path'])
    d['logo_path']=None; d['reconfigure_event'].set()
    await update.message.reply_text("تم طلب إزالة الشعار مع إعادة اتصال قصيرة.")


async def logo_opacity(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get('running'):
        await update.message.reply_text("لا يوجد بث نشط."); return
    try: v=int(context.args[0]); assert 10<=v<=100
    except Exception:
        await update.message.reply_text("استخدم /logoopacity 75 (من 10 إلى 100)."); return
    d['settings']['logo_opacity']=v/100; d['reconfigure_event'].set()
    await update.message.reply_text(f"تم ضبط شفافية الشعار على {v}%؛ قد يحدث انقطاع قصير.")


async def logo_width(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get('running'):
        await update.message.reply_text("لا يوجد بث نشط."); return
    try: v=int(context.args[0]); assert 40<=v<=500
    except Exception:
        await update.message.reply_text("استخدم /logowidth 150 (من 40 إلى 500)."); return
    d['settings']['logo_width']=v; d['reconfigure_event'].set()
    await update.message.reply_text(f"تم ضبط عرض الشعار على {v}px؛ قد يحدث انقطاع قصير.")


async def logo_position(update, context):
    d=active_streams.get(update.effective_user.id)
    if not d or not d.get('running'):
        await update.message.reply_text("لا يوجد بث نشط."); return
    choices={'1':'top_right','2':'top_left','3':'bottom_right','4':'bottom_left','5':'center'}
    if not context.args or context.args[0] not in choices:
        await update.message.reply_text("/logoposition 1 أعلى اليمين، 2 أعلى اليسار، 3 أسفل اليمين، 4 أسفل اليسار، 5 الوسط."); return
    d['settings']['logo_position']=choices[context.args[0]]; d['reconfigure_event'].set()
    await update.message.reply_text("تم تغيير موضع الشعار؛ قد يحدث انقطاع قصير.")


async def help_command(update, context):
    await update.message.reply_text("أوامر MOUDTV-BOT:\n/stream إعداد بث\n/status الحالة\n/stop إيقاف\n/switch 2 تغيير المصدر\n/source 1 URL تغيير رابط\n/headers 1 ثم الهيدرات تعديل هيدرات\n/setlogo تغيير الشعار\n/logooff إزالة الشعار\n/logoopacity 70 الشفافية\n/logowidth 150 الحجم\n/logoposition 1 الموضع\n/help المساعدة")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.message.reply_text("📴 لا يوجد بث نشط حالياً.")
        return

    elapsed = datetime.now() - data["started"]
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    proc = data.get("proc")
    if proc and proc.poll() is None:
        state = "🟢 FFmpeg يعمل"
    else:
        state = "🟠 انتظار إعادة المحاولة / تبديل المصدر"

    source = data.get("current_source") or "لم يبدأ بعد"
    source_number = data.get("source_index", 0) + 1
    await update.message.reply_text(
        "📡 حالة البث\n\n"
        f"{state}\n"
        f"⏱ المدة منذ البدء: {mins}د {secs}ث\n"
        f"🔁 عدد المحاولات: {data.get('attempts', 0)}\n"
        f"📚 المصدر الحالي: {source_number}/{len(data['sources'])}\n"
        f"🔗 الرابط: {source[:180]}\n"
        f"🖼️ الشعار: {'مفعّل' if data.get('logo_path') else 'غير مفعّل'}\n"
        f"🌫 الشفافية: {int(data.get('settings', {}).get('logo_opacity', LOGO_OPACITY)*100)}%"
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cleanup_temp_file(context.user_data.get("logo_path"))
    context.user_data.clear()
    await update.message.reply_text("❌ تم إلغاء الإعداد.")
    return ConversationHandler.END


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN غير موجود في متغيرات Railway!")
    if not shutil.which("ffmpeg"):
        logger.warning("FFmpeg is not installed. Install it using the provided Dockerfile.")

    app = Application.builder().token(BOT_TOKEN).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("stream", stream_start)],
        states={
            WAIT_STREAM_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_key)],
            WAIT_SOURCES: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_sources)],
            WAIT_SOURCE_HEADERS: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_source_headers), CommandHandler("skip_headers", receive_source_headers)],
            WAIT_PERMISSION: [CommandHandler("authorized", confirm_authorized)],
            WAIT_LOGO: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_logo),
                CommandHandler("skip_logo", skip_logo),
            ],
            WAIT_LOGO_POSITION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_logo_position)],
            WAIT_LOGO_SIZE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_logo_size)],
            WAIT_LOGO_OPACITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_logo_opacity)],
            WAIT_BOTTOM_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bottom_text), CommandHandler("skip_text", skip_bottom_text)],
            CONFIRM: [CallbackQueryHandler(confirm, pattern="^(start_stream|cancel_stream)$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("switch", switch_source))
    app.add_handler(CommandHandler("source", replace_source))
    app.add_handler(CommandHandler("headers", change_source_headers))
    app.add_handler(CommandHandler("setlogo", set_logo_prompt))
    app.add_handler(CommandHandler("logooff", logo_off))
    app.add_handler(CommandHandler("logoopacity", logo_opacity))
    app.add_handler(CommandHandler("logowidth", logo_width))
    app.add_handler(CommandHandler("logoposition", logo_position))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, live_logo_upload))

    async def publish_commands(application):
        await application.bot.set_my_commands([
            BotCommand("start", "القائمة الرئيسية"), BotCommand("stream", "إعداد بث"),
            BotCommand("status", "حالة البث"), BotCommand("switch", "تغيير المصدر"),
            BotCommand("source", "تغيير رابط مصدر"), BotCommand("headers", "تعديل هيدرات مصدر"), BotCommand("setlogo", "تغيير الشعار"),
            BotCommand("logooff", "إزالة الشعار"), BotCommand("logoopacity", "شفافية الشعار"),
            BotCommand("logowidth", "حجم الشعار"), BotCommand("logoposition", "موضع الشعار"),
            BotCommand("stop", "إيقاف البث"), BotCommand("help", "المساعدة"), BotCommand("cancel", "إلغاء")
        ])
    app.post_init = publish_commands
    logger.info("MOUD streaming bot is running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
