from __future__ import annotations

import asyncio
import html
import logging
import sqlite3
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ================= CONFIGURATION =================
BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"

# Primary Owner numeric Telegram ID (get it from @userinfobot)
# The Owner always has full admin access and cannot be removed.
OWNER_ID = 123456789

# Default Main Channel (can also be changed anytime inside /admin -> Settings)
DEFAULT_MAIN_CHANNEL = "@your_main_channel"

# Branding Credits
OWNER_NAME = "꧁ ༒ ࿐₳_¥_น_ຮ_ђ  メ ᏕᎯᏒᏦᎯᏒ ࿐ ༒ ꧂"
DEVELOPER_NAME = "𝓢𝓱𝓲𝓿𝓪𝓶"

DB_PATH = "giveaway_admin_bot.db"
# =================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

VALID_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
}

# Per-giveaway locks to prevent duplicate auto-announcements on simultaneous votes
GIVEAWAY_LOCKS: dict[int, asyncio.Lock] = {}


def get_giveaway_lock(giveaway_id: int) -> asyncio.Lock:
    if giveaway_id not in GIVEAWAY_LOCKS:
        GIVEAWAY_LOCKS[giveaway_id] = asyncio.Lock()
    return GIVEAWAY_LOCKS[giveaway_id]


# ---------------- UI & TEXT HELPERS ----------------
def parse_chat_id(raw_id: str) -> int | str:
    raw_id = str(raw_id).strip()
    if raw_id.lstrip("-").isdigit():
        return int(raw_id)
    return raw_id


def make_progress_bar(count: int, total: int, length: int = 10) -> str:
    if total <= 0:
        return "░" * length
    filled = min(length, round((count / total) * length))
    return "▓" * filled + "░" * (length - filled)


def rank_medal(rank_index: int) -> str:
    return {0: "🥇", 1: "🥈", 2: "🥉"}.get(rank_index, "🔸")


def credits_footer() -> str:
    return (
        f"✦ ━━━━━━━━━━━━━━━ ✦\n"
        f"👑 <b>Owner:</b> {OWNER_NAME}\n"
        f"⚡ <b>Developer:</b> {DEVELOPER_NAME}"
    )


