import html
import logging
import os
import sqlite3
from datetime import time
from zoneinfo import ZoneInfo
import requests
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
)

# --- CONFIGURATION ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "9056194287:AAG8iT6zUv42W0-g9fC6rqPkgRBadDZ3axY")
TRACKING_API_KEY = os.getenv("TRACKING_API_KEY", "1jyfby4k-gwy2-nhrf-5fxp-wzzlf2d03f8m")
LOCAL_TZ = ZoneInfo("Europe/London")  # Automatically tracks GMT and BST

# Add allowed @usernames (without @, case-insensitive) and/or numeric user IDs.
# If both remain empty, the bot fails closed and denies access.
DEFAULT_ALLOWED_USERNAMES: set[str] = {"eccco2k2", "AD_217633"}
DEFAULT_ALLOWED_IDS: set[int] = {8536014591}


def get_allowed_usernames() -> set[str]:
    raw = os.getenv("ALLOWED_USERNAMES", "").strip()
    names = {u.lstrip("@").strip().lower() for u in DEFAULT_ALLOWED_USERNAMES if u.strip()}
    if raw:
        for part in raw.split(","):
            cleaned = part.lstrip("@").strip().lower()
            if cleaned:
                names.add(cleaned)
    return names


def get_allowed_user_ids() -> set[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    ids = set(DEFAULT_ALLOWED_IDS)
    if raw:
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit():
                ids.add(int(part))
    return ids


ALLOWED_USERNAMES = get_allowed_usernames()
ALLOWED_USER_IDS = get_allowed_user_ids()


def record_authorized_chat(update: Update) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    username = user.username.lower() if user.username else None
    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        """
        INSERT INTO authorized_chats (chat_id, user_id, username)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            user_id = excluded.user_id,
            username = excluded.username
        """,
        (chat.id, user.id, username),
    )
    conn.commit()
    conn.close()


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if not ALLOWED_USERNAMES and not ALLOWED_USER_IDS:
        return False
    if user.id in ALLOWED_USER_IDS:
        return True
    if user.username and user.username.lower() in ALLOWED_USERNAMES:
        return True
    return False


def is_chat_still_authorized(user_id: int | None, username: str | None) -> bool:
    if not ALLOWED_USERNAMES and not ALLOWED_USER_IDS:
        return False
    if user_id is not None and user_id in ALLOWED_USER_IDS:
        return True
    if username and username.lower() in ALLOWED_USERNAMES:
        return True
    return False


async def reject_unauthorized(update: Update) -> None:
    if update.message:
        await update.message.reply_text("This bot is private.")


STATUS_LABELS = {
    "INFORECEIVED": "Info Received (awaiting carrier pickup)",
    "TRANSIT": "In Transit",
    "PICKUP": "Picked Up",
    "OUTFORDELIVERY": "Out for Delivery",
    "DELIVERED": "Delivered",
    "ALERT": "Alert / Exception",
    "EXPIRED": "Expired / No Recent Scans",
    "NOTFOUND": "Not Found Yet",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)


