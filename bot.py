#!/usr/bin/env python3
"""
Standalone Telegram VIP Store Bot (single file).
Built with pyTelegramBotAPI (telebot) + SQLite.

Features:
- Full-width colored inline buttons using Telegram Bot API 9.4+ `style`
  ("primary" = blue, "success" = green, "danger" = red) and optional
  `icon_custom_emoji_id` custom emoji icons.
- 100% dynamic settings managed inside Telegram via /admin:
  * Welcome photo & text
  * Plans (name, price, description, active toggle, delete)
  * Multi-item delivery bundles per plan (photo, video, document/file, text/links)
    with add, list, preview, reorder (up/down), remove, and test-send
  * UPI QR code photo & UPI ID
  * Support link/username, Support text, and How to Buy text
- Manual payment screenshot verification, atomic Approve/Reject guards,
  and batch bundle delivery using `sendMediaGroup` with 429 rate-limit retries.

Quick Setup:
  1. pip install --upgrade pytelegrambotapi
  2. Create a `.env` file next to `bot.py` (or export env vars):
       BOT_TOKEN=your_bot_token_from_botfather
       ADMIN_ID=123456789
       DB_PATH=bot_database.sqlite3   # optional
  3. python bot.py
"""

from __future__ import annotations

import html
import inspect
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

# ---------------------------------------------------------------------------
# Logging & Constants
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("vip_bot")

T = TypeVar("T")

MAX_CAPTION_LEN = 1024
MAX_TEXT_LEN = 4096
MEDIA_GROUP_LIMIT = 10
BATCH_PACING_SECONDS = 0.35

ALLOWED_ITEM_TYPES = frozenset({"photo", "video", "document", "text"})

ITEM_TYPE_ICON: dict[str, str] = {
    "photo": "🖼️",
    "video": "🎬",
    "document": "📄",
    "text": "📝",
}

# Optional Telegram Premium / Fragment custom emoji IDs for button icons.
# Leave values empty to render standard Unicode emojis in button labels.
CUSTOM_EMOJI_IDS: dict[str, str] = {
    "plans": "",
    "how_to_buy": "",
    "support": "",
    "proof": "",
    "pay": "",
    "verify": "",
    "approve": "",
    "reject": "",
    "back": "",
}

DEFAULT_SETTINGS: dict[str, str] = {
    "welcome_photo_id": "",
    "welcome_text": (
        "💎 <b>Welcome to VIP Store!</b>\n\n"
        "Choose a service/pack below to get started. After payment verification, "
        "your complete package will be delivered directly to your DM."
    ),
    "how_to_buy_text": (
        "🔖 VIP Kaise Kharidein\n\n"
        "1️⃣ Apna plan select karein\n"
        "2️⃣ Pay Now par click karke QR scan karein\n"
        "3️⃣ UPI se exact amount pay karein\n"
        "▶️ Verify Payment par click karein\n"
        "▶️ Payment screenshot bhejein\n"
        "▶️ 15-30 minute me vidoes prapt karein\n\n"
        "⚠️ Kripya hamesha dikhaya gaya exact amount hi pay karein."
    ),
    "support_text": (
        "🚨 Need help?\n"
        "Tap below to message our support team directly."
    ),
    "support_url": "https://t.me/telegram",
    "proof_channel_url": "https://t.me/telegram",
    "upi_qr_photo_id": "",
    "upi_id": "",
}

# Detect native style / icon_custom_emoji_id support in installed pyTelegramBotAPI
_BTN_PARAMS = inspect.signature(InlineKeyboardButton.__init__).parameters
_BTN_SUPPORTS_STYLE = "style" in _BTN_PARAMS
_BTN_SUPPORTS_ICON = "icon_custom_emoji_id" in _BTN_PARAMS


# ---------------------------------------------------------------------------
# Environment / .env Loader (zero external dependency required)
# ---------------------------------------------------------------------------
def load_env_file(path: str = ".env") -> None:
    """Load simple KEY=VALUE lines from .env without requiring python-dotenv."""
    env_path = Path(path)
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError as exc:
        logger.warning("Could not read %s: %s", path, exc)


def load_config() -> tuple[str, int, str]:
    load_env_file(".env")
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    admin_id_raw = os.getenv("ADMIN_ID", "").strip()
    db_path = os.getenv("DB_PATH", "bot_database.sqlite3").strip() or "bot_database.sqlite3"

    if not bot_token:
        raise RuntimeError("BOT_TOKEN is missing. Add it to .env or environment variables.")
    if not admin_id_raw:
        raise RuntimeError("ADMIN_ID is missing. Add your numeric Telegram user ID to .env.")
    try:
        admin_id = int(admin_id_raw)
    except ValueError as exc:
        raise RuntimeError("ADMIN_ID must be a numeric Telegram user ID.") from exc

    return bot_token, admin_id, db_path


# ---------------------------------------------------------------------------
# Formatting & Validation Helpers
# ---------------------------------------------------------------------------
def format_price(price: float | int) -> str:
    value = float(price)
    return str(int(value)) if value.is_integer() else f"{value:.2f}"


def is_valid_telegram_url(url: str) -> bool:
    cleaned = (url or "").strip()
    return cleaned.startswith(("https://", "http://", "tg://")) and " " not in cleaned