# ---------------- DATABASE ----------------
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT
            );

            CREATE TABLE IF NOT EXISTS sponsor_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sponsor_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                url TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS prizes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS giveaways (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                prize_text TEXT NOT NULL,
                chat_id TEXT,
                message_id INTEGER,
                is_open INTEGER DEFAULT 1,
                target_votes INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS options (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giveaway_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                FOREIGN KEY (giveaway_id) REFERENCES giveaways(id)
            );

            CREATE TABLE IF NOT EXISTS votes (
                giveaway_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                option_id INTEGER NOT NULL,
                PRIMARY KEY (giveaway_id, user_id),
                FOREIGN KEY (giveaway_id) REFERENCES giveaways(id),
                FOREIGN KEY (option_id) REFERENCES options(id)
            );
            """
        )

        # Safe migration for existing databases created with earlier versions
        cols = [r[1] for r in conn.execute("PRAGMA table_info(giveaways)").fetchall()]
        if "target_votes" not in cols:
            conn.execute("ALTER TABLE giveaways ADD COLUMN target_votes INTEGER DEFAULT 0")

        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('main_channel', ?)",
            (DEFAULT_MAIN_CHANNEL,),
        )
        conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (OWNER_ID,))


def get_setting(key: str, default: str = "") -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )


def is_admin(user_id: int) -> bool:
    if user_id == OWNER_ID:
        return True
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM admins WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row is not None


def save_user(user) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
            (user.id, user.username or "", user.full_name or ""),
        )


def get_sponsor_channels() -> list[tuple[int, str, str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, chat_id, title, url FROM sponsor_channels ORDER BY id ASC"
        ).fetchall()


def get_sponsor_folders() -> list[tuple[int, str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, title, url FROM sponsor_folders ORDER BY id ASC"
        ).fetchall()


def get_prizes() -> list[tuple[int, str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, name, description FROM prizes ORDER BY id ASC"
        ).fetchall()


def get_options_with_counts(giveaway_id: int) -> list[tuple[int, str, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            """
            SELECT o.id, o.label, COUNT(v.user_id) AS vote_count
            FROM options o
            LEFT JOIN votes v ON o.id = v.option_id
            WHERE o.giveaway_id = ?
            GROUP BY o.id
            ORDER BY o.id ASC
            """,
            (giveaway_id,),
        ).fetchall()


def get_giveaway_target(giveaway_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT target_votes FROM giveaways WHERE id = ?", (giveaway_id,)
        ).fetchone()
    return int(row[0] or 0) if row else 0


# ---------------- SUBSCRIPTION CHECK & ANTI-CHEAT AUDIT ----------------
async def get_channel_membership_map(
    bot, user_id: int, channels: list[tuple[int, str, str, str]] | None = None
) -> dict[int, bool]:
    if channels is None:
        channels = get_sponsor_channels()
    status_map: dict[int, bool] = {}
    for cid, chat_id_str, _, _ in channels:
        try:
            member = await bot.get_chat_member(
                chat_id=parse_chat_id(chat_id_str), user_id=user_id
            )
            status_map[cid] = member.status in VALID_STATUSES
        except TelegramError as e:
            logger.warning(
                "Membership check failed for %s (ensure bot is admin): %s",
                chat_id_str,
                e,
            )
            status_map[cid] = False
    return status_map


async def get_missing_channels(
    bot, user_id: int, channels: list[tuple[int, str, str, str]] | None = None
) -> list[tuple[int, str, str, str]]:
    if channels is None:
        channels = get_sponsor_channels()
    status_map = await get_channel_membership_map(bot, user_id, channels)
    return [ch for ch in channels if not status_map.get(ch[0], False)]


async def count_option_legit_votes(bot, giveaway_id: int, option_id: int) -> int:
    """Fast anti-cheat check for a single candidate to confirm if target is truly met."""
    with sqlite3.connect(DB_PATH) as conn:
        voter_ids = [
            r[0]
            for r in conn.execute(
                "SELECT user_id FROM votes WHERE giveaway_id = ? AND option_id = ?",
                (giveaway_id, option_id),
            ).fetchall()
        ]

    channels = get_sponsor_channels()
    if not channels:
        return len(voter_ids)

    legit = 0
    for idx, uid in enumerate(voter_ids):
        missing = await get_missing_channels(bot, uid, channels)
        if not missing:
            legit += 1
        if idx % 15 == 14:
            await asyncio.sleep(0.2)
    return legit


async def audit_legit_votes(bot, giveaway_id: int) -> dict:
    """
    Re-verifies every voter against all required sponsor channels.
    Only votes from users who are STILL subscribed count as legit votes.
    """
    with sqlite3.connect(DB_PATH) as conn:
        options = conn.execute(
            "SELECT id, label FROM options WHERE giveaway_id = ? ORDER BY id ASC",
            (giveaway_id,),
        ).fetchall()
        votes = conn.execute(
            "SELECT user_id, option_id FROM votes WHERE giveaway_id = ?",
            (giveaway_id,),
        ).fetchall()

    channels = get_sponsor_channels()
    raw_counts = {oid: 0 for oid, _ in options}
    legit_counts = {oid: 0 for oid, _ in options}
    disqualified = 0

    for idx, (uid, oid) in enumerate(votes):
        if oid not in raw_counts:
            continue
        raw_counts[oid] += 1

        if not channels:
            legit_counts[oid] += 1
        else:
            missing = await get_missing_channels(bot, uid, channels)
            if not missing:
                legit_counts[oid] += 1
            else:
                disqualified += 1
            if idx % 15 == 14:
                await asyncio.sleep(0.25)

    leaderboard = [
        {
            "option_id": oid,
            "label": label,
            "legit": legit_counts[oid],
            "raw": raw_counts[oid],
        }
        for oid, label in options
    ]
    leaderboard.sort(key=lambda item: (-item["legit"], -item["raw"], item["option_id"]))

    return {
        "leaderboard": leaderboard,
        "total_raw": sum(raw_counts.values()),
        "total_legit": sum(legit_counts.values()),
        "disqualified": disqualified,
        "channels_checked": len(channels),
    }


# ---------------- DYNAMIC KEYBOARDS ----------------
async def build_dynamic_join_keyboard(
    bot, user_id: int
) -> tuple[InlineKeyboardMarkup, int, int]:
    channels = get_sponsor_channels()
    folders = get_sponsor_folders()
    status_map = await get_channel_membership_map(bot, user_id, channels)

    buttons = []
    for _, title, url in folders:
        buttons.append(
            [InlineKeyboardButton(f"📂 Quick-Join Folder • {title}", url=url)]
        )

    joined_count = 0
    for cid, _, title, url in channels:
        if status_map.get(cid, False):
            joined_count += 1
            btn_text = f"✅ Joined • {title}"
        else:
            btn_text = f"❌ Join Now • {title}"
        buttons.append([InlineKeyboardButton(btn_text, url=url)])

    total_channels = len(channels)
    if total_channels > 0 and joined_count == total_channels:
        verify_label = "🎉 All Verified! Refresh Status"
    else:
        verify_label = f"🔄 Verify My Joins ({joined_count}/{total_channels})"

    buttons.append([InlineKeyboardButton(verify_label, callback_data="verify_subs")])
    return InlineKeyboardMarkup(buttons), joined_count, total_channels


def build_vote_keyboard(
    giveaway_id: int,
    bot_username: str,
    is_open: bool = True,
    verified_counts: dict[int, int] | None = None,
) -> InlineKeyboardMarkup:
    options = get_options_with_counts(giveaway_id)
    target_votes = get_giveaway_target(giveaway_id)
    counts = [
        (oid, label, verified_counts[oid] if verified_counts is not None else count)
        for oid, label, count in options
    ]
    total_votes = sum(c for _, _, c in counts)

    distinct_scores = sorted({c for _, _, c in counts if c > 0}, reverse=True)
    score_to_rank = {score: idx for idx, score in enumerate(distinct_scores)}

    buttons = []
    for oid, label, count in counts:
        rank = score_to_rank.get(count)

        if is_open:
            badge = {0: "👑", 1: "🥈", 2: "🥉"}.get(rank, "⚡")
            if target_votes > 0:
                pct = min(100, round((count / target_votes) * 100))
                suffix = f"{count}/{target_votes} ({pct}%)"
            else:
                pct = round((count / total_votes) * 100) if total_votes > 0 else 0
                suffix = f"{count} ({pct}%)" if total_votes > 0 else "0"
            btn_text = f"{badge} {label}  •  {suffix}"
            cb_data = f"vote:{giveaway_id}:{oid}"
        else:
            badge = {0: "🏆", 1: "🥈", 2: "🥉"}.get(rank, "🔒")
            if target_votes > 0:
                btn_text = f"{badge} {label}  •  {count}/{target_votes} Legit"
            else:
                btn_text = f"{badge} {label}  •  {count} Legit"
            cb_data = "closed"

        buttons.append([InlineKeyboardButton(btn_text, callback_data=cb_data)])

    if is_open:
        for _, title, url in get_sponsor_folders():
            buttons.append(
                [InlineKeyboardButton(f"📂 1-Tap Folder • {title}", url=url)]
            )
        buttons.append(
            [
                InlineKeyboardButton(
                    "🚀 Join Sponsor Channels to Unlock Vote",
                    url=f"https://t.me/{bot_username}?start=channels",
                )
            ]
        )

    return InlineKeyboardMarkup(buttons)


# ---------------- PUBLIC USER HANDLERS ----------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    save_user(user)
    channels = get_sponsor_channels()
    folders = get_sponsor_folders()

    if channels or folders:
        markup, joined, total = await build_dynamic_join_keyboard(context.bot, user.id)
        if total > 0 and joined == total:
            status_banner = (
                "🟢 <b>Status: VERIFIED!</b>\n"
                "You've joined every required channel. Head back to the main channel and cast your vote!"
            )
        else:
            status_banner = (
                f"🟡 <b>Progress: {joined}/{total} Channels Joined</b>\n"
                "Tap every ❌ channel below to join, then hit <b>Verify My Joins</b>!"
            )

        body = (
            f"✨ <b>OFFICIAL GIVEAWAY VOTING BOT</b> ✨\n\n"
            f"👋 Hey <b>{html.escape(user.first_name or 'Friend')}</b>!\n\n"
            f"{status_banner}\n\n"
        )
    else:
        body = (
            f"✨ <b>OFFICIAL GIVEAWAY VOTING BOT</b> ✨\n\n"
            f"👋 Hey <b>{html.escape(user.first_name or 'Friend')}</b>!\n"
            f"🎁 Upcoming giveaways will appear in our main channel soon.\n\n"
        )
        markup = None

    if is_admin(user.id):
        body += "🛠 <i>Admin Access Active — send /admin to open the Control Window.</i>\n\n"

    await update.message.reply_text(
        body + credits_footer(),
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def verify_subs_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user = query.from_user
    markup, joined, total = await build_dynamic_join_keyboard(context.bot, user.id)

    if total == 0 or joined == total:
        status_banner = (
            "🟢 <b>Status: ALL CHANNELS VERIFIED!</b>\n"
            "You're all set—head back to the giveaway post and tap your favorite candidate!"
        )
        alert = "✅ Verified! All required channels joined. Go cast your vote now!"
    else:
        remaining = total - joined
        status_banner = (
            f"🟡 <b>Progress: {joined}/{total} Channels Joined</b>\n"
            f"Join the remaining <b>{remaining}</b> ❌ channel(s) below, then tap verify again."
        )
        alert = f"❌ {remaining} channel(s) still missing! Join all ❌ channels first."

    await query.answer(alert[:195], show_alert=True)

    text = (
        f"✨ <b>OFFICIAL GIVEAWAY VOTING BOT</b> ✨\n\n"
        f"👋 Hey <b>{html.escape(user.first_name or 'Friend')}</b>!\n\n"
        f"{status_banner}\n\n"
        f"{credits_footer()}"
    )
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except TelegramError:
        pass


async def check_and_auto_close_giveaway(
    bot, giveaway_id: int, option_id: int, target_votes: int
) -> None:
    """
    Runs in background when a candidate's raw votes reach target_votes.
    Confirms their LEGIT votes also meet target_votes, then atomically closes
    the giveaway and announces the winner in the main giveaway channel.
    """
    lock = get_giveaway_lock(giveaway_id)
    async with lock:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT is_open FROM giveaways WHERE id = ?", (giveaway_id,)
            ).fetchone()
            if not row or not row[0]:
                return  # Already closed by another task or admin

        legit_count = await count_option_legit_votes(bot, giveaway_id, option_id)
        if legit_count < target_votes:
            logger.info(
                "Giveaway #%s option %s reached raw target, but only has %s/%s legit votes. Staying open.",
                giveaway_id,
                option_id,
                legit_count,
                target_votes,
            )
            return

        # Atomically close giveaway before running full leaderboard announcement
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE giveaways SET is_open = 0 WHERE id = ?", (giveaway_id,))

        await execute_winner_announcement(
            bot=bot,
            admin_chat_id=None,
            giveaway_id=giveaway_id,
            auto_triggered=True,
        )


async def handle_vote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = query.from_user
    save_user(user)

    if query.data == "closed":
        await query.answer("🔒 Voting is closed! Check the winner announcement.", show_alert=True)
        return

    _, giveaway_id_str, option_id_str = query.data.split(":")
    giveaway_id = int(giveaway_id_str)
    option_id = int(option_id_str)

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT is_open, target_votes FROM giveaways WHERE id = ?", (giveaway_id,)
        ).fetchone()
        if not row or not row[0]:
            await query.answer("🔒 This giveaway has already ended!", show_alert=True)
            return
        target_votes = int(row[1] or 0)

    required = get_sponsor_channels()
    missing = await get_missing_channels(context.bot, user.id, required)
    if missing:
        alert = (
            f"🚫 Join all {len(required)} sponsor channels first! "
            f"Missing {len(missing)} channel(s).\n\n"
            "Tap '🚀 Join Sponsor Channels to Unlock Vote' below."
        )
        await query.answer(alert[:195], show_alert=True)
        return

    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute(
            "SELECT option_id FROM votes WHERE giveaway_id = ? AND user_id = ?",
            (giveaway_id, user.id),
        ).fetchone()
        if existing:
            await query.answer("⚠️ You already voted in this giveaway!", show_alert=True)
            return

        opt_row = conn.execute(
            "SELECT label FROM options WHERE id = ?", (option_id,)
        ).fetchone()
        opt_label = opt_row[0] if opt_row else "your choice"

        conn.execute(
            """
            INSERT INTO votes (giveaway_id, user_id, username, full_name, option_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (giveaway_id, user.id, user.username or "", user.full_name or "", option_id),
        )

        raw_option_count = conn.execute(
            "SELECT COUNT(*) FROM votes WHERE giveaway_id = ? AND option_id = ?",
            (giveaway_id, option_id),
        ).fetchone()[0]

    await query.answer(
        f"✅ Legit vote counted for {opt_label}!\n⚠️ Stay subscribed to all sponsor channels or your vote won't count.",
        show_alert=True,
    )

    try:
        new_markup = build_vote_keyboard(giveaway_id, context.bot.username, is_open=True)
        await query.edit_message_reply_markup(reply_markup=new_markup)
    except TelegramError as e:
        logger.debug("Skipped live markup refresh: %s", e)

    # Check if Limited Giveaway target has been hit!
    if target_votes > 0 and raw_option_count >= target_votes:
        asyncio.create_task(
            check_and_auto_close_giveaway(
                context.bot, giveaway_id, option_id, target_votes
            )
        )


# ---------------- WINNER ANNOUNCEMENT ENGINE ----------------
async def execute_winner_announcement(
    bot,
    admin_chat_id: int | None,
    giveaway_id: int,
    auto_triggered: bool = False,
) -> None:
    """
    Audits all votes for legitimacy (active membership in all sponsor channels),
    closes the giveaway, locks the channel poll with final legit counts,
    and posts the Official Winner Announcement in the Main Giveaway Channel.
    """
    with sqlite3.connect(DB_PATH) as conn:
        gw = conn.execute(
            "SELECT id, title, prize_text, chat_id, message_id, target_votes "
            "FROM giveaways WHERE id = ?",
            (giveaway_id,),
        ).fetchone()

    if not gw:
        if admin_chat_id:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=f"❌ Giveaway <b>#{giveaway_id}</b> not found.",
                parse_mode=ParseMode.HTML,
            )
        return

    gid, title, prize_text, chat_id_str, message_id, target_votes = gw
    target_votes = int(target_votes or 0)

    progress_msg = None
    if admin_chat_id:
        progress_msg = await bot.send_message(
            chat_id=admin_chat_id,
            text=(
                f"🛡 <b>Auditing Giveaway #{gid}...</b>\n"
                f"Checking every voter's live subscription across all sponsor channels to count <b>legit votes only</b>. Please wait..."
            ),
            parse_mode=ParseMode.HTML,
        )

    audit = await audit_legit_votes(bot, gid)
    leaderboard = audit["leaderboard"]
    total_legit = audit["total_legit"]
    total_raw = audit["total_raw"]
    disqualified = audit["disqualified"]

    if not leaderboard or total_legit == 0:
        if progress_msg:
            await progress_msg.edit_text(
                f"❌ <b>Cannot announce winner for Giveaway #{gid}.</b>\n\n"
                f"• Raw Votes: <b>{total_raw}</b>\n"
                f"• Legit Verified Votes: <b>0</b>\n"
                f"• Disqualified (Unsubscribed): <b>{disqualified}</b>\n\n"
                f"<i>No candidate has any legit votes yet.</i>",
                parse_mode=ParseMode.HTML,
            )
        return

    # Ensure giveaway is closed in DB
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE giveaways SET is_open = 0 WHERE id = ?", (gid,))

    # Lock original poll buttons with FINAL LEGIT counts
    verified_map = {item["option_id"]: item["legit"] for item in leaderboard}
    if chat_id_str and message_id:
        try:
            closed_kb = build_vote_keyboard(
                gid, bot.username, is_open=False, verified_counts=verified_map
            )
            await bot.edit_message_reply_markup(
                chat_id=parse_chat_id(chat_id_str),
                message_id=message_id,
                reply_markup=closed_kb,
            )
        except TelegramError as e:
            logger.warning("Could not lock original poll keyboard: %s", e)

    # Identify winner(s) with the highest legit votes
    top_votes = leaderboard[0]["legit"]
    winners = [item for item in leaderboard if item["legit"] == top_votes]

    if auto_triggered and target_votes > 0:
        trigger_badge = f"🎯 <b>TARGET ACHIEVED ({target_votes} LEGIT VOTES) — AUTO-CLOSED!</b>\n\n"
    else:
        trigger_badge = ""

    if len(winners) == 1:
        w = winners[0]
        winner_header = "🏆✨ <b>OFFICIAL WINNER ANNOUNCEMENT</b> ✨🏆"
        winner_block = (
            f"👑 <b>CHAMPION:</b> <b>{html.escape(w['label'])}</b>\n"
            f"🔥 <b>Verified Legit Votes:</b> <b>{w['legit']}</b>"
            + (f" / {target_votes}" if target_votes > 0 else "")
        )
    else:
        tied_names = "  &  ".join(html.escape(w["label"]) for w in winners)
        winner_header = "🏆✨ <b>OFFICIAL CO-WINNERS (TIE!)</b> ✨🏆"
        winner_block = (
            f"👑 <b>TIED CHAMPIONS:</b> <b>{tied_names}</b>\n"
            f"🔥 <b>Verified Legit Votes Each:</b> <b>{top_votes}</b>"
        )

    lb_lines = ["📊 <b>FINAL VERIFIED LEADERBOARD</b>"]
    for idx, item in enumerate(leaderboard):
        medal = rank_medal(idx)
        denom = target_votes if target_votes > 0 else total_legit
        pct = min(100.0, (item["legit"] / denom * 100)) if denom else 0.0
        bar = make_progress_bar(item["legit"], denom, length=8)
        score_str = (
            f"<b>{item['legit']}/{target_votes}</b>"
            if target_votes > 0
            else f"<b>{item['legit']}</b>"
        )
        lb_lines.append(
            f"{medal} <b>{html.escape(item['label'])}</b> — {score_str} legit ({pct:.1f}%)\n"
            f"     <code>{bar}</code>"
        )

    announcement_text = (
        f"{winner_header}\n"
        f"✦ ━━━━━━━━━━━━━━━ ✦\n\n"
        f"{trigger_badge}"
        f"📌 <b>Giveaway #{gid}:</b> {html.escape(title)}\n"
        f"🎁 <b>Prize Won:</b> {html.escape(prize_text)}\n\n"
        f"{winner_block}\n\n"
        f"{chr(10).join(lb_lines)}\n\n"
        f"🛡 <b>Anti-Cheat Verification Report:</b>\n"
        f"• ✅ Legit Verified Votes: <b>{total_legit}</b>\n"
        f"• 🚫 Unsubscribers Filtered Out: <b>{disqualified}</b>\n\n"
        f"🎉 <i>Huge congratulations to our winner! Contact the Owner to claim your prize.</i>\n\n"
        f"{credits_footer()}"
    )

    target_channel = chat_id_str or get_setting("main_channel", DEFAULT_MAIN_CHANNEL)
    try:
        await bot.send_message(
            chat_id=parse_chat_id(target_channel),
            text=announcement_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        summary = (
            f"{'🎯 <b>AUTO-ANNOUNCEMENT COMPLETED!</b>' if auto_triggered else '✅ <b>Winner Announced!</b>'}\n"
            f"📺 Channel: <code>{html.escape(str(target_channel))}</code>\n"
            f"📌 Giveaway: <b>#{gid} {html.escape(title)}</b>\n\n"
            f"{winner_block}\n"
            f"• Raw Votes: <b>{total_raw}</b>  |  ✅ Legit: <b>{total_legit}</b>  |  🚫 Disqualified: <b>{disqualified}</b>"
        )
        if progress_msg:
            await progress_msg.edit_text(summary, parse_mode=ParseMode.HTML)
        else:
            # Notify the Owner privately when auto-triggered
            try:
                await bot.send_message(
                    chat_id=OWNER_ID, text=summary, parse_mode=ParseMode.HTML
                )
            except TelegramError:
                pass
    except TelegramError as e:
        err_text = (
            f"⚠️ <b>Audit completed, but posting to <code>{html.escape(str(target_channel))}</code> failed:</b>\n"
            f"{html.escape(str(e))}\n\n"
            f"Here is the announcement preview:\n\n{announcement_text}"
        )
        if progress_msg:
            await progress_msg.edit_text(err_text, parse_mode=ParseMode.HTML)
        else:
            try:
                await bot.send_message(
                    chat_id=OWNER_ID, text=err_text, parse_mode=ParseMode.HTML
                )
            except TelegramError:
                pass


async def announce_winner_cmd(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied. Only Owner/Admins can announce winners.")
        return

    cmd_text = (update.message.text or "").split()[0].lower()
    args = [a.strip().lower() for a in context.args]
    giveaway_id: int | None = None

    if "winner" in cmd_text:
        if args and args[0].isdigit():
            giveaway_id = int(args[0])
    else:
        if not args or args[0] != "winner":
            await update.message.reply_text(
                "🏆 <b>How to Announce Winner:</b>\n\n"
                "• Latest giveaway: <code>/anounce winner</code>\n"
                "• Specific giveaway ID: <code>/anounce winner 1</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if len(args) >= 2 and args[1].isdigit():
            giveaway_id = int(args[1])

    if giveaway_id is None:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id FROM giveaways WHERE is_open = 1 ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id FROM giveaways ORDER BY id DESC LIMIT 1"
                ).fetchone()
        if not row:
            await update.message.reply_text("❌ No giveaways found yet. Create one in /admin first!")
            return
        giveaway_id = row[0]

    lock = get_giveaway_lock(giveaway_id)
    async with lock:
        await execute_winner_announcement(
            bot=context.bot,
            admin_chat_id=update.effective_chat.id,
            giveaway_id=giveaway_id,
            auto_triggered=False,
        )


# ---------------- ADMIN WINDOW VIEWS ----------------
def build_admin_home() -> tuple[str, InlineKeyboardMarkup]:
    with sqlite3.connect(DB_PATH) as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        gw_count = conn.execute("SELECT COUNT(*) FROM giveaways").fetchone()[0]
        ch_count = conn.execute("SELECT COUNT(*) FROM sponsor_channels").fetchone()[0]
        fol_count = conn.execute("SELECT COUNT(*) FROM sponsor_folders").fetchone()[0]
        prize_count = conn.execute("SELECT COUNT(*) FROM prizes").fetchone()[0]

    main_ch = html.escape(get_setting("main_channel", DEFAULT_MAIN_CHANNEL))
    text = (
        f"🎛✨ <b>ADMINISTRATION WINDOW</b> ✨🎛\n"
        f"✦ ━━━━━━━━━━━━━━━ ✦\n"
        f"📺 <b>Main Channel:</b> <code>{main_ch}</code>\n"
        f"🎁 <b>Prizes:</b> {prize_count}   •   🗳 <b>Giveaways:</b> {gw_count}\n"
        f"📢 <b>Sponsor Channels:</b> {ch_count}   •   📂 <b>Folders:</b> {fol_count}\n"
        f"👥 <b>Bot Users:</b> {user_count}\n\n"
        f"💡 <i>Limited giveaways auto-close & announce winners once the legit vote target is reached. "
        f"Use <code>/anounce winner</code> anytime for manual closure!</i>\n\n"
        f"{credits_footer()}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🚀 Create Giveaway", callback_data="adm:gw_new"),
                InlineKeyboardButton("📊 Manage Giveaways", callback_data="adm:gw_list"),
            ],
            [
                InlineKeyboardButton("📢 Must-Join Channels", callback_data="adm:channels"),
                InlineKeyboardButton("📂 Sponsor Folders", callback_data="adm:folders"),
            ],
            [
                InlineKeyboardButton("🎁 Manage Prizes", callback_data="adm:prizes"),
                InlineKeyboardButton("📣 Broadcast Hub", callback_data="adm:broadcast"),
            ],
            [
                InlineKeyboardButton("⚙️ Channel & Admins", callback_data="adm:settings"),
                InlineKeyboardButton("🔄 Refresh Panel", callback_data="adm:home"),
            ],
        ]
    )
    return text, keyboard


