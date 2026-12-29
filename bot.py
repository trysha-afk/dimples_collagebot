import asyncio
import io
import logging
import os
import threading
import time
from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps
from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

# ── Configuration ──────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GUIDE_FILE_ID = os.environ.get("GUIDE_FILE_ID", "").strip()
BASE_DIR = Path(__file__).parent

GAP_PX = int(os.environ.get("GAP_PX", "16"))
PADDING_PX = int(os.environ.get("PADDING_PX", "16"))
BG_COLOR = (255, 255, 255, 255)  # Clean solid white
PENDING_TTL_SECONDS = 600        # 10 minutes to send the 2nd screenshot
MANILA_TZ = ZoneInfo("Asia/Manila")

# Telegram bot upload ceiling safety
MAX_PNG_BYTES = 45 * 1024 * 1024
HIGH_COMPRESS_THRESHOLD = 8 * 1024 * 1024  # Re-compress losslessly if PNG > 8 MB

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

pending_images: dict[tuple[int, int], dict] = {}
user_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)
cached_guide_file_id: str | None = GUIDE_FILE_ID or None


# ── Optional Health Check Server (Render Free Web Service compatibility) ───────
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK - Auto-Collage Bot Running")

    def log_message(self, format, *args):
        return


def start_health_server_if_needed() -> None:
    port = os.environ.get("PORT")
    if not port:
        return
    try:
        server = HTTPServer(("0.0.0.0", int(port)), _HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        logger.info("Health server listening on port %s", port)
    except Exception as exc:
        logger.warning("Could not start health server: %s", exc)


# ── Find /start infographic regardless of jpg/jpeg/png ─────────────────────────
def find_guide_image() -> Path | None:
    for name in ("guide.jpg", "guide.jpeg", "guide.png", "GUIDE.jpg", "GUIDE.png"):
        p = BASE_DIR / name
        if p.exists():
            return p
    return None


# ── Lossless Pillow Collage Engine ─────────────────────────────────────────────
def build_collage_png(raw1: bytes, raw2: bytes) -> tuple[io.BytesIO, str]:
    with Image.open(io.BytesIO(raw1)) as im1_raw, Image.open(io.BytesIO(raw2)) as im2_raw:
        im1 = ImageOps.exif_transpose(im1_raw).convert("RGBA")
        im2 = ImageOps.exif_transpose(im2_raw).convert("RGBA")

        w1, h1 = im1.size
        w2, h2 = im2.size
        r1 = w1 / h1
        r2 = w2 / h2

        both_portrait = (h1 >= w1) and (h2 >= w2)
        both_landscape = (w1 > h1) and (w2 > h2)
        use_row = both_portrait or (not both_landscape and (1 / r1 + 1 / r2) >= 2.0)

        if use_row:
            target_h = max(h1, h2)
            nw1, nh1 = max(1, round(target_h * r1)), target_h
            nw2, nh2 = max(1, round(target_h * r2)), target_h
            if (nw1, nh1) != (w1, h1):
                im1 = im1.resize((nw1, nh1), Image.Resampling.LANCZOS)
            if (nw2, nh2) != (w2, h2):
                im2 = im2.resize((nw2, nh2), Image.Resampling.LANCZOS)

            canvas_w = PADDING_PX + nw1 + GAP_PX + nw2 + PADDING_PX
            canvas_h = PADDING_PX + target_h + PADDING_PX
            canvas = Image.new("RGBA", (canvas_w, canvas_h), BG_COLOR)
            canvas.paste(im1, (PADDING_PX, PADDING_PX), im1)
            canvas.paste(im2, (PADDING_PX + nw1 + GAP_PX, PADDING_PX), im2)
            layout_label = "side-by-side"
        else:
            target_w = max(w1, w2)
            nw1, nh1 = target_w, max(1, round(target_w / r1))
            nw2, nh2 = target_w, max(1, round(target_w / r2))
            if (nw1, nh1) != (w1, h1):
                im1 = im1.resize((nw1, nh1), Image.Resampling.LANCZOS)
            if (nw2, nh2) != (w2, h2):
                im2 = im2.resize((nw2, nh2), Image.Resampling.LANCZOS)

            canvas_w = PADDING_PX + target_w + PADDING_PX
            canvas_h = PADDING_PX + nh1 + GAP_PX + nh2 + PADDING_PX
            canvas = Image.new("RGBA", (canvas_w, canvas_h), BG_COLOR)
            canvas.paste(im1, (PADDING_PX, PADDING_PX), im1)
            canvas.paste(im2, (PADDING_PX, PADDING_PX + nh1 + GAP_PX), im2)
            layout_label = "stacked"

        rgb = canvas.convert("RGB")
        output = io.BytesIO()
        rgb.save(output, format="PNG", compress_level=6)

        # Tighten losslessly if the PNG is heavy, to make Telegram upload fast & reliable
        if output.tell() > HIGH_COMPRESS_THRESHOLD or output.tell() > MAX_PNG_BYTES:
            output = io.BytesIO()
            rgb.save(output, format="PNG", compress_level=9, optimize=True)

        size_mb = output.tell() / (1024 * 1024)
        logger.info("Rendered %s PNG: %dx%d (%.2f MB)", layout_label, canvas_w, canvas_h, size_mb)
        output.seek(0)
        return output, layout_label


# ── Helpers ────────────────────────────────────────────────────────────────────
def purge_expired_pending() -> None:
    now = time.time()
    expired = [k for k, v in pending_images.items() if now - v["ts"] > PENDING_TTL_SECONDS]
    for k in expired:
        pending_images.pop(k, None)


def extract_image_info(msg) -> dict | None:
    if msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
        return {
            "file_id": msg.document.file_id,
            "file_name": msg.document.file_name or "screenshot.png",
            "is_photo": False,
        }
    if msg.photo:
        best = msg.photo[-1]
        return {
            "file_id": best.file_id,
            "file_name": "screenshot.jpg",
            "is_photo": True,
        }
    return None


# ── Handlers ───────────────────────────────────────────────────────────────────
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global cached_guide_file_id
    msg = update.effective_message
    if not msg:
        return

    key = (msg.chat_id, msg.from_user.id if msg.from_user else msg.chat_id)
    pending_images.pop(key, None)

    caption = (
        "Send 2 screenshots and I'll stitch them into one lossless PNG file.\n\n"
        "• Portrait pair → Side-by-side\n"
        "• Landscape pair → Stacked top & bottom\n"
        "• Output → Sent as a File (zero compression)\n\n"
        "Tip: Attach screenshots as File (not Photo) for full original quality.\n"
        "Use /cancel to reset anytime."
    )

    if cached_guide_file_id:
        await msg.reply_photo(photo=cached_guide_file_id, caption=caption)
        return

    guide_path = find_guide_image()
    if guide_path:
        with guide_path.open("rb") as f:
            sent = await msg.reply_photo(photo=f, caption=caption, read_timeout=60, write_timeout=60)
            if sent.photo:
                cached_guide_file_id = sent.photo[-1].file_id
        return

    await msg.reply_text(caption)


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    key = (msg.chat_id, msg.from_user.id if msg.from_user else msg.chat_id)
    existed = pending_images.pop(key, None) is not None
    await msg.reply_text(
        "Cleared your saved screenshot. Send 2 new screenshots anytime."
        if existed
        else "Nothing to cancel. Send 2 screenshots to start."
    )


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return

    media = extract_image_info(msg)
    if not media:
        await msg.reply_text("Please send a screenshot image (as a File for best quality, or as a Photo).")
        return

    key = (msg.chat_id, msg.from_user.id if msg.from_user else msg.chat_id)
    first_item = None

    async with user_locks[key]:
        purge_expired_pending()
        if key not in pending_images:
            pending_images[key] = {
                **media,
                "ts": time.time(),
                "media_group_id": msg.media_group_id or "",
            }
        else:
            first_item = pending_images.pop(key)

    if first_item is None:
        if not msg.media_group_id:
            tip = (
                "\n(Tip: Send as File instead of Photo to avoid Telegram compression.)"
                if media["is_photo"]
                else ""
            )
            await msg.reply_text(f"Got screenshot 1/2. Send one more screenshot to create your collage.{tip}")
        return

    status = await msg.reply_text("Stitching your lossless HD collage...")
    step = "download"

    try:
        tg_file1 = await context.bot.get_file(first_item["file_id"], read_timeout=60)
        tg_file2 = await context.bot.get_file(media["file_id"], read_timeout=60)

        raw1 = bytes(await tg_file1.download_as_bytearray(read_timeout=120))
        raw2 = bytes(await tg_file2.download_as_bytearray(read_timeout=120))

        step = "stitch"
        png_bytes, _layout = await asyncio.to_thread(build_collage_png, raw1, raw2)

        step = "upload"
        stamp = datetime.now(MANILA_TZ).strftime("%Y%m%d_%H%M%S")
        filename = f"collage_{stamp}.png"

        caption = (
            "Done! Tip: Send both screenshots as File next time for full uncompressed quality."
            if (first_item["is_photo"] or media["is_photo"])
            else None
        )

        await msg.reply_document(
            document=png_bytes,
            filename=filename,
            caption=caption,
            disable_content_type_detection=True,
            read_timeout=120,
            write_timeout=120,
        )
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.exception("Collage failed at [%s]", step)
        try:
            await status.delete()
        except Exception:
            pass
        await msg.reply_text(f"Collage failed [{step}]: {exc}")


async def handle_non_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg:
        await msg.reply_text("Send 2 screenshots (as File for best quality, or as Photo) and I'll collage them automatically.")


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Show visual guide"),
        BotCommand("cancel", "Reset saved 1st screenshot"),
    ])
    logger.info("Bot commands registered and polling started.")


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Missing BOT_TOKEN environment variable.")

    start_health_server_if_needed()

    # Generous timeouts across all Telegram API calls to prevent upload timeouts
    request = HTTPXRequest(
        connect_timeout=30.0,
        read_timeout=120.0,
        write_timeout=120.0,
        pool_timeout=30.0,
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_image))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_non_image))

    app.run_polling(drop_pending_updates=True, allowed_updates=["message"])


if __name__ == "__main__":
    main()