def normalize_support_url(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith(("https://t.me/", "http://t.me/", "https://telegram.me/", "tg://")):
        return cleaned
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    if re.fullmatch(r"[A-Za-z0-9_]{3,64}", cleaned):
        return f"https://t.me/{cleaned}"
    if cleaned.startswith(("https://", "http://")) and " " not in cleaned:
        return cleaned
    return None


def parse_price(raw: str) -> float | None:
    cleaned = raw.strip().replace("₹", "").replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value <= 0 or value > 10_000_000:
        return None
    return round(value, 2)


def chunk_text(text: str, limit: int = MAX_TEXT_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def truncate_caption(caption: str | None) -> tuple[str | None, str | None]:
    if not caption:
        return None, None
    if len(caption) <= MAX_CAPTION_LEN:
        return caption, None
    return caption[: MAX_CAPTION_LEN - 3] + "...", caption


def extract_html_text(message: Message) -> str:
    html_text = getattr(message, "html_text", None)
    if html_text:
        return str(html_text)
    return html.escape(message.text or "")


def extract_html_caption(message: Message) -> str:
    if not message.caption:
        return ""
    html_caption = getattr(message, "html_caption", None)
    if html_caption:
        return str(html_caption)
    return html.escape(message.caption)


def is_slash_command(message: Message) -> bool:
    return bool(message.text and message.text.strip().startswith("/"))


# ---------------------------------------------------------------------------
# Thread-Safe In-Memory State Store
# ---------------------------------------------------------------------------
class StateStore:
    """Thread-safe FSM storage keyed by user_id."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: dict[int, tuple[str, dict[str, Any]]] = {}

    def set(self, user_id: int, state: str, data: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._states[user_id] = (state, dict(data) if data else {})

    def get(self, user_id: int) -> tuple[str | None, dict[str, Any]]:
        with self._lock:
            entry = self._states.get(user_id)
            if not entry:
                return None, {}
            return entry[0], dict(entry[1])

    def update(self, user_id: int, **kwargs: Any) -> None:
        with self._lock:
            entry = self._states.get(user_id)
            if not entry:
                return
            state, data = entry
            data.update(kwargs)
            self._states[user_id] = (state, data)

    def clear(self, user_id: int) -> None:
        with self._lock:
            self._states.pop(user_id, None)


# ---------------------------------------------------------------------------
# SQLite Database Layer (thread-safe)
# ---------------------------------------------------------------------------
class Database:
    """Thread-safe SQLite repository with exact required schema."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    price REAL NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    photo_id TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            # Safe migration for existing databases created before per-pack photos
            plan_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(plans);").fetchall()
            }
            if "photo_id" not in plan_cols:
                conn.execute("ALTER TABLE plans ADD COLUMN photo_id TEXT NOT NULL DEFAULT '';")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plan_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL,
                    item_type TEXT NOT NULL CHECK (item_type IN ('photo', 'video', 'document', 'text')),
                    file_id TEXT,
                    content_text TEXT,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (plan_id) REFERENCES plans (id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_plan_items_plan_sort
                ON plan_items (plan_id, sort_order, id);
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    plan_id INTEGER NOT NULL,
                    screenshot_file_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (plan_id) REFERENCES plans (id) ON DELETE CASCADE
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_status_created
                ON orders (status, created_at DESC);
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    joined_at TEXT NOT NULL
                );
                """
            )
            for key, default_val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?);",
                    (key, default_val),
                )
            conn.commit()

    # -- Settings -----------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?;", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def get_settings(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT key, value FROM settings WHERE key IN ({placeholders});",
                tuple(keys),
            ).fetchall()
        result = {str(r["key"]): str(r["value"]) for r in rows}
        for k in keys:
            result.setdefault(k, DEFAULT_SETTINGS.get(k, ""))
        return result

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (key, value),
            )
            conn.commit()

    # -- Users --------------------------------------------------------------
    def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, joined_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name;
                """,
                (user_id, username or "", first_name or "", now),
            )
            conn.commit()

    # -- Plans --------------------------------------------------------------
    def create_plan(
        self, name: str, price: float, description: str = "", is_active: bool = True
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO plans (name, price, description, is_active) VALUES (?, ?, ?, ?);",
                (name.strip(), float(price), description.strip(), 1 if is_active else 0),
            )
            conn.commit()
            return int(cur.lastrowid)

    def list_plans(self, active_only: bool = False) -> list[dict[str, Any]]:
        query = """
            SELECT p.*, COUNT(pi.id) AS item_count
            FROM plans p
            LEFT JOIN plan_items pi ON pi.plan_id = p.id
        """
        if active_only:
            query += " WHERE p.is_active = 1 "
        query += " GROUP BY p.id ORDER BY p.id ASC;"
        with self._lock, self._connect() as conn:
            rows = conn.execute(query).fetchall()
            return [dict(r) for r in rows]

    def get_plan(self, plan_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, COUNT(pi.id) AS item_count
                FROM plans p
                LEFT JOIN plan_items pi ON pi.plan_id = p.id
                WHERE p.id = ?
                GROUP BY p.id;
                """,
                (plan_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_plan_field(self, plan_id: int, field: str, value: Any) -> bool:
        if field not in {"name", "price", "description", "photo_id", "is_active"}:
            raise ValueError(f"Invalid plan field: {field}")
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"UPDATE plans SET {field} = ? WHERE id = ?;", (value, plan_id))
            conn.commit()
            return cur.rowcount > 0

    def toggle_plan_active(self, plan_id: int) -> bool | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT is_active FROM plans WHERE id = ?;", (plan_id,)).fetchone()
            if not row:
                return None
            new_val = 0 if row["is_active"] else 1
            conn.execute("UPDATE plans SET is_active = ? WHERE id = ?;", (new_val, plan_id))
            conn.commit()
            return bool(new_val)

    def delete_plan(self, plan_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM plans WHERE id = ?;", (plan_id,))
            conn.commit()
            return cur.rowcount > 0

    # -- Plan Bundle Items --------------------------------------------------
    def add_plan_item(
        self,
        plan_id: int,
        item_type: str,
        file_id: str | None = None,
        content_text: str | None = None,
    ) -> tuple[int, int]:
        if item_type not in ALLOWED_ITEM_TYPES:
            raise ValueError(f"Unsupported item_type: {item_type}")
        with self._lock, self._connect() as conn:
            next_order = int(
                conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM plan_items WHERE plan_id = ?;",
                    (plan_id,),
                ).fetchone()[0]
            )
            cur = conn.execute(
                """
                INSERT INTO plan_items (plan_id, item_type, file_id, content_text, sort_order)
                VALUES (?, ?, ?, ?, ?);
                """,
                (plan_id, item_type, file_id, content_text, next_order),
            )
            item_id = int(cur.lastrowid)
            position = int(
                conn.execute(
                    "SELECT COUNT(*) FROM plan_items WHERE plan_id = ?;", (plan_id,)
                ).fetchone()[0]
            )
            conn.commit()
            return item_id, position

    def list_plan_items(self, plan_id: int) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_items WHERE plan_id = ? ORDER BY sort_order ASC, id ASC;",
                (plan_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_plan_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM plan_items WHERE id = ?;", (item_id,)).fetchone()
            return dict(row) if row else None

    def delete_plan_item(self, item_id: int) -> int | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT plan_id FROM plan_items WHERE id = ?;", (item_id,)
            ).fetchone()
            if not row:
                return None
            plan_id = int(row["plan_id"])
            conn.execute("DELETE FROM plan_items WHERE id = ?;", (item_id,))
            self._normalize_order(conn, plan_id)
            conn.commit()
            return plan_id

    def move_plan_item(self, item_id: int, direction: str) -> tuple[bool, int | None]:
        if direction not in {"up", "down"}:
            return False, None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT plan_id FROM plan_items WHERE id = ?;", (item_id,)
            ).fetchone()
            if not row:
                return False, None
            plan_id = int(row["plan_id"])
            rows = conn.execute(
                "SELECT id FROM plan_items WHERE plan_id = ? ORDER BY sort_order ASC, id ASC;",
                (plan_id,),
            ).fetchall()
            ordered_ids = [int(r["id"]) for r in rows]
            if item_id not in ordered_ids:
                return False, plan_id
            idx = ordered_ids.index(item_id)
            target_idx = idx - 1 if direction == "up" else idx + 1
            if target_idx < 0 or target_idx >= len(ordered_ids):
                return False, plan_id
            ordered_ids[idx], ordered_ids[target_idx] = ordered_ids[target_idx], ordered_ids[idx]
            for pos, pid in enumerate(ordered_ids):
                conn.execute(
                    "UPDATE plan_items SET sort_order = ? WHERE id = ?;", (pos, pid)
                )
            conn.commit()
            return True, plan_id

    @staticmethod
    def _normalize_order(conn: sqlite3.Connection, plan_id: int) -> None:
        rows = conn.execute(
            "SELECT id FROM plan_items WHERE plan_id = ? ORDER BY sort_order ASC, id ASC;",
            (plan_id,),
        ).fetchall()
        for pos, row in enumerate(rows):
            conn.execute(
                "UPDATE plan_items SET sort_order = ? WHERE id = ?;", (pos, int(row["id"]))
            )

    # -- Orders -------------------------------------------------------------
    def create_order(
        self, user_id: int, username: str | None, plan_id: int, screenshot_file_id: str
    ) -> int:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO orders (user_id, username, plan_id, screenshot_file_id, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?);
                """,
                (user_id, username or "", plan_id, screenshot_file_id, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT o.*, p.name AS plan_name, p.price AS plan_price,
                       u.first_name AS user_first_name
                FROM orders o
                LEFT JOIN plans p ON p.id = o.plan_id
                LEFT JOIN users u ON u.user_id = o.user_id
                WHERE o.id = ?;
                """,
                (order_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_pending_orders(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT o.*, p.name AS plan_name, p.price AS plan_price,
                       u.first_name AS user_first_name
                FROM orders o
                LEFT JOIN plans p ON p.id = o.plan_id
                LEFT JOIN users u ON u.user_id = o.user_id
                WHERE o.status = 'pending'
                ORDER BY o.id ASC
                LIMIT ?;
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def transition_order_status(self, order_id: int, new_status: str) -> bool:
        if new_status not in {"approved", "rejected"}:
            raise ValueError(f"Invalid target status: {new_status}")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE orders SET status = ? WHERE id = ? AND status = 'pending';",
                (new_status, order_id),
            )
            conn.commit()
            return cur.rowcount == 1

    # -- Stats --------------------------------------------------------------
    def get_stats(self) -> dict[str, int]:
        queries = {
            "users": "SELECT COUNT(*) FROM users;",
            "plans": "SELECT COUNT(*) FROM plans;",
            "active_plans": "SELECT COUNT(*) FROM plans WHERE is_active = 1;",
            "pending_orders": "SELECT COUNT(*) FROM orders WHERE status = 'pending';",
            "approved_orders": "SELECT COUNT(*) FROM orders WHERE status = 'approved';",
        }
        with self._lock, self._connect() as conn:
            return {k: int(conn.execute(q).fetchone()[0]) for k, q in queries.items()}


# ---------------------------------------------------------------------------
# Styled Inline Keyboards (full-width, 1 button per row)
# ---------------------------------------------------------------------------
def _btn(
    text: str,
    *,
    callback_data: str | None = None,
    url: str | None = None,
    style: str | None = None,
    emoji_key: str | None = None,
) -> InlineKeyboardButton:
    """Create a colored InlineKeyboardButton compatible with old & new pyTelegramBotAPI."""
    kwargs: dict[str, Any] = {"text": text}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    elif url is not None:
        kwargs["url"] = url
    else:
        raise ValueError("Button requires either callback_data or url.")

    custom_emoji_id = CUSTOM_EMOJI_IDS.get(emoji_key or "", "").strip()

    extra: dict[str, str] = {}
    if style:
        if _BTN_SUPPORTS_STYLE:
            kwargs["style"] = style
        else:
            extra["style"] = style
    if custom_emoji_id:
        if _BTN_SUPPORTS_ICON:
            kwargs["icon_custom_emoji_id"] = custom_emoji_id
        else:
            extra["icon_custom_emoji_id"] = custom_emoji_id

    button = InlineKeyboardButton(**kwargs)
    if extra:
        orig_to_dict = button.to_dict

        def _patched_to_dict() -> dict[str, Any]:
            data = orig_to_dict()
            data.update(extra)
            return data

        button.to_dict = _patched_to_dict  # type: ignore[method-assign]
    return button


def _column(*buttons: InlineKeyboardButton) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for button in buttons:
        markup.row(button)
    return markup


# -- User Keyboards ---------------------------------------------------------
def welcome_keyboard(
    plans: list[dict[str, Any]], proof_channel_url: str = ""
) -> InlineKeyboardMarkup:
    """Main /start screen: active services/packs directly above utility buttons."""
    buttons = [
        _btn(
            f"💎 {p['name']} - ₹{format_price(p['price'])}",
            callback_data=f"user:plan:{p['id']}",
            style="primary",
            emoji_key="plans",
        )
        for p in plans
    ]
    buttons.append(
        _btn("🔖 How to Buy", callback_data="user:how_to_buy", style="primary", emoji_key="how_to_buy")
    )
    buttons.append(
        _btn("🚨 Support", callback_data="user:support", style="primary", emoji_key="support")
    )
    if is_valid_telegram_url(proof_channel_url):
        buttons.append(
            _btn(
                "📢 Proof Channel",
                url=proof_channel_url.strip(),
                style="primary",
                emoji_key="proof",
            )
        )
    return _column(*buttons)


def plan_detail_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    return _column(
        _btn("💳 Pay Now", callback_data=f"user:pay:{plan_id}", style="success", emoji_key="pay"),
        _btn("✅ Verify Payment", callback_data=f"user:verify:{plan_id}", style="success", emoji_key="verify"),
        _btn("🔙 Back", callback_data="user:start", style="primary", emoji_key="back"),
    )


def pay_now_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    return _column(
        _btn("✅ Verify Payment", callback_data=f"user:verify:{plan_id}", style="success", emoji_key="verify"),
        _btn("🔙 Back", callback_data=f"user:plan:{plan_id}", style="primary", emoji_key="back"),
    )


def cancel_verification_keyboard() -> InlineKeyboardMarkup:
    return _column(
        _btn("❌ Cancel", callback_data="user:cancel_verify", style="danger", emoji_key="reject")
    )


def back_to_start_keyboard() -> InlineKeyboardMarkup:
    return _column(
        _btn("🔙 Back", callback_data="user:start", style="primary", emoji_key="back")
    )


def support_keyboard(support_url: str) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    if is_valid_telegram_url(support_url):
        buttons.append(
            _btn("💬 Contact Support", url=support_url.strip(), style="success", emoji_key="support")
        )
    buttons.append(_btn("🔙 Back", callback_data="user:start", style="primary", emoji_key="back"))
    return _column(*buttons)


def order_rejected_keyboard(support_url: str) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    if is_valid_telegram_url(support_url):
        buttons.append(
            _btn("💬 Contact Support", url=support_url.strip(), style="success", emoji_key="support")
        )
    buttons.append(
        _btn("🔙 Back to Services", callback_data="user:start", style="primary", emoji_key="back")
    )
    return _column(*buttons)


# -- Admin Keyboards --------------------------------------------------------
def admin_home_keyboard(pending_count: int = 0) -> InlineKeyboardMarkup:
    pending_label = (
        f"🧾 Pending Orders ({pending_count})" if pending_count > 0 else "🧾 Pending Orders"
    )
    return _column(
        _btn("👋 Welcome Settings", callback_data="admin:welcome", style="primary"),
        _btn("📦 Manage Plans & Bundles", callback_data="admin:plans", style="primary"),
        _btn("💳 Payment Settings", callback_data="admin:payment", style="primary"),
        _btn("🚨 Support & Info Settings", callback_data="admin:support", style="primary"),
        _btn(pending_label, callback_data="admin:orders", style="primary"),
        _btn("✖️ Close Panel", callback_data="admin:close", style="danger"),
    )


def admin_cancel_keyboard(return_callback: str = "admin:home") -> InlineKeyboardMarkup:
    return _column(
        _btn("❌ Cancel", callback_data=f"admin:cancel:{return_callback}", style="danger")
    )


def admin_welcome_keyboard(has_photo: bool) -> InlineKeyboardMarkup:
    buttons = [
        _btn("🖼️ Update Welcome Photo", callback_data="admin:welcome_photo", style="success"),
        _btn("📝 Update Welcome Text", callback_data="admin:welcome_text", style="success"),
    ]
    if has_photo:
        buttons.append(
            _btn("🗑️ Remove Welcome Photo", callback_data="admin:welcome_photo_rm", style="danger")
        )
    buttons.extend(
        [
            _btn("👁️ Preview Welcome Screen", callback_data="admin:welcome_preview", style="primary"),
            _btn("🔙 Back", callback_data="admin:home", style="primary"),
        ]
    )
    return _column(*buttons)


def admin_payment_keyboard(has_qr: bool) -> InlineKeyboardMarkup:
    buttons = [
        _btn("📷 Upload / Change UPI QR", callback_data="admin:pay_qr", style="success"),
        _btn("💳 Update UPI ID", callback_data="admin:pay_upi", style="success"),
    ]
    if has_qr:
        buttons.append(_btn("👁️ Preview UPI QR", callback_data="admin:pay_qr_preview", style="primary"))
        buttons.append(_btn("🗑️ Remove UPI QR", callback_data="admin:pay_qr_rm", style="danger"))
    buttons.append(_btn("🔙 Back", callback_data="admin:home", style="primary"))
    return _column(*buttons)


def admin_support_keyboard() -> InlineKeyboardMarkup:
    return _column(
        _btn("🔗 Update Support Link / @username", callback_data="admin:sup_url", style="success"),
        _btn("📢 Update Proof Channel Link", callback_data="admin:proof_url", style="success"),
        _btn("💬 Update Support Text", callback_data="admin:sup_text", style="success"),
        _btn("🔖 Update How to Buy Text", callback_data="admin:htb_text", style="success"),
        _btn("🔙 Back", callback_data="admin:home", style="primary"),
    )


def admin_plans_keyboard(plans: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    buttons = [_btn("➕ Create New Service / Pack", callback_data="admin:plan_new", style="success")]
    for p in plans:
        dot = "🟢" if p["is_active"] else "🔴"
        cnt = int(p.get("item_count", 0))
        label = f"{dot} {p['name']} — ₹{format_price(p['price'])} ({cnt} item{'s' if cnt != 1 else ''})"
        buttons.append(_btn(label, callback_data=f"admin:plan:{p['id']}", style="primary"))
    buttons.append(_btn("🔙 Back", callback_data="admin:home", style="primary"))
    return _column(*buttons)


def admin_plan_detail_keyboard(plan: dict[str, Any]) -> InlineKeyboardMarkup:
    plan_id = int(plan["id"])
    cnt = int(plan.get("item_count", 0))
    is_active = bool(plan["is_active"])
    has_photo = bool((plan.get("photo_id") or "").strip())
    buttons = [
        _btn(f"🎁 Manage Bundle Items ({cnt})", callback_data=f"admin:bundle:{plan_id}", style="primary"),
        _btn("🖼️ Set / Change Pack Photo", callback_data=f"admin:plan_photo:{plan_id}", style="success"),
    ]
    if has_photo:
        buttons.append(
            _btn("🗑️ Remove Pack Photo", callback_data=f"admin:plan_photo_rm:{plan_id}", style="danger")
        )
    buttons.extend(
        [
            _btn("✏️ Edit Name", callback_data=f"admin:plan_edit:{plan_id}:name", style="primary"),
            _btn("✏️ Edit Price", callback_data=f"admin:plan_edit:{plan_id}:price", style="primary"),
            _btn("✏️ Edit Description", callback_data=f"admin:plan_edit:{plan_id}:desc", style="primary"),
            _btn(
                "🔴 Deactivate Pack" if is_active else "🟢 Activate Pack",
                callback_data=f"admin:plan_toggle:{plan_id}",
                style="danger" if is_active else "success",
            ),
            _btn("🗑️ Delete Pack", callback_data=f"admin:plan_del_ask:{plan_id}", style="danger"),
            _btn("🔙 Back", callback_data="admin:plans", style="primary"),
        ]
    )
    return _column(*buttons)


def admin_plan_delete_confirm_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    return _column(
        _btn("✅ Yes, Delete Plan", callback_data=f"admin:plan_del_yes:{plan_id}", style="danger"),
        _btn("🔙 Cancel", callback_data=f"admin:plan:{plan_id}", style="primary"),
    )


def admin_bundle_keyboard(plan_id: int, items: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    buttons = [
        _btn("➕ Add Item(s) to Bundle", callback_data=f"admin:item_add:{plan_id}", style="success")
    ]
    for idx, item in enumerate(items, start=1):
        itype = item["item_type"]
        icon = ITEM_TYPE_ICON.get(itype, "📦")
        preview = re.sub(r"<[^>]+>", "", item.get("content_text") or "").replace("\n", " ").strip()
        if len(preview) > 28:
            preview = preview[:25] + "..."
        label = f"#{idx} {icon} {itype.capitalize()}" + (f" — {preview}" if preview else "")
        buttons.append(_btn(label, callback_data=f"admin:item:{item['id']}", style="primary"))
    if items:
        buttons.append(
            _btn("📤 Test Send Bundle to Me", callback_data=f"admin:bundle_test:{plan_id}", style="success")
        )
    buttons.append(_btn("🔙 Back to Plan", callback_data=f"admin:plan:{plan_id}", style="primary"))
    return _column(*buttons)


def admin_bundle_add_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    return _column(
        _btn("✅ Done Adding Items", callback_data=f"admin:item_done:{plan_id}", style="success"),
        _btn("❌ Cancel", callback_data=f"admin:cancel:admin:bundle:{plan_id}", style="danger"),
    )


def admin_bundle_item_keyboard(
    item_id: int, plan_id: int, can_move_up: bool, can_move_down: bool
) -> InlineKeyboardMarkup:
    buttons: list[InlineKeyboardButton] = []
    if can_move_up:
        buttons.append(_btn("⬆️ Move Up", callback_data=f"admin:item_mv:{item_id}:up", style="primary"))
    if can_move_down:
        buttons.append(_btn("⬇️ Move Down", callback_data=f"admin:item_mv:{item_id}:down", style="primary"))
    buttons.extend(
        [
            _btn("👁️ Preview Item", callback_data=f"admin:item_prev:{item_id}", style="primary"),
            _btn("🗑️ Remove Item", callback_data=f"admin:item_del:{item_id}", style="danger"),
            _btn("🔙 Back to Bundle", callback_data=f"admin:bundle:{plan_id}", style="primary"),
        ]
    )
    return _column(*buttons)


def admin_order_action_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return _column(
        _btn("✅ Approve", callback_data=f"admin:order_approve:{order_id}", style="success", emoji_key="approve"),
        _btn("❌ Reject", callback_data=f"admin:order_reject:{order_id}", style="danger", emoji_key="reject"),
    )


def admin_pending_orders_keyboard(orders: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    buttons = [
        _btn(
            f"🧾 Order #{o['id']} — {o.get('plan_name') or 'Plan'} (₹{format_price(o.get('plan_price') or 0)})",
            callback_data=f"admin:order_view:{o['id']}",
            style="primary",
        )
        for o in orders
    ]
    buttons.append(_btn("🔙 Back", callback_data="admin:home", style="primary"))
    return _column(*buttons)


# ---------------------------------------------------------------------------
# Telegram API Retry, Screen Rendering & Batch Bundle Delivery
# ---------------------------------------------------------------------------
def _retry_after_seconds(exc: ApiTelegramException) -> float | None:
    if exc.error_code != 429:
        return None
    params = getattr(exc, "result_json", None) or {}
    retry_after = params.get("parameters", {}).get("retry_after")
    if retry_after is not None:
        try:
            return float(retry_after)
        except (TypeError, ValueError):
            pass
    match = re.search(r"retry after (\d+)", str(exc).lower())
    return float(match.group(1)) if match else 3.0


def send_with_retry(action: Callable[[], T], max_attempts: int = 5) -> T:
    """Retry on Telegram HTTP 429 rate limits and transient 5xx/network errors."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return action()
        except ApiTelegramException as exc:
            wait_s = _retry_after_seconds(exc)
            if wait_s is not None and attempt < max_attempts:
                logger.warning("Rate limited (429); sleeping %.1fs (attempt %s).", wait_s + 0.5, attempt)
                time.sleep(wait_s + 0.5)
                continue
            if exc.error_code in {500, 502, 503, 504} and attempt < max_attempts:
                backoff = min(2 ** attempt, 10)
                logger.warning("Telegram server %s; retrying in %ss.", exc.error_code, backoff)
                time.sleep(backoff)
                continue
            raise
        except Exception as exc:
            if attempt >= max_attempts:
                raise
            backoff = min(2 ** attempt, 8)
            logger.warning("Transient error (%s); retrying in %ss.", exc, backoff)
            time.sleep(backoff)


def _send_text_safe(
    bot: telebot.TeleBot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    disable_web_page_preview: bool = True,
) -> Message:
    try:
        return send_with_retry(
            lambda: bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        )
    except ApiTelegramException as exc:
        if "can't parse entities" in str(exc).lower():
            return send_with_retry(
                lambda: bot.send_message(
                    chat_id,
                    text,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    disable_web_page_preview=disable_web_page_preview,
                )
            )
        raise


def show_screen(
    bot: telebot.TeleBot,
    target: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    photo_id: str | None = None,
) -> None:
    """Cleanly send or edit a photo/text screen without Telegram edit-type errors."""
    clean_photo = (photo_id or "").strip()
    is_callback = isinstance(target, CallbackQuery)
    msg = target.message if is_callback else target
    if msg is None:
        return
    chat_id = msg.chat.id

    def _send_fresh() -> None:
        if clean_photo:
            if len(text) <= MAX_CAPTION_LEN:
                try:
                    send_with_retry(
                        lambda: bot.send_photo(
                            chat_id,
                            clean_photo,
                            caption=text,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                    )
                    return
                except ApiTelegramException as exc:
                    if "can't parse entities" in str(exc).lower():
                        send_with_retry(
                            lambda: bot.send_photo(
                                chat_id,
                                clean_photo,
                                caption=text,
                                parse_mode=None,
                                reply_markup=reply_markup,
                            )
                        )
                        return
                    logger.warning("Failed to send photo (%s); falling back to text.", exc)
            else:
                try:
                    send_with_retry(lambda: bot.send_photo(chat_id, clean_photo))
                except ApiTelegramException as exc:
                    logger.warning("Failed to send photo (%s); falling back to text.", exc)
        _send_text_safe(bot, chat_id, text, reply_markup=reply_markup)

    if is_callback:
        msg_has_photo = bool(msg.photo)
        if (bool(clean_photo) != msg_has_photo) or clean_photo:
            try:
                bot.delete_message(chat_id, msg.message_id)
            except ApiTelegramException:
                pass
            _send_fresh()
            return
        try:
            bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=msg.message_id,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except ApiTelegramException as exc:
            err_lower = str(exc).lower()
            if "message is not modified" in err_lower:
                return
            if "can't parse entities" in err_lower:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=msg.message_id,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                return
            try:
                bot.delete_message(chat_id, msg.message_id)
            except ApiTelegramException:
                pass
            _send_fresh()
            return

    _send_fresh()


def deliver_bundle(
    bot: telebot.TeleBot, chat_id: int, items: list[dict[str, Any]]
) -> tuple[int, int, list[str]]:
    """
    Deliver all bundle items to chat_id in order:
    - Groups consecutive photo/video items into sendMediaGroup (max 10).
    - Groups consecutive document items into sendMediaGroup (max 10).
    - Sends single items via send_photo/send_video/send_document.
    - Sends text/links via send_message (auto-chunked at 4096 chars).
    - Retries on 429 rate limits and falls back per-item if a media group fails.
    """
    total = len(items)
    sent = 0
    errors: list[str] = []
    if total == 0:
        return 0, 0, errors

    def _send_text(text: str) -> None:
        for chunk in chunk_text(text):
            _send_text_safe(bot, chat_id, chunk, disable_web_page_preview=False)
            time.sleep(BATCH_PACING_SECONDS)

    def _send_single(item: dict[str, Any]) -> None:
        itype = item["item_type"]
        file_id = (item.get("file_id") or "").strip()
        caption, overflow = truncate_caption(item.get("content_text") or None)

        if itype == "text":
            _send_text(item.get("content_text") or "")
            return

        def _call(parse_mode: str | None) -> Message:
            if itype == "photo":
                return bot.send_photo(chat_id, file_id, caption=caption, parse_mode=parse_mode)
            if itype == "video":
                return bot.send_video(chat_id, file_id, caption=caption, parse_mode=parse_mode)
            return bot.send_document(chat_id, file_id, caption=caption, parse_mode=parse_mode)

        try:
            send_with_retry(lambda: _call("HTML"))
        except ApiTelegramException as exc:
            if "can't parse entities" in str(exc).lower():
                send_with_retry(lambda: _call(None))
            else:
                raise

        if overflow:
            time.sleep(BATCH_PACING_SECONDS)
            _send_text(overflow)

    def _flush_group(batch: list[dict[str, Any]]) -> None:
        nonlocal sent
        if not batch:
            return
        if len(batch) == 1:
            try:
                _send_single(batch[0])
                sent += 1
                time.sleep(BATCH_PACING_SECONDS)
            except ApiTelegramException as exc:
                if exc.error_code == 403:
                    raise
                errors.append(f"Item #{batch[0]['id']} ({batch[0]['item_type']}): {exc}")
            except Exception as exc:
                errors.append(f"Item #{batch[0]['id']} ({batch[0]['item_type']}): {exc}")
            return

        media: list[InputMediaPhoto | InputMediaVideo | InputMediaDocument] = []
        overflows: list[str] = []
        for item in batch:
            itype = item["item_type"]
            file_id = (item.get("file_id") or "").strip()
            caption, overflow = truncate_caption(item.get("content_text") or None)
            if overflow:
                overflows.append(overflow)
            if itype == "photo":
                media.append(InputMediaPhoto(media=file_id, caption=caption, parse_mode="HTML"))
            elif itype == "video":
                media.append(InputMediaVideo(media=file_id, caption=caption, parse_mode="HTML"))
            else:
                media.append(InputMediaDocument(media=file_id, caption=caption, parse_mode="HTML"))

        try:
            send_with_retry(lambda: bot.send_media_group(chat_id, media))
            sent += len(batch)
            time.sleep(BATCH_PACING_SECONDS)
            for extra in overflows:
                _send_text(extra)
        except ApiTelegramException as exc:
            if exc.error_code == 403:
                raise
            logger.warning("sendMediaGroup failed (%s); falling back to single sends.", exc)
            for item in batch:
                try:
                    _send_single(item)
                    sent += 1
                    time.sleep(BATCH_PACING_SECONDS)
                except ApiTelegramException as item_exc:
                    if item_exc.error_code == 403:
                        raise
                    errors.append(f"Item #{item['id']} ({item['item_type']}): {item_exc}")
                except Exception as item_exc:
                    errors.append(f"Item #{item['id']} ({item['item_type']}): {item_exc}")

    i = 0
    try:
        while i < len(items):
            itype = items[i]["item_type"]
            if itype in {"photo", "video"}:
                batch: list[dict[str, Any]] = []
                while (
                    i < len(items)
                    and items[i]["item_type"] in {"photo", "video"}
                    and len(batch) < MEDIA_GROUP_LIMIT
                ):
                    batch.append(items[i])
                    i += 1
                _flush_group(batch)
            elif itype == "document":
                batch = []
                while (
                    i < len(items)
                    and items[i]["item_type"] == "document"
                    and len(batch) < MEDIA_GROUP_LIMIT
                ):
                    batch.append(items[i])
                    i += 1
                _flush_group(batch)
            else:
                try:
                    _send_single(items[i])
                    sent += 1
                except ApiTelegramException as exc:
                    if exc.error_code == 403:
                        raise
                    errors.append(f"Item #{items[i]['id']} (text): {exc}")
                except Exception as exc:
                    errors.append(f"Item #{items[i]['id']} (text): {exc}")
                i += 1
    except ApiTelegramException as exc:
        if exc.error_code == 403:
            errors.append("User has blocked the bot or disabled DMs.")
        else:
            errors.append(str(exc))

    return sent, total, errors


# ---------------------------------------------------------------------------
# Bot Application Builder & Handler Registration
# ---------------------------------------------------------------------------
def build_bot(bot_token: str, admin_id: int, db: Database) -> telebot.TeleBot:
    bot = telebot.TeleBot(bot_token, parse_mode="HTML", threaded=True)
    states = StateStore()

    def is_admin(user_id: int | None) -> bool:
        return user_id is not None and user_id == admin_id

    def safe_answer(call: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
        try:
            bot.answer_callback_query(call.id, text=text, show_alert=alert)
        except ApiTelegramException:
            pass

    # -- Shared Screen Builders ---------------------------------------------
    def show_welcome(target: Message | CallbackQuery) -> None:
        s = db.get_settings(["welcome_photo_id", "welcome_text", "proof_channel_url"])
        plans = db.list_plans(active_only=True)
        welcome_text = s["welcome_text"].strip() or "💎 Welcome to VIP Store!"
        show_screen(
            bot,
            target,
            welcome_text,
            welcome_keyboard(plans, s["proof_channel_url"]),
            photo_id=s["welcome_photo_id"],
        )

    def resolve_pack_photo(
        plan: dict[str, Any], settings: dict[str, str], prefer_qr: bool = False
    ) -> str:
        pack_photo = (plan.get("photo_id") or "").strip()
        qr_photo = (settings.get("upi_qr_photo_id") or "").strip()
        welcome_photo = (settings.get("welcome_photo_id") or "").strip()
        if prefer_qr:
            return qr_photo or pack_photo or welcome_photo
        return pack_photo or qr_photo or welcome_photo

    def plan_caption(plan: dict[str, Any], upi_id: str, highlight_pay: bool = False) -> str:
        name = html.escape(str(plan["name"]))
        price = format_price(plan["price"])
        desc = html.escape(str(plan.get("description") or "").strip())
        upi_display = (
            f"<code>{html.escape(upi_id.strip())}</code>"
            if upi_id.strip()
            else "<i>Not configured yet — contact support</i>"
        )
        lines: list[str] = []
        if highlight_pay:
            lines.append("💳 <b>Payment Details</b>")
            lines.append("Scan the QR code above or copy the UPI ID below and pay the <b>exact amount</b>.")
            lines.append("")
        lines.append(f"💎 <b>{name}</b>")
        if desc:
            lines.append(desc)
        lines.append("")
        lines.append(f"💰 <b>Exact Payable Amount:</b> <code>₹{price}</code>")
        lines.append(f"🏦 <b>UPI ID:</b> {upi_display}")
        lines.append("")
        if highlight_pay:
            lines.append("After completing payment, tap <b>✅ Verify Payment</b> below and upload your screenshot.")
        else:
            lines.append(
                "Tap <b>💳 Pay Now</b> to view highlighted payment instructions or "
                "<b>✅ Verify Payment</b> once you have paid."
            )
        return "\n".join(lines)

    def show_admin_home(target: Message | CallbackQuery) -> None:
        stats = db.get_stats()
        text = (
            "🛠️ <b>Admin Panel</b>\n\n"
            f"👥 Users: <b>{stats['users']}</b>\n"
            f"📦 Plans: <b>{stats['active_plans']}</b> active / {stats['plans']} total\n"
            f"⏳ Pending Orders: <b>{stats['pending_orders']}</b>\n"
            f"✅ Approved Orders: <b>{stats['approved_orders']}</b>\n\n"
            "Select a section below to manage your bot dynamically."
        )
        show_screen(bot, target, text, admin_home_keyboard(stats["pending_orders"]))

    def show_welcome_settings(target: Message | CallbackQuery) -> None:
        s = db.get_settings(["welcome_photo_id", "welcome_text"])
        has_photo = bool(s["welcome_photo_id"].strip())
        preview = s["welcome_text"].strip()
        if len(preview) > 500:
            preview = preview[:497] + "..."
        text = (
            "👋 <b>Welcome Settings</b>\n\n"
            f"🖼️ <b>Welcome Photo:</b> {'✅ Configured' if has_photo else '❌ Not set'}\n"
            f"📝 <b>Welcome Text:</b>\n{preview}"
        )
        show_screen(bot, target, text, admin_welcome_keyboard(has_photo))

    def show_payment_settings(target: Message | CallbackQuery) -> None:
        s = db.get_settings(["upi_qr_photo_id", "upi_id"])
        has_qr = bool(s["upi_qr_photo_id"].strip())
        upi_id = s["upi_id"].strip()
        upi_display = f"<code>{html.escape(upi_id)}</code>" if upi_id else "<i>Not set</i>"
        text = (
            "💳 <b>Payment Settings</b>\n\n"
            f"📷 <b>UPI QR Code:</b> {'✅ Uploaded' if has_qr else '❌ Not uploaded'}\n"
            f"🏦 <b>UPI ID:</b> {upi_display}"
        )
        show_screen(bot, target, text, admin_payment_keyboard(has_qr))

    def show_support_settings(target: Message | CallbackQuery) -> None:
        s = db.get_settings(["support_url", "proof_channel_url", "support_text", "how_to_buy_text"])
        sup_url = html.escape(s["support_url"].strip() or "Not set")
        proof_url = html.escape(s["proof_channel_url"].strip() or "Not set")
        sup_text = html.escape(s["support_text"].strip())
        htb_text = html.escape(s["how_to_buy_text"].strip())
        if len(sup_text) > 250:
            sup_text = sup_text[:247] + "..."
        if len(htb_text) > 350:
            htb_text = htb_text[:347] + "..."
        text = (
            "🚨 <b>Support &amp; Info Settings</b>\n\n"
            f"🔗 <b>Support URL:</b> {sup_url}\n"
            f"📢 <b>Proof Channel URL:</b> {proof_url}\n\n"
            f"💬 <b>Support Text:</b>\n{sup_text}\n\n"
            f"🔖 <b>How to Buy Text:</b>\n{htb_text}"
        )
        show_screen(bot, target, text, admin_support_keyboard())

    def show_plans_list(target: Message | CallbackQuery) -> None:
        plans = db.list_plans(active_only=False)
        text = (
            "📦 <b>Manage Plans &amp; Bundles</b>\n\n"
            "Tap a service/pack to edit its details, photo, or attached bundle items "
            "(photos, videos, documents/files, and text/links)."
            if plans
            else "📦 <b>Manage Plans &amp; Bundles</b>\n\nNo services/packs created yet. Tap <b>➕ Create New Service / Pack</b> to add your first package."
        )
        show_screen(bot, target, text, admin_plans_keyboard(plans))

    def show_plan_detail(target: Message | CallbackQuery, plan_id: int) -> None:
        plan = db.get_plan(plan_id)
        if not plan:
            if isinstance(target, CallbackQuery):
                safe_answer(target, "Service/pack not found.", alert=True)
            show_plans_list(target)
            return
        items = db.list_plan_items(plan_id)
        counts = {"photo": 0, "video": 0, "document": 0, "text": 0}
        for it in items:
            counts[it["item_type"]] = counts.get(it["item_type"], 0) + 1
        status = "🟢 Active" if plan["is_active"] else "🔴 Inactive"
        has_photo = bool((plan.get("photo_id") or "").strip())
        desc = html.escape((plan.get("description") or "").strip()) or "<i>None</i>"
        text = (
            f"📦 <b>Pack #{plan['id']}: {html.escape(plan['name'])}</b>\n\n"
            f"💰 <b>Price:</b> ₹{format_price(plan['price'])}\n"
            f"📌 <b>Status:</b> {status}\n"
            f"🖼️ <b>Pack Photo:</b> {'✅ Configured' if has_photo else '❌ Not set (uses QR/Welcome fallback)'}\n"
            f"📝 <b>Description:</b> {desc}\n\n"
            f"🎁 <b>Bundle Items ({len(items)}):</b>\n"
            f"🖼️ Photos: {counts['photo']}  |  🎬 Videos: {counts['video']}\n"
            f"📄 Docs: {counts['document']}  |  📝 Text/Links: {counts['text']}"
        )
        show_screen(bot, target, text, admin_plan_detail_keyboard(plan))

    def show_bundle_menu(target: Message | CallbackQuery, plan_id: int) -> None:
        plan = db.get_plan(plan_id)
        if not plan:
            show_plans_list(target)
            return
        items = db.list_plan_items(plan_id)
        text = (
            f"🎁 <b>Bundle Contents — {html.escape(plan['name'])}</b>\n\n"
            f"Total items: <b>{len(items)}</b>\n"
            "Items are delivered in the exact order listed below when an order is approved. "
            "Consecutive photos/videos and documents are automatically grouped via Telegram media groups."
        )
        if not items:
            text += "\n\n<i>No items attached yet. Tap ➕ Add Item(s) to Bundle below.</i>"
        show_screen(bot, target, text, admin_bundle_keyboard(plan_id, items))

    # -----------------------------------------------------------------------
    # Commands: /start and /admin
    # -----------------------------------------------------------------------
    @bot.message_handler(commands=["start"])
    def cmd_start(message: Message) -> None:
        if message.from_user:
            states.clear(message.from_user.id)
            db.upsert_user(
                message.from_user.id,
                message.from_user.username,
                message.from_user.first_name,
            )
        show_welcome(message)

    @bot.message_handler(commands=["admin"])
    def cmd_admin(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not is_admin(user_id):
            bot.reply_to(message, "⛔ Access denied. Admins only.")
            return
        assert user_id is not None
        states.clear(user_id)
        show_admin_home(message)

    # -----------------------------------------------------------------------
    # User Callback Handlers
    # -----------------------------------------------------------------------
    @bot.callback_query_handler(func=lambda c: bool(c.data and c.data.startswith("user:")))
    def handle_user_callbacks(call: CallbackQuery) -> None:
        data = call.data or ""
        user_id = call.from_user.id

        if data == "user:start":
            states.clear(user_id)
            safe_answer(call)
            show_welcome(call)
            return

        if data == "user:plans":
            states.clear(user_id)
            safe_answer(call)
            show_welcome(call)
            return

        if data.startswith("user:plan:"):
            states.clear(user_id)
            try:
                plan_id = int(data.split(":")[2])
            except (IndexError, ValueError):
                safe_answer(call, "Invalid service/pack.", alert=True)
                return
            plan = db.get_plan(plan_id)
            if not plan or not plan["is_active"]:
                safe_answer(call, "This service/pack is no longer available.", alert=True)
                show_welcome(call)
                return
            safe_answer(call)
            s = db.get_settings(["upi_qr_photo_id", "upi_id", "welcome_photo_id"])
            show_screen(
                bot,
                call,
                plan_caption(plan, s["upi_id"], highlight_pay=False),
                plan_detail_keyboard(plan_id),
                photo_id=resolve_pack_photo(plan, s, prefer_qr=False),
            )
            return

        if data.startswith("user:pay:"):
            states.clear(user_id)
            try:
                plan_id = int(data.split(":")[2])
            except (IndexError, ValueError):
                safe_answer(call, "Invalid service/pack.", alert=True)
                return
            plan = db.get_plan(plan_id)
            if not plan or not plan["is_active"]:
                safe_answer(call, "This service/pack is no longer available.", alert=True)
                return
            safe_answer(call, "Payment details highlighted below.")
            s = db.get_settings(["upi_qr_photo_id", "upi_id", "welcome_photo_id"])
            show_screen(
                bot,
                call,
                plan_caption(plan, s["upi_id"], highlight_pay=True),
                pay_now_keyboard(plan_id),
                photo_id=resolve_pack_photo(plan, s, prefer_qr=True),
            )
            return

        if data.startswith("user:verify:"):
            try:
                plan_id = int(data.split(":")[2])
            except (IndexError, ValueError):
                safe_answer(call, "Invalid service/pack.", alert=True)
                return
            plan = db.get_plan(plan_id)
            if not plan or not plan["is_active"]:
                safe_answer(call, "This service/pack is no longer available.", alert=True)
                return
            states.set(user_id, "user:verify_screenshot", {"plan_id": plan_id})
            safe_answer(call)
            prompt = (
                f"📸 <b>Verify Payment — {html.escape(plan['name'])}</b>\n\n"
                f"Amount: <b>₹{format_price(plan['price'])}</b>\n\n"
                "Please upload/send your <b>payment screenshot</b> as a photo now.\n"
                "Our admin team will verify your payment manually."
            )
            show_screen(bot, call, prompt, cancel_verification_keyboard())
            return

        if data == "user:cancel_verify":
            _, sdata = states.get(user_id)
            plan_id = sdata.get("plan_id")
            states.clear(user_id)
            safe_answer(call, "Payment verification cancelled.")
            if plan_id:
                plan = db.get_plan(int(plan_id))
                if plan and plan["is_active"]:
                    s = db.get_settings(["upi_qr_photo_id", "upi_id", "welcome_photo_id"])
                    show_screen(
                        bot,
                        call,
                        plan_caption(plan, s["upi_id"], highlight_pay=False),
                        plan_detail_keyboard(int(plan_id)),
                        photo_id=resolve_pack_photo(plan, s, prefer_qr=False),
                    )
                    return
            show_welcome(call)
            return

        if data == "user:how_to_buy":
            states.clear(user_id)
            safe_answer(call)
            show_screen(bot, call, db.get_setting("how_to_buy_text"), back_to_start_keyboard())
            return

        if data == "user:support":
            states.clear(user_id)
            safe_answer(call)
            s = db.get_settings(["support_text", "support_url"])
            show_screen(bot, call, s["support_text"], support_keyboard(s["support_url"]))
            return

    # -----------------------------------------------------------------------
    # Admin Callback Handlers (strictly restricted to ADMIN_ID)
    # -----------------------------------------------------------------------
    @bot.callback_query_handler(func=lambda c: bool(c.data and c.data.startswith("admin:")))
    def handle_admin_callbacks(call: CallbackQuery) -> None:
        user_id = call.from_user.id
        if not is_admin(user_id):
            safe_answer(call, "⛔ Access denied. Admins only.", alert=True)
            return

        data = call.data or ""

        if data == "admin:home":
            states.clear(user_id)
            safe_answer(call)
            show_admin_home(call)
            return

        if data == "admin:close":
            states.clear(user_id)
            safe_answer(call, "Admin Panel closed.")
            if call.message:
                try:
                    bot.delete_message(call.message.chat.id, call.message.message_id)
                except ApiTelegramException:
                    pass
            return

        if data.startswith("admin:cancel:"):
            states.clear(user_id)
            dest = data[len("admin:cancel:") :]
            safe_answer(call, "Cancelled.")
            if dest == "admin:welcome":
                show_welcome_settings(call)
            elif dest == "admin:payment":
                show_payment_settings(call)
            elif dest == "admin:support":
                show_support_settings(call)
            elif dest == "admin:plans":
                show_plans_list(call)
            elif dest.startswith("admin:plan:"):
                show_plan_detail(call, int(dest.split(":")[2]))
            elif dest.startswith("admin:bundle:"):
                show_bundle_menu(call, int(dest.split(":")[2]))
            else:
                show_admin_home(call)
            return

        # 1. Welcome Settings
        if data == "admin:welcome":
            states.clear(user_id)
            safe_answer(call)
            show_welcome_settings(call)
            return

        if data == "admin:welcome_photo":
            states.set(user_id, "admin:welcome_photo")
            safe_answer(call)
            show_screen(bot, call, "🖼️ Send the new <b>Welcome Photo</b> now.", admin_cancel_keyboard("admin:welcome"))
            return

        if data == "admin:welcome_photo_rm":
            db.set_setting("welcome_photo_id", "")
            safe_answer(call, "Welcome photo removed.")
            show_welcome_settings(call)
            return

        if data == "admin:welcome_text":
            states.set(user_id, "admin:welcome_text")
            safe_answer(call)
            show_screen(
                bot,
                call,
                "📝 Send the new <b>Welcome Description Text</b>.\n"
                "<i>Basic Telegram HTML formatting (e.g. &lt;b&gt;, &lt;i&gt;) is supported.</i>",
                admin_cancel_keyboard("admin:welcome"),
            )
            return

        if data == "admin:welcome_preview":
            safe_answer(call, "Sending preview...")
            if call.message:
                show_welcome(call.message)
            return

        # 2. Plans & Bundles
        if data == "admin:plans":
            states.clear(user_id)
            safe_answer(call)
            show_plans_list(call)
            return

        if data == "admin:plan_new":
            states.set(user_id, "admin:plan_new_name")
            safe_answer(call)
            show_screen(
                bot,
                call,
                "➕ <b>Create New Plan (1/3)</b>\n\nSend the <b>plan name</b> (e.g. <code>Silver VIP</code>).",
                admin_cancel_keyboard("admin:plans"),
            )
            return

        if data.startswith("admin:plan:"):
            states.clear(user_id)
            safe_answer(call)
            show_plan_detail(call, int(data.split(":")[2]))
            return

        if data.startswith("admin:plan_photo_rm:"):
            plan_id = int(data.split(":")[2])
            db.update_plan_field(plan_id, "photo_id", "")
            safe_answer(call, "Pack photo removed.")
            show_plan_detail(call, plan_id)
            return

        if data.startswith("admin:plan_photo:"):
            plan_id = int(data.split(":")[2])
            states.set(user_id, "admin:plan_photo", {"plan_id": plan_id})
            safe_answer(call)
            show_screen(
                bot,
                call,
                "🖼️ Send the photo for this <b>Service / Pack</b> now.",
                admin_cancel_keyboard(f"admin:plan:{plan_id}"),
            )
            return

        if data.startswith("admin:plan_edit:"):
            parts = data.split(":")
            plan_id, field = int(parts[2]), parts[3]
            states.set(user_id, "admin:plan_edit_value", {"plan_id": plan_id, "field": field})
            safe_answer(call)
            prompts = {
                "name": "✏️ Send the new <b>Service / Pack Name</b>:",
                "price": "✏️ Send the new <b>Price in ₹</b> (e.g. <code>299</code>):",
                "desc": "✏️ Send the new <b>Description</b> (or <code>-</code> to clear):",
            }
            show_screen(bot, call, prompts[field], admin_cancel_keyboard(f"admin:plan:{plan_id}"))
            return

        if data.startswith("admin:plan_toggle:"):
            plan_id = int(data.split(":")[2])
            new_status = db.toggle_plan_active(plan_id)
            if new_status is None:
                safe_answer(call, "Plan not found.", alert=True)
                return
            safe_answer(call, "Plan activated." if new_status else "Plan deactivated.")
            show_plan_detail(call, plan_id)
            return

        if data.startswith("admin:plan_del_ask:"):
            plan_id = int(data.split(":")[2])
            plan = db.get_plan(plan_id)
            if not plan:
                safe_answer(call, "Plan not found.", alert=True)
                return
            safe_answer(call)
            show_screen(
                bot,
                call,
                f"🗑️ <b>Delete Plan “{html.escape(plan['name'])}”?</b>\n\n"
                "This permanently deletes the plan, all attached bundle items, and linked order records.",
                admin_plan_delete_confirm_keyboard(plan_id),
            )
            return

        if data.startswith("admin:plan_del_yes:"):
            plan_id = int(data.split(":")[2])
            deleted = db.delete_plan(plan_id)
            safe_answer(call, "Plan deleted." if deleted else "Plan not found.")
            show_plans_list(call)
            return

        if data.startswith("admin:bundle_test:"):
            plan_id = int(data.split(":")[2])
            items = db.list_plan_items(plan_id)
            if not items:
                safe_answer(call, "Bundle is empty.", alert=True)
                return
            safe_answer(call, "Sending test bundle to your DM...")
            sent, total, errors = deliver_bundle(bot, admin_id, items)
            summary = f"📤 Test delivery finished: <b>{sent}/{total}</b> items sent."
            if errors:
                summary += f"\n⚠️ Errors:\n<code>{html.escape(chr(10).join(errors[:5]))}</code>"
            _send_text_safe(bot, admin_id, summary)
            return

        if data.startswith("admin:bundle:"):
            states.clear(user_id)
            safe_answer(call)
            show_bundle_menu(call, int(data.split(":")[2]))
            return

        if data.startswith("admin:item_add:"):
            plan_id = int(data.split(":")[2])
            plan = db.get_plan(plan_id)
            if not plan:
                safe_answer(call, "Plan not found.", alert=True)
                return
            states.set(user_id, "admin:bundle_add_item", {"plan_id": plan_id})
            safe_answer(call)
            show_screen(
                bot,
                call,
                f"➕ <b>Add Bundle Items — {html.escape(plan['name'])}</b>\n\n"
                "Send any combination of items (one or multiple messages):\n"
                "• 🖼️ <b>Photo</b> (caption preserved)\n"
                "• 🎬 <b>Video</b> (caption preserved)\n"
                "• 📄 <b>Document / File</b> (PDF, ZIP, APK, etc.)\n"
                "• 📝 <b>Text / Links</b>\n\n"
                "Tap <b>✅ Done Adding Items</b> when finished.",
                admin_bundle_add_keyboard(plan_id),
            )
            return

        if data.startswith("admin:item_done:"):
            plan_id = int(data.split(":")[2])
            states.clear(user_id)
            safe_answer(call, "Bundle saved!")
            show_bundle_menu(call, plan_id)
            return

        if data.startswith("admin:item_mv:"):
            parts = data.split(":")
            item_id, direction = int(parts[2]), parts[3]
            moved, plan_id = db.move_plan_item(item_id, direction)
            if plan_id is None:
                safe_answer(call, "Item not found.", alert=True)
                return
            safe_answer(call, "Item reordered." if moved else "Already at edge.")
            show_bundle_menu(call, plan_id)
            return

        if data.startswith("admin:item_prev:"):
            item_id = int(data.split(":")[2])
            item = db.get_plan_item(item_id)
            if not item:
                safe_answer(call, "Item not found.", alert=True)
                return
            safe_answer(call, "Sending item preview...")
            sent, total, errors = deliver_bundle(bot, admin_id, [item])
            if errors or sent < total:
                _send_text_safe(bot, admin_id, f"⚠️ Preview failed: {html.escape('; '.join(errors))}")
            return

        if data.startswith("admin:item_del:"):
            item_id = int(data.split(":")[2])
            plan_id = db.delete_plan_item(item_id)
            if plan_id is None:
                safe_answer(call, "Item not found.", alert=True)
                return
            safe_answer(call, "Item removed from bundle.")
            show_bundle_menu(call, plan_id)
            return

        if data.startswith("admin:item:"):
            item_id = int(data.split(":")[2])
            item = db.get_plan_item(item_id)
            if not item:
                safe_answer(call, "Item not found.", alert=True)
                return
            plan_id = int(item["plan_id"])
            items = db.list_plan_items(plan_id)
            ordered_ids = [int(i["id"]) for i in items]
            idx = ordered_ids.index(item_id)
            icon = ITEM_TYPE_ICON.get(item["item_type"], "📦")
            preview = html.escape((item.get("content_text") or "").strip()) or "<i>None</i>"
            if len(preview) > 500:
                preview = preview[:497] + "..."
            safe_answer(call)
            show_screen(
                bot,
                call,
                f"{icon} <b>Bundle Item #{idx + 1} ({item['item_type'].capitalize()})</b>\n\n"
                f"<b>Caption / Text:</b>\n{preview}",
                admin_bundle_item_keyboard(item_id, plan_id, idx > 0, idx < len(ordered_ids) - 1),
            )
            return

        # 3. Payment Settings
        if data == "admin:payment":
            states.clear(user_id)
            safe_answer(call)
            show_payment_settings(call)
            return

        if data == "admin:pay_qr":
            states.set(user_id, "admin:payment_qr")
            safe_answer(call)
            show_screen(bot, call, "📷 Upload the new <b>UPI QR Code photo</b> now.", admin_cancel_keyboard("admin:payment"))
            return

        if data == "admin:pay_qr_preview":
            s = db.get_settings(["upi_qr_photo_id", "upi_id"])
            qr_id = s["upi_qr_photo_id"].strip()
            if not qr_id:
                safe_answer(call, "No QR uploaded.", alert=True)
                return
            safe_answer(call)
            bot.send_photo(
                admin_id,
                qr_id,
                caption=f"🏦 UPI ID: <code>{html.escape(s['upi_id'] or 'Not set')}</code>",
                parse_mode="HTML",
            )
            return

        if data == "admin:pay_qr_rm":
            db.set_setting("upi_qr_photo_id", "")
            safe_answer(call, "UPI QR removed.")
            show_payment_settings(call)
            return

        if data == "admin:pay_upi":
            states.set(user_id, "admin:payment_upi")
            safe_answer(call)
            show_screen(
                bot,
                call,
                "💳 Send the new <b>UPI ID</b> (e.g. <code>yourname@upi</code>).",
                admin_cancel_keyboard("admin:payment"),
            )
            return

        # 4. Support & Info Settings
        if data == "admin:support":
            states.clear(user_id)
            safe_answer(call)
            show_support_settings(call)
            return

        if data == "admin:sup_url":
            states.set(user_id, "admin:support_url")
            safe_answer(call)
            show_screen(
                bot,
                call,
                "🔗 Send your <b>Support Telegram username or link</b>.\n"
                "Examples: <code>@YourSupport</code> or <code>https://t.me/YourSupport</code>",
                admin_cancel_keyboard("admin:support"),
            )
            return

        if data == "admin:proof_url":
            states.set(user_id, "admin:proof_channel_url")
            safe_answer(call)
            show_screen(
                bot,
                call,
                "📢 Send your <b>Proof Channel username or link</b>.\n"
                "Examples: <code>@YourProofChannel</code> or <code>https://t.me/YourProofChannel</code>",
                admin_cancel_keyboard("admin:support"),
            )
            return

        if data == "admin:sup_text":
            states.set(user_id, "admin:support_text")
            safe_answer(call)
            show_screen(bot, call, "💬 Send the new <b>Support message text</b>.", admin_cancel_keyboard("admin:support"))
            return

        if data == "admin:htb_text":
            states.set(user_id, "admin:how_to_buy_text")
            safe_answer(call)
            show_screen(bot, call, "🔖 Send the new <b>How to Buy text</b>.", admin_cancel_keyboard("admin:support"))
            return

        # 5. Pending Orders & Manual Approval / Batch Delivery
        if data == "admin:orders":
            safe_answer(call)
            pending = db.list_pending_orders(limit=25)
            text = (
                f"🧾 <b>Pending Orders ({len(pending)})</b>\n\n"
                "Tap an order below to inspect its screenshot and approve or reject it."
                if pending
                else "🧾 <b>Pending Orders</b>\n\nNo pending orders right now. You're all caught up!"
            )
            show_screen(bot, call, text, admin_pending_orders_keyboard(pending))
            return

        if data.startswith("admin:order_view:"):
            order_id = int(data.split(":")[2])
            order = db.get_order(order_id)
            if not order:
                safe_answer(call, "Order not found.", alert=True)
                return
            safe_answer(call)
            full_name = html.escape(order.get("user_first_name") or "User")
            username = order.get("username") or ""
            username_text = f"@{html.escape(username)}" if username else "<i>No username</i>"
            plan_name = html.escape(order.get("plan_name") or "Unknown Plan")
            price = format_price(order.get("plan_price") or 0)
            caption = (
                f"🧾 <b>Order #{order_id}</b>\n\n"
                f"👤 <b>Name:</b> {full_name}\n"
                f"🔗 <b>Username:</b> {username_text}\n"
                f"🆔 <b>User ID:</b> <code>{order['user_id']}</code>\n"
                f"📦 <b>Plan:</b> {plan_name}\n"
                f"💰 <b>Amount:</b> <code>₹{price}</code>\n"
                f"📌 <b>Status:</b> {order['status'].upper()}\n"
                f"🕒 <b>Submitted:</b> {html.escape(order['created_at'])}"
            )
            markup = admin_order_action_keyboard(order_id) if order["status"] == "pending" else None
            try:
                bot.send_photo(admin_id, order["screenshot_file_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
            except ApiTelegramException:
                bot.send_document(admin_id, order["screenshot_file_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
            return

        if data.startswith("admin:order_approve:"):
            order_id = int(data.split(":")[2])
            order = db.get_order(order_id)
            if not order:
                safe_answer(call, "Order not found.", alert=True)
                return
            if not db.transition_order_status(order_id, "approved"):
                safe_answer(call, f"Order #{order_id} was already {order['status']}.", alert=True)
                return

            safe_answer(call, "Approved! Delivering package...")
            plan_name = order.get("plan_name") or "VIP Plan"
            target_user_id = int(order["user_id"])

            if call.message:
                updated = (
                    call.message.caption or call.message.text or f"Order #{order_id}"
                ).replace("⏳ Pending", "✅ Approved")
                if "✅ Approved" not in updated:
                    updated += "\n\n✅ <b>APPROVED</b>"
                try:
                    if call.message.photo or call.message.document:
                        bot.edit_message_caption(updated, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                    else:
                        bot.edit_message_text(updated, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                except ApiTelegramException:
                    pass

            try:
                _send_text_safe(
                    bot,
                    target_user_id,
                    (
                        f"✅ <b>Payment Approved!</b>\n\n"
                        f"Your order <b>#{order_id}</b> for <b>{html.escape(plan_name)}</b> "
                        "has been verified.\n"
                        "Delivering your package items now..."
                    ),
                )
            except ApiTelegramException as exc:
                if exc.error_code == 403:
                    _send_text_safe(
                        bot,
                        admin_id,
                        f"⚠️ Order #{order_id} approved, but user <code>{target_user_id}</code> has blocked the bot.",
                    )
                    return
                logger.error("Could not notify user %s on approval: %s", target_user_id, exc)

            items = db.list_plan_items(int(order["plan_id"]))
            if not items:
                _send_text_safe(
                    bot,
                    admin_id,
                    f"ℹ️ Order #{order_id} approved &amp; user notified, "
                    f"but plan <b>{html.escape(plan_name)}</b> has <b>0 bundle items</b> configured.",
                )
                return

            sent, total, errors = deliver_bundle(bot, target_user_id, items)
            report = (
                f"📦 <b>Batch Delivery Complete — Order #{order_id}</b>\n"
                f"User: <code>{target_user_id}</code> | Plan: <b>{html.escape(plan_name)}</b>\n"
                f"Delivered: <b>{sent}/{total}</b> items"
            )
            if errors:
                report += f"\n\n⚠️ <b>Issues ({len(errors)}):</b>\n<code>{html.escape(chr(10).join(errors[:5]))}</code>"
            _send_text_safe(bot, admin_id, report)
            return

        if data.startswith("admin:order_reject:"):
            order_id = int(data.split(":")[2])
            order = db.get_order(order_id)
            if not order:
                safe_answer(call, "Order not found.", alert=True)
                return
            if not db.transition_order_status(order_id, "rejected"):
                safe_answer(call, f"Order #{order_id} was already {order['status']}.", alert=True)
                return

            safe_answer(call, "Order rejected.")
            if call.message:
                updated = (
                    call.message.caption or call.message.text or f"Order #{order_id}"
                ).replace("⏳ Pending", "❌ Rejected")
                if "❌ Rejected" not in updated:
                    updated += "\n\n❌ <b>REJECTED</b>"
                try:
                    if call.message.photo or call.message.document:
                        bot.edit_message_caption(updated, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                    else:
                        bot.edit_message_text(updated, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                except ApiTelegramException:
                    pass

            support_url = db.get_setting("support_url")
            plan_name = html.escape(order.get("plan_name") or "VIP Plan")
            try:
                _send_text_safe(
                    bot,
                    int(order["user_id"]),
                    (
                        f"❌ <b>Payment Not Verified — Order #{order_id}</b>\n\n"
                        f"We could not verify your payment for <b>{plan_name}</b>.\n"
                        "Please re-check your payment amount and screenshot, "
                        "or contact our support team for help."
                    ),
                    reply_markup=order_rejected_keyboard(support_url),
                )
            except ApiTelegramException as exc:
                _send_text_safe(
                    bot,
                    admin_id,
                    f"⚠️ Order #{order_id} rejected, but could not notify user <code>{order['user_id']}</code>: {html.escape(str(exc))}",
                )
            return

    # -----------------------------------------------------------------------
    # Stateful Message Handler (User Screenshot Upload & Admin Inputs)
    # -----------------------------------------------------------------------
    @bot.message_handler(
        content_types=["text", "photo", "video", "document"],
        func=lambda m: m.from_user is not None and states.get(m.from_user.id)[0] is not None and not is_slash_command(m),
    )
    def handle_state_messages(message: Message) -> None:
        assert message.from_user is not None
        user_id = message.from_user.id
        state, sdata = states.get(user_id)
        if not state:
            return

        # -- User Screenshot Submission -------------------------------------
        if state == "user:verify_screenshot":
            plan_id = sdata.get("plan_id")
            if not plan_id:
                states.clear(user_id)
                _send_text_safe(bot, message.chat.id, "Session expired. Please choose your plan again.", back_to_start_keyboard())
                return
            plan = db.get_plan(int(plan_id))
            if not plan or not plan["is_active"]:
                states.clear(user_id)
                _send_text_safe(bot, message.chat.id, "This plan is no longer available.", back_to_start_keyboard())
                return

            is_doc = False
            if message.photo:
                screenshot_file_id = message.photo[-1].file_id
            elif message.document and (message.document.mime_type or "").startswith("image/"):
                screenshot_file_id = message.document.file_id
                is_doc = True
            else:
                _send_text_safe(
                    bot,
                    message.chat.id,
                    "⚠️ Please upload/send your <b>payment screenshot image</b> (photo or image file).",
                    cancel_verification_keyboard(),
                )
                return

            user = message.from_user
            db.upsert_user(user.id, user.username, user.first_name)
            order_id = db.create_order(user.id, user.username, int(plan["id"]), screenshot_file_id)
            states.clear(user_id)

            full_name = html.escape(f"{user.first_name or ''} {user.last_name or ''}".strip() or "Unknown")
            username_text = f"@{html.escape(user.username)}" if user.username else "<i>No username</i>"
            plan_name = html.escape(plan["name"])
            amount = format_price(plan["price"])
            admin_caption = (
                f"🧾 <b>New Payment Screenshot — Order #{order_id}</b>\n\n"
                f"👤 <b>Name:</b> {full_name}\n"
                f"🔗 <b>Username:</b> {username_text}\n"
                f"🆔 <b>User ID:</b> <code>{user.id}</code>\n"
                f"📦 <b>Plan:</b> {plan_name}\n"
                f"💰 <b>Amount:</b> <code>₹{amount}</code>\n"
                f"📌 <b>Status:</b> ⏳ Pending"
            )
            try:
                if is_doc:
                    send_with_retry(
                        lambda: bot.send_document(
                            admin_id,
                            screenshot_file_id,
                            caption=admin_caption,
                            parse_mode="HTML",
                            reply_markup=admin_order_action_keyboard(order_id),
                        )
                    )
                else:
                    try:
                        send_with_retry(
                            lambda: bot.send_photo(
                                admin_id,
                                screenshot_file_id,
                                caption=admin_caption,
                                parse_mode="HTML",
                                reply_markup=admin_order_action_keyboard(order_id),
                            )
                        )
                    except ApiTelegramException:
                        send_with_retry(
                            lambda: bot.send_document(
                                admin_id,
                                screenshot_file_id,
                                caption=admin_caption,
                                parse_mode="HTML",
                                reply_markup=admin_order_action_keyboard(order_id),
                            )
                        )
            except Exception as exc:
                logger.error("Failed to notify admin for order #%s: %s", order_id, exc)

            _send_text_safe(
                bot,
                message.chat.id,
                "Your payment screenshot has been submitted for review. Please wait 15–30 minutes.",
                back_to_start_keyboard(),
            )
            return

        # -- Admin-only States ----------------------------------------------
        if not is_admin(user_id):
            states.clear(user_id)
            return

        if state == "admin:welcome_photo":
            if not message.photo:
                _send_text_safe(bot, message.chat.id, "⚠️ Please send a valid photo image.", admin_cancel_keyboard("admin:welcome"))
                return
            db.set_setting("welcome_photo_id", message.photo[-1].file_id)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ Welcome photo updated!")
            show_welcome_settings(message)
            return

        if state == "admin:welcome_text" and message.text:
            db.set_setting("welcome_text", extract_html_text(message))
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ Welcome text updated!")
            show_welcome_settings(message)
            return

        if state == "admin:payment_qr":
            if not message.photo:
                _send_text_safe(bot, message.chat.id, "⚠️ Please upload a valid QR code image photo.", admin_cancel_keyboard("admin:payment"))
                return
            db.set_setting("upi_qr_photo_id", message.photo[-1].file_id)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ UPI QR code updated!")
            show_payment_settings(message)
            return

        if state == "admin:payment_upi" and message.text:
            upi_id = message.text.strip()
            db.set_setting("upi_id", upi_id)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, f"✅ UPI ID updated to <code>{html.escape(upi_id)}</code>!")
            show_payment_settings(message)
            return

        if state == "admin:support_url" and message.text:
            normalized = normalize_support_url(message.text)
            if not normalized:
                _send_text_safe(
                    bot,
                    message.chat.id,
                    "⚠️ Invalid username/link. Try <code>@username</code> or <code>https://t.me/username</code>.",
                    admin_cancel_keyboard("admin:support"),
                )
                return
            db.set_setting("support_url", normalized)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, f"✅ Support URL updated to {html.escape(normalized)}")
            show_support_settings(message)
            return

        if state == "admin:proof_channel_url" and message.text:
            normalized = normalize_support_url(message.text)
            if not normalized:
                _send_text_safe(
                    bot,
                    message.chat.id,
                    "⚠️ Invalid channel link. Try <code>@channel</code> or <code>https://t.me/channel</code>.",
                    admin_cancel_keyboard("admin:support"),
                )
                return
            db.set_setting("proof_channel_url", normalized)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, f"✅ Proof Channel URL updated to {html.escape(normalized)}")
            show_support_settings(message)
            return

        if state == "admin:support_text" and message.text:
            db.set_setting("support_text", extract_html_text(message))
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ Support text updated!")
            show_support_settings(message)
            return

        if state == "admin:how_to_buy_text" and message.text:
            db.set_setting("how_to_buy_text", extract_html_text(message))
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ How to Buy text updated!")
            show_support_settings(message)
            return

        if state == "admin:plan_new_name" and message.text:
            name = message.text.strip()
            if not name or len(name) > 80:
                _send_text_safe(bot, message.chat.id, "⚠️ Plan name must be 1–80 characters.", admin_cancel_keyboard("admin:plans"))
                return
            states.set(user_id, "admin:plan_new_price", {"name": name})
            _send_text_safe(
                bot,
                message.chat.id,
                "➕ <b>Create New Plan (2/3)</b>\n\nSend the <b>exact price in ₹</b> (numbers only, e.g. <code>199</code> or <code>499.50</code>).",
                admin_cancel_keyboard("admin:plans"),
            )
            return

        if state == "admin:plan_new_price" and message.text:
            price = parse_price(message.text)
            if price is None:
                _send_text_safe(bot, message.chat.id, "⚠️ Invalid price. Send a positive number (e.g. <code>199</code>).", admin_cancel_keyboard("admin:plans"))
                return
            states.set(user_id, "admin:plan_new_desc", {"name": sdata["name"], "price": price})
            _send_text_safe(
                bot,
                message.chat.id,
                "➕ <b>Create New Plan (3/3)</b>\n\nSend the <b>plan description</b> (or send <code>-</code> to skip).",
                admin_cancel_keyboard("admin:plans"),
            )
            return

        if state == "admin:plan_new_desc" and message.text:
            raw_desc = message.text.strip()
            desc = "" if raw_desc == "-" else raw_desc
            plan_id = db.create_plan(sdata["name"], sdata["price"], desc, is_active=True)
            states.clear(user_id)
            _send_text_safe(
                bot,
                message.chat.id,
                f"✅ Plan <b>{html.escape(sdata['name'])}</b> created! "
                "Now you can attach photos, videos, files, and text/links to its bundle.",
            )
            show_plan_detail(message, plan_id)
            return

        if state == "admin:plan_photo":
            plan_id = int(sdata["plan_id"])
            if not message.photo:
                _send_text_safe(
                    bot,
                    message.chat.id,
                    "⚠️ Please send a valid photo image.",
                    admin_cancel_keyboard(f"admin:plan:{plan_id}"),
                )
                return
            db.update_plan_field(plan_id, "photo_id", message.photo[-1].file_id)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ Pack photo updated!")
            show_plan_detail(message, plan_id)
            return

        if state == "admin:plan_edit_value" and message.text:
            plan_id = int(sdata["plan_id"])
            field = sdata["field"]
            raw = message.text.strip()
            if field == "name":
                if not raw or len(raw) > 80:
                    _send_text_safe(bot, message.chat.id, "⚠️ Name must be 1–80 characters.", admin_cancel_keyboard(f"admin:plan:{plan_id}"))
                    return
                db.update_plan_field(plan_id, "name", raw)
            elif field == "price":
                price = parse_price(raw)
                if price is None:
                    _send_text_safe(bot, message.chat.id, "⚠️ Enter a valid positive number (e.g. <code>299</code>).", admin_cancel_keyboard(f"admin:plan:{plan_id}"))
                    return
                db.update_plan_field(plan_id, "price", price)
            elif field == "desc":
                db.update_plan_field(plan_id, "description", "" if raw == "-" else raw)
            states.clear(user_id)
            _send_text_safe(bot, message.chat.id, "✅ Service/pack updated!")
            show_plan_detail(message, plan_id)
            return

        if state == "admin:bundle_add_item":
            plan_id = int(sdata["plan_id"])
            if message.photo:
                item_type = "photo"
                file_id = message.photo[-1].file_id
                content_text = extract_html_caption(message)
            elif message.video:
                item_type = "video"
                file_id = message.video.file_id
                content_text = extract_html_caption(message)
            elif message.document:
                item_type = "document"
                file_id = message.document.file_id
                content_text = (
                    extract_html_caption(message)
                    if message.caption
                    else html.escape(message.document.file_name or "")
                )
            elif message.text:
                item_type = "text"
                file_id = None
                content_text = extract_html_text(message)
            else:
                _send_text_safe(
                    bot,
                    message.chat.id,
                    "⚠️ Unsupported item. Please send a <b>photo, video, document/file, or text/link</b>.",
                    admin_bundle_add_keyboard(plan_id),
                )
                return

            _, pos = db.add_plan_item(plan_id, item_type, file_id, content_text)
            icon = ITEM_TYPE_ICON.get(item_type, "📦")
            _send_text_safe(
                bot,
                message.chat.id,
                f"✅ Added <b>#{pos} {icon} {item_type.capitalize()}</b> to bundle.\n"
                "Send another item or tap <b>✅ Done Adding Items</b>.",
                admin_bundle_add_keyboard(plan_id),
            )
            return

    return bot


def configure_commands(bot: telebot.TeleBot, admin_id: int) -> None:
    try:
        bot.set_my_commands(
            [BotCommand("start", "Open VIP Store menu")],
            scope=BotCommandScopeDefault(),
        )
        bot.set_my_commands(
            [
                BotCommand("start", "Open VIP Store menu"),
                BotCommand("admin", "Open Admin Panel"),
            ],
            scope=BotCommandScopeChat(chat_id=admin_id),
        )
    except ApiTelegramException as exc:
        logger.warning("Could not register bot commands: %s", exc)


def main() -> None:
    bot_token, admin_id, db_path = load_config()
    db = Database(db_path)
    bot = build_bot(bot_token, admin_id, db)

    try:
        bot.delete_webhook(drop_pending_updates=True)
    except ApiTelegramException as exc:
        logger.warning("delete_webhook warning: %s", exc)

    configure_commands(bot, admin_id)
    logger.info(
        "VIP Store Bot started (pyTelegramBotAPI, admin_id=%s, db=%s, native_style=%s).",
        admin_id,
        db_path,
        _BTN_SUPPORTS_STYLE,
    )
    bot.infinity_polling(
        timeout=30,
        long_polling_timeout=30,
        skip_pending=True,
        allowed_updates=["message", "callback_query"],
    )


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