def cancel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Cancel & Return to Panel", callback_data="adm:cancel")]]
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Access denied. Admins only.")
        return

    context.user_data.clear()
    text, markup = build_admin_home()
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
    )


async def show_prizes_menu(query) -> None:
    prizes = get_prizes()
    lines = ["🎁✨ <b>PRIZE MANAGER</b> ✨🎁\n"]
    buttons = [[InlineKeyboardButton("➕ Add New Prize", callback_data="adm:prize_add")]]

    if not prizes:
        lines.append("<i>No prizes saved yet. Tap '➕ Add New Prize' below.</i>")
    else:
        for pid, name, desc in prizes:
            safe_name = html.escape(name)
            safe_desc = f" — {html.escape(desc)}" if desc else ""
            lines.append(f"• <b>#{pid}</b> {safe_name}{safe_desc}")
            buttons.append(
                [InlineKeyboardButton(f"🗑 Delete • {name[:28]}", callback_data=f"adm:prize_del:{pid}")]
            )

    buttons.append([InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")])
    await query.edit_message_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons)
    )


async def show_channels_menu(query) -> None:
    channels = get_sponsor_channels()
    lines = [
        "📢✨ <b>MUST-JOIN SPONSOR CHANNELS</b> ✨📢\n"
        "<i>Bot must be an Admin in every channel below for legit vote verification!</i>\n"
    ]
    buttons = [[InlineKeyboardButton("➕ Add Must-Join Channel", callback_data="adm:ch_add")]]

    if not channels:
        lines.append("<i>No sponsor channels configured yet.</i>")
    else:
        for cid, chat_id, title, url in channels:
            lines.append(
                f"• <b>{html.escape(title)}</b> (<code>{html.escape(chat_id)}</code>)\n"
                f"  🔗 {html.escape(url)}"
            )
            buttons.append(
                [InlineKeyboardButton(f"🗑 Remove • {title[:28]}", callback_data=f"adm:ch_del:{cid}")]
            )

    buttons.append([InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")])
    await query.edit_message_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True,
    )


async def show_folders_menu(query) -> None:
    folders = get_sponsor_folders()
    lines = [
        "📂✨ <b>SPONSOR FOLDERS (ADDLIST)</b> ✨📂\n"
        "<i>Let users join a whole pack of sponsor channels in 1 click. "
        "Add those individual channels under 'Must-Join Channels' to verify every vote!</i>\n"
    ]
    buttons = [[InlineKeyboardButton("➕ Add Folder Link", callback_data="adm:fol_add")]]

    if not folders:
        lines.append("<i>No sponsor folders added yet.</i>")
    else:
        for fid, title, url in folders:
            lines.append(f"• <b>{html.escape(title)}</b>\n  🔗 {html.escape(url)}")
            buttons.append(
                [InlineKeyboardButton(f"🗑 Remove • {title[:28]}", callback_data=f"adm:fol_del:{fid}")]
            )

    buttons.append([InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")])
    await query.edit_message_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True,
    )


async def show_broadcast_menu(query) -> None:
    main_ch = html.escape(get_setting("main_channel", DEFAULT_MAIN_CHANNEL))
    with sqlite3.connect(DB_PATH) as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    text = (
        f"📣✨ <b>BROADCAST HUB</b> ✨📣\n"
        f"✦ ━━━━━━━━━━━━━━━ ✦\n\n"
        f"Choose where to broadcast your announcement (supports <b>Text</b> or <b>Photo + Caption</b>):\n\n"
        f"• 📺 <b>Main Giveaway Channel:</b> <code>{main_ch}</code>\n"
        f"• 👥 <b>All Bot Users:</b> {user_count} subscriber(s)\n"
        f"• 🌐 <b>Both:</b> Post in Channel + DM all Bot Users"
    )
    buttons = [
        [InlineKeyboardButton("📺 Broadcast to Main Giveaway Channel", callback_data="adm:bc_target:channel")],
        [InlineKeyboardButton("👥 Broadcast to All Bot Users", callback_data="adm:bc_target:users")],
        [InlineKeyboardButton("🌐 Broadcast to Both (Channel + Users)", callback_data="adm:bc_target:both")],
        [InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")],
    ]
    await query.edit_message_text(
        text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons)
    )


async def show_giveaway_list(query) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, title, is_open, target_votes FROM giveaways ORDER BY id DESC LIMIT 15"
        ).fetchall()

    lines = ["📊✨ <b>MANAGE GIVEAWAYS</b> ✨📊\n"]
    buttons = []

    if not rows:
        lines.append("<i>No giveaways created yet. Tap '🚀 Create Giveaway' from the main panel.</i>")
    else:
        lines.append("Tap any giveaway to inspect live stats, audit legit votes, or announce the winner:")
        for gid, title, is_open, target_votes in rows:
            icon = "🟢" if is_open else "🔒"
            mode_tag = f" [🎯{target_votes}]" if target_votes else " [♾️]"
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"{icon} #{gid} • {title[:22]}{mode_tag}",
                        callback_data=f"adm:gw_view:{gid}",
                    )
                ]
            )

    buttons.append([InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")])
    await query.edit_message_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons)
    )