# --- DATABASE SETUP ---
def init_db():
    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS shipments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            tracking_number TEXT NOT NULL UNIQUE,
            carrier_code TEXT,
            last_status TEXT,
            note TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS authorized_chats (
            chat_id INTEGER PRIMARY KEY,
            user_id INTEGER,
            username TEXT
        )
    """)
    c.execute("PRAGMA table_info(shipments)")
    columns = {row[1] for row in c.fetchall()}
    if "note" not in columns:
        c.execute("ALTER TABLE shipments ADD COLUMN note TEXT")
    conn.commit()
    conn.close()


# --- TRACKING API HELPER (TrackingMore v4) ---
def detect_courier_codes(tracking_number: str, hint_name: str = "") -> list[str]:
    """Finds likely TrackingMore courier_code values for a tracking number."""
    headers = {
        "Content-Type": "application/json",
        "Tracking-Api-Key": TRACKING_API_KEY,
    }
    codes: list[str] = []

    if "dpd" in hint_name.lower():
        codes.extend(["dpd-uk", "dpd"])

    try:
        resp = requests.post(
            "https://api.trackingmore.com/v4/couriers/detect",
            json={"tracking_number": tracking_number},
            headers=headers,
            timeout=15,
        )
        data = resp.json().get("data") or []
        for item in data:
            c_code = item.get("courier_code")
            if c_code and c_code not in codes:
                codes.append(c_code)
    except Exception:
        pass

    return codes


def format_tracking_details(latest: dict) -> str:
    """Formats a TrackingMore tracking item into clean, readable HTML lines."""
    raw_status = str(latest.get("delivery_status") or "UNKNOWN").upper().strip()
    label = STATUS_LABELS.get(raw_status, raw_status.replace("_", " ").title())

    raw_event = str(latest.get("latest_event") or "").strip()
    parts = [p.strip() for p in raw_event.split(",")] if raw_event else []

    event_text = parts[0] if len(parts) >= 1 and parts[0] else "No scan details yet"
    location = parts[1] if len(parts) >= 2 and parts[1] else ""
    timestamp = parts[2] if len(parts) >= 3 and parts[2] else ""

    lines = [f"<b>{html.escape(label)}</b>"]
    lines.append(f"Latest: {html.escape(event_text)}")
    if location:
        lines.append(f"Hub / Carrier note: {html.escape(location)}")
    if timestamp:
        lines.append(f"Last scan: <code>{html.escape(timestamp)}</code>")

    return "\n".join(lines)


def register_and_fetch_tracking(tracking_number: str, hint_name: str = "") -> str:
    """Registers tracking with a courier_code and returns formatted HTML status."""
    if not TRACKING_API_KEY or TRACKING_API_KEY == "YOUR_TRACKINGMORE_API_KEY":
        return "<i>Missing TRACKING_API_KEY in bot.py or environment.</i>"

    headers = {
        "Content-Type": "application/json",
        "Tracking-Api-Key": TRACKING_API_KEY,
    }

    try:
        candidate_codes = detect_courier_codes(tracking_number, hint_name) or [None]
        create_err = None

        for code in candidate_codes:
            payload = {"tracking_number": tracking_number}
            if code:
                payload["courier_code"] = code

            c_resp = requests.post(
                "https://api.trackingmore.com/v4/trackings/create",
                json=payload,
                headers=headers,
                timeout=15,
            )
            c_json = c_resp.json()
            c_meta = c_json.get("meta", {})
            c_code_num = c_meta.get("code")

            if c_resp.status_code < 400 and c_code_num in (None, 200, 4101):
                create_err = None
                break
            create_err = c_meta.get("message") or f"HTTP {c_resp.status_code}"

        get_url = (
            "https://api.trackingmore.com/v4/trackings/get"
            f"?tracking_numbers={tracking_number}"
        )
        resp = requests.get(get_url, headers=headers, timeout=15)
        res = resp.json()

        meta = res.get("meta", {})
        if resp.status_code >= 400 or (meta.get("code") not in (None, 200)):
            msg = meta.get("message") or create_err or f"HTTP {resp.status_code}"
            return f"<b>API Notice:</b> {html.escape(str(msg))}"

        items = res.get("data") or []
        if not items:
            return "<i>Pending carrier data (registered; check again shortly).</i>"

        return format_tracking_details(items[0])
    except Exception as e:
        return f"<b>Lookup Error:</b> {html.escape(str(e))}"


# --- TELEGRAM COMMANDS ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    await update.message.reply_text(
        "<b>Air Freight &amp; Shipment Tracker Ready</b>\n\n"
        "Commands:\n"
        "• <code>/add &lt;Name&gt; &lt;Tracking/AWB&gt;</code> — Add a shipment\n"
        "• <code>/addnote &lt;NameOrTracking&gt; &lt;Note&gt;</code> — Save/update a note on a shipment\n"
        "• <code>/updates</code> — Check all active shipments now\n"
        "• <code>/list</code> — View saved shipments &amp; notes\n"
        "• <code>/remove &lt;Tracking/AWB&gt;</code> — Stop tracking a shipment\n"
        "• <code>/removeall</code> — Remove all tracked shipments\n"
        "• <code>/testdigest</code> — Run the daily summary right now\n\n"
        "<i>Daily summaries run at 11:30 AM Europe/London time.</i>",
        parse_mode="HTML",
    )


async def add_shipment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: <code>/add &lt;Name&gt; &lt;TrackingNumber&gt;</code>\n"
            "Example: <code>/add ShenzhenBatch1 999-12345675</code>",
            parse_mode="HTML",
        )
        return

    tracking_number = context.args[-1].strip()
    name = " ".join(context.args[:-1]).strip()
    chat_id = update.effective_chat.id

    await update.message.reply_text(
        f"Registering <b>{html.escape(name)}</b> (<code>{html.escape(tracking_number)}</code>)...",
        parse_mode="HTML",
    )
    formatted_status = register_and_fetch_tracking(tracking_number, name)

    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    try:
        c.execute(
            "INSERT INTO shipments (chat_id, name, tracking_number, last_status) VALUES (?, ?, ?, ?)",
            (chat_id, name, tracking_number, formatted_status),
        )
        conn.commit()
        await update.message.reply_text(
            f"Added <b>{html.escape(name)}</b> — <code>{html.escape(tracking_number)}</code>\n"
            f"{formatted_status}",
            parse_mode="HTML",
        )
    except sqlite3.IntegrityError:
        await update.message.reply_text("That tracking number is already in your list.")
    finally:
        conn.close()


async def add_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: <code>/addnote &lt;NameOrTracking&gt; &lt;Note&gt;</code>\n"
            "Example: <code>/addnote 15505749294338 Customs invoice sent to Apex</code>\n"
            "Or: <code>/addnote DPD Awaiting pickup at depot</code>",
            parse_mode="HTML",
        )
        return

    target = context.args[0].strip()
    note_text = " ".join(context.args[1:]).strip()
    chat_id = update.effective_chat.id

    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        """
        SELECT id, name, tracking_number FROM shipments
        WHERE chat_id = ? AND (tracking_number = ? OR LOWER(name) = LOWER(?))
        """,
        (chat_id, target, target),
    )
    row = c.fetchone()

    if not row:
        conn.close()
        await update.message.reply_text(
            f"No shipment found matching <code>{html.escape(target)}</code>. "
            "Check <code>/list</code> first.",
            parse_mode="HTML",
        )
        return

    row_id, name, tracking_num = row
    c.execute("UPDATE shipments SET note = ? WHERE id = ?", (note_text, row_id))
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"Saved note for <b>{html.escape(name)}</b> (<code>{html.escape(tracking_num)}</code>):\n"
        f"📝 {html.escape(note_text)}",
        parse_mode="HTML",
    )


async def build_updates_report(chat_id: int) -> str:
    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        "SELECT id, name, tracking_number, note FROM shipments WHERE chat_id = ?",
        (chat_id,),
    )
    rows = c.fetchall()

    if not rows:
        conn.close()
        return (
            "You have no active shipments. Use "
            "<code>/add &lt;Name&gt; &lt;TrackingNumber&gt;</code> to start."
        )

    lines = ["<b>Shipment Tracking Update</b>\n"]
    for row_id, name, tracking_num, note in rows:
        formatted_status = register_and_fetch_tracking(tracking_num, name)
        c.execute(
            "UPDATE shipments SET last_status = ? WHERE id = ?",
            (formatted_status, row_id),
        )
        note_line = f"\n📝 Note: <i>{html.escape(note)}</i>" if note else ""
        lines.append(
            f"• <b>{html.escape(name)}</b> — <code>{html.escape(tracking_num)}</code>\n"
            f"{formatted_status}{note_line}\n"
        )

    conn.commit()
    conn.close()
    return "\n".join(lines)


async def updates_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    await update.message.reply_text("Fetching latest freight updates...")
    report = await build_updates_report(update.effective_chat.id)
    await update.message.reply_text(report, parse_mode="HTML")


async def list_shipments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        "SELECT name, tracking_number, last_status, note FROM shipments WHERE chat_id = ?",
        (update.effective_chat.id,),
    )
    rows = c.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("No shipments saved.")
        return

    lines = ["<b>Tracked Shipments:</b>\n"]
    for n, t, last_s, note in rows:
        status_block = last_s if last_s else "<i>Pending</i>"
        note_line = f"\n📝 Note: <i>{html.escape(note)}</i>" if note else ""
        lines.append(
            f"• <b>{html.escape(n)}</b> — <code>{html.escape(t)}</code>\n{status_block}{note_line}\n"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def remove_shipment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    if not context.args:
        await update.message.reply_text(
            "Usage: <code>/remove &lt;TrackingNumber&gt;</code>",
            parse_mode="HTML",
        )
        return

    tracking_num = context.args[0].strip()
    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        "DELETE FROM shipments WHERE chat_id = ? AND tracking_number = ?",
        (update.effective_chat.id, tracking_num),
    )
    deleted = c.rowcount
    conn.commit()
    conn.close()

    if deleted:
        await update.message.reply_text(
            f"Removed <code>{html.escape(tracking_num)}</code>.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("Tracking number not found.")


async def remove_all_shipments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute(
        "DELETE FROM shipments WHERE chat_id = ?",
        (update.effective_chat.id,),
    )
    deleted_count = c.rowcount
    conn.commit()
    conn.close()

    if deleted_count:
        await update.message.reply_text(
            f"Removed all {deleted_count} tracked shipment(s) and cleared their latest status.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("You have no tracked shipments to remove.")


# --- SCHEDULED DAILY JOB (11:30 AM EUROPE/LONDON TIME) ---
async def daily_morning_digest(context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect("shipments.db")
    c = conn.cursor()
    c.execute("""
        SELECT DISTINCT s.chat_id, a.user_id, a.username
        FROM shipments s
        LEFT JOIN authorized_chats a ON s.chat_id = a.chat_id
    """)
    rows = c.fetchall()
    conn.close()

    for chat_id, user_id, username in rows:
        if not is_chat_still_authorized(user_id, username):
            continue
        report = await build_updates_report(chat_id)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"<b>11:30 AM Daily Freight Digest</b>\n\n{report}",
            parse_mode="HTML",
        )


async def test_digest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await reject_unauthorized(update)
        return
    record_authorized_chat(update)

    await update.message.reply_text("Running test daily digest...")
    report = await build_updates_report(update.effective_chat.id)
    await update.message.reply_text(
        f"<b>11:30 AM Daily Freight Digest (Test)</b>\n\n{report}",
        parse_mode="HTML",
    )


if __name__ == "__main__":
    init_db()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("add", add_shipment))
    app.add_handler(CommandHandler("addnote", add_note))
    app.add_handler(CommandHandler("updates", updates_command))
    app.add_handler(CommandHandler("list", list_shipments))
    app.add_handler(CommandHandler("remove", remove_shipment))
    app.add_handler(CommandHandler("testdigest", test_digest_command))
    app.add_handler(CommandHandler("removeall", remove_all_shipments))

    app.job_queue.run_daily(
        daily_morning_digest,
        time=time(hour=11, minute=30, second=0, tzinfo=LOCAL_TZ),
    )

    print("Bot is running...")
    app.run_polling()