async def show_giveaway_detail(
    query, giveaway_id: int, audit_data: dict | None = None
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        gw = conn.execute(
            "SELECT id, title, prize_text, is_open, target_votes FROM giveaways WHERE id = ?",
            (giveaway_id,),
        ).fetchone()

    if not gw:
        await show_giveaway_list(query)
        return

    gid, title, prize_text, is_open, target_votes = gw
    target_votes = int(target_votes or 0)
    status_str = "🟢 Open" if is_open else "🔒 Closed"
    mode_str = (
        f"🎯 Limited — Auto-Wins at <b>{target_votes}</b> Legit Votes"
        if target_votes > 0
        else "♾️ Unlimited (Manual /anounce winner)"
    )

    lines = [
        f"🗳 <b>Giveaway #{gid}</b>  ({status_str})",
        f"📌 <b>Title:</b> {html.escape(title)}",
        f"🎁 <b>Prize:</b> {html.escape(prize_text)}",
        f"⚡ <b>Mode:</b> {mode_str}\n",
    ]

    if audit_data:
        total_legit = audit_data["total_legit"]
        lines.append(
            f"🛡 <b>LIVE LEGIT VOTE AUDIT</b>\n"
            f"• ✅ Legit: <b>{total_legit}</b>  |  🚫 Unsubscribed: <b>{audit_data['disqualified']}</b>\n"
        )
        for idx, item in enumerate(audit_data["leaderboard"]):
            denom = target_votes if target_votes > 0 else total_legit
            pct = min(100.0, (item["legit"] / denom * 100)) if denom else 0.0
            bar = make_progress_bar(item["legit"], denom, length=8)
            score_str = f"<b>{item['legit']}/{target_votes}</b>" if target_votes > 0 else f"<b>{item['legit']}</b>"
            lines.append(
                f"{rank_medal(idx)} <b>{html.escape(item['label'])}</b> — "
                f"{score_str} legit <i>(raw: {item['raw']})</i> • {pct:.1f}%\n"
                f"     <code>{bar}</code>"
            )
    else:
        options = sorted(get_options_with_counts(gid), key=lambda x: (-x[2], x[0]))
        total = sum(c for _, _, c in options)
        lines.append(f"📈 <b>Raw Total Votes:</b> <b>{total}</b>\n")
        for idx, (_, label, count) in enumerate(options):
            denom = target_votes if target_votes > 0 else total
            pct = min(100.0, (count / denom * 100)) if denom else 0.0
            bar = make_progress_bar(count, denom, length=8)
            score_str = f"<b>{count}/{target_votes}</b>" if target_votes > 0 else f"<b>{count}</b>"
            lines.append(
                f"{rank_medal(idx)} <b>{html.escape(label)}</b> — {score_str} ({pct:.1f}%)\n"
                f"     <code>{bar}</code>"
            )

    lines.append(f"\n💡 <i>Or send <code>/anounce winner {gid}</code> in chat!</i>")

    toggle_label = "🔒 Close Voting" if is_open else "🔓 Reopen Voting"
    buttons = [
        [
            InlineKeyboardButton("🛡 Audit Legit Votes", callback_data=f"adm:gw_audit:{gid}"),
            InlineKeyboardButton(toggle_label, callback_data=f"adm:gw_toggle:{gid}"),
        ],
        [
            InlineKeyboardButton("🏆 Announce Winner Now", callback_data=f"adm:gw_announce:{gid}"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"adm:gw_view:{gid}"),
            InlineKeyboardButton("🗑 Delete", callback_data=f"adm:gw_del:{gid}"),
        ],
        [InlineKeyboardButton("⬅️ Back to Giveaways", callback_data="adm:gw_list")],
    ]
    try:
        await query.edit_message_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons)
        )
    except TelegramError:
        pass


async def show_settings_menu(query) -> None:
    main_ch = html.escape(get_setting("main_channel", DEFAULT_MAIN_CHANNEL))
    with sqlite3.connect(DB_PATH) as conn:
        admin_rows = conn.execute("SELECT user_id FROM admins ORDER BY user_id ASC").fetchall()

    lines = [
        "⚙️✨ <b>CHANNEL & ADMIN SETTINGS</b> ✨⚙️\n",
        f"📺 <b>Main Channel:</b> <code>{main_ch}</code>\n",
        "👮 <b>Authorized Admins:</b>",
    ]
    buttons = [
        [InlineKeyboardButton("📺 Change Main Channel", callback_data="adm:set_main_ch")],
        [InlineKeyboardButton("➕ Add Admin (User ID)", callback_data="adm:admin_add")],
    ]

    for (aid,) in admin_rows:
        tag = " 👑 (Owner)" if aid == OWNER_ID else ""
        lines.append(f"• <code>{aid}</code>{tag}")
        if aid != OWNER_ID:
            buttons.append(
                [InlineKeyboardButton(f"🗑 Remove Admin {aid}", callback_data=f"adm:admin_del:{aid}")]
            )

    buttons.append([InlineKeyboardButton("⬅️ Back to Admin Window", callback_data="adm:home")])
    await query.edit_message_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons)
    )


# ---------------- ADMIN CALLBACK ROUTER ----------------
async def admin_callback_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("⛔ Admins only.", show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[1]

    if action in ("home", "cancel"):
        context.user_data.clear()
        await query.answer()
        text, markup = build_admin_home()
        try:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
            )
        except TelegramError:
            pass
        return

    # ---- PRIZES ----
    if action == "prizes":
        await query.answer()
        await show_prizes_menu(query)
        return

    if action == "prize_add":
        await query.answer()
        context.user_data["admin_state"] = "add_prize"
        await query.edit_message_text(
            "🎁 <b>Add New Prize</b>\n\n"
            "Send the prize name (optional description separated by <code>|</code>):\n\n"
            "Example:\n<code>Telegram Premium 3 Months | Gifted instantly to winner</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "prize_del":
        pid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM prizes WHERE id = ?", (pid,))
        await query.answer("🗑 Prize removed.")
        await show_prizes_menu(query)
        return

    # ---- MUST-JOIN CHANNELS ----
    if action == "channels":
        await query.answer()
        await show_channels_menu(query)
        return

    if action == "ch_add":
        await query.answer()
        context.user_data["admin_state"] = "add_channel"
        await query.edit_message_text(
            "📢 <b>Add Must-Join Sponsor Channel</b>\n\n"
            "Send in this exact format:\n"
            "<code>ChatID | Channel Title | Invite Link</code>\n\n"
            "<b>Public channel example:</b>\n"
            "<code>@sponsor_channel | Sponsor 1 | https://t.me/sponsor_channel</code>\n\n"
            "<b>Private channel example:</b>\n"
            "<code>-1001234567890 | VIP Channel | https://t.me/+AbCdEfGh</code>\n\n"
            "⚠️ <i>Make sure this bot is an Admin in that channel!</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "ch_del":
        cid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM sponsor_channels WHERE id = ?", (cid,))
        await query.answer("🗑 Sponsor channel removed.")
        await show_channels_menu(query)
        return

    # ---- SPONSOR FOLDERS ----
    if action == "folders":
        await query.answer()
        await show_folders_menu(query)
        return

    if action == "fol_add":
        await query.answer()
        context.user_data["admin_state"] = "add_folder"
        await query.edit_message_text(
            "📂 <b>Add Sponsor Folder (Addlist)</b>\n\n"
            "Send in this format:\n"
            "<code>Folder Name | https://t.me/addlist/YourFolderCode</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "fol_del":
        fid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM sponsor_folders WHERE id = ?", (fid,))
        await query.answer("🗑 Folder removed.")
        await show_folders_menu(query)
        return

    # ---- CREATE GIVEAWAY WIZARD (4 STEPS) ----
    if action == "gw_new":
        await query.answer()
        prizes = get_prizes()
        buttons = [
            [InlineKeyboardButton(f"🎁 {name[:36]}", callback_data=f"adm:gw_pick_prize:{pid}")]
            for pid, name, _ in prizes
        ]
        buttons.append(
            [InlineKeyboardButton("✍️ Type Custom Prize", callback_data="adm:gw_custom_prize")]
        )
        buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="adm:cancel")])
        await query.edit_message_text(
            "🚀 <b>Create Giveaway — Step 1/4</b>\n\nSelect a saved prize or type a custom one:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if action == "gw_pick_prize":
        await query.answer()
        pid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT name, description FROM prizes WHERE id = ?", (pid,)
            ).fetchone()
        if not row:
            await query.answer("Prize not found.", show_alert=True)
            return
        prize_text = f"{row[0]} ({row[1]})" if row[1] else row[0]
        context.user_data["gw_prize"] = prize_text
        context.user_data["admin_state"] = "gw_title"
        await query.edit_message_text(
            f"🚀 <b>Create Giveaway — Step 2/4</b>\n\n"
            f"🎁 Selected Prize: <b>{html.escape(prize_text)}</b>\n\n"
            f"Now send the <b>Giveaway Title</b> (e.g., <i>Mega Voting Battle Round 1</i>):",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "gw_custom_prize":
        await query.answer()
        context.user_data["admin_state"] = "gw_custom_prize"
        await query.edit_message_text(
            "🚀 <b>Create Giveaway — Step 1/4</b>\n\nSend the prize text for this giveaway:",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "gw_mode":
        await query.answer()
        mode = parts[2]
        if mode == "unlimited":
            context.user_data["gw_target"] = 0
            context.user_data["admin_state"] = "gw_options"
            await query.edit_message_text(
                "🚀 <b>Create Giveaway — Step 4/4</b>\n\n"
                "⚡ Mode: <b>♾️ Unlimited</b> (Manual <code>/anounce winner</code>)\n\n"
                "Send the contestants/voting options separated by <code>|</code> (at least 2):\n\n"
                "Example:\n<code>Rahul | Priya | Aman | Neha</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
        else:
            context.user_data["admin_state"] = "gw_target_input"
            await query.edit_message_text(
                "🎯 <b>Create Giveaway — Step 3/4 (Vote Target)</b>\n\n"
                "Send the exact number of <b>Legit Votes required to WIN</b> (e.g., <code>25</code>, <code>50</code>, <code>100</code>):\n\n"
                "<i>Once any candidate hits this many verified legit votes, the bot will automatically close voting and announce the winner in the Main Channel!</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
        return

    # ---- MANAGE GIVEAWAYS ----
    if action == "gw_list":
        await query.answer()
        await show_giveaway_list(query)
        return

    if action == "gw_view":
        await query.answer()
        await show_giveaway_detail(query, int(parts[2]))
        return

    if action == "gw_audit":
        gid = int(parts[2])
        await query.answer("🛡 Auditing legit votes... please wait.")
        audit_data = await audit_legit_votes(context.bot, gid)
        await show_giveaway_detail(query, gid, audit_data=audit_data)
        return

    if action == "gw_toggle":
        gid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT chat_id, message_id, is_open FROM giveaways WHERE id = ?", (gid,)
            ).fetchone()
            if not row:
                await query.answer("Giveaway not found.", show_alert=True)
                return
            chat_id, message_id, is_open = row
            new_state = 0 if is_open else 1
            conn.execute("UPDATE giveaways SET is_open = ? WHERE id = ?", (new_state, gid))

        try:
            markup = build_vote_keyboard(gid, context.bot.username, is_open=bool(new_state))
            await context.bot.edit_message_reply_markup(
                chat_id=parse_chat_id(chat_id), message_id=message_id, reply_markup=markup
            )
        except TelegramError as e:
            logger.warning("Could not update channel post markup: %s", e)

        await query.answer("🔓 Voting reopened!" if new_state else "🔒 Voting closed!")
        await show_giveaway_detail(query, gid)
        return

    if action == "gw_announce":
        gid = int(parts[2])
        await query.answer("🏆 Auditing & announcing winner...")
        lock = get_giveaway_lock(gid)
        async with lock:
            await execute_winner_announcement(
                bot=context.bot,
                admin_chat_id=query.message.chat_id,
                giveaway_id=gid,
                auto_triggered=False,
            )
        return

    if action == "gw_del":
        gid = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM votes WHERE giveaway_id = ?", (gid,))
            conn.execute("DELETE FROM options WHERE giveaway_id = ?", (gid,))
            conn.execute("DELETE FROM giveaways WHERE id = ?", (gid,))
        await query.answer("🗑 Giveaway deleted.")
        await show_giveaway_list(query)
        return

    # ---- SETTINGS & ADMINS ----
    if action == "settings":
        await query.answer()
        await show_settings_menu(query)
        return

    if action == "set_main_ch":
        await query.answer()
        context.user_data["admin_state"] = "set_main_ch"
        await query.edit_message_text(
            "📺 <b>Set Main Channel</b>\n\n"
            "Send your Main Channel username (<code>@channelname</code>) "
            "or numeric ID (<code>-1001234567890</code>).\n\n"
            "⚠️ <i>Ensure this bot is an Admin with post permissions there.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "admin_add":
        await query.answer()
        context.user_data["admin_state"] = "add_admin"
        await query.edit_message_text(
            "👮 <b>Add New Admin</b>\n\n"
            "Send the numeric Telegram User ID of the new admin (from @userinfobot):",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    if action == "admin_del":
        aid = int(parts[2])
        if aid == OWNER_ID:
            await query.answer("❌ Cannot remove the Owner!", show_alert=True)
            return
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM admins WHERE user_id = ?", (aid,))
        await query.answer("🗑 Admin removed.")
        await show_settings_menu(query)
        return

    # ---- BROADCAST HUB ----
    if action == "broadcast":
        await query.answer()
        await show_broadcast_menu(query)
        return

    if action == "bc_target":
        await query.answer()
        bc_target = parts[2]  # channel | users | both
        context.user_data["bc_target"] = bc_target
        context.user_data["admin_state"] = "broadcast_send"

        target_label = {
            "channel": f"📺 Main Giveaway Channel (<code>{html.escape(get_setting('main_channel', DEFAULT_MAIN_CHANNEL))}</code>)",
            "users": "👥 All Bot Users",
            "both": "🌐 Both Main Giveaway Channel & All Bot Users",
        }.get(bc_target, bc_target)

        await query.edit_message_text(
            f"📣 <b>Compose Broadcast</b>\n\n"
            f"🎯 <b>Destination:</b> {target_label}\n\n"
            f"Now send your <b>Text Announcement</b> or a <b>Photo with Caption</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return


# ---------------- ADMIN INPUT HANDLER (TEXT + PHOTO) ----------------
async def admin_input_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not is_admin(update.effective_user.id):
        return

    state = context.user_data.get("admin_state")
    if not state:
        return

    # Handle Broadcast (supports both Text and Photo + Caption)
    if state == "broadcast_send":
        bc_target = context.user_data.get("bc_target", "channel")
        context.user_data.clear()

        photo_id = update.message.photo[-1].file_id if update.message.photo else None
        raw_text = (update.message.caption or update.message.text or "").strip()

        if not raw_text and not photo_id:
            await update.message.reply_text("❌ Empty broadcast cancelled.")
            return

        body_html = f"{html.escape(raw_text)}\n\n" if raw_text else ""
        formatted_msg = (
            f"📣✨ <b>OFFICIAL ANNOUNCEMENT</b> ✨📣\n"
            f"✦ ━━━━━━━━━━━━━━━ ✦\n\n"
            f"{body_html}"
            f"{credits_footer()}"
        )

        # Optional quick-join button on channel broadcasts if sponsor channels exist
        bc_markup = None
        if get_sponsor_channels() or get_sponsor_folders():
            bc_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🚀 Open Giveaway Bot & Join Channels",
                            url=f"https://t.me/{context.bot.username}?start=channels",
                        )
                    ]
                ]
            )

        report_lines = ["📣 <b>Broadcast Report</b>"]

        # 1. Send to Main Giveaway Channel
        if bc_target in ("channel", "both"):
            main_ch = get_setting("main_channel", DEFAULT_MAIN_CHANNEL)
            try:
                if photo_id:
                    await context.bot.send_photo(
                        chat_id=parse_chat_id(main_ch),
                        photo=photo_id,
                        caption=formatted_msg,
                        parse_mode=ParseMode.HTML,
                        reply_markup=bc_markup,
                    )
                else:
                    await context.bot.send_message(
                        chat_id=parse_chat_id(main_ch),
                        text=formatted_msg,
                        parse_mode=ParseMode.HTML,
                        reply_markup=bc_markup,
                        disable_web_page_preview=True,
                    )
                report_lines.append(
                    f"📺 Main Channel (<code>{html.escape(main_ch)}</code>): <b>✅ Posted!</b>"
                )
            except TelegramError as e:
                report_lines.append(
                    f"📺 Main Channel (<code>{html.escape(main_ch)}</code>): <b>❌ Failed</b> ({html.escape(str(e))})"
                )

        # 2. Send to All Bot Users
        if bc_target in ("users", "both"):
            with sqlite3.connect(DB_PATH) as conn:
                user_ids = [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]
            sent_ok = 0
            failed = 0
            for idx, uid in enumerate(user_ids):
                try:
                    if photo_id:
                        await context.bot.send_photo(
                            chat_id=uid,
                            photo=photo_id,
                            caption=formatted_msg,
                            parse_mode=ParseMode.HTML,
                        )
                    else:
                        await context.bot.send_message(
                            chat_id=uid,
                            text=formatted_msg,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    sent_ok += 1
                except TelegramError:
                    failed += 1
                if idx % 20 == 19:
                    await asyncio.sleep(0.3)
            report_lines.append(
                f"👥 Bot Users: <b>✅ {sent_ok} Delivered</b>  |  <b>❌ {failed} Failed/Blocked</b>"
            )

        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            "\n".join(report_lines) + "\n\n" + home_text,
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # All other admin steps require text input
    if not update.message.text:
        await update.message.reply_text(
            "❌ Please send a text message for this step.", reply_markup=cancel_markup()
        )
        return

    text = update.message.text.strip()

    # 1. Add Prize
    if state == "add_prize":
        parts = [p.strip() for p in text.split("|", 1)]
        name = parts[0]
        desc = parts[1] if len(parts) > 1 else ""
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO prizes (name, description) VALUES (?, ?)", (name, desc)
            )
        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            f"✅ Prize <b>{html.escape(name)}</b> saved!\n\n{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # 2. Add Must-Join Channel
    if state == "add_channel":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) != 3:
            await update.message.reply_text(
                "❌ Invalid format. Use:\n<code>ChatID | Channel Title | Invite Link</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
            return
        chat_id_str, title, url = parts
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sponsor_channels (chat_id, title, url) VALUES (?, ?, ?)",
                (chat_id_str, title, url),
            )
        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            f"✅ Must-join channel <b>{html.escape(title)}</b> added!\n\n{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # 3. Add Sponsor Folder
    if state == "add_folder":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) != 2 or not parts[1].startswith("http"):
            await update.message.reply_text(
                "❌ Invalid format. Use:\n<code>Folder Name | https://t.me/addlist/...</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
            return
        title, url = parts
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO sponsor_folders (title, url) VALUES (?, ?)", (title, url)
            )
        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            f"✅ Sponsor folder <b>{html.escape(title)}</b> added!\n\n{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # 4. Giveaway Wizard — Custom Prize -> Title
    if state == "gw_custom_prize":
        context.user_data["gw_prize"] = text
        context.user_data["admin_state"] = "gw_title"
        await update.message.reply_text(
            f"🚀 <b>Create Giveaway — Step 2/4</b>\n\n"
            f"🎁 Prize: <b>{html.escape(text)}</b>\n\n"
            f"Now send the <b>Giveaway Title</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    # 5. Giveaway Wizard — Title -> Choose Mode (Limited vs Unlimited)
    if state == "gw_title":
        context.user_data["gw_title"] = text
        context.user_data["admin_state"] = None
        mode_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🎯 Limited (Auto-Win at Target Votes)",
                        callback_data="adm:gw_mode:limited",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "♾️ Unlimited (Manual /anounce winner)",
                        callback_data="adm:gw_mode:unlimited",
                    )
                ],
                [InlineKeyboardButton("❌ Cancel", callback_data="adm:cancel")],
            ]
        )
        await update.message.reply_text(
            f"🚀 <b>Create Giveaway — Step 3/4</b>\n\n"
            f"📌 Title: <b>{html.escape(text)}</b>\n\n"
            f"Choose your <b>Giveaway Mode</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=mode_kb,
        )
        return

    # 6. Giveaway Wizard — Vote Target Input -> Options
    if state == "gw_target_input":
        if not text.isdigit() or int(text) < 1:
            await update.message.reply_text(
                "❌ Please enter a valid positive number (e.g., <code>25</code> or <code>100</code>).",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
            return
        target = int(text)
        context.user_data["gw_target"] = target
        context.user_data["admin_state"] = "gw_options"
        await update.message.reply_text(
            f"🚀 <b>Create Giveaway — Step 4/4</b>\n\n"
            f"🎯 Target Set: <b>First to {target} Legit Votes Wins Automatically!</b>\n\n"
            f"Now send the contestants/voting options separated by <code>|</code> (at least 2):\n\n"
            f"Example:\n<code>Rahul | Priya | Aman | Neha</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_markup(),
        )
        return

    # 7. Giveaway Wizard — Options & Publish
    if state == "gw_options":
        options = [o.strip() for o in text.split("|") if o.strip()]
        if len(options) < 2:
            await update.message.reply_text(
                "❌ Send at least 2 contestants/options separated by <code>|</code>.",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
            return

        title = context.user_data.get("gw_title", "Giveaway")
        prize_text = context.user_data.get("gw_prize", "Special Prize")
        target_votes = int(context.user_data.get("gw_target", 0))
        main_channel = get_setting("main_channel", DEFAULT_MAIN_CHANNEL)

        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "INSERT INTO giveaways (title, prize_text, is_open, target_votes) VALUES (?, ?, 1, ?)",
                (title, prize_text, target_votes),
            )
            gid = cur.lastrowid
            for opt in options:
                conn.execute(
                    "INSERT INTO options (giveaway_id, label) VALUES (?, ?)", (gid, opt)
                )

        channels = get_sponsor_channels()
        folders = get_sponsor_folders()

        req_lines = []
        if folders:
            req_lines.append("📂 <b>1-Tap Sponsor Folders:</b>")
            for _, ftitle, furl in folders:
                req_lines.append(f'• <a href="{html.escape(furl)}">{html.escape(ftitle)}</a>')
        if channels:
            req_lines.append("📢 <b>Must-Join Channels:</b>")
            for _, _, ctitle, curl in channels:
                req_lines.append(f'• <a href="{html.escape(curl)}">{html.escape(ctitle)}</a>')

        req_block = ("\n".join(req_lines) + "\n\n") if req_lines else ""

        if target_votes > 0:
            rule_block = (
                f"🎯 <b>LIMITED GIVEAWAY TARGET:</b> First to <b>{target_votes} LEGIT VOTES</b> wins!\n"
                f"⚡ <i>Auto-closes & announces the winner the instant the target is achieved!</i>\n"
            )
        else:
            rule_block = (
                f"🏆 <b>Rule:</b> Candidate with the <b>MOST LEGIT VOTES</b> wins!\n"
            )

        post_text = (
            f"🔥✨ <b>LIVE GIVEAWAY VOTING #{gid}</b> ✨🔥\n"
            f"✦ ━━━━━━━━━━━━━━━ ✦\n\n"
            f"📌 <b>{html.escape(title)}</b>\n"
            f"🎁 <b>Grand Prize:</b> {html.escape(prize_text)}\n\n"
            f"{req_block}"
            f"{rule_block}"
            f"<i>⚠️ Stay subscribed to all sponsor channels or your vote will be disqualified.</i>\n\n"
            f"{credits_footer()}"
        )

        markup = build_vote_keyboard(gid, context.bot.username, is_open=True)
        try:
            sent = await context.bot.send_message(
                chat_id=parse_chat_id(main_channel),
                text=post_text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except TelegramError as e:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute("DELETE FROM options WHERE giveaway_id = ?", (gid,))
                conn.execute("DELETE FROM giveaways WHERE id = ?", (gid,))
            await update.message.reply_text(
                f"❌ Failed to publish to <code>{html.escape(main_channel)}</code>:\n{html.escape(str(e))}\n\n"
                "Verify the bot is an Admin with post rights in your Main Channel.",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_markup(),
            )
            return

        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE giveaways SET chat_id = ?, message_id = ? WHERE id = ?",
                (str(main_channel), sent.message_id, gid),
            )

        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        mode_note = (
            f"🎯 Auto-closes & announces winner at <b>{target_votes} legit votes</b>!"
            if target_votes > 0
            else "🏆 Send <code>/anounce winner</code> whenever you're ready to close & declare the champion."
        )
        await update.message.reply_text(
            f"✅ Giveaway <b>#{gid}</b> is LIVE in <code>{html.escape(main_channel)}</code>!\n"
            f"{mode_note}\n\n"
            f"{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # 8. Change Main Channel
    if state == "set_main_ch":
        set_setting("main_channel", text)
        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            f"✅ Main Channel updated to <code>{html.escape(text)}</code>!\n\n{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return

    # 9. Add Admin
    if state == "add_admin":
        if not text.isdigit():
            await update.message.reply_text(
                "❌ Send a valid numeric Telegram User ID.",
                reply_markup=cancel_markup(),
            )
            return
        new_id = int(text)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (new_id,))
        context.user_data.clear()
        home_text, home_kb = build_admin_home()
        await update.message.reply_text(
            f"✅ Admin <code>{new_id}</code> added!\n\n{home_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=home_kb,
        )
        return


# ---------------- MAIN ----------------
def main() -> None:
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(
        CommandHandler(
            ["anounce", "announce", "anounce_winner", "announce_winner"],
            announce_winner_cmd,
        )
    )

    app.add_handler(CallbackQueryHandler(admin_callback_handler, pattern="^adm:"))
    app.add_handler(CallbackQueryHandler(verify_subs_callback, pattern="^verify_subs$"))
    app.add_handler(CallbackQueryHandler(handle_vote, pattern="^(vote:|closed)"))

    app.add_handler(
        MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, admin_input_handler)
    )

    logger.info("Giveaway Admin Bot with Limited Target & Channel Broadcast is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
