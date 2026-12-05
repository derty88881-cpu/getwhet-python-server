#!/usr/bin/env python3
"""
GetWhet — Standalone Python 3 + SQLite Backend Server
Drop-in replacement for api/index.php designed for:
  - Python hosting (VPS, PythonAnywhere, Railway, bot hostings with web port)
  - Android Termux
  - Local ZIP mobile apps (AppMint / AndroidIDE / Capacitor / iOS IPA)

Zero external pip dependencies — runs strictly on the Python 3.8+ standard library.
Database: auto-created SQLite file at ./data/getwhet.db (WAL mode).
Uploads:  auto-created ./uploads/ directory with strict path confinement.
"""

import base64
import hashlib
import hmac
import html as html_lib
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


BASE_DIR = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """Load key=value pairs from .env without overriding already-set OS env vars."""
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and not os.environ.get(key):
                os.environ[key] = val
    except OSError:
        pass


def _env_int(key: str, default: int, fallback_key: Optional[str] = None) -> int:
    """Safely parse integer environment variables, tolerating empty or invalid strings."""
    candidates = [os.environ.get(key, "")]
    if fallback_key:
        candidates.append(os.environ.get(fallback_key, ""))
    for raw in candidates:
        s = str(raw or "").strip()
        if s:
            try:
                return int(s)
            except ValueError:
                continue
    return default


load_dotenv(BASE_DIR / ".env")

HOST = (os.environ.get("HOST") or "0.0.0.0").strip() or "0.0.0.0"
# bot-hosting.net / Pterodactyl injects SERVER_PORT at container runtime — prioritize it over .env PORT
PORT = _env_int("SERVER_PORT", 8080, fallback_key="PORT")
DATA_DIR = Path((os.environ.get("DATA_DIR") or "").strip() or str(BASE_DIR / "data")).resolve()
DB_PATH = Path((os.environ.get("DB_PATH") or "").strip() or str(DATA_DIR / "getwhet.db")).resolve()
UPLOAD_DIR = Path((os.environ.get("UPLOAD_DIR") or "").strip() or str(BASE_DIR / "uploads")).resolve()
TMP_CHUNK_DIR = DATA_DIR / "chunks"

SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = _env_int("SMTP_PORT", 465)
SMTP_SECURE = os.environ.get("SMTP_SECURE", "ssl").strip().lower()  # ssl | tls | none
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER or "no-reply@getwhet.local").strip()
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "GetWhet").strip()
# Optional HTTPS email delivery over port 443 (works even if hosting blocks SMTP ports 587/465)
# SprintHost / custom PHP mail-relay.php (hidden HTTPS endpoint with shared secret)
MAIL_RELAY_URL = os.environ.get("MAIL_RELAY_URL", "").strip()
MAIL_RELAY_SECRET = os.environ.get("MAIL_RELAY_SECRET", "").strip()
# Official Google Apps Script (sends directly from your own Gmail — zero third-party services)
GMAIL_SCRIPT_URL = os.environ.get("GMAIL_SCRIPT_URL", "").strip()
GMAIL_SCRIPT_SECRET = os.environ.get("GMAIL_SCRIPT_SECRET", "").strip()
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()

ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
ALLOW_MOBILE_WEBVIEW = os.environ.get("ALLOW_MOBILE_WEBVIEW", "1").strip() == "1"
DEV_LOG_OTP = os.environ.get("DEV_LOG_OTP", "0").strip() == "1"

RAW_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.environ.get("ALLOWED_ORIGINS", "").split(",")
    if o.strip()
]
if PUBLIC_BASE_URL and PUBLIC_BASE_URL not in RAW_ORIGINS:
    RAW_ORIGINS.append(PUBLIC_BASE_URL)

MOBILE_WEBVIEW_ORIGINS = {
    "capacitor://localhost",
    "ionic://localhost",
    "http://localhost",
    "https://localhost",
    "http://127.0.0.1",
    "https://127.0.0.1",
    "app://localhost",
    "https://appassets.androidplatform.net",  # Android WebViewAssetLoader / AppMint local ZIP
    "http://appassets.androidplatform.net",
    "https://mct.getwhet.com",
    "http://mct.getwhet.com",
    "https://getwhet.com",
    "http://getwhet.com",
    "https://www.getwhet.com",
    "file://",
    "null",  # Android file:// WebView / AppMint local ZIP import (token auth only, never cookies)
}

MAX_UPLOAD_BYTES = _env_int("MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
OTP_TTL_SECONDS = 600
OTP_RESEND_COOLDOWN = 60
OTP_MAX_ATTEMPTS = 5
RESET_TOKEN_TTL_SECONDS = 600
LOGIN_MAX_ATTEMPTS = 8
LOGIN_WINDOW_SECONDS = 600
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
SESSION_TTL_DAYS = 90
ONLINE_WINDOW_SECONDS = 75

ALLOWED_UPLOAD_MIMES: Dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mp4",
    "video/x-m4v": ".mp4",
    "video/3gpp": ".mp4",
    "video/mpeg": ".mp4",
    "video/x-matroska": ".mp4",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "application/pdf": ".pdf",
}

NFT_CATALOG_SERVER = {
    "night_chrono": {"supply": 1000, "stars": 1500},
    "jester_crown": {"supply": 7000, "stars": 650},
    "star_lollipop": {"supply": 25000, "stars": 280},
    "witch_cauldron": {"supply": 30000, "stars": 220},
    "fresh_broccoli": {"supply": 50000, "stars": 120},
}
GIFT_CATALOG_SERVER = {
    "classic_gift": {"stars": 15},
    "plush_teddy": {"stars": 15},
    "champagne_pop": {"stars": 50},
    "blue_diamond": {"stars": 100},
    "golden_trophy": {"stars": 100},
}
STAR_PACKS_SERVER = {
    "stars_50": {"stars": 50, "priceRub": 99},
    "stars_100": {"stars": 100, "priceRub": 189},
    "stars_250": {"stars": 250, "priceRub": 449},
    "stars_500": {"stars": 500, "priceRub": 849},
    "stars_1000": {"stars": 1000, "priceRub": 1590},
    "stars_2500": {"stars": 2500, "priceRub": 3790},
}
NFT_KEYS = set(NFT_CATALOG_SERVER.keys())
GIFT_KEYS = set(GIFT_CATALOG_SERVER.keys())

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
TMP_CHUNK_DIR.mkdir(parents=True, exist_ok=True)

DB_LOCK = threading.RLock()
CSRF_SECRET = os.environ.get("SESSION_SECRET", "").encode("utf-8") or secrets.token_bytes(32)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now(offset_seconds: int = 0) -> str:
    return (utc_now() + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        s = val.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_otp(code: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(code.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return base64.b64encode(salt).decode("ascii") + ":" + base64.b64encode(dk).decode("ascii")


def verify_otp(code: str, stored: str) -> bool:
    try:
        salt_b64, dk_b64 = stored.split(":", 1)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.scrypt(code.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def hash_password(password: str) -> str:
    return hash_otp(password)


def verify_password(password: str, stored: str) -> bool:
    if not stored or ":" not in stored:
        return False
    return verify_otp(password, stored)


def make_csrf_token(seed: str = "") -> str:
    msg = (seed or secrets.token_hex(16)).encode("utf-8")
    sig = hmac.new(CSRF_SECRET, msg, hashlib.sha256).hexdigest()
    return f"{sig[:32]}"


def mask_ip(ip: str) -> str:
    if ":" in ip:
        parts = ip.split(":")
        return ":".join(parts[:3]) + ":*:*:*:*"
    parts = ip.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.*"
    return "0.0.*.*"


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL DEFAULT '',
                    username_lower TEXT UNIQUE,
                    bio TEXT NOT NULL DEFAULT '',
                    photo_url TEXT NOT NULL DEFAULT '',
                    banner_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    is_online INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT,
                    theme TEXT NOT NULL DEFAULT 'dark',
                    hide_following INTEGER NOT NULL DEFAULT 0,
                    is_banned INTEGER NOT NULL DEFAULT 0,
                    is_premium INTEGER NOT NULL DEFAULT 0,
                    premium_until TEXT,
                    premium_badge_color TEXT NOT NULL DEFAULT '#3B82F6',
                    flame_days INTEGER NOT NULL DEFAULT 0,
                    flame_name TEXT NOT NULL DEFAULT '',
                    pinned_nft_key TEXT,
                    role TEXT NOT NULL DEFAULT 'user',
                    password_hash TEXT NOT NULL DEFAULT '',
                    consent_accepted_at TEXT,
                    stars_balance INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS email_codes (
                    email TEXT PRIMARY KEY,
                    code_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    request_ip_hash TEXT
                );

                CREATE TABLE IF NOT EXISTS password_reset_tokens (
                    email TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS login_attempts (
                    email TEXT PRIMARY KEY,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    window_start TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    session_token_hash TEXT NOT NULL UNIQUE,
                    device_label TEXT NOT NULL DEFAULT 'GetWhet App',
                    ip_masked TEXT NOT NULL DEFAULT '',
                    is_trusted INTEGER NOT NULL DEFAULT 1,
                    expires_at TEXT NOT NULL,
                    last_active_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS follows (
                    follower_id INTEGER NOT NULL,
                    following_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (follower_id, following_id)
                );

                CREATE TABLE IF NOT EXISTS relationship_series (
                    user_a INTEGER NOT NULL,
                    user_b INTEGER NOT NULL,
                    streak_days INTEGER NOT NULL DEFAULT 0,
                    last_completed_date TEXT,
                    active_a_date TEXT,
                    active_b_date TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_a, user_b)
                );

                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL DEFAULT 'private',
                    member_a INTEGER NOT NULL,
                    member_b INTEGER NOT NULL,
                    last_message TEXT NOT NULL DEFAULT '',
                    last_message_at TEXT,
                    last_message_sender_id INTEGER,
                    pinned_message_id INTEGER,
                    unread_a INTEGER NOT NULL DEFAULT 0,
                    unread_b INTEGER NOT NULL DEFAULT 0,
                    typing_a INTEGER NOT NULL DEFAULT 0,
                    typing_b INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (member_a, member_b)
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    sender_id INTEGER NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    type TEXT NOT NULL DEFAULT 'text',
                    reply_to INTEGER,
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    edited INTEGER NOT NULL DEFAULT 0,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    reactions_json TEXT NOT NULL DEFAULT '{}',
                    read_by_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);

                CREATE TABLE IF NOT EXISTS blocks (
                    blocker_id INTEGER NOT NULL,
                    blocked_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (blocker_id, blocked_id)
                );

                CREATE TABLE IF NOT EXISTS reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reporter_id INTEGER NOT NULL,
                    reported_uid INTEGER NOT NULL,
                    chat_id TEXT,
                    message_id INTEGER,
                    target_type TEXT NOT NULL DEFAULT 'message',
                    target_id INTEGER,
                    reason TEXT NOT NULL,
                    text_snapshot TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reels_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    author_id INTEGER NOT NULL,
                    video_url TEXT NOT NULL,
                    cover_url TEXT NOT NULL DEFAULT '',
                    caption TEXT NOT NULL DEFAULT '',
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    views_count INTEGER NOT NULL DEFAULT 0,
                    likes_count INTEGER NOT NULL DEFAULT 0,
                    comments_count INTEGER NOT NULL DEFAULT 0,
                    reposts_count INTEGER NOT NULL DEFAULT 0,
                    options_json TEXT NOT NULL DEFAULT '{}',
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reels_likes (
                    reel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (reel_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS reels_reposts (
                    reel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (reel_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS reels_favorites (
                    reel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (reel_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS reels_views (
                    reel_id INTEGER NOT NULL,
                    viewer_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (reel_id, viewer_id)
                );

                CREATE TABLE IF NOT EXISTS reels_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reel_id INTEGER NOT NULL,
                    parent_id INTEGER,
                    author_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    likes_count INTEGER NOT NULL DEFAULT 0,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reels_comment_likes (
                    comment_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (comment_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'channel',
                    name TEXT NOT NULL,
                    username TEXT NOT NULL,
                    username_lower TEXT NOT NULL UNIQUE,
                    is_private INTEGER NOT NULL DEFAULT 0,
                    invite_token TEXT UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    subscribers_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_members (
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS channel_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id INTEGER NOT NULL,
                    author_id INTEGER NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    media_url TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT '',
                    is_silent INTEGER NOT NULL DEFAULT 0,
                    views_count INTEGER NOT NULL DEFAULT 0,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS premium_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    yoomoney_receiver TEXT NOT NULL DEFAULT '',
                    yoomoney_secret TEXT NOT NULL DEFAULT '',
                    price_1m INTEGER NOT NULL DEFAULT 199,
                    price_3m INTEGER NOT NULL DEFAULT 499,
                    price_12m INTEGER NOT NULL DEFAULT 1490,
                    currency TEXT NOT NULL DEFAULT 'RUB',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS premium_payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    plan_id TEXT NOT NULL,
                    months INTEGER NOT NULL DEFAULT 1,
                    amount_rub REAL NOT NULL,
                    label TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    yoomoney_operation_id TEXT,
                    paid_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_collectibles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    from_user_id INTEGER,
                    kind TEXT NOT NULL DEFAULT 'gift',
                    item_key TEXT NOT NULL,
                    serial_num INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    is_hidden INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS email_register_tokens (
                    email TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS star_transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    delta INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    caller_id INTEGER NOT NULL,
                    callee_id INTEGER NOT NULL,
                    media_type TEXT NOT NULL DEFAULT 'audio',
                    status TEXT NOT NULL DEFAULT 'ringing',
                    started_at TEXT NOT NULL,
                    answered_at TEXT,
                    ended_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS call_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    target_id INTEGER NOT NULL,
                    signal_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            # Idempotent schema upgrade for existing getwhet.db instances
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "password_hash" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''")
            if "consent_accepted_at" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN consent_accepted_at TEXT")
            if "stars_balance" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN stars_balance INTEGER NOT NULL DEFAULT 0")
            if "privacy_calls" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN privacy_calls TEXT NOT NULL DEFAULT 'contacts'")
            # Update 2.6 schema migrations: comment media/stickers, channel post pin/reactions/edited, streak restores
            rc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(reels_comments)").fetchall()}
            if "media_url" not in rc_cols:
                conn.execute("ALTER TABLE reels_comments ADD COLUMN media_url TEXT DEFAULT ''")
            if "media_type" not in rc_cols:
                conn.execute("ALTER TABLE reels_comments ADD COLUMN media_type TEXT DEFAULT ''")
            if "sticker_kind" not in rc_cols:
                conn.execute("ALTER TABLE reels_comments ADD COLUMN sticker_kind TEXT DEFAULT ''")
            cp_cols = {row["name"] for row in conn.execute("PRAGMA table_info(channel_posts)").fetchall()}
            if "is_pinned" not in cp_cols:
                conn.execute("ALTER TABLE channel_posts ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
            if "reactions_json" not in cp_cols:
                conn.execute("ALTER TABLE channel_posts ADD COLUMN reactions_json TEXT NOT NULL DEFAULT '{}'")
            if "edited_at" not in cp_cols:
                conn.execute("ALTER TABLE channel_posts ADD COLUMN edited_at TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS streak_restores (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    peer_uid TEXT NOT NULL DEFAULT '',
                    month_key TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL DEFAULT 0,
                    name TEXT NOT NULL,
                    username TEXT NOT NULL,
                    username_lower TEXT NOT NULL UNIQUE,
                    about TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    token TEXT NOT NULL DEFAULT '',
                    token_hash TEXT NOT NULL DEFAULT '',
                    commands_json TEXT NOT NULL DEFAULT '[]',
                    welcome_message TEXT NOT NULL DEFAULT '',
                    webhook_url TEXT NOT NULL DEFAULT '',
                    is_system INTEGER NOT NULL DEFAULT 0,
                    is_verified INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    sender TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    buttons_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bot_messages_pair ON bot_messages(bot_id, user_id, id);

                CREATE TABLE IF NOT EXISTS bot_wizard_state (
                    user_id INTEGER PRIMARY KEY,
                    step TEXT NOT NULL DEFAULT '',
                    draft_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                """
            )
            now_seed = iso_now()
            remaster_cmds = json.dumps(
                [
                    {"command": "start", "description": "Открыть меню RemasterBot / Open menu"},
                    {"command": "newbot", "description": "Создать нового бота / Create a new bot"},
                    {"command": "mybots", "description": "Список ваших ботов / Manage your bots"},
                    {"command": "token", "description": "Показать токен бота / Show bot token"},
                    {"command": "setabout", "description": "Изменить описание / Set bot about"},
                    {"command": "setwelcome", "description": "Приветствие бота / Set welcome message"},
                    {"command": "deletebot", "description": "Удалить бота / Delete a bot"},
                    {"command": "help", "description": "Справка по командам / Help"},
                ],
                ensure_ascii=False,
            )
            remaster_welcome = (
                "Добро пожаловать в @RemasterBot — официальный конструктор ботов GetWhet!\n\n"
                "Здесь можно создавать ботов с юзернеймами вида username_bot или usernamebot, "
                "получать API-токен и прямые ссылки для входа в GetWhet.\n\n"
                "Доступные команды:\n"
                "• /newbot — создать нового бота\n"
                "• /mybots — ваши боты и ссылки\n"
                "• /token @bot — получить API-токен\n"
                "• /setwelcome @bot <текст> — задать приветствие\n"
                "• /deletebot @bot — удалить бота\n"
                "• /help — справка"
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO bots
                (owner_id, name, username, username_lower, about, description, avatar_url,
                 token, token_hash, commands_json, welcome_message, webhook_url,
                 is_system, is_verified, is_active, created_at, updated_at)
                VALUES (0, 'RemasterBot', 'RemasterBot', 'remasterbot',
                        'Официальный конструктор ботов GetWhet · Official Bot Builder',
                        'Create and manage GetWhet bots with @username_bot handles and deep links.',
                        'assets/images/avatar-preset-bot.jpg',
                        '', '', ?, ?, '', 1, 1, 1, ?, ?)
                """,
                (remaster_cmds, remaster_welcome, now_seed, now_seed),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO premium_settings
                (id, enabled, yoomoney_receiver, yoomoney_secret, price_1m, price_3m, price_12m, currency, updated_at)
                VALUES (1, 1, '', '', 199, 499, 1490, 'RUB', ?)
                """,
                (now_seed,),
            )
            conn.commit()
        finally:
            conn.close()


def _mail_mode() -> str:
    if GMAIL_SCRIPT_URL:
        return "gmail_script_https"
    if MAIL_RELAY_URL and MAIL_RELAY_SECRET:
        return "sprinthost_https"
    if BREVO_API_KEY:
        return "brevo_https"
    if RESEND_API_KEY:
        return "resend_https"
    if SMTP_HOST and SMTP_USER and SMTP_PASS:
        return f"smtp_{SMTP_SECURE}_{SMTP_PORT}"
    if DEV_LOG_OTP:
        return "dev_console"
    return "unconfigured"


def _is_safe_relay_url(url: str) -> bool:
    """Validate that MAIL_RELAY_URL is a public HTTP(S) endpoint (blocks SSRF to loopback/private/metadata IPs)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("https", "http") or not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    default_port = 443 if parsed.scheme == "https" else 80
    try:
        infos = socket.getaddrinfo(host, parsed.port or default_port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        except ValueError:
            return False
    return True


def _send_via_mail_relay(to_email: str, subject: str, text_body: str, html_body: str) -> Tuple[bool, str]:
    """Send 6-digit OTP email through the owner's hidden SprintHost mail-relay.php over HTTP(S)."""
    if not _is_safe_relay_url(MAIL_RELAY_URL):
        print("[GetWhet MAIL RELAY ERROR] MAIL_RELAY_URL must be a public http:// or https:// address", flush=True)
        return False, "MAIL_DELIVERY_FAILED"

    payload = {
        "to": to_email,
        "subject": subject,
        "text": text_body,
        "html": html_body,
        "fromName": SMTP_FROM_NAME,
    }
    req = urllib.request.Request(
        MAIL_RELAY_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-GetWhet-Relay-Secret": MAIL_RELAY_SECRET,
            "User-Agent": "GetWhet-Python-API/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            low = raw.lower()
            if "<html" in low or "antiddos" in low or "<!doctype" in low:
                print(
                    "[GetWhet MAIL RELAY ERROR] Blocked by AntiDDOS/HTML challenge page on relay domain. "
                    "Disable AntiDDOS on that domain or use a direct *.xsph.ru / Google Apps Script URL.",
                    flush=True,
                )
                return False, "MAIL_RELAY_ANTIDDOS"
            data = json.loads(raw or "{}")
            if data.get("ok") is True:
                return True, ""
            print(f"[GetWhet MAIL RELAY ERROR] Relay returned: {data.get('error') or 'unknown'}", flush=True)
            return False, "MAIL_DELIVERY_FAILED"
    except Exception as exc:
        print(f"[GetWhet MAIL RELAY ERROR] {exc}", flush=True)
        return False, "MAIL_DELIVERY_FAILED"


def _send_via_gmail_script(to_email: str, subject: str, text_body: str, html_body: str) -> Tuple[bool, str]:
    """Send email via the owner's own Google Apps Script Web App over HTTPS 443."""
    parsed = urllib.parse.urlparse(GMAIL_SCRIPT_URL)
    if parsed.scheme != "https" or parsed.hostname != "script.google.com" or not parsed.path.startswith("/macros/"):
        print("[GetWhet GMAIL SCRIPT ERROR] GMAIL_SCRIPT_URL must start with https://script.google.com/macros/", flush=True)
        return False, "MAIL_DELIVERY_FAILED"

    payload = {
        "secret": GMAIL_SCRIPT_SECRET,
        "to": to_email,
        "subject": subject,
        "text": text_body,
        "html": html_body,
        "fromName": SMTP_FROM_NAME,
    }
    req = urllib.request.Request(
        GMAIL_SCRIPT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except Exception:
                print("[GetWhet GMAIL SCRIPT ERROR] Non-JSON response — check Google Apps Script access is set to 'Anyone' (Все).", flush=True)
                return False, "MAIL_DELIVERY_FAILED"
            if data.get("ok") is True:
                return True, ""
            print(f"[GetWhet GMAIL SCRIPT ERROR] Script returned: {data.get('error') or 'unknown'}", flush=True)
            return False, "MAIL_DELIVERY_FAILED"
    except Exception as exc:
        print(f"[GetWhet GMAIL SCRIPT ERROR] {exc}", flush=True)
        return False, "MAIL_DELIVERY_FAILED"


def _send_via_https_api(to_email: str, subject: str, text_body: str, html_body: str) -> Tuple[bool, str]:
    if BREVO_API_KEY:
        url = "https://api.brevo.com/v3/smtp/email"
        payload = {
            "sender": {"name": SMTP_FROM_NAME, "email": SMTP_FROM},
            "to": [{"email": to_email}],
            "subject": subject,
            "textContent": text_body,
            "htmlContent": html_body,
        }
        headers = {
            "api-key": BREVO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    elif RESEND_API_KEY:
        url = "https://api.resend.com/emails"
        payload = {
            "from": f"{SMTP_FROM_NAME} <{SMTP_FROM}>",
            "to": [to_email],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }
        headers = {
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    else:
        return False, "MAIL_NOT_CONFIGURED"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            print(f"[GetWhet HTTPS MAIL ERROR] status={resp.status}", flush=True)
            return False, "MAIL_DELIVERY_FAILED"
    except Exception as exc:
        print(f"[GetWhet HTTPS MAIL ERROR] {exc}", flush=True)
        return False, "MAIL_DELIVERY_FAILED"


def _resolve_ipv4(host: str, port: int) -> str:
    """Prefer IPv4 address to avoid Errno 101 Network is unreachable on IPv4-only Docker containers."""
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0]
    except OSError:
        pass
    return host


def _send_via_smtp_attempt(msg: EmailMessage, host: str, port: int, secure: str) -> None:
    context = ssl.create_default_context()
    connect_ip = _resolve_ipv4(host, port)
    if secure == "ssl":
        raw_sock = socket.create_connection((connect_ip, port), timeout=15)
        try:
            tls_sock = context.wrap_socket(raw_sock, server_hostname=host)
            smtp = smtplib.SMTP_SSL(timeout=15, context=context)
            smtp.sock = tls_sock
            smtp.file = tls_sock.makefile("rb")
            smtp._host = host
            code, resp = smtp.getreply()
            if code != 220:
                raise smtplib.SMTPConnectError(code, resp)
            try:
                smtp.ehlo()
                smtp.login(SMTP_USER, SMTP_PASS)
                smtp.send_message(msg)
            finally:
                try:
                    smtp.quit()
                except Exception:
                    smtp.close()
        except Exception:
            try:
                raw_sock.close()
            except Exception:
                pass
            raise
    else:
        with smtplib.SMTP(connect_ip, port, timeout=15) as smtp:
            smtp._host = host
            smtp.ehlo()
            if secure == "tls":
                smtp.starttls(context=context)
                smtp.ehlo()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)


EMAIL_OTP_TEMPLATES: Dict[str, Tuple[str, str, str, str, str]] = {
    "ru": (
        "GetWhet — код входа: {code}",
        "Ваш код для входа в GetWhet: {code}\n\nКод действует 10 минут. Если вы не запрашивали вход, просто проигнорируйте это письмо.",
        "Код подтверждения для входа в аккаунт:",
        "Действует 10 минут. Никому не передавайте этот код.",
        "GetWhet",
    ),
    "en": (
        "GetWhet — verification code: {code}",
        "Your GetWhet verification code is: {code}\n\nThis code is valid for 10 minutes. If you didn't request this, ignore this email.",
        "Your account verification code:",
        "Valid for 10 minutes. Never share this code with anyone.",
        "GetWhet",
    ),
    "de": (
        "GetWhet — Bestätigungscode: {code}",
        "Dein GetWhet-Bestätigungscode lautet: {code}\n\nGültig für 10 Minuten. Falls du dies nicht angefordert hast, ignoriere diese E-Mail.",
        "Dein Bestätigungscode für das Konto:",
        "10 Minuten gültig. Teile diesen Code mit niemandem.",
        "GetWhet",
    ),
    "it": (
        "GetWhet — codice di verifica: {code}",
        "Il tuo codice di verifica GetWhet è: {code}\n\nValido per 10 minuti. Se non l'hai richiesto, ignora questa email.",
        "Il tuo codice di verifica dell'account:",
        "Valido per 10 minuti. Non condividere questo codice.",
        "GetWhet",
    ),
    "es": (
        "GetWhet — código de verificación: {code}",
        "Tu código de verificación de GetWhet es: {code}\n\nVálido durante 10 minutos. Si no lo solicitaste, ignora este correo.",
        "Tu código de verificación de cuenta:",
        "Válido por 10 minutos. No compartas este código con nadie.",
        "GetWhet",
    ),
    "fr": (
        "GetWhet — code de vérification : {code}",
        "Votre code de vérification GetWhet : {code}\n\nValable 10 minutes. Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail.",
        "Votre code de confirmation de compte :",
        "Valable 10 minutes. Ne partagez jamais ce code.",
        "GetWhet",
    ),
    "uk": (
        "GetWhet — код входу: {code}",
        "Ваш код для входу в GetWhet: {code}\n\nКод дійсний 10 хвилин. Якщо ви не запитували вхід, проігноруйте цей лист.",
        "Код підтвердження для входу в акаунт:",
        "Дійсний 10 хвилин. Нікому не передавайте цей код.",
        "GetWhet",
    ),
    "tr": (
        "GetWhet — doğrulama kodu: {code}",
        "GetWhet doğrulama kodunuz: {code}\n\n10 dakika geçerlidir. Bu isteği siz yapmadıysanız bu e-postayı yok sayın.",
        "Hesap doğrulama kodunuz:",
        "10 dakika geçerlidir. Bu kodu kimseyle paylaşmayın.",
        "GetWhet",
    ),
    "pt": (
        "GetWhet — código de verificação: {code}",
        "Seu código de verificação GetWhet é: {code}\n\nVálido por 10 minutos. Se você não solicitou isso, ignore este e-mail.",
        "Seu código de verificação de conta:",
        "Válido por 10 minutos. Nunca compartilhe este código.",
        "GetWhet",
    ),
    "pl": (
        "GetWhet — kod weryfikacyjny: {code}",
        "Twój kod weryfikacyjny GetWhet: {code}\n\nKod jest ważny przez 10 minut.",
        "Twój kod potwierdzenia konta:",
        "Ważny 10 minut. Nikomu nie udostępniaj tego kodu.",
        "GetWhet",
    ),
    "kk": (
        "GetWhet — растау коды: {code}",
        "GetWhet кіру кодыңыз: {code}\n\nКод 10 минут жарамды.",
        "Аккаунтқа кіруді растау коды:",
        "10 минут жарамды. Кодты ешкімге бермеңіз.",
        "GetWhet",
    ),
    "uz": (
        "GetWhet — tasdiqlash kodi: {code}",
        "GetWhet tasdiqlash kodingiz: {code}\n\nKod 10 daqiqa amal qiladi.",
        "Hisobingizni tasdiqlash kodi:",
        "10 daqiqa amal qiladi. Kodni hech kimga bermang.",
        "GetWhet",
    ),
    "ar": (
        "GetWhet — رمز التحقق: {code}",
        "رمز التحقق الخاص بك في GetWhet هو: {code}\n\nصالح لمدة 10 دقائق.",
        "رمز التحقق لتسجيل الدخول:",
        "صالح لمدة 10 دقائق. لا تشارك هذا الرمز مع أحد.",
        "GetWhet",
    ),
    "zh": (
        "GetWhet — 验证码：{code}",
        "您的 GetWhet 验证码是：{code}\n\n有效期 10 分钟。如非本人操作请忽略。",
        "您的账号验证码：",
        "10 分钟内有效，请勿泄露给他人。",
        "GetWhet",
    ),
    "ja": (
        "GetWhet — 認証コード: {code}",
        "GetWhet 認証コード: {code}\n\n有効期限は10分間です。",
        "アカウント認証コード:",
        "10分間有効です。このコードは他人に共有しないでください。",
        "GetWhet",
    ),
    "ko": (
        "GetWhet — 인증 코드: {code}",
        "GetWhet 인증 코드: {code}\n\n10분 동안 유효합니다.",
        "계정 인증 코드:",
        "10분 동안 유효합니다. 코드를 타인과 공유하지 마세요.",
        "GetWhet",
    ),
}


def send_otp_email(to_email: str, code: str, language: str = "en") -> Tuple[bool, str]:
    """Send 6-digit verification code via Google Apps Script HTTPS, HTTPS Mail API, or IPv4-first SMTP."""
    lang_code = str(language or "en").strip().lower()[:2]
    subj_tpl, txt_tpl, html_lead, html_foot, brand = EMAIL_OTP_TEMPLATES.get(lang_code, EMAIL_OTP_TEMPLATES["en"])
    subject = subj_tpl.format(code=code)
    text_body = txt_tpl.format(code=code)
    html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;background:#0a0a0d;color:#ffffff;padding:28px;border-radius:16px;max-width:420px;margin:0 auto;">'
        f'<h2 style="margin:0 0 8px;font-size:22px;">{brand}</h2>'
        f'<p style="margin:0 0 18px;color:#a1a1aa;font-size:14px;">{html_lead}</p>'
        f'<div style="font-size:34px;font-weight:800;letter-spacing:8px;padding:16px;text-align:center;background:#18181f;border-radius:12px;color:#38bdf8;">{code}</div>'
        f'<p style="margin:16px 0 0;color:#71717a;font-size:12px;">{html_foot}</p>'
        "</div>"
    )

    last_err = ""
    # Primary transport: Google Apps Script (HTTPS 443)
    if GMAIL_SCRIPT_URL:
        ok, err = _send_via_gmail_script(to_email, subject, text_body, html_body)
        if ok:
            return True, ""
        last_err = err or last_err

    if MAIL_RELAY_URL and MAIL_RELAY_SECRET:
        ok, err = _send_via_mail_relay(to_email, subject, text_body, html_body)
        if ok:
            return True, ""
        last_err = err or last_err

    if BREVO_API_KEY or RESEND_API_KEY:
        ok, err = _send_via_https_api(to_email, subject, text_body, html_body)
        if ok:
            return True, ""
        last_err = err or last_err

    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        if last_err:
            return False, last_err
        if DEV_LOG_OTP:
            print(f"[GetWhet DEV OTP] {to_email} -> {code}", flush=True)
            return True, ""
        print("[GetWhet MAIL ERROR] SMTP_HOST / SMTP_USER / SMTP_PASS are not configured in .env", flush=True)
        return False, "MAIL_NOT_CONFIGURED"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    attempts = [(SMTP_PORT, SMTP_SECURE)]
    # If primary SMTP port is blocked/unreachable, automatically try the alternate Gmail/SMTP port
    if SMTP_SECURE == "tls" and SMTP_PORT == 587:
        attempts.append((465, "ssl"))
    elif SMTP_SECURE == "ssl" and SMTP_PORT == 465:
        attempts.append((587, "tls"))

    last_exc: Optional[Exception] = None
    for port, secure in attempts:
        try:
            _send_via_smtp_attempt(msg, SMTP_HOST, port, secure)
            return True, ""
        except smtplib.SMTPAuthenticationError as exc:
            print(f"[GetWhet SMTP AUTH ERROR] Check SMTP_USER and Gmail App Password: {exc}", flush=True)
            return False, "MAIL_DELIVERY_FAILED"
        except Exception as exc:
            last_exc = exc
            print(f"[GetWhet SMTP ERROR] {SMTP_HOST}:{port} ({secure}) failed: {exc}", flush=True)

    print(f"[GetWhet SMTP FAILED] All SMTP attempts failed: {last_exc}", flush=True)
    return False, "MAIL_DELIVERY_FAILED"


def parse_multipart_form(body: bytes, content_type: str) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
    """Safe, stdlib-only multipart/form-data parser (no deprecated cgi module)."""
    fields: Dict[str, str] = {}
    files: Dict[str, Dict[str, Any]] = {}
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not m:
        return fields, files
    boundary = ("--" + (m.group(1) or m.group(2))).encode("utf-8")
    parts = body.split(boundary)
    for part in parts[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        sep = part.find(b"\r\n\r\n")
        if sep == -1:
            continue
        raw_headers = part[:sep].decode("utf-8", errors="replace")
        content = part[sep + 4 :]
        if content.endswith(b"\r\n"):
            content = content[:-2]
        name_m = re.search(r'name="([^"]+)"', raw_headers, re.IGNORECASE)
        if not name_m:
            continue
        field_name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', raw_headers, re.IGNORECASE)
        type_m = re.search(r"content-type:\s*([^\r\n]+)", raw_headers, re.IGNORECASE)
        if file_m and file_m.group(1):
            files[field_name] = {
                "filename": os.path.basename(file_m.group(1)),
                "mime": (type_m.group(1) if type_m else "application/octet-stream").strip().lower(),
                "data": content,
            }
        else:
            fields[field_name] = content.decode("utf-8", errors="replace")
    return fields, files


def save_uploaded_file(file_obj: Dict[str, Any], prefix: str) -> Tuple[Optional[str], Optional[str]]:
    data: bytes = file_obj.get("data") or b""
    if not data or len(data) > MAX_UPLOAD_BYTES:
        return None, "FILE_TOO_LARGE"
    mime = str(file_obj.get("mime") or "").split(";")[0].strip().lower()
    ext = ALLOWED_UPLOAD_MIMES.get(mime)
    if not ext:
        guessed, _ = mimetypes.guess_type(file_obj.get("filename") or "")
        ext = ALLOWED_UPLOAD_MIMES.get((guessed or "").lower())
    if not ext:
        return None, "UNSUPPORTED_FILE_TYPE"
    safe_prefix = re.sub(r"[^a-z0-9_]", "", prefix.lower()) or "file"
    filename = f"{safe_prefix}_{int(time.time())}_{secrets.token_hex(8)}{ext}"
    dest = (UPLOAD_DIR / filename).resolve()
    if not str(dest).startswith(str(UPLOAD_DIR) + os.sep):
        return None, "INVALID_PATH"
    dest.write_bytes(data)
    rel = f"uploads/{filename}"
    return (f"{PUBLIC_BASE_URL}/{rel}" if PUBLIC_BASE_URL else rel), None


def is_user_admin(user_row: sqlite3.Row) -> bool:
    if not user_row:
        return False
    if str(user_row["role"] or "").lower() == "admin":
        return True
    if ADMIN_EMAIL and str(user_row["email"] or "").lower() == ADMIN_EMAIL:
        return True
    return False


def is_user_premium(user_row: sqlite3.Row) -> bool:
    if not user_row or not int(user_row["is_premium"] or 0):
        return False
    until = parse_iso(user_row["premium_until"])
    if until and until < utc_now():
        return False
    return True


def is_user_online(user_row: sqlite3.Row) -> bool:
    if not user_row or not int(user_row["is_online"] or 0):
        return False
    dt = parse_iso(user_row["last_seen"])
    if not dt:
        return False
    return (utc_now() - dt).total_seconds() <= ONLINE_WINDOW_SECONDS


def format_profile(conn: sqlite3.Connection, u: sqlite3.Row, viewer_id: Optional[int] = None) -> Dict[str, Any]:
    uid = int(u["id"])
    followers = conn.execute("SELECT COUNT(*) FROM follows WHERE following_id = ?", (uid,)).fetchone()[0]
    following = conn.execute("SELECT COUNT(*) FROM follows WHERE follower_id = ?", (uid,)).fetchone()[0]
    reels_count = conn.execute("SELECT COUNT(*) FROM reels_posts WHERE author_id = ? AND is_deleted = 0", (uid,)).fetchone()[0]
    is_following = False
    is_mutual = False
    series_days = 0
    if viewer_id and viewer_id != uid:
        f1 = conn.execute("SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?", (viewer_id, uid)).fetchone()
        f2 = conn.execute("SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?", (uid, viewer_id)).fetchone()
        is_following = f1 is not None
        is_mutual = bool(f1 and f2)
        a, b = sorted((viewer_id, uid))
        sr = conn.execute("SELECT streak_days FROM relationship_series WHERE user_a = ? AND user_b = ?", (a, b)).fetchone()
        if sr:
            series_days = int(sr["streak_days"] or 0)
    hide_following = bool(u["hide_following"])
    return {
        "uid": str(uid),
        "email": u["email"] if viewer_id == uid else "",
        "displayName": u["display_name"] or "",
        "username": u["username"] or "",
        "bio": u["bio"] or "",
        "photoURL": u["photo_url"] or "",
        "bannerURL": u["banner_url"] or "",
        "status": u["status"] or "",
        "isOnline": is_user_online(u),
        "lastSeen": u["last_seen"] or u["updated_at"],
        "isBanned": bool(u["is_banned"]),
        "isAdmin": is_user_admin(u),
        "isPremium": is_user_premium(u),
        "premiumUntil": u["premium_until"],
        "premiumBadgeColor": u["premium_badge_color"] or "#3B82F6",
        "flameDays": int(u["flame_days"] or 0),
        "flameName": u["flame_name"] or "",
        "pinnedNftKey": u["pinned_nft_key"] or None,
        "starsBalance": int(u["stars_balance"] or 0) if viewer_id == uid else 0,
        "followersCount": int(followers),
        "followingCount": 0 if (hide_following and viewer_id != uid) else int(following),
        "reelsCount": int(reels_count),
        "isFollowing": is_following,
        "isMutual": is_mutual,
        "seriesDays": series_days,
        "privacy": {
            "hideFollowing": hide_following,
            "calls": (u["privacy_calls"] if "privacy_calls" in u.keys() and u["privacy_calls"] in ("everyone", "contacts", "nobody") else "contacts"),
        },
        "canCall": _can_user_call(conn, viewer_id, u),
        "settings": {
            "theme": u["theme"] or "dark",
            "hideFollowing": hide_following,
            "privacyCalls": (u["privacy_calls"] if "privacy_calls" in u.keys() and u["privacy_calls"] in ("everyone", "contacts", "nobody") else "contacts"),
        },
        "createdAt": u["created_at"],
    }


def _can_user_call(conn: sqlite3.Connection, caller_id: int, target_row: sqlite3.Row) -> bool:
    if not target_row or not caller_id:
        return False
    tid = int(target_row["id"])
    if tid == int(caller_id):
        return False
    if int(target_row["is_banned"] or 0):
        return False
    pref = (target_row["privacy_calls"] if "privacy_calls" in target_row.keys() else "contacts") or "contacts"
    if pref == "nobody":
        return False
    if pref == "everyone":
        return True
    # "contacts": caller must already be chatting with target (private chat exists) or target follows caller
    a, b = (min(caller_id, tid), max(caller_id, tid))
    has_chat = conn.execute(
        "SELECT 1 FROM chats WHERE member_a = ? AND member_b = ?",
        (a, b),
    ).fetchone() is not None
    if has_chat:
        return True
    target_follows_caller = conn.execute(
        "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?",
        (tid, caller_id),
    ).fetchone() is not None
    return target_follows_caller


def format_chat(conn: sqlite3.Connection, c: sqlite3.Row) -> Dict[str, Any]:
    a, b = int(c["member_a"]), int(c["member_b"])
    return {
        "id": c["id"],
        "chatId": c["id"],
        "type": c["type"] or "private",
        "members": [str(a), str(b)],
        "lastMessage": c["last_message"] or "",
        "lastMessageAt": c["last_message_at"] or c["updated_at"],
        "lastMessageSenderId": str(c["last_message_sender_id"]) if c["last_message_sender_id"] else None,
        "pinnedMessageId": str(c["pinned_message_id"]) if c["pinned_message_id"] else None,
        "unreadCount": {str(a): int(c["unread_a"] or 0), str(b): int(c["unread_b"] or 0)},
        "typing": {str(a): bool(c["typing_a"]), str(b): bool(c["typing_b"])},
        "updatedAt": c["updated_at"],
    }


def format_message(m: sqlite3.Row) -> Dict[str, Any]:
    try:
        attachments = json.loads(m["attachments_json"] or "[]")
    except Exception:
        attachments = []
    try:
        reactions = json.loads(m["reactions_json"] or "{}")
    except Exception:
        reactions = {}
    try:
        read_by = json.loads(m["read_by_json"] or "[]")
    except Exception:
        read_by = []
    return {
        "id": str(m["id"]),
        "chatId": m["chat_id"],
        "senderId": str(m["sender_id"]),
        "text": "" if m["deleted"] else (m["text"] or ""),
        "type": m["type"] or "text",
        "replyTo": str(m["reply_to"]) if m["reply_to"] else None,
        "attachments": [] if m["deleted"] else attachments,
        "edited": bool(m["edited"]),
        "deleted": bool(m["deleted"]),
        "reactions": reactions,
        "readBy": [str(x) for x in read_by],
        "createdAt": m["created_at"],
    }


def format_reel(conn: sqlite3.Connection, r: sqlite3.Row, viewer_id: int) -> Dict[str, Any]:
    author = conn.execute("SELECT * FROM users WHERE id = ?", (r["author_id"],)).fetchone()
    rid = int(r["id"])
    liked = conn.execute("SELECT 1 FROM reels_likes WHERE reel_id = ? AND user_id = ?", (rid, viewer_id)).fetchone() is not None
    reposted = conn.execute("SELECT 1 FROM reels_reposts WHERE reel_id = ? AND user_id = ?", (rid, viewer_id)).fetchone() is not None
    favorited = conn.execute("SELECT 1 FROM reels_favorites WHERE reel_id = ? AND user_id = ?", (rid, viewer_id)).fetchone() is not None
    fav_cnt = conn.execute("SELECT COUNT(*) FROM reels_favorites WHERE reel_id = ?", (rid,)).fetchone()[0]
    following = conn.execute(
        "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?", (viewer_id, r["author_id"])
    ).fetchone() is not None
    try:
        options = json.loads(r["options_json"] or "{}")
    except Exception:
        options = {}
    author_name = ((author["display_name"] if author else "") or (author["username"] if author else "") or "GetWhet")
    author_username = (author["username"] if author else "") or ""
    author_photo = (author["photo_url"] if author else "") or ""
    author_premium = is_user_premium(author) if author else False
    author_badge = (author["premium_badge_color"] if author else "#3B82F6") or "#3B82F6"
    author_online = is_user_online(author) if author else False
    is_own = int(r["author_id"]) == int(viewer_id)
    return {
        "id": str(rid),
        "authorId": str(r["author_id"]),
        "authorName": author_name,
        "authorUsername": author_username,
        "authorPhotoURL": author_photo,
        "authorIsPremium": author_premium,
        "authorBadgeColor": author_badge,
        "author": {
            "uid": str(r["author_id"]),
            "displayName": author_name,
            "username": author_username,
            "photoURL": author_photo,
            "isOnline": author_online,
            "isFollowing": following,
            "isPremium": author_premium,
            "premiumBadgeColor": author_badge,
        },
        "videoUrl": r["video_url"],
        "coverUrl": r["cover_url"] or "",
        "caption": r["caption"] or "",
        "durationSec": int(r["duration_sec"] or 0),
        "viewsCount": int(r["views_count"] or 0),
        "likesCount": int(r["likes_count"] or 0),
        "commentsCount": int(r["comments_count"] or 0),
        "repostsCount": int(r["reposts_count"] or 0),
        "favoritesCount": int(fav_cnt or 0),
        "isOwn": is_own,
        "canDelete": is_own,
        "isLiked": liked,
        "isReposted": reposted,
        "isFavorited": favorited,
        "liked": liked,
        "reposted": reposted,
        "favorited": favorited,
        "authorFollowing": following,
        "isFollowingAuthor": following,
        "options": options,
        "createdAt": r["created_at"],
    }


def format_channel(conn: sqlite3.Connection, ch: sqlite3.Row, viewer_id: int) -> Dict[str, Any]:
    is_owner = int(ch["owner_id"]) == int(viewer_id)
    mem = conn.execute(
        "SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (ch["id"], viewer_id)
    ).fetchone()
    if is_owner and (mem is None or mem["role"] != "owner"):
        # Auto-heal owner membership so owner can never lose ownership
        conn.execute(
            "INSERT INTO channel_members (channel_id, user_id, role, created_at) VALUES (?, ?, 'owner', ?) "
            "ON CONFLICT(channel_id, user_id) DO UPDATE SET role = 'owner'",
            (ch["id"], viewer_id, iso_now()),
        )
        conn.commit()
        my_role = "owner"
    else:
        my_role = mem["role"] if mem else None
    is_admin = is_owner or my_role == "admin"
    is_subscribed = True if is_owner else (mem is not None)
    kind = ch["kind"] or "channel"
    can_post = True if is_owner else (is_subscribed if kind == "group" else is_admin)
    admins_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM channel_members WHERE channel_id = ? AND role IN ('owner', 'admin')",
            (ch["id"],),
        ).fetchone()[0]
        or 1
    )
    subs_cnt = max(1, int(ch["subscribers_count"] or 1))
    last_post = conn.execute(
        "SELECT text, created_at FROM channel_posts WHERE channel_id = ? AND is_deleted = 0 ORDER BY id DESC LIMIT 1",
        (ch["id"],),
    ).fetchone()
    return {
        "id": str(ch["id"]),
        "ownerId": str(ch["owner_id"]),
        "kind": kind,
        "name": ch["name"],
        "username": ch["username"],
        "isPrivate": bool(ch["is_private"]),
        "inviteToken": ch["invite_token"] if is_admin else None,
        "description": ch["description"] or "",
        "avatarUrl": ch["avatar_url"] or "",
        "subscribersCount": subs_cnt,
        "membersCount": subs_cnt,
        "adminsCount": admins_cnt,
        "isSubscribed": is_subscribed,
        "isOwner": is_owner,
        "isAdmin": is_admin,
        "canPost": can_post,
        "myRole": my_role,
        "lastPostText": last_post["text"] if last_post else "",
        "lastPostAt": last_post["created_at"] if last_post else ch["created_at"],
        "createdAt": ch["created_at"],
    }


PUBLIC_BASE_URL = os.environ.get("GETWHET_PUBLIC_URL", "https://eefa5pk8le.apps.bot-hosting.cloud").rstrip("/")
DEEP_LINK_SCHEME = os.environ.get("GETWHET_DEEP_LINK_SCHEME", "getwhet://start").strip()


def _validate_bot_username(raw: str) -> Tuple[bool, str, str]:
    cleaned = str(raw or "").strip().lstrip("@")
    if not cleaned:
        return False, "", "BOT_USERNAME_EMPTY"
    if len(cleaned) < 5 or len(cleaned) > 32:
        return False, cleaned, "BOT_USERNAME_LENGTH"
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9_]{3,31}$", cleaned) or "__" in cleaned:
        return False, cleaned, "BOT_USERNAME_CHARS"
    low = cleaned.lower()
    if not low.endswith("bot"):
        return False, cleaned, "BOT_USERNAME_MUST_END_WITH_BOT"
    stem = low[:-4] if low.endswith("_bot") else low[:-3]
    if not stem or not re.search(r"[a-z0-9]", stem):
        return False, cleaned, "BOT_USERNAME_STEM"
    return True, cleaned, ""


def _is_safe_webhook_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u:
        return True
    if not u.lower().startswith("https://") or len(u) > 512:
        return False
    return _is_safe_relay_url(u)


def _bot_links(username: str, base_origin: str = "") -> Tuple[str, str]:
    origin = (base_origin or PUBLIC_BASE_URL).rstrip("/")
    q = urllib.parse.urlencode({"bot": username})
    return f"{DEEP_LINK_SCHEME}?{q}", f"{origin}/open?{q}"


def _parse_json_list(raw: Any) -> List[Any]:
    try:
        val = json.loads(raw or "[]")
        return val if isinstance(val, list) else []
    except Exception:
        return []


def format_bot(conn: sqlite3.Connection, row: sqlite3.Row, viewer_id: int = 0, base_origin: str = "") -> Dict[str, Any]:
    is_system = bool(row["is_system"])
    is_owner = (not is_system) and int(row["owner_id"]) == int(viewer_id) and viewer_id > 0
    deep_link, share_url = _bot_links(row["username"], base_origin)
    last_msg = None
    if viewer_id > 0:
        last_msg = conn.execute(
            "SELECT text, created_at FROM bot_messages WHERE bot_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
            (row["id"], viewer_id),
        ).fetchone()
    return {
        "id": str(row["id"]),
        "ownerId": str(row["owner_id"]),
        "name": row["name"],
        "username": row["username"],
        "about": row["about"] or "",
        "description": row["description"] or "",
        "avatarUrl": row["avatar_url"] or "assets/images/avatar-preset-bot.jpg",
        "commands": _parse_json_list(row["commands_json"]),
        "welcomeMessage": row["welcome_message"] or "",
        "isSystem": is_system,
        "isVerified": bool(row["is_verified"]) or is_system,
        "isOwner": is_owner,
        "token": row["token"] if is_owner else None,
        "webhookUrl": row["webhook_url"] if is_owner else None,
        "deepLink": deep_link,
        "shareUrl": share_url,
        "lastMessage": last_msg["text"] if last_msg else (row["about"] or ""),
        "lastMessageAt": last_msg["created_at"] if last_msg else row["updated_at"],
        "createdAt": row["created_at"],
    }


def _format_bot_msg(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "botId": str(row["bot_id"]),
        "userId": str(row["user_id"]),
        "sender": row["sender"],
        "text": row["text"] or "",
        "buttons": _parse_json_list(row["buttons_json"]),
        "createdAt": row["created_at"],
    }


def _insert_bot_message(
    conn: sqlite3.Connection,
    bot_id: int,
    user_id: int,
    sender: str,
    text: str,
    buttons: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    now = iso_now()
    btn_json = json.dumps(buttons or [], ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO bot_messages (bot_id, user_id, sender, text, buttons_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (bot_id, user_id, sender, str(text or "")[:4000], btn_json, now),
    )
    row = conn.execute("SELECT * FROM bot_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _format_bot_msg(row)


def _username_in_use(conn: sqlite3.Connection, username_lower: str) -> bool:
    if conn.execute("SELECT 1 FROM bots WHERE username_lower = ?", (username_lower,)).fetchone():
        return True
    if conn.execute("SELECT 1 FROM users WHERE username_lower = ?", (username_lower,)).fetchone():
        return True
    if conn.execute("SELECT 1 FROM channels WHERE username_lower = ?", (username_lower,)).fetchone():
        return True
    return False


def _create_bot_record(
    conn: sqlite3.Connection,
    owner_id: int,
    name: str,
    raw_username: str,
    about: str = "",
    welcome_message: str = "",
) -> Tuple[Optional[sqlite3.Row], str]:
    clean_name = str(name or "").strip()[:48]
    if len(clean_name) < 2:
        return None, "BOT_NAME_TOO_SHORT"
    ok, clean_user, err = _validate_bot_username(raw_username)
    if not ok:
        return None, err
    low = clean_user.lower()
    if _username_in_use(conn, low):
        return None, "BOT_USERNAME_TAKEN"
    now = iso_now()
    default_cmds = json.dumps(
        [
            {"command": "start", "description": "Запустить бота / Start bot"},
            {"command": "help", "description": "Помощь / Help"},
        ],
        ensure_ascii=False,
    )
    default_welcome = str(welcome_message or "").strip()[:1000] or (
        f"Привет! Я {clean_name} (@{clean_user}).\nНапишите /help, чтобы увидеть доступные команды."
    )
    cur = conn.execute(
        """
        INSERT INTO bots
        (owner_id, name, username, username_lower, about, description, avatar_url,
         token, token_hash, commands_json, welcome_message, webhook_url,
         is_system, is_verified, is_active, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'assets/images/avatar-preset-bot.jpg',
                '', '', ?, ?, '', 0, 0, 1, ?, ?)
        """,
        (
            owner_id,
            clean_name,
            clean_user,
            low,
            str(about or "").strip()[:180],
            str(about or "").strip()[:500],
            default_cmds,
            default_welcome,
            now,
            now,
        ),
    )
    bot_id = int(cur.lastrowid)
    token = f"{bot_id}:{secrets.token_urlsafe(24)}"
    conn.execute(
        "UPDATE bots SET token = ?, token_hash = ? WHERE id = ?",
        (token, sha256_hex(token), bot_id),
    )
    conn.commit()
    return conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone(), ""


def _set_wizard(conn: sqlite3.Connection, uid: int, step: str, draft: Dict[str, Any]) -> None:
    now = iso_now()
    if not step:
        conn.execute("DELETE FROM bot_wizard_state WHERE user_id = ?", (uid,))
    else:
        conn.execute(
            """
            INSERT INTO bot_wizard_state (user_id, step, draft_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET step = excluded.step, draft_json = excluded.draft_json, updated_at = excluded.updated_at
            """,
            (uid, step, json.dumps(draft, ensure_ascii=False), now),
        )


def _handle_remasterbot_message(
    conn: sqlite3.Connection,
    bot_row: sqlite3.Row,
    uid: int,
    raw_text: str,
    base_origin: str = "",
) -> Tuple[str, List[Dict[str, Any]]]:
    text = str(raw_text or "").strip()
    low = text.lower()
    wiz = conn.execute("SELECT * FROM bot_wizard_state WHERE user_id = ?", (uid,)).fetchone()
    step = wiz["step"] if wiz else ""
    try:
        draft = json.loads(wiz["draft_json"] or "{}") if wiz else {}
    except Exception:
        draft = {}

    base_buttons = [
        {"label": "+ Создать бота", "command": "/newbot"},
        {"label": "Мои боты", "command": "/mybots"},
        {"label": "Помощь", "command": "/help"},
    ]

    if low.startswith("/cancel"):
        _set_wizard(conn, uid, "", {})
        return "Действие отменено. Выберите команду ниже.", base_buttons

    if low.startswith("/start") or low.startswith("/help"):
        _set_wizard(conn, uid, "", {})
        return (
            "🤖 RemasterBot — официальный конструктор ботов GetWhet.\n\n"
            "Команды:\n"
            "/newbot — создать нового бота (@username_bot или @usernamebot)\n"
            "/mybots — список ваших ботов, токены и ссылки\n"
            "/token @bot — показать API-токен бота\n"
            "/regen @bot — перевыпустить API-токен\n"
            "/setabout @bot <текст> — изменить описание\n"
            "/setwelcome @bot <текст> — изменить приветствие\n"
            "/deletebot @bot — удалить бота\n"
            "/cancel — отменить текущий шаг",
            base_buttons,
        )

    if low.startswith("/newbot"):
        _set_wizard(conn, uid, "await_name", {})
        return (
            "Отлично! Создаём нового бота.\n\n"
            "Шаг 1 из 2: напишите имя вашего бота (например, «Помощник магазина» или «News Digest»).",
            [{"label": "Отмена", "command": "/cancel"}],
        )

    if low.startswith("/mybots"):
        _set_wizard(conn, uid, "", {})
        rows = conn.execute(
            "SELECT * FROM bots WHERE owner_id = ? AND is_system = 0 ORDER BY id DESC LIMIT 25",
            (uid,),
        ).fetchall()
        if not rows:
            return (
                "У вас пока нет созданных ботов. Нажмите «+ Создать бота» или отправьте /newbot.",
                [{"label": "+ Создать бота", "command": "/newbot"}],
            )
        lines = ["Ваши боты в GetWhet:"]
        btns: List[Dict[str, Any]] = []
        for r in rows:
            dlink, slink = _bot_links(r["username"], base_origin)
            lines.append(f"• {r['name']} — @{r['username']}\n  Ссылка: {slink}\n  App: {dlink}")
            btns.append({"label": f"Открыть @{r['username']}", "openBot": r["username"]})
            btns.append({"label": f"Токен @{r['username']}", "command": f"/token @{r['username']}"})
        btns.append({"label": "+ Создать ещё", "command": "/newbot"})
        return "\n\n".join(lines), btns[:12]

    if low.startswith("/token") or low.startswith("/regen"):
        is_regen = low.startswith("/regen")
        parts = text.split(None, 1)
        if len(parts) < 2:
            return "Укажите юзернейм бота, например: /token @myhelper_bot", [{"label": "Мои боты", "command": "/mybots"}]
        uname = parts[1].strip().lstrip("@").lower()
        target = conn.execute(
            "SELECT * FROM bots WHERE username_lower = ? AND owner_id = ? AND is_system = 0",
            (uname, uid),
        ).fetchone()
        if not target:
            return f"Бот @{uname} не найден среди ваших ботов.", [{"label": "Мои боты", "command": "/mybots"}]
        token = target["token"]
        if is_regen:
            token = f"{target['id']}:{secrets.token_urlsafe(24)}"
            conn.execute(
                "UPDATE bots SET token = ?, token_hash = ?, updated_at = ? WHERE id = ?",
                (token, sha256_hex(token), iso_now(), target["id"]),
            )
            conn.commit()
        dlink, slink = _bot_links(target["username"], base_origin)
        origin = (base_origin or PUBLIC_BASE_URL).rstrip("/")
        prefix = "Новый API-токен перевыпущен" if is_regen else "API-токен вашего бота"
        return (
            f"🔑 {prefix} для @{target['username']}:\n\n"
            f"{token}\n\n"
            f"Bot HTTP API:\n{origin}/bot{token}/getMe\n"
            f"Ссылка для входа: {slink}\n"
            f"Deep Link: {dlink}",
            [
                {"label": f"Открыть @{target['username']}", "openBot": target["username"]},
                {"label": "Перевыпустить токен", "command": f"/regen @{target['username']}"},
                {"label": "Мои боты", "command": "/mybots"},
            ],
        )

    if low.startswith("/setabout") or low.startswith("/setwelcome"):
        is_welcome = low.startswith("/setwelcome")
        parts = text.split(None, 2)
        if len(parts) < 3:
            cmd = "/setwelcome" if is_welcome else "/setabout"
            return f"Формат: {cmd} @my_bot Новый текст", [{"label": "Мои боты", "command": "/mybots"}]
        uname = parts[1].strip().lstrip("@").lower()
        val = parts[2].strip()
        target = conn.execute(
            "SELECT * FROM bots WHERE username_lower = ? AND owner_id = ? AND is_system = 0",
            (uname, uid),
        ).fetchone()
        if not target:
            return f"Бот @{uname} не найден среди ваших ботов.", [{"label": "Мои боты", "command": "/mybots"}]
        col = "welcome_message" if is_welcome else "about"
        conn.execute(
            f"UPDATE bots SET {col} = ?, updated_at = ? WHERE id = ?",
            (val[:1000 if is_welcome else 180], iso_now(), target["id"]),
        )
        conn.commit()
        label = "Приветствие" if is_welcome else "Описание"
        return (
            f"✅ {label} для @{target['username']} обновлено.",
            [{"label": f"Открыть @{target['username']}", "openBot": target["username"]}],
        )

    if low.startswith("/deletebot"):
        parts = text.split(None, 1)
        if len(parts) < 2:
            return "Укажите юзернейм бота: /deletebot @myhelper_bot", [{"label": "Мои боты", "command": "/mybots"}]
        uname = parts[1].strip().lstrip("@").lower()
        target = conn.execute(
            "SELECT * FROM bots WHERE username_lower = ? AND owner_id = ? AND is_system = 0",
            (uname, uid),
        ).fetchone()
        if not target:
            return f"Бот @{uname} не найден среди ваших ботов.", [{"label": "Мои боты", "command": "/mybots"}]
        conn.execute("DELETE FROM bot_messages WHERE bot_id = ?", (target["id"],))
        conn.execute("DELETE FROM bots WHERE id = ?", (target["id"],))
        conn.commit()
        return f"🗑 Бот @{target['username']} удалён.", base_buttons

    # Wizard flow
    if step == "await_name":
        if text.startswith("/"):
            return "Пожалуйста, введите обычное имя бота (без «/») или отправьте /cancel.", [{"label": "Отмена", "command": "/cancel"}]
        clean_name = text[:48]
        if len(clean_name) < 2:
            return "Имя слишком короткое (минимум 2 символа). Попробуйте ещё раз.", [{"label": "Отмена", "command": "/cancel"}]
        _set_wizard(conn, uid, "await_username", {"name": clean_name})
        return (
            f"Отлично, имя бота: «{clean_name}».\n\n"
            "Шаг 2 из 2: придумайте username для бота.\n"
            "Юзернейм должен быть на латинице (5–32 символа) и обязательно заканчиваться на bot или _bot.\n"
            "Примеры: helper_bot, shopassistantbot, music_news_bot",
            [{"label": "Отмена", "command": "/cancel"}],
        )

    if step == "await_username":
        if text.startswith("/"):
            return "Введите юзернейм бота (например, myhelper_bot) или нажмите Отмена.", [{"label": "Отмена", "command": "/cancel"}]
        bot_name = str(draft.get("name") or "My Bot")
        created, err = _create_bot_record(conn, uid, bot_name, text)
        if not created:
            err_hints = {
                "BOT_USERNAME_MUST_END_WITH_BOT": "Юзернейм бота обязательно должен заканчиваться на «bot» или «_bot» (например, username_bot или usernamebot).",
                "BOT_USERNAME_LENGTH": "Длина юзернейма должна быть от 5 до 32 символов (например, my_helper_bot).",
                "BOT_USERNAME_CHARS": "Разрешены только латинские буквы, цифры и одиночное подчёркивание «_», начинаться нужно с буквы.",
                "BOT_USERNAME_STEM": "Добавьте название перед «bot» или «_bot», например: helper_bot.",
                "BOT_USERNAME_TAKEN": "Этот юзернейм уже занят. Попробуйте другой вариант, заканчивающийся на _bot или bot.",
            }
            return (
                f"⚠️ {err_hints.get(err, 'Некорректный юзернейм бота.')}\nПопробуйте ввести другой юзернейм:",
                [{"label": "Отмена", "command": "/cancel"}],
            )
        _set_wizard(conn, uid, "", {})
        dlink, slink = _bot_links(created["username"], base_origin)
        origin = (base_origin or PUBLIC_BASE_URL).rstrip("/")
        return (
            f"🎉 Готово! Бот «{created['name']}» успешно создан.\n\n"
            f"Юзернейм: @{created['username']}\n"
            f"Ссылка для друзей и Telegram: {slink}\n"
            f"Прямая ссылка в GetWhet: {dlink}\n\n"
            f"🔑 API-токен (храните в секрете):\n{created['token']}\n\n"
            f"HTTP API: {origin}/bot{created['token']}/getMe",
            [
                {"label": f"Открыть @{created['username']}", "openBot": created["username"]},
                {"label": "Мои боты", "command": "/mybots"},
                {"label": "+ Создать ещё", "command": "/newbot"},
            ],
        )

    return (
        "Выберите команду для работы с ботами или нажмите /newbot, чтобы создать своего бота.",
        base_buttons,
    )


def _handle_user_bot_message(
    conn: sqlite3.Connection,
    bot_row: sqlite3.Row,
    uid: int,
    raw_text: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    text = str(raw_text or "").strip()
    low = text.lower()
    cmds = _parse_json_list(bot_row["commands_json"])
    quick_btns = [{"label": f"/{c.get('command', 'start')}", "command": f"/{c.get('command', 'start')}"} for c in cmds[:4] if isinstance(c, dict) and c.get("command")]
    if not quick_btns:
        quick_btns = [{"label": "/start", "command": "/start"}, {"label": "/help", "command": "/help"}]

    if low.startswith("/start"):
        parts = text.split(None, 1)
        param = parts[1].strip() if len(parts) > 1 else ""
        welcome = bot_row["welcome_message"] or f"Привет! Я {bot_row['name']} (@{bot_row['username']})."
        if param:
            return f"{welcome}\n\nПараметр запуска: {param}", quick_btns
        return welcome, quick_btns

    if low.startswith("/help"):
        lines = [f"Команды @{bot_row['username']}:"]
        for c in cmds:
            if isinstance(c, dict) and c.get("command"):
                lines.append(f"/{c['command']} — {c.get('description') or ''}")
        if len(lines) == 1:
            lines.append("/start — Запустить бота")
        return "\n".join(lines), quick_btns

    return (
        f"@{bot_row['username']} получил ваше сообщение: «{text[:240]}».\n"
        f"Используйте /help для списка команд.",
        quick_btns,
    )


def _resolve_public_entity(
    conn: sqlite3.Connection,
    kind_hint: str,
    value: str,
    start_param: str = "",
    base_origin: str = "",
) -> Optional[Dict[str, Any]]:
    clean = str(value or "").strip().lstrip("@")
    if not clean:
        return None
    low = clean.lower()
    origin = (base_origin or PUBLIC_BASE_URL).rstrip("/")

    if kind_hint == "invite":
        ch = conn.execute("SELECT * FROM channels WHERE invite_token = ?", (clean,)).fetchone()
        if not ch:
            return None
        q = urllib.parse.urlencode({"invite": clean})
        return {
            "type": ch["kind"] or "channel",
            "title": ch["name"],
            "username": ch["username"],
            "subtitle": ch["description"] or ("Закрытая группа GetWhet" if ch["kind"] == "group" else "Закрытый канал GetWhet"),
            "avatarUrl": ch["avatar_url"] or "",
            "membersCount": max(1, int(ch["subscribers_count"] or 1)),
            "deepLink": f"{DEEP_LINK_SCHEME}?{q}",
            "shareUrl": f"{origin}/open?{q}",
        }

    if kind_hint in ("bot", "auto"):
        bot = conn.execute("SELECT * FROM bots WHERE username_lower = ? AND is_active = 1", (low,)).fetchone()
        if bot:
            params: Dict[str, str] = {"bot": bot["username"]}
            if start_param:
                params["start"] = start_param[:64]
            q = urllib.parse.urlencode(params)
            return {
                "type": "bot",
                "title": bot["name"],
                "username": bot["username"],
                "subtitle": bot["about"] or "Бот в GetWhet",
                "avatarUrl": bot["avatar_url"] or "",
                "isVerified": bool(bot["is_verified"] or bot["is_system"]),
                "deepLink": f"{DEEP_LINK_SCHEME}?{q}",
                "shareUrl": f"{origin}/open?{q}",
            }

    if kind_hint in ("channel", "group", "auto"):
        ch = conn.execute("SELECT * FROM channels WHERE username_lower = ? AND is_private = 0", (low,)).fetchone()
        if ch:
            q = urllib.parse.urlencode({"c": ch["username"]})
            return {
                "type": ch["kind"] or "channel",
                "title": ch["name"],
                "username": ch["username"],
                "subtitle": ch["description"] or ("Группа в GetWhet" if ch["kind"] == "group" else "Канал в GetWhet"),
                "avatarUrl": ch["avatar_url"] or "",
                "membersCount": max(1, int(ch["subscribers_count"] or 1)),
                "deepLink": f"{DEEP_LINK_SCHEME}?{q}",
                "shareUrl": f"{origin}/open?{q}",
            }

    if kind_hint in ("user", "auto"):
        u = conn.execute(
            "SELECT id, display_name, username, bio, photo_url, is_premium FROM users WHERE username_lower = ? AND is_banned = 0",
            (low,),
        ).fetchone()
        if u:
            q = urllib.parse.urlencode({"u": u["username"]})
            return {
                "type": "user",
                "title": u["display_name"] or u["username"],
                "username": u["username"],
                "subtitle": u["bio"] or "Пользователь GetWhet",
                "avatarUrl": u["photo_url"] or "",
                "isVerified": bool(u["is_premium"]),
                "deepLink": f"{DEEP_LINK_SCHEME}?{q}",
                "shareUrl": f"{origin}/open?{q}",
            }

    return None


def _render_open_html(entity: Optional[Dict[str, Any]], fallback_deep_link: str) -> bytes:
    title = entity["title"] if entity else "GetWhet Messenger"
    uname = f"@{entity['username']}" if (entity and entity.get("username")) else "GetWhet 2.6"
    subtitle = entity["subtitle"] if entity else "Откройте ссылку в приложении GetWhet."
    kind_labels = {
        "bot": "BOT · GetWhet Bot",
        "channel": "CHANNEL · GetWhet",
        "group": "GROUP · GetWhet",
        "user": "CHAT · GetWhet",
    }
    badge = kind_labels.get(entity["type"], "GETWHET LINK") if entity else "GETWHET LINK"
    deep_link = entity["deepLink"] if entity else fallback_deep_link
    if not deep_link.lower().startswith("getwhet://"):
        deep_link = DEEP_LINK_SCHEME
    safe_title = html_lib.escape(title)
    safe_uname = html_lib.escape(uname)
    safe_sub = html_lib.escape(subtitle)
    safe_badge = html_lib.escape(badge)
    safe_dl = html_lib.escape(deep_link, quote=True)
    safe_dl_js = json.dumps(deep_link)
    initial = html_lib.escape((title[:1] or "G").upper())

    doc = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>{safe_title} ({safe_uname}) — GetWhet</title>
  <meta name="description" content="{safe_sub}">
  <meta property="og:title" content="{safe_title} ({safe_uname}) — GetWhet">
  <meta property="og:description" content="{safe_sub}">
  <meta property="og:type" content="website">
  <style>
    :root {{ color-scheme: dark; }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      min-height: 100vh; display: grid; place-items: center; padding: 24px;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at 20% 0%, #1c2440 0%, #090c14 55%, #05070c 100%);
      color: #f5f7fb;
    }}
    .card {{
      width: 100%; max-width: 420px; padding: 32px 26px; border-radius: 26px;
      background: rgba(20, 24, 36, 0.88); border: 1px solid rgba(255,255,255,0.1);
      box-shadow: 0 24px 64px rgba(0,0,0,0.48); text-align: center; backdrop-filter: blur(18px);
    }}
    .avatar {{
      width: 84px; height: 84px; margin: 0 auto 16px; border-radius: 26px;
      background: linear-gradient(135deg, #2b7fff 0%, #6366f1 100%);
      display: grid; place-items: center; font-size: 34px; font-weight: 700; color: #fff;
      box-shadow: 0 12px 30px rgba(43,127,255,0.34);
    }}
    .badge {{
      display: inline-block; padding: 4px 10px; border-radius: 8px; margin-bottom: 10px;
      font-size: 11px; font-weight: 700; letter-spacing: 0.06em;
      background: rgba(59,130,246,0.16); color: #7cc0ff; border: 1px solid rgba(59,130,246,0.28);
    }}
    h1 {{ font-size: 24px; font-weight: 700; letter-spacing: -0.02em; margin-bottom: 4px; }}
    .handle {{ font-size: 15px; color: #7cc0ff; margin-bottom: 12px; }}
    .sub {{ font-size: 14px; line-height: 1.5; color: #a7b1c6; margin-bottom: 24px; word-break: break-word; }}
    .btn {{
      display: block; width: 100%; padding: 14px 18px; border-radius: 14px; border: 0;
      font-size: 16px; font-weight: 600; text-decoration: none; cursor: pointer;
      background: linear-gradient(135deg, #0a84ff, #2563eb); color: #fff;
      box-shadow: 0 10px 24px rgba(10,132,255,0.35); margin-bottom: 10px;
    }}
    .btn-sec {{
      display: block; width: 100%; padding: 12px 16px; border-radius: 14px;
      border: 1px solid rgba(255,255,255,0.12); background: rgba(255,255,255,0.05);
      color: #d7deed; font-size: 14px; font-weight: 600; cursor: pointer;
    }}
    .code {{
      margin-top: 16px; padding: 10px 12px; border-radius: 12px;
      background: rgba(0,0,0,0.35); border: 1px solid rgba(255,255,255,0.07);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
      color: #93a1be; word-break: break-all;
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="avatar">{initial}</div>
    <div class="badge">{safe_badge}</div>
    <h1>{safe_title}</h1>
    <div class="handle">{safe_uname}</div>
    <p class="sub">{safe_sub}</p>
    <a class="btn" id="open-btn" href="{safe_dl}">Открыть в GetWhet / Open in GetWhet</a>
    <button class="btn-sec" id="copy-btn" type="button">Скопировать ссылку / Copy link</button>
    <div class="code">{safe_dl}</div>
  </main>
  <script>
    (function() {{
      var deepLink = {safe_dl_js};
      var isMobile = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent || "");
      if (isMobile) {{
        setTimeout(function() {{ window.location.href = deepLink; }}, 220);
      }}
      var copyBtn = document.getElementById("copy-btn");
      if (copyBtn) {{
        copyBtn.addEventListener("click", function() {{
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            navigator.clipboard.writeText(window.location.href).then(function() {{
              copyBtn.textContent = "Ссылка скопирована / Copied!";
            }}).catch(function() {{}});
          }}
        }});
      }}
    }})();
  </script>
</body>
</html>"""
    return doc.encode("utf-8")


class GetWhetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("QUIET_LOGS", "0") != "1":
            super().log_message(fmt, *args)

    def _allowed_origin(self) -> Tuple[Optional[str], bool]:
        """Return (origin, allow_credentials). Never uses wildcard '*'."""
        raw_origin = (self.headers.get("Origin") or "").strip()
        if not raw_origin:
            return None, False
        # Do NOT strip trailing slashes from file:// (rstrip("/") turns "file://" into "file:")
        normalized = raw_origin.rstrip("/") if raw_origin.lower().startswith(("http://", "https://")) else raw_origin
        if normalized in RAW_ORIGINS:
            return raw_origin, True
        if ALLOW_MOBILE_WEBVIEW:
            if raw_origin in MOBILE_WEBVIEW_ORIGINS or normalized in MOBILE_WEBVIEW_ORIGINS:
                return raw_origin, False
            if re.match(
                r"^("
                r"file://.*"
                r"|(capacitor|ionic|app|android-app|appmint|webview|content|hybrid|freewebtoapk|webtoapk)://[a-z0-9._:/-]+"
                r"|https?://(localhost|127\.0\.0\.1|0\.0\.0\.0)(:\d+)?"
                r"|https?://([a-z0-9-]+\.)*(getwhet\.com|androidplatform\.net|appassets\.androidplatform\.net|appmint\.[a-z]+|freewebtoapk\.[a-z]+|webtoapk\.[a-z]+|bot-hosting\.net|bot-hosting\.cloud|xsph\.ru|netlify\.app|vercel\.app|github\.io|local|localhost|internal)(:\d+)?"
                r"|https?://[a-z0-9-]+(:\d+)?"
                r")$",
                normalized,
                re.IGNORECASE,
            ):
                return raw_origin, False
        return None, False

    def _send_cors_headers(self) -> None:
        origin, allow_creds = self._allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS, HEAD")
            base_headers = "Content-Type, Accept, Authorization, X-Device-Token, X-CSRF-Token, Cache-Control, Pragma, X-Requested-With"
            req_headers = (self.headers.get("Access-Control-Request-Headers") or "").strip()
            if req_headers and re.match(r"^[A-Za-z0-9_, -]{1,256}$", req_headers):
                allow_headers = f"{base_headers}, {req_headers}"
            else:
                allow_headers = base_headers
            self.send_header("Access-Control-Allow-Headers", allow_headers)
            self.send_header("Access-Control-Max-Age", "86400")
            # Emit Allow-Credentials only for explicitly configured web origins, never for null/WebView
            if allow_creds and origin != "null":
                self.send_header("Access-Control-Allow-Credentials", "true")

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _ok(self, data: Any = None) -> None:
        self._send_json(200, {"success": True, "data": data if data is not None else {}})

    def _err(self, status: int, code: str, extra: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {"success": False, "error": code}
        if extra:
            payload.update(extra)
        self._send_json(status, payload)

    def _extract_device_token(self) -> str:
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (self.headers.get("X-Device-Token") or "").strip()

    def _authenticate(self, conn: sqlite3.Connection) -> Tuple[Optional[sqlite3.Row], Optional[sqlite3.Row]]:
        token = self._extract_device_token()
        if not token or len(token) < 16:
            return None, None
        token_hash = sha256_hex(token)
        sess = conn.execute(
            "SELECT * FROM user_sessions WHERE session_token_hash = ?", (token_hash,)
        ).fetchone()
        if not sess:
            return None, None
        exp = parse_iso(sess["expires_at"])
        if exp and exp < utc_now():
            conn.execute("DELETE FROM user_sessions WHERE id = ?", (sess["id"],))
            conn.commit()
            return None, None
        user = conn.execute("SELECT * FROM users WHERE id = ?", (sess["user_id"],)).fetchone()
        if not user or int(user["is_banned"] or 0):
            return None, None
        now = iso_now()
        conn.execute("UPDATE user_sessions SET last_active_at = ? WHERE id = ?", (now, sess["id"]))
        conn.execute("UPDATE users SET is_online = 1, last_seen = ? WHERE id = ?", (now, user["id"]))
        conn.commit()
        return user, sess

    def do_OPTIONS(self) -> None:
        self.close_connection = True
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        self.close_connection = True
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/uploads/"):
            return self._serve_upload(parsed.path[len("/uploads/") :], head_only=True)
        if parsed.path in ("/api/index.php", "/api", "/api/"):
            qs = urllib.parse.parse_qs(parsed.query)
            if (qs.get("action") or [""])[0] == "media":
                rel = (qs.get("file") or [""])[0]
                if rel.startswith("/uploads/"):
                    rel = rel[len("/uploads/"):]
                elif rel.startswith("uploads/"):
                    rel = rel[len("uploads/"):]
                return self._serve_upload(rel, head_only=True)
        if parsed.path in ("/health", "/"):
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self._send_cors_headers()
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/health" or path == "/":
            mode = _mail_mode()
            return self._ok({
                "service": "GetWhet Python API",
                "version": "2.6",
                "status": "ok",
                "port": PORT,
                "mailConfigured": mode != "unconfigured",
                "mailMode": mode,
                "time": iso_now(),
            })

        if path.startswith("/uploads/"):
            return self._serve_upload(path[len("/uploads/") :], head_only=False)

        # Universal deep-link web launcher: /open, /open.html, /@username, /bot/name, /c/name, /u/name, /join/token
        if (
            path in ("/open", "/open.html")
            or path.startswith("/@")
            or path.startswith("/bot/")
            or path.startswith("/c/")
            or path.startswith("/u/")
            or path.startswith("/join/")
        ):
            return self._handle_open_page(parsed)

        # Telegram-style Bot HTTP API (GET): /bot<token>/getMe | /bot<token>/getUpdates
        bot_api_match = re.match(r"^/bot([^/]+)/([a-zA-Z0-9_]+)$", path)
        if bot_api_match:
            qs = urllib.parse.parse_qs(parsed.query)
            flat_qs = {k: (v[0] if v else "") for k, v in qs.items()}
            return self._handle_bot_http_api(bot_api_match.group(1), bot_api_match.group(2), flat_qs)

        if path in ("/api/index.php", "/api", "/api/"):
            qs = urllib.parse.parse_qs(parsed.query)
            action = (qs.get("action") or [""])[0]
            if action == "health":
                mode = _mail_mode()
                return self._ok({
                    "service": "GetWhet Python API",
                    "version": "2.6",
                    "status": "ok",
                    "mailConfigured": mode != "unconfigured",
                    "mailMode": mode,
                    "time": iso_now(),
                })
            if action == "public_catalog":
                return self._handle_public_catalog()
            if action == "public_resolve":
                return self._handle_public_resolve(qs)
            if action == "bootstrap":
                return self._handle_bootstrap()
            if action == "media":
                rel = (qs.get("file") or [""])[0]
                if rel.startswith("/uploads/"):
                    rel = rel[len("/uploads/"):]
                elif rel.startswith("uploads/"):
                    rel = rel[len("uploads/"):]
                return self._serve_upload(rel, head_only=False)
            return self._err(400, "UNKNOWN_ACTION")

        self._err(404, "NOT_FOUND")

    def _request_origin_url(self) -> str:
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip()
        proto = (self.headers.get("X-Forwarded-Proto") or "https").strip().split(",")[0]
        if host and re.match(r"^[a-zA-Z0-9.:-]+$", host):
            scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else proto
            return f"{scheme}://{host}"
        return PUBLIC_BASE_URL

    def _extract_public_target(self, parsed: urllib.parse.ParseResult) -> Tuple[str, str, str]:
        qs = urllib.parse.parse_qs(parsed.query)
        start_param = str((qs.get("start") or [""])[0] or "").strip()[:64]
        if (qs.get("invite") or qs.get("join") or [""])[0]:
            return "invite", str((qs.get("invite") or qs.get("join"))[0]).strip(), ""
        if (qs.get("bot") or qs.get("b") or [""])[0]:
            return "bot", str((qs.get("bot") or qs.get("b"))[0]).strip(), start_param
        if (qs.get("c") or qs.get("channel") or qs.get("group") or [""])[0]:
            return "channel", str((qs.get("c") or qs.get("channel") or qs.get("group"))[0]).strip(), ""
        if (qs.get("u") or qs.get("user") or [""])[0]:
            return "user", str((qs.get("u") or qs.get("user"))[0]).strip(), start_param
        if (qs.get("open") or qs.get("target") or [""])[0]:
            return "auto", str((qs.get("open") or qs.get("target"))[0]).strip(), start_param
        p = urllib.parse.unquote(parsed.path)
        if p.startswith("/@"):
            return "auto", p[2:].split("/", 1)[0], start_param
        if p.startswith("/bot/"):
            return "bot", p[5:].split("/", 1)[0], start_param
        if p.startswith("/c/"):
            return "channel", p[3:].split("/", 1)[0], ""
        if p.startswith("/u/"):
            return "user", p[3:].split("/", 1)[0], start_param
        if p.startswith("/join/"):
            return "invite", p[6:].split("/", 1)[0], ""
        return "auto", "", start_param

    def _handle_public_resolve(self, qs: Dict[str, List[str]]) -> None:
        fake_parsed = urllib.parse.urlparse("/open?" + urllib.parse.urlencode({k: v[0] for k, v in qs.items() if v}))
        kind_hint, value, start_param = self._extract_public_target(fake_parsed)
        if not value:
            return self._err(400, "MISSING_TARGET")
        with DB_LOCK:
            conn = get_db()
            try:
                entity = _resolve_public_entity(conn, kind_hint, value, start_param, self._request_origin_url())
                if not entity:
                    return self._err(404, "LINK_TARGET_NOT_FOUND")
                return self._ok(entity)
            finally:
                conn.close()

    def _handle_open_page(self, parsed: urllib.parse.ParseResult) -> None:
        kind_hint, value, start_param = self._extract_public_target(parsed)
        base_origin = self._request_origin_url()
        entity = None
        if value:
            with DB_LOCK:
                conn = get_db()
                try:
                    entity = _resolve_public_entity(conn, kind_hint, value, start_param, base_origin)
                finally:
                    conn.close()
        fallback_q = parsed.query
        if not fallback_q and value:
            key = {"invite": "invite", "bot": "bot", "channel": "c", "user": "u"}.get(kind_hint, "open")
            qp = {key: value.lstrip("@")}
            if start_param:
                qp["start"] = start_param
            fallback_q = urllib.parse.urlencode(qp)
        fallback_dl = f"{DEEP_LINK_SCHEME}?{fallback_q}" if fallback_q else DEEP_LINK_SCHEME
        raw = _render_open_html(entity, fallback_dl)
        self.close_connection = True
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle_bot_http_api(self, token: str, method: str, params: Dict[str, Any]) -> None:
        clean_tok = str(token or "").strip()
        if not clean_tok or ":" not in clean_tok:
            return self._send_json(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        with DB_LOCK:
            conn = get_db()
            try:
                bot = conn.execute(
                    "SELECT * FROM bots WHERE token_hash = ? AND is_active = 1 AND is_system = 0",
                    (sha256_hex(clean_tok),),
                ).fetchone()
                if not bot or not hmac.compare_digest(str(bot["token"] or ""), clean_tok):
                    return self._send_json(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                m_low = method.lower()
                if m_low == "getme":
                    return self._send_json(
                        200,
                        {
                            "ok": True,
                            "result": {
                                "id": int(bot["id"]),
                                "is_bot": True,
                                "first_name": bot["name"],
                                "username": bot["username"],
                                "about": bot["about"] or "",
                            },
                        },
                    )
                if m_low == "getupdates":
                    offset = int(params.get("offset") or 0)
                    limit = max(1, min(100, int(params.get("limit") or 50)))
                    rows = conn.execute(
                        "SELECT * FROM bot_messages WHERE bot_id = ? AND sender = 'user' AND id >= ? ORDER BY id ASC LIMIT ?",
                        (bot["id"], offset, limit),
                    ).fetchall()
                    updates = [
                        {
                            "update_id": int(r["id"]),
                            "message": {
                                "message_id": int(r["id"]),
                                "from": {"id": int(r["user_id"])},
                                "chat": {"id": int(r["user_id"]), "type": "private"},
                                "text": r["text"] or "",
                                "date": r["created_at"],
                            },
                        }
                        for r in rows
                    ]
                    return self._send_json(200, {"ok": True, "result": updates})
                if m_low == "sendmessage":
                    chat_id = int(params.get("chat_id") or 0)
                    text = str(params.get("text") or "").strip()
                    if chat_id <= 0 or not text:
                        return self._send_json(400, {"ok": False, "error_code": 400, "description": "chat_id and text are required"})
                    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (chat_id,)).fetchone():
                        return self._send_json(404, {"ok": False, "error_code": 404, "description": "chat not found"})
                    msg = _insert_bot_message(conn, int(bot["id"]), chat_id, "bot", text)
                    conn.commit()
                    return self._send_json(200, {"ok": True, "result": msg})
                return self._send_json(404, {"ok": False, "error_code": 404, "description": f"Unknown method {method}"})
            finally:
                conn.close()

    def _handle_public_catalog(self) -> None:
        with DB_LOCK:
            conn = get_db()
            try:
                minted_rows = conn.execute(
                    "SELECT item_key, COUNT(*) AS cnt FROM user_collectibles WHERE kind = 'nft' GROUP BY item_key"
                ).fetchall()
                minted_map = {r["item_key"]: int(r["cnt"] or 0) for r in minted_rows}
                nfts = {}
                for key, cfg in NFT_CATALOG_SERVER.items():
                    supply = int(cfg["supply"])
                    minted = minted_map.get(key, 0)
                    remaining = max(0, supply - minted)
                    nfts[key] = {
                        "supply": supply,
                        "minted": minted,
                        "remaining": remaining,
                        "soldOut": remaining <= 0,
                        "stars": int(cfg["stars"]),
                    }
                gifts = {key: {"stars": int(cfg["stars"])} for key, cfg in GIFT_CATALOG_SERVER.items()}
                star_packs = [
                    {"id": pid, "stars": int(p["stars"]), "priceRub": int(p["priceRub"])}
                    for pid, p in STAR_PACKS_SERVER.items()
                ]
                return self._ok({
                    "version": "2.6",
                    "nfts": nfts,
                    "gifts": gifts,
                    "starPacks": star_packs,
                })
            finally:
                conn.close()

    def _serve_upload(self, rel_name: str, head_only: bool = False) -> None:
        clean = os.path.basename(urllib.parse.unquote(rel_name))
        if not clean or clean != urllib.parse.unquote(rel_name) or ".." in rel_name or "/" in rel_name or "\\" in rel_name:
            return self._err(403, "FORBIDDEN")
        target = (UPLOAD_DIR / clean).resolve()
        if not str(target).startswith(str(UPLOAD_DIR) + os.sep) or not target.is_file():
            return self._err(404, "NOT_FOUND")

        ext_mime = {
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".3gp": "video/mp4",
            ".mov": "video/mp4",
            ".webm": "video/webm",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".wav": "audio/wav",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".pdf": "application/pdf",
        }
        mime = ext_mime.get(target.suffix.lower()) or (mimetypes.guess_type(str(target))[0]) or "application/octet-stream"
        total_size = target.stat().st_size
        range_hdr = (self.headers.get("Range") or "").strip()
        start = 0
        end = max(0, total_size - 1)
        is_partial = False

        if range_hdr.startswith("bytes=") and total_size > 0:
            spec = range_hdr[len("bytes="):].split(",")[0].strip()
            if "-" in spec:
                s_part, e_part = spec.split("-", 1)
                try:
                    if s_part == "" and e_part:
                        suffix = int(e_part)
                        start = max(0, total_size - suffix)
                        end = total_size - 1
                    else:
                        start = max(0, int(s_part))
                        end = min(total_size - 1, int(e_part)) if e_part else (total_size - 1)
                    if start > end or start >= total_size:
                        self.close_connection = True
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total_size}")
                        self.send_header("Access-Control-Allow-Origin", "*")
                        self.send_header("Connection", "close")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    is_partial = True
                except ValueError:
                    is_partial = False

        chunk_len = (end - start + 1) if total_size > 0 else 0
        self.close_connection = True
        self.send_response(206 if is_partial else 200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        if is_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.send_header("Content-Length", str(chunk_len))
        self.end_headers()
        if head_only or chunk_len == 0:
            return
        try:
            with target.open("rb") as fh:
                fh.seek(start)
                remaining = chunk_len
                while remaining > 0:
                    buf = fh.read(min(65536, remaining))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remaining -= len(buf)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_bootstrap(self) -> None:
        with DB_LOCK:
            conn = get_db()
            try:
                user, _ = self._authenticate(conn)
                csrf = make_csrf_token(str(user["id"]) if user else "guest")
                payload: Dict[str, Any] = {
                    "csrf": csrf,
                    "user": None,
                    "profile": None,
                    "limits": {
                        "upload_max_filesize": f"{MAX_UPLOAD_BYTES // (1024 * 1024)}M",
                        "post_max_size": f"{(MAX_UPLOAD_BYTES // (1024 * 1024)) + 10}M",
                        "effective_max_bytes": MAX_UPLOAD_BYTES,
                    },
                }
                if user:
                    payload["user"] = {
                        "uid": str(user["id"]),
                        "email": user["email"],
                        "displayName": user["display_name"] or "",
                        "photoURL": user["photo_url"] or "",
                    }
                    if user["username"]:
                        payload["profile"] = format_profile(conn, user, int(user["id"]))
                return self._ok(payload)
            finally:
                conn.close()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        bot_api_match = re.match(r"^/bot([^/]+)/([a-zA-Z0-9_]+)$", parsed.path)
        if not bot_api_match and parsed.path not in ("/api/index.php", "/api", "/api/"):
            return self._err(404, "NOT_FOUND")

        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_UPLOAD_BYTES + 1024 * 1024:
            return self._err(413, "PAYLOAD_TOO_LARGE")
        raw_body = self.rfile.read(length) if length > 0 else b""
        ct = (self.headers.get("Content-Type") or "").lower()

        body: Dict[str, Any] = {}
        files: Dict[str, Dict[str, Any]] = {}
        if "multipart/form-data" in ct:
            body, files = parse_multipart_form(raw_body, self.headers.get("Content-Type") or "")
        elif "application/x-www-form-urlencoded" in ct:
            body = {k: (v[0] if v else "") for k, v in urllib.parse.parse_qs(raw_body.decode("utf-8", errors="replace")).items()}
        else:
            try:
                body = json.loads(raw_body.decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    body = {}
            except Exception:
                body = {}

        if bot_api_match:
            return self._handle_bot_http_api(bot_api_match.group(1), bot_api_match.group(2), body)

        qs = urllib.parse.parse_qs(parsed.query)
        action = str(body.get("action") or (qs.get("action") or [""])[0] or "").strip()
        if not action:
            return self._err(400, "MISSING_ACTION")

        with DB_LOCK:
            conn = get_db()
            try:
                self._dispatch_action(conn, action, body, files)
            except Exception as exc:
                print(f"[GetWhet API ERROR] action={action}: {exc}", flush=True)
                self._err(500, "INTERNAL_ERROR")
            finally:
                conn.close()

    @staticmethod
    def _detect_device_label(ua: str) -> str:
        low = str(ua or "").lower()
        if "iphone" in low:
            return "GetWhet · iPhone"
        if "ipad" in low:
            return "GetWhet · iPad"
        if "android" in low:
            return "GetWhet · Android"
        if "mac os" in low or "macintosh" in low or "macos" in low:
            return "GetWhet · macOS"
        if "windows" in low:
            return "GetWhet · Windows"
        if "linux" in low:
            return "GetWhet · Linux"
        if "mobile" in low:
            return "GetWhet Mobile"
        return "GetWhet App"

    @classmethod
    def _sanitize_device_label(cls, raw_label: str) -> str:
        raw = str(raw_label or "").strip()
        if not raw:
            return "GetWhet App"
        if re.search(r"\b(google|chrome|chromium|safari|firefox|mozilla|edge|opera|webview|browser)\b", raw, re.I):
            return cls._detect_device_label(raw)
        return raw[:120]

    def _issue_auth_session(self, conn: sqlite3.Connection, user: sqlite3.Row, client_ip: str) -> None:
        now = iso_now()
        raw_token = secrets.token_hex(32)
        ua = (self.headers.get("User-Agent") or "GetWhet App")[:180]
        label = self._detect_device_label(ua)
        exp_sess = (utc_now() + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            """
            INSERT INTO user_sessions (user_id, session_token_hash, device_label, ip_masked, is_trusted, expires_at, last_active_at, created_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (user["id"], sha256_hex(raw_token), label, mask_ip(client_ip), exp_sess, now, now),
        )
        conn.commit()
        refreshed = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        self._ok(
            {
                "csrf": make_csrf_token(str(refreshed["id"])),
                "deviceToken": raw_token,
                "user": {
                    "uid": str(refreshed["id"]),
                    "email": refreshed["email"],
                    "displayName": refreshed["display_name"] or "",
                    "photoURL": refreshed["photo_url"] or "",
                },
                "profile": format_profile(conn, refreshed, int(refreshed["id"])) if refreshed["username"] else None,
            }
        )

    def _dispatch_action(
        self,
        conn: sqlite3.Connection,
        action: str,
        body: Dict[str, Any],
        files: Dict[str, Dict[str, Any]],
    ) -> None:
        client_ip = (self.headers.get("X-Forwarded-For") or self.client_address[0] or "0.0.0.0").split(",")[0].strip()

        # ---------- PUBLIC AUTH ROUTES ----------
        if action == "check_email":
            email = str(body.get("email") or "").strip().lower()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            row = conn.execute("SELECT id, password_hash, username, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if row and int(row["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            return self._ok(
                {
                    "exists": row is not None,
                    "hasPassword": bool(row and str(row["password_hash"] or "").strip()),
                    "hasProfile": bool(row and str(row["username"] or "").strip()),
                }
            )

        if action == "request_register_code":
            email = str(body.get("email") or "").strip().lower()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            existing_user = conn.execute("SELECT id, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if existing_user:
                if int(existing_user["is_banned"] or 0):
                    return self._err(403, "USER_BANNED")
                return self._err(409, "ACCOUNT_ALREADY_EXISTS")
            existing_code = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if existing_code:
                sent_dt = parse_iso(existing_code["sent_at"])
                if sent_dt:
                    elapsed = int((utc_now() - sent_dt).total_seconds())
                    if elapsed < OTP_RESEND_COOLDOWN:
                        return self._err(429, "RESEND_WAIT", {"retryAfter": OTP_RESEND_COOLDOWN - elapsed})
            code = f"{secrets.randbelow(1_000_000):06d}"
            lang = str(body.get("language") or "en")
            ok, err_code = send_otp_email(email, code, language=lang)
            if not ok:
                return self._err(500, err_code)
            now = iso_now()
            exp = iso_now(OTP_TTL_SECONDS)
            conn.execute(
                """
                INSERT INTO email_codes (email, code_hash, expires_at, sent_at, attempts, request_ip_hash)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    sent_at = excluded.sent_at,
                    attempts = 0,
                    request_ip_hash = excluded.request_ip_hash
                """,
                (email, hash_otp(code), exp, now, sha256_hex(client_ip)),
            )
            conn.commit()
            return self._ok({"sent": True, "resendAfter": OTP_RESEND_COOLDOWN})

        if action == "verify_register_code":
            email = str(body.get("email") or "").strip().lower()
            code = str(body.get("code") or "").strip()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or not re.match(r"^\d{6}$", code):
                return self._err(400, "INVALID_CODE_INPUT")
            existing_user = conn.execute("SELECT id, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if existing_user:
                if int(existing_user["is_banned"] or 0):
                    return self._err(403, "USER_BANNED")
                return self._err(409, "ACCOUNT_ALREADY_EXISTS")
            rec = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if not rec:
                return self._err(400, "CODE_EXPIRED")
            exp = parse_iso(rec["expires_at"])
            if not exp or exp < utc_now():
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "CODE_EXPIRED")
            if int(rec["attempts"] or 0) >= OTP_MAX_ATTEMPTS:
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(429, "CODE_EXPIRED")
            if not verify_otp(code, rec["code_hash"]):
                conn.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "INVALID_CODE")
            conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
            register_token = secrets.token_hex(32)
            now = iso_now()
            exp_tok = iso_now(RESET_TOKEN_TTL_SECONDS)
            conn.execute(
                """
                INSERT INTO email_register_tokens (email, token_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at
                """,
                (email, sha256_hex(register_token), exp_tok, now),
            )
            conn.commit()
            return self._ok({"verified": True, "registerToken": register_token})

        if action == "register_password":
            email = str(body.get("email") or "").strip().lower()
            password = str(body.get("password") or "")
            confirm_password = str(body.get("confirmPassword") or "")
            register_token = str(body.get("registerToken") or "").strip()
            consent = bool(body.get("consentAccepted"))
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            if len(register_token) < 32:
                return self._err(400, "REGISTER_TOKEN_INVALID")
            tok_row = conn.execute("SELECT * FROM email_register_tokens WHERE email = ?", (email,)).fetchone()
            if not tok_row:
                return self._err(400, "REGISTER_TOKEN_INVALID")
            exp_tok = parse_iso(tok_row["expires_at"])
            if not exp_tok or exp_tok < utc_now():
                conn.execute("DELETE FROM email_register_tokens WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "REGISTER_TOKEN_INVALID")
            if not hmac.compare_digest(sha256_hex(register_token), str(tok_row["token_hash"] or "")):
                return self._err(400, "REGISTER_TOKEN_INVALID")
            if not consent:
                return self._err(400, "CONSENT_REQUIRED")
            if len(password) < MIN_PASSWORD_LEN:
                return self._err(400, "PASSWORD_TOO_SHORT")
            if len(password) > MAX_PASSWORD_LEN:
                return self._err(400, "PASSWORD_TOO_LONG")
            if password != confirm_password:
                return self._err(400, "PASSWORD_MISMATCH")
            existing = conn.execute("SELECT id, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if existing:
                if int(existing["is_banned"] or 0):
                    return self._err(403, "USER_BANNED")
                return self._err(409, "ACCOUNT_ALREADY_EXISTS")
            now = iso_now()
            role = "admin" if (ADMIN_EMAIL and email == ADMIN_EMAIL) else "user"
            local_part = email.split("@", 1)[0]
            clean_base = re.sub(r"[^a-z0-9_]+", "_", local_part.lower()).strip("_")[:14]
            if len(clean_base) < 3:
                clean_base = f"user_{clean_base or 'gw'}"[:14]
            candidate = clean_base
            suffix_idx = 0
            while conn.execute("SELECT 1 FROM users WHERE username_lower = ?", (candidate.lower(),)).fetchone():
                suffix_idx += 1
                candidate = f"{clean_base[:14]}_{secrets.randbelow(9000) + 1000}"[:20]
                if suffix_idx > 12:
                    candidate = f"u_{secrets.token_hex(4)}"[:20]
                    break
            display_words = [w[:1].upper() + w[1:] for w in re.split(r"[._\-\s]+", local_part) if w]
            init_display = (" ".join(display_words[:2])[:40] or "GetWhet User")
            init_avatar = "assets/images/avatar-preset-fox.jpg"
            cur = conn.execute(
                """
                INSERT INTO users (email, password_hash, display_name, username, username_lower, photo_url, consent_accepted_at, is_online, last_seen, role, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (email, hash_password(password), init_display, candidate, candidate.lower(), init_avatar, now, now, role, now, now),
            )
            conn.execute("DELETE FROM email_register_tokens WHERE email = ?", (email,))
            user = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._issue_auth_session(conn, user, client_ip)

        if action == "login_password":
            email = str(body.get("email") or "").strip().lower()
            password = str(body.get("password") or "")
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            if not password or len(password) > MAX_PASSWORD_LEN:
                return self._err(400, "INVALID_PASSWORD")

            now = iso_now()
            att = conn.execute("SELECT attempts, window_start FROM login_attempts WHERE email = ?", (email,)).fetchone()
            if att:
                w_start = parse_iso(att["window_start"])
                if w_start and (utc_now() - w_start).total_seconds() < LOGIN_WINDOW_SECONDS:
                    if int(att["attempts"] or 0) >= LOGIN_MAX_ATTEMPTS:
                        return self._err(429, "TOO_MANY_LOGIN_ATTEMPTS")
                else:
                    conn.execute("DELETE FROM login_attempts WHERE email = ?", (email,))
                    conn.commit()
                    att = None

            user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if not user:
                return self._err(401, "INVALID_PASSWORD")
            if int(user["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            stored_hash = str(user["password_hash"] or "").strip()
            if not stored_hash:
                return self._err(409, "PASSWORD_NOT_SET")
            if not verify_password(password, stored_hash):
                if att:
                    conn.execute("UPDATE login_attempts SET attempts = attempts + 1 WHERE email = ?", (email,))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO login_attempts (email, attempts, window_start) VALUES (?, 1, ?)",
                        (email, now),
                    )
                conn.commit()
                return self._err(401, "INVALID_PASSWORD")

            conn.execute("DELETE FROM login_attempts WHERE email = ?", (email,))
            conn.execute(
                """
                UPDATE users
                SET is_online = 1, last_seen = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, user["id"]),
            )
            return self._issue_auth_session(conn, user, client_ip)

        if action == "request_password_reset_code":
            email = str(body.get("email") or "").strip().lower()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            user = conn.execute("SELECT id, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if not user:
                return self._err(404, "ACCOUNT_NOT_FOUND")
            if int(user["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            existing = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if existing:
                sent_dt = parse_iso(existing["sent_at"])
                if sent_dt:
                    elapsed = int((utc_now() - sent_dt).total_seconds())
                    if elapsed < OTP_RESEND_COOLDOWN:
                        return self._err(429, "RESEND_WAIT", {"retryAfter": OTP_RESEND_COOLDOWN - elapsed})
            code = f"{secrets.randbelow(1_000_000):06d}"
            lang = str(body.get("language") or "en")
            ok, err_code = send_otp_email(email, code, language=lang)
            if not ok:
                return self._err(500, err_code)
            now = iso_now()
            exp = iso_now(OTP_TTL_SECONDS)
            conn.execute(
                """
                INSERT INTO email_codes (email, code_hash, expires_at, sent_at, attempts, request_ip_hash)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    sent_at = excluded.sent_at,
                    attempts = 0,
                    request_ip_hash = excluded.request_ip_hash
                """,
                (email, hash_otp(code), exp, now, sha256_hex(client_ip)),
            )
            conn.commit()
            return self._ok({"sent": True, "resendAfter": OTP_RESEND_COOLDOWN})

        if action == "verify_password_reset_code":
            email = str(body.get("email") or "").strip().lower()
            code = str(body.get("code") or "").strip()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or not re.match(r"^\d{6}$", code):
                return self._err(400, "INVALID_CODE_INPUT")
            rec = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if not rec:
                return self._err(400, "CODE_EXPIRED")
            exp = parse_iso(rec["expires_at"])
            if not exp or exp < utc_now():
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "CODE_EXPIRED")
            if int(rec["attempts"] or 0) >= OTP_MAX_ATTEMPTS:
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(429, "CODE_EXPIRED")
            if not verify_otp(code, rec["code_hash"]):
                conn.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "INVALID_CODE")
            user = conn.execute("SELECT id, is_banned FROM users WHERE email = ?", (email,)).fetchone()
            if not user:
                return self._err(404, "ACCOUNT_NOT_FOUND")
            if int(user["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
            reset_token = secrets.token_hex(32)
            now = iso_now()
            exp_tok = iso_now(RESET_TOKEN_TTL_SECONDS)
            conn.execute(
                """
                INSERT INTO password_reset_tokens (email, token_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at
                """,
                (email, sha256_hex(reset_token), exp_tok, now),
            )
            conn.commit()
            return self._ok({"verified": True, "resetToken": reset_token})

        if action == "reset_password":
            email = str(body.get("email") or "").strip().lower()
            reset_token = str(body.get("resetToken") or "").strip()
            new_password = str(body.get("newPassword") or "")
            confirm_password = str(body.get("confirmPassword") or "")
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(reset_token) < 32:
                return self._err(400, "RESET_TOKEN_INVALID")
            if len(new_password) < MIN_PASSWORD_LEN:
                return self._err(400, "PASSWORD_TOO_SHORT")
            if len(new_password) > MAX_PASSWORD_LEN:
                return self._err(400, "PASSWORD_TOO_LONG")
            if new_password != confirm_password:
                return self._err(400, "PASSWORD_MISMATCH")
            tok_row = conn.execute("SELECT * FROM password_reset_tokens WHERE email = ?", (email,)).fetchone()
            if not tok_row:
                return self._err(400, "RESET_TOKEN_INVALID")
            exp_tok = parse_iso(tok_row["expires_at"])
            if not exp_tok or exp_tok < utc_now():
                conn.execute("DELETE FROM password_reset_tokens WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "RESET_TOKEN_INVALID")
            if not hmac.compare_digest(sha256_hex(reset_token), str(tok_row["token_hash"] or "")):
                return self._err(400, "RESET_TOKEN_INVALID")
            user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if not user:
                return self._err(404, "ACCOUNT_NOT_FOUND")
            if int(user["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            current_hash = str(user["password_hash"] or "").strip()
            if current_hash and verify_password(new_password, current_hash):
                return self._err(400, "SAME_AS_CURRENT_PASSWORD")
            now = iso_now()
            conn.execute(
                """
                UPDATE users
                SET password_hash = ?, is_online = 1, last_seen = ?, consent_accepted_at = COALESCE(consent_accepted_at, ?), updated_at = ?
                WHERE id = ?
                """,
                (hash_password(new_password), now, now, now, user["id"]),
            )
            conn.execute("DELETE FROM password_reset_tokens WHERE email = ?", (email,))
            conn.execute("DELETE FROM login_attempts WHERE email = ?", (email,))
            return self._issue_auth_session(conn, user, client_ip)

        if action == "request_code":
            email = str(body.get("email") or "").strip().lower()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(email) > 254:
                return self._err(400, "INVALID_EMAIL")
            existing = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if existing:
                sent_dt = parse_iso(existing["sent_at"])
                if sent_dt:
                    elapsed = int((utc_now() - sent_dt).total_seconds())
                    if elapsed < OTP_RESEND_COOLDOWN:
                        return self._err(429, "RESEND_WAIT", {"retryAfter": OTP_RESEND_COOLDOWN - elapsed})
            code = f"{secrets.randbelow(1_000_000):06d}"
            lang = str(body.get("language") or "en")
            ok, err_code = send_otp_email(email, code, language=lang)
            if not ok:
                return self._err(500, err_code)
            now = iso_now()
            exp = iso_now(OTP_TTL_SECONDS)
            conn.execute(
                """
                INSERT INTO email_codes (email, code_hash, expires_at, sent_at, attempts, request_ip_hash)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    sent_at = excluded.sent_at,
                    attempts = 0,
                    request_ip_hash = excluded.request_ip_hash
                """,
                (email, hash_otp(code), exp, now, sha256_hex(client_ip)),
            )
            conn.commit()
            return self._ok({"sent": True, "resendAfter": OTP_RESEND_COOLDOWN})

        if action == "verify_code":
            email = str(body.get("email") or "").strip().lower()
            code = str(body.get("code") or "").strip()
            if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or not re.match(r"^\d{6}$", code):
                return self._err(400, "INVALID_CODE_INPUT")
            rec = conn.execute("SELECT * FROM email_codes WHERE email = ?", (email,)).fetchone()
            if not rec:
                return self._err(400, "CODE_EXPIRED")
            exp = parse_iso(rec["expires_at"])
            if not exp or exp < utc_now():
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "CODE_EXPIRED")
            if int(rec["attempts"] or 0) >= OTP_MAX_ATTEMPTS:
                conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
                conn.commit()
                return self._err(429, "CODE_EXPIRED")
            if not verify_otp(code, rec["code_hash"]):
                conn.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
                conn.commit()
                return self._err(400, "INVALID_CODE")

            conn.execute("DELETE FROM email_codes WHERE email = ?", (email,))
            now = iso_now()
            user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if not user:
                role = "admin" if (ADMIN_EMAIL and email == ADMIN_EMAIL) else "user"
                cur = conn.execute(
                    """
                    INSERT INTO users (email, is_online, last_seen, role, created_at, updated_at)
                    VALUES (?, 1, ?, ?, ?, ?)
                    """,
                    (email, now, role, now, now),
                )
                user = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            elif int(user["is_banned"] or 0):
                return self._err(403, "USER_BANNED")
            else:
                conn.execute("UPDATE users SET is_online = 1, last_seen = ?, updated_at = ? WHERE id = ?", (now, now, user["id"]))
            return self._issue_auth_session(conn, user, client_ip)

        # ---------- AUTHENTICATED ROUTES ----------
        me, current_sess = self._authenticate(conn)
        if not me:
            return self._err(401, "NOT_AUTHENTICATED")
        uid = int(me["id"])
        now = iso_now()

        if action == "logout":
            if current_sess:
                conn.execute("DELETE FROM user_sessions WHERE id = ?", (current_sess["id"],))
            conn.execute("UPDATE users SET is_online = 0, last_seen = ? WHERE id = ?", (now, uid))
            conn.commit()
            return self._ok({"loggedOut": True})

        if action == "list_sessions":
            rows = conn.execute(
                "SELECT * FROM user_sessions WHERE user_id = ? ORDER BY last_active_at DESC", (uid,)
            ).fetchall()
            return self._ok(
                {
                    "sessions": [
                        {
                            "id": str(r["id"]),
                            "deviceLabel": self._sanitize_device_label(r["device_label"]),
                            "ipMasked": r["ip_masked"],
                            "isTrusted": bool(r["is_trusted"]),
                            "isCurrent": bool(current_sess and r["id"] == current_sess["id"]),
                            "lastActiveAt": r["last_active_at"],
                            "createdAt": r["created_at"],
                        }
                        for r in rows
                    ]
                }
            )

        if action == "revoke_session":
            sid = int(body.get("sessionId") or 0)
            conn.execute("DELETE FROM user_sessions WHERE id = ? AND user_id = ?", (sid, uid))
            conn.commit()
            return self._ok({"revoked": True})

        if action == "revoke_other_sessions":
            if current_sess:
                conn.execute("DELETE FROM user_sessions WHERE user_id = ? AND id != ?", (uid, current_sess["id"]))
                conn.commit()
            return self._ok({"revokedOthers": True})

        if action == "set_online":
            online = 1 if body.get("online", True) else 0
            conn.execute("UPDATE users SET is_online = ?, last_seen = ? WHERE id = ?", (online, now, uid))
            conn.commit()
            return self._ok({"ok": True})

        # ---------- PROFILES & FOLLOWS ----------
        if action == "username_available":
            uname = str(body.get("username") or "").strip().lower()
            if not re.match(r"^[a-z0-9_]{3,20}$", uname):
                return self._ok({"available": False})
            row = conn.execute("SELECT id FROM users WHERE username_lower = ?", (uname,)).fetchone()
            return self._ok({"available": row is None or int(row["id"]) == uid})

        if action == "create_profile":
            dname = str(body.get("displayName") or "").strip()[:40]
            uname = str(body.get("username") or "").strip()
            uname_l = uname.lower()
            bio = str(body.get("bio") or "").strip()[:160]
            photo_url = str(body.get("photoURL") or me["photo_url"] or "").strip()[:500]
            allowed_presets = {
                "assets/images/avatar-preset-fox.jpg",
                "assets/images/avatar-preset-cat.jpg",
                "assets/images/avatar-preset-bot.jpg",
            }
            if files.get("avatar"):
                saved_url, up_err = save_uploaded_file(files["avatar"], "avatar")
                if up_err:
                    return self._err(400, up_err)
                photo_url = saved_url or photo_url
            elif str(body.get("presetAvatar") or "").strip() in allowed_presets:
                photo_url = str(body.get("presetAvatar") or "").strip()
            if not dname or not re.match(r"^[a-z0-9_]{3,20}$", uname_l):
                return self._err(400, "INVALID_PROFILE")
            taken = conn.execute("SELECT id FROM users WHERE username_lower = ? AND id != ?", (uname_l, uid)).fetchone()
            if taken:
                return self._err(409, "USERNAME_TAKEN")
            conn.execute(
                """
                UPDATE users SET display_name = ?, username = ?, username_lower = ?, bio = ?, photo_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (dname, uname, uname_l, bio, photo_url, now, uid),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return self._ok({"profile": format_profile(conn, updated, uid)})

        if action == "get_profile":
            target_id = int(body.get("uid") or uid)
            target = conn.execute("SELECT * FROM users WHERE id = ?", (target_id,)).fetchone()
            if not target:
                return self._err(404, "USER_NOT_FOUND")
            return self._ok({"profile": format_profile(conn, target, uid)})

        if action == "update_profile":
            fields_sql: List[str] = []
            params: List[Any] = []
            if "displayName" in body:
                dname = str(body["displayName"] or "").strip()[:40]
                if dname:
                    fields_sql.append("display_name = ?")
                    params.append(dname)
            if "username" in body:
                uname = str(body["username"] or "").strip()
                uname_l = uname.lower()
                if not re.match(r"^[a-z0-9_]{3,20}$", uname_l):
                    return self._err(400, "INVALID_USERNAME")
                taken = conn.execute("SELECT id FROM users WHERE username_lower = ? AND id != ?", (uname_l, uid)).fetchone()
                if taken:
                    return self._err(409, "USERNAME_TAKEN")
                fields_sql.extend(["username = ?", "username_lower = ?"])
                params.extend([uname, uname_l])
            if "bio" in body:
                fields_sql.append("bio = ?")
                params.append(str(body["bio"] or "").strip()[:160])
            if "photoURL" in body:
                fields_sql.append("photo_url = ?")
                params.append(str(body["photoURL"] or "").strip()[:500])
            if "bannerURL" in body:
                fields_sql.append("banner_url = ?")
                params.append(str(body["bannerURL"] or "").strip()[:500])
            if "theme" in body and body["theme"] in ("dark", "light", "system"):
                fields_sql.append("theme = ?")
                params.append(body["theme"])
            if "hideFollowing" in body:
                fields_sql.append("hide_following = ?")
                params.append(1 if body["hideFollowing"] else 0)
            p_calls = body.get("privacyCalls") or body.get("settings.privacyCalls")
            if p_calls in ("everyone", "contacts", "nobody"):
                fields_sql.append("privacy_calls = ?")
                params.append(p_calls)
            if fields_sql:
                fields_sql.append("updated_at = ?")
                params.append(now)
                params.append(uid)
                conn.execute(f"UPDATE users SET {', '.join(fields_sql)} WHERE id = ?", params)
                conn.commit()
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return self._ok({"profile": format_profile(conn, updated, uid)})

        if action == "upload_profile_media":
            kind = str(body.get("kind") or "avatar")
            file_obj = files.get("file")
            if not file_obj:
                return self._err(400, "NO_FILE")
            url, err = save_uploaded_file(file_obj, f"profile_{kind}")
            if err or not url:
                return self._err(400, err or "UPLOAD_FAILED")
            col = "banner_url" if kind == "banner" else "photo_url"
            conn.execute(f"UPDATE users SET {col} = ?, updated_at = ? WHERE id = ?", (url, now, uid))
            conn.commit()
            return self._ok({"url": url})

        if action == "search_users":
            q = str(body.get("query") or "").strip().lower()
            like = f"%{q}%"
            rows = conn.execute(
                """
                SELECT * FROM users
                WHERE id != ? AND is_banned = 0 AND username != ''
                  AND (? = '' OR lower(display_name) LIKE ? OR username_lower LIKE ?)
                ORDER BY is_online DESC, id DESC LIMIT 30
                """,
                (uid, q, like, like),
            ).fetchall()
            return self._ok({"users": [format_profile(conn, r, uid) for r in rows]})

        if action == "follow_user":
            tid = int(body.get("targetUid") or 0)
            if not tid or tid == uid:
                return self._err(400, "INVALID_TARGET")
            blocked = conn.execute(
                "SELECT 1 FROM blocks WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
                (uid, tid, tid, uid),
            ).fetchone()
            if blocked:
                return self._err(403, "USER_BLOCKED")
            conn.execute("INSERT OR IGNORE INTO follows (follower_id, following_id, created_at) VALUES (?, ?, ?)", (uid, tid, now))
            conn.commit()
            target = conn.execute("SELECT * FROM users WHERE id = ?", (tid,)).fetchone()
            return self._ok({"profile": format_profile(conn, target, uid) if target else None})

        if action == "unfollow_user":
            tid = int(body.get("targetUid") or 0)
            conn.execute("DELETE FROM follows WHERE follower_id = ? AND following_id = ?", (uid, tid))
            conn.commit()
            target = conn.execute("SELECT * FROM users WHERE id = ?", (tid,)).fetchone()
            return self._ok({"profile": format_profile(conn, target, uid) if target else None})

        if action == "list_followers":
            tid = int(body.get("uid") or uid)
            rows = conn.execute(
                """
                SELECT u.* FROM users u
                JOIN follows f ON f.follower_id = u.id
                WHERE f.following_id = ? AND u.is_banned = 0
                ORDER BY f.created_at DESC LIMIT 100
                """,
                (tid,),
            ).fetchall()
            return self._ok({"users": [format_profile(conn, r, uid) for r in rows]})

        if action == "list_following":
            tid = int(body.get("uid") or uid)
            target = conn.execute("SELECT hide_following FROM users WHERE id = ?", (tid,)).fetchone()
            if target and int(target["hide_following"] or 0) and tid != uid:
                return self._ok({"users": [], "hidden": True})
            rows = conn.execute(
                """
                SELECT u.* FROM users u
                JOIN follows f ON f.following_id = u.id
                WHERE f.follower_id = ? AND u.is_banned = 0
                ORDER BY f.created_at DESC LIMIT 100
                """,
                (tid,),
            ).fetchall()
            return self._ok({"users": [format_profile(conn, r, uid) for r in rows]})

        if action == "start_series":
            tid = int(body.get("targetUid") or 0)
            if not tid or tid == uid:
                return self._err(400, "INVALID_TARGET")
            a, b = sorted((uid, tid))
            today = utc_now().strftime("%Y-%m-%d")
            conn.execute(
                """
                INSERT INTO relationship_series (user_a, user_b, streak_days, last_completed_date, active_a_date, active_b_date, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(user_a, user_b) DO UPDATE SET streak_days = MAX(1, streak_days), updated_at = excluded.updated_at
                """,
                (a, b, today, today, today, now, now),
            )
            conn.commit()
            return self._ok({"seriesDays": 1})

        # ---------- CHATS & MESSAGES ----------
        if action == "list_chats":
            rows = conn.execute(
                "SELECT * FROM chats WHERE member_a = ? OR member_b = ? ORDER BY updated_at DESC LIMIT 100",
                (uid, uid),
            ).fetchall()
            return self._ok({"chats": [format_chat(conn, r) for r in rows]})

        if action in ("create_chat", "create_or_get_chat"):
            peer_id = int(body.get("peerUid") or body.get("targetUid") or 0)
            if not peer_id or peer_id == uid:
                return self._err(400, "INVALID_PEER")
            a, b = sorted((uid, peer_id))
            chat_id = f"u{a}_u{b}"
            row = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO chats (id, type, member_a, member_b, last_message, last_message_at, created_at, updated_at)
                    VALUES (?, 'private', ?, ?, '', ?, ?, ?)
                    """,
                    (chat_id, a, b, now, now, now),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            return self._ok({"chatId": chat_id, "chat": format_chat(conn, row)})

        if action == "get_chat":
            cid = str(body.get("chatId") or "")
            c = conn.execute("SELECT * FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (cid, uid, uid)).fetchone()
            if not c:
                return self._err(404, "CHAT_NOT_FOUND")
            return self._ok({"chat": format_chat(conn, c)})

        if action == "list_messages":
            cid = str(body.get("chatId") or "")
            c = conn.execute("SELECT * FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (cid, uid, uid)).fetchone()
            if not c:
                return self._err(404, "CHAT_NOT_FOUND")
            rows = conn.execute("SELECT * FROM messages WHERE chat_id = ? ORDER BY id ASC LIMIT 200", (cid,)).fetchall()
            return self._ok({"messages": [format_message(r) for r in rows]})

        if action == "older_messages":
            cid = str(body.get("chatId") or "")
            cursor_val = int(body.get("cursor") or 0)
            c = conn.execute("SELECT * FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (cid, uid, uid)).fetchone()
            if not c:
                return self._err(404, "CHAT_NOT_FOUND")
            if cursor_val > 0:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE chat_id = ? AND id < ? ORDER BY id DESC LIMIT 60",
                    (cid, cursor_val),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 60",
                    (cid,),
                ).fetchall()
            ordered = list(reversed(rows))
            next_cursor = int(ordered[0]["id"]) if len(ordered) == 60 else None
            return self._ok({"messages": [format_message(r) for r in ordered], "cursor": next_cursor})

        if action == "send_message":
            cid = str(body.get("chatId") or "")
            c = conn.execute("SELECT * FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (cid, uid, uid)).fetchone()
            if not c:
                return self._err(404, "CHAT_NOT_FOUND")
            text = str(body.get("text") or "").strip()[:4000]
            msg_type = str(body.get("type") or "text")[:16]
            reply_to = int(body["replyTo"]) if body.get("replyTo") else None
            attachments = body.get("attachments") if isinstance(body.get("attachments"), list) else []
            if not text and not attachments:
                return self._err(400, "EMPTY_MESSAGE")
            cur = conn.execute(
                """
                INSERT INTO messages (chat_id, sender_id, text, type, reply_to, attachments_json, read_by_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, uid, text, msg_type, reply_to, json.dumps(attachments), json.dumps([str(uid)]), now, now),
            )
            preview = text or ("[Медиа]" if attachments else "")
            if int(c["member_a"]) == uid:
                conn.execute(
                    "UPDATE chats SET last_message = ?, last_message_at = ?, last_message_sender_id = ?, unread_b = unread_b + 1, updated_at = ? WHERE id = ?",
                    (preview[:140], now, uid, now, cid),
                )
            else:
                conn.execute(
                    "UPDATE chats SET last_message = ?, last_message_at = ?, last_message_sender_id = ?, unread_a = unread_a + 1, updated_at = ? WHERE id = ?",
                    (preview[:140], now, uid, now, cid),
                )
            conn.commit()
            msg_row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._ok({"message": format_message(msg_row)})

        if action == "edit_message":
            mid = int(body.get("messageId") or 0)
            text = str(body.get("text") or "").strip()[:4000]
            if not text:
                return self._err(400, "EMPTY_MESSAGE")
            cur = conn.execute(
                "UPDATE messages SET text = ?, edited = 1, updated_at = ? WHERE id = ? AND sender_id = ? AND deleted = 0",
                (text, now, mid, uid),
            )
            conn.commit()
            if cur.rowcount == 0:
                return self._err(403, "FORBIDDEN")
            return self._ok({"edited": True})

        if action == "delete_message":
            mid = int(body.get("messageId") or 0)
            cur = conn.execute(
                "UPDATE messages SET deleted = 1, text = '', attachments_json = '[]', updated_at = ? WHERE id = ? AND sender_id = ?",
                (now, mid, uid),
            )
            conn.commit()
            if cur.rowcount == 0:
                return self._err(403, "FORBIDDEN")
            return self._ok({"deleted": True})

        if action == "toggle_reaction":
            mid = int(body.get("messageId") or 0)
            emoji = str(body.get("emoji") or "").strip()[:12]
            m = conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
            if not m or not emoji:
                return self._err(404, "NOT_FOUND")
            c = conn.execute("SELECT 1 FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (m["chat_id"], uid, uid)).fetchone()
            if not c:
                return self._err(403, "FORBIDDEN")
            reactions = json.loads(m["reactions_json"] or "{}")
            users_list = list(reactions.get(emoji) or [])
            if str(uid) in users_list:
                users_list.remove(str(uid))
            else:
                users_list.append(str(uid))
            if users_list:
                reactions[emoji] = users_list
            else:
                reactions.pop(emoji, None)
            conn.execute("UPDATE messages SET reactions_json = ?, updated_at = ? WHERE id = ?", (json.dumps(reactions), now, mid))
            conn.commit()
            return self._ok({"reactions": reactions})

        if action in ("mark_chat_read", "mark_messages_read", "touch_chat", "set_typing"):
            cid = str(body.get("chatId") or "")
            c = conn.execute("SELECT * FROM chats WHERE id = ? AND (member_a = ? OR member_b = ?)", (cid, uid, uid)).fetchone()
            if not c:
                return self._ok({"ok": True})
            is_a = int(c["member_a"]) == uid
            if action == "set_typing":
                col = "typing_a" if is_a else "typing_b"
                conn.execute(f"UPDATE chats SET {col} = ? WHERE id = ?", (1 if body.get("typing") else 0, cid))
            elif action in ("mark_chat_read", "mark_messages_read"):
                col = "unread_a" if is_a else "unread_b"
                conn.execute(f"UPDATE chats SET {col} = 0 WHERE id = ?", (cid,))
            conn.commit()
            return self._ok({"ok": True})

        if action == "pin_message":
            cid = str(body.get("chatId") or "")
            mid = int(body["messageId"]) if body.get("messageId") else None
            conn.execute(
                "UPDATE chats SET pinned_message_id = ?, updated_at = ? WHERE id = ? AND (member_a = ? OR member_b = ?)",
                (mid, now, cid, uid, uid),
            )
            conn.commit()
            return self._ok({"pinnedMessageId": str(mid) if mid else None})

        if action == "upload_chat_file":
            file_obj = files.get("file")
            if not file_obj:
                return self._err(400, "NO_FILE")
            url, err = save_uploaded_file(file_obj, "chat")
            if err or not url:
                return self._err(400, err or "UPLOAD_FAILED")
            return self._ok({"url": url, "name": file_obj.get("filename") or "file", "mime": file_obj.get("mime") or ""})

        # ---------- REALS (SHORT VIDEOS) ----------
        if action == "reals_feed":
            mode = str(body.get("mode") or body.get("tab") or "for_you")
            if mode == "following":
                rows = conn.execute(
                    """
                    SELECT r.* FROM reels_posts r
                    JOIN follows f ON f.following_id = r.author_id
                    WHERE f.follower_id = ? AND r.is_deleted = 0
                    ORDER BY r.id DESC LIMIT 40
                    """,
                    (uid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reels_posts WHERE is_deleted = 0 ORDER BY id DESC LIMIT 40"
                ).fetchall()
            items = [format_reel(conn, r, uid) for r in rows]
            return self._ok({"reels": items, "items": items})

        if action == "reals_user_list":
            tid = int(body.get("targetUid") or body.get("uid") or uid)
            tab = str(body.get("tab") or "posts")
            if tab == "saved" and tid == uid:
                rows = conn.execute(
                    """
                    SELECT r.* FROM reels_posts r
                    JOIN reels_favorites fv ON fv.reel_id = r.id
                    WHERE fv.user_id = ? AND r.is_deleted = 0
                    ORDER BY fv.created_at DESC LIMIT 60
                    """,
                    (uid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reels_posts WHERE author_id = ? AND is_deleted = 0 ORDER BY id DESC LIMIT 60",
                    (tid,),
                ).fetchall()
            items = [format_reel(conn, r, uid) for r in rows]
            return self._ok({"reels": items, "items": items})

        if action == "reals_get":
            rid = int(body.get("reelId") or 0)
            r = conn.execute("SELECT * FROM reels_posts WHERE id = ? AND is_deleted = 0", (rid,)).fetchone()
            if not r:
                return self._err(404, "REEL_NOT_FOUND")
            return self._ok({"reel": format_reel(conn, r, uid)})

        if action == "reals_upload":
            video_file = files.get("video")
            if not video_file:
                return self._err(400, "NO_VIDEO")
            video_url, err = save_uploaded_file(video_file, "reel")
            if err or not video_url:
                return self._err(400, err or "UPLOAD_FAILED")
            cover_url = ""
            if files.get("cover"):
                cover_url, _ = save_uploaded_file(files["cover"], "cover")
                cover_url = cover_url or ""
            caption = str(body.get("caption") or "").strip()[:1000]
            duration = max(0, int(float(body.get("durationSec") or 0)))
            options_raw = str(body.get("options") or "{}")
            cur = conn.execute(
                """
                INSERT INTO reels_posts (author_id, video_url, cover_url, caption, duration_sec, options_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, video_url, cover_url, caption, duration, options_raw, now, now),
            )
            conn.commit()
            r = conn.execute("SELECT * FROM reels_posts WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._ok({"reel": format_reel(conn, r, uid)})

        if action == "reals_upload_init":
            upload_id = secrets.token_hex(12)
            (TMP_CHUNK_DIR / upload_id).mkdir(parents=True, exist_ok=True)
            return self._ok({"uploadId": upload_id, "chunkSize": 1024 * 1024})

        if action == "reals_upload_chunk":
            upload_id = re.sub(r"[^a-f0-9]", "", str(body.get("uploadId") or ""))
            idx = int(body.get("chunkIndex") or 0)
            chunk = files.get("chunk")
            folder = (TMP_CHUNK_DIR / upload_id).resolve()
            if not upload_id or not str(folder).startswith(str(TMP_CHUNK_DIR) + os.sep) or not folder.is_dir() or not chunk:
                return self._err(400, "INVALID_CHUNK")
            (folder / f"{idx:06d}.part").write_bytes(chunk["data"])
            return self._ok({"received": idx})

        if action == "reals_upload_finalize":
            upload_id = re.sub(r"[^a-f0-9]", "", str(body.get("uploadId") or ""))
            folder = (TMP_CHUNK_DIR / upload_id).resolve()
            if not upload_id or not str(folder).startswith(str(TMP_CHUNK_DIR) + os.sep) or not folder.is_dir():
                return self._err(400, "INVALID_UPLOAD")
            parts = sorted(folder.glob("*.part"))
            merged = b"".join(p.read_bytes() for p in parts)
            shutil.rmtree(folder, ignore_errors=True)
            mime = str(body.get("mime") or "video/mp4").lower()
            fname = str(body.get("fileName") or "reel.mp4").strip() or "reel.mp4"
            video_url, err = save_uploaded_file({"data": merged, "mime": mime, "filename": fname}, "reel")
            if err or not video_url:
                return self._err(400, err or "UPLOAD_FAILED")
            cover_url = ""
            if files.get("cover"):
                cover_url, _ = save_uploaded_file(files["cover"], "cover")
                cover_url = cover_url or ""
            caption = str(body.get("caption") or "").strip()[:1000]
            duration = max(0, int(float(body.get("durationSec") or 0)))
            options_raw = str(body.get("options") or "{}")
            cur = conn.execute(
                """
                INSERT INTO reels_posts (author_id, video_url, cover_url, caption, duration_sec, options_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, video_url, cover_url, caption, duration, options_raw, now, now),
            )
            conn.commit()
            r = conn.execute("SELECT * FROM reels_posts WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._ok({"reel": format_reel(conn, r, uid)})

        if action == "reals_delete":
            rid = int(body.get("reelId") or 0)
            if is_user_admin(me):
                cur = conn.execute("UPDATE reels_posts SET is_deleted = 1 WHERE id = ?", (rid,))
            else:
                cur = conn.execute("UPDATE reels_posts SET is_deleted = 1 WHERE id = ? AND author_id = ?", (rid, uid))
            conn.commit()
            if cur.rowcount == 0:
                return self._err(403, "FORBIDDEN")
            return self._ok({"deleted": True})

        if action in ("reals_toggle_like", "reals_toggle_repost", "reals_toggle_favorite"):
            rid = int(body.get("reelId") or 0)
            tbl, col = {
                "reals_toggle_like": ("reels_likes", "likes_count"),
                "reals_toggle_repost": ("reels_reposts", "reposts_count"),
                "reals_toggle_favorite": ("reels_favorites", None),
            }[action]
            exists = conn.execute(f"SELECT 1 FROM {tbl} WHERE reel_id = ? AND user_id = ?", (rid, uid)).fetchone()
            if exists:
                conn.execute(f"DELETE FROM {tbl} WHERE reel_id = ? AND user_id = ?", (rid, uid))
                active = False
            else:
                conn.execute(f"INSERT INTO {tbl} (reel_id, user_id, created_at) VALUES (?, ?, ?)", (rid, uid, now))
                active = True
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE reel_id = ?", (rid,)).fetchone()[0]
            if col:
                conn.execute(f"UPDATE reels_posts SET {col} = ? WHERE id = ?", (cnt, rid))
            conn.commit()
            r = conn.execute("SELECT * FROM reels_posts WHERE id = ?", (rid,)).fetchone()
            formatted = format_reel(conn, r, uid) if r else None
            resp_data = {"active": active, "reel": formatted}
            if action == "reals_toggle_like":
                resp_data.update({"liked": active, "isLiked": active, "likesCount": int(cnt)})
            elif action == "reals_toggle_repost":
                resp_data.update({"reposted": active, "isReposted": active, "repostsCount": int(cnt)})
            else:
                resp_data.update({"favorited": active, "isFavorited": active, "favoritesCount": int(cnt)})
            return self._ok(resp_data)

        if action == "reals_record_view":
            rid = int(body.get("reelId") or 0)
            cur = conn.execute("INSERT OR IGNORE INTO reels_views (reel_id, viewer_id, created_at) VALUES (?, ?, ?)", (rid, uid, now))
            if cur.rowcount:
                conn.execute("UPDATE reels_posts SET views_count = views_count + 1 WHERE id = ?", (rid,))
            conn.commit()
            return self._ok({"ok": True})

        if action == "reals_list_comments":
            rid = int(body.get("reelId") or 0)
            rows = conn.execute(
                """
                SELECT c.*, u.display_name, u.username, u.photo_url, u.is_premium, u.premium_until, u.premium_badge_color
                FROM reels_comments c
                JOIN users u ON u.id = c.author_id
                WHERE c.reel_id = ? AND c.is_deleted = 0
                ORDER BY c.id DESC LIMIT 200
                """,
                (rid,),
            ).fetchall()
            items = []
            for c in rows:
                liked = conn.execute(
                    "SELECT 1 FROM reels_comment_likes WHERE comment_id = ? AND user_id = ?", (c["id"], uid)
                ).fetchone() is not None
                c_prem = is_user_premium(c)
                c_badge = c["premium_badge_color"] or "#3B82F6"
                c_name = c["display_name"] or c["username"] or "GetWhet"
                is_own_c = int(c["author_id"]) == int(uid) or is_user_admin(me)
                items.append(
                    {
                        "id": str(c["id"]),
                        "reelId": str(c["reel_id"]),
                        "parentId": str(c["parent_id"]) if c["parent_id"] else None,
                        "authorId": str(c["author_id"]),
                        "authorName": c_name,
                        "authorUsername": c["username"] or "",
                        "authorPhotoURL": c["photo_url"] or "",
                        "author": {
                            "uid": str(c["author_id"]),
                            "displayName": c_name,
                            "username": c["username"] or "",
                            "photoURL": c["photo_url"] or "",
                            "isPremium": c_prem,
                            "premiumBadgeColor": c_badge,
                        },
                        "text": c["text"],
                        "mediaUrl": c["media_url"] or "" if "media_url" in c.keys() else "",
                        "mediaType": c["media_type"] or "" if "media_type" in c.keys() else "",
                        "stickerKind": c["sticker_kind"] or "" if "sticker_kind" in c.keys() else "",
                        "likesCount": int(c["likes_count"] or 0),
                        "liked": liked,
                        "isLiked": liked,
                        "isOwn": is_own_c,
                        "createdAt": c["created_at"],
                    }
                )
            return self._ok({"comments": items})

        if action == "reals_add_comment":
            rid = int(body.get("reelId") or 0)
            text = str(body.get("text") or "").strip()[:500]
            parent_id = int(body["parentId"]) if body.get("parentId") else None
            media_url = str(body.get("stickerUrl") or body.get("mediaUrl") or "").strip()[:500]
            media_type = str(body.get("mediaType") or "").strip()[:32]
            sticker_kind = str(body.get("stickerKind") or "").strip()[:32]
            if files.get("media"):
                saved_url, err = save_uploaded_file(files["media"], "rcomment")
                if err:
                    return self._err(400, err)
                media_url = saved_url
                mime = str(files["media"].get("mime") or "")
                media_type = "video_sticker" if mime.startswith("video/") else "image"
            elif media_url and not media_type:
                media_type = "video_sticker" if sticker_kind == "video" else "sticker"
            if not text and not media_url:
                return self._err(400, "EMPTY_COMMENT")
            cur = conn.execute(
                "INSERT INTO reels_comments (reel_id, parent_id, author_id, text, media_url, media_type, sticker_kind, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, parent_id, uid, text, media_url, media_type, sticker_kind, now),
            )
            conn.execute("UPDATE reels_posts SET comments_count = comments_count + 1 WHERE id = ?", (rid,))
            conn.commit()
            total_c = conn.execute("SELECT comments_count FROM reels_posts WHERE id = ?", (rid,)).fetchone()
            c_name = me["display_name"] or me["username"] or "GetWhet"
            comment_obj = {
                "id": str(cur.lastrowid),
                "reelId": str(rid),
                "parentId": str(parent_id) if parent_id else None,
                "authorId": str(uid),
                "authorName": c_name,
                "authorUsername": me["username"] or "",
                "authorPhotoURL": me["photo_url"] or "",
                "author": {
                    "uid": str(uid),
                    "displayName": c_name,
                    "username": me["username"] or "",
                    "photoURL": me["photo_url"] or "",
                    "isPremium": is_user_premium(me),
                    "premiumBadgeColor": me["premium_badge_color"] or "#3B82F6",
                },
                "text": text,
                "mediaUrl": media_url,
                "mediaType": media_type,
                "stickerKind": sticker_kind,
                "likesCount": 0,
                "liked": False,
                "isLiked": False,
                "isOwn": True,
                "createdAt": now,
            }
            return self._ok(
                {
                    "id": str(cur.lastrowid),
                    "commentsCount": int(total_c["comments_count"] or 0) if total_c else 1,
                    "comment": comment_obj,
                }
            )

        if action == "upload_sticker":
            f = files.get("file") or files.get("media")
            if not f:
                return self._err(400, "NO_FILE")
            saved_url, err = save_uploaded_file(f, "sticker")
            if err:
                return self._err(400, err)
            mime = str(f.get("mime") or "")
            kind = "video" if mime.startswith("video/") else "image"
            name = str(body.get("name") or "Стикер").strip()[:32]
            return self._ok({"sticker": {"url": saved_url, "kind": kind, "name": name}})

        if action == "streak_restore":
            peer_uid = str(body.get("peerUid") or "").strip()[:64]
            month_key = utc_now().strftime("%Y-%m")
            used = int(
                conn.execute(
                    "SELECT COUNT(*) FROM streak_restores WHERE user_id = ? AND month_key = ?",
                    (uid, month_key),
                ).fetchone()[0]
                or 0
            )
            if used >= 4:
                return self._err(400, "STREAK_RESTORE_LIMIT", {"used": used, "max": 4})
            conn.execute(
                "INSERT INTO streak_restores (user_id, peer_uid, month_key, created_at) VALUES (?, ?, ?, ?)",
                (uid, peer_uid, month_key, now),
            )
            conn.commit()
            return self._ok({"restored": True, "used": used + 1, "remaining": max(0, 3 - used), "monthKey": month_key})

        if action == "reals_delete_comment":
            cmid = int(body.get("commentId") or 0)
            row = conn.execute("SELECT reel_id, author_id FROM reels_comments WHERE id = ?", (cmid,)).fetchone()
            if not row or (int(row["author_id"]) != uid and not is_user_admin(me)):
                return self._err(403, "FORBIDDEN")
            conn.execute("UPDATE reels_comments SET is_deleted = 1 WHERE id = ?", (cmid,))
            conn.execute("UPDATE reels_posts SET comments_count = MAX(0, comments_count - 1) WHERE id = ?", (row["reel_id"],))
            conn.commit()
            total_c = conn.execute("SELECT comments_count FROM reels_posts WHERE id = ?", (row["reel_id"],)).fetchone()
            return self._ok({"deleted": True, "commentsCount": int(total_c["comments_count"] or 0) if total_c else 0})

        if action == "reals_toggle_comment_like":
            cmid = int(body.get("commentId") or 0)
            exists = conn.execute("SELECT 1 FROM reels_comment_likes WHERE comment_id = ? AND user_id = ?", (cmid, uid)).fetchone()
            if exists:
                conn.execute("DELETE FROM reels_comment_likes WHERE comment_id = ? AND user_id = ?", (cmid, uid))
                active = False
            else:
                conn.execute("INSERT INTO reels_comment_likes (comment_id, user_id, created_at) VALUES (?, ?, ?)", (cmid, uid, now))
                active = True
            cnt = conn.execute("SELECT COUNT(*) FROM reels_comment_likes WHERE comment_id = ?", (cmid,)).fetchone()[0]
            conn.execute("UPDATE reels_comments SET likes_count = ? WHERE id = ?", (cnt, cmid))
            conn.commit()
            return self._ok({"liked": active, "likesCount": int(cnt)})

        # ---------- CHANNELS & GROUPS ----------
        if action == "channels_list":
            kind = str(body.get("kind") or "").strip()
            if kind in ("channel", "group"):
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.* FROM channels c
                    LEFT JOIN channel_members m ON m.channel_id = c.id AND m.user_id = ?
                    WHERE c.kind = ? AND (c.is_private = 0 OR m.user_id IS NOT NULL)
                    ORDER BY c.subscribers_count DESC, c.id DESC LIMIT 60
                    """,
                    (uid, kind),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.* FROM channels c
                    LEFT JOIN channel_members m ON m.channel_id = c.id AND m.user_id = ?
                    WHERE c.is_private = 0 OR m.user_id IS NOT NULL
                    ORDER BY c.subscribers_count DESC, c.id DESC LIMIT 60
                    """,
                    (uid,),
                ).fetchall()
            return self._ok({"channels": [format_channel(conn, r, uid) for r in rows]})

        if action == "channels_create":
            name = str(body.get("name") or "").strip()[:60]
            kind = "group" if body.get("kind") == "group" else "channel"
            uname = str(body.get("username") or "").strip() or f"{kind}_{secrets.token_hex(4)}"
            uname_l = re.sub(r"[^a-z0-9_]", "", uname.lower())[:32] or f"{kind}_{secrets.token_hex(4)}"
            is_priv = 1 if body.get("isPrivate") else 0
            desc = str(body.get("description") or "").strip()[:240]
            if not name:
                return self._err(400, "INVALID_NAME")
            if conn.execute("SELECT 1 FROM channels WHERE username_lower = ?", (uname_l,)).fetchone():
                return self._err(409, "USERNAME_TAKEN")
            invite = secrets.token_hex(12) if is_priv else None
            cur = conn.execute(
                """
                INSERT INTO channels (owner_id, kind, name, username, username_lower, is_private, invite_token, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, kind, name, uname, uname_l, is_priv, invite, desc, now, now),
            )
            chid = cur.lastrowid
            conn.execute("INSERT INTO channel_members (channel_id, user_id, role, created_at) VALUES (?, ?, 'owner', ?)", (chid, uid, now))
            conn.commit()
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            return self._ok({"channel": format_channel(conn, ch, uid)})

        if action == "channels_get":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            conn.execute("UPDATE channel_posts SET views_count = COALESCE(views_count, 0) + 1 WHERE channel_id = ? AND is_deleted = 0", (chid,))
            conn.commit()
            posts = conn.execute(
                """
                SELECT p.*, u.display_name, u.username, u.photo_url
                FROM channel_posts p JOIN users u ON u.id = p.author_id
                WHERE p.channel_id = ? AND p.is_deleted = 0
                ORDER BY p.id ASC LIMIT 120
                """,
                (chid,),
            ).fetchall()
            post_items = []
            for p in posts:
                raw_react = p["reactions_json"] if "reactions_json" in p.keys() else "{}"
                try:
                    rmap = json.loads(raw_react or "{}")
                except Exception:
                    rmap = {}
                counts: Dict[str, int] = {}
                my_react = None
                for k, v in rmap.items():
                    if isinstance(v, list):
                        counts[k] = len(v)
                        if str(uid) in [str(x) for x in v]:
                            my_react = k
                    elif isinstance(v, (int, float)):
                        counts[k] = int(v)
                post_items.append(
                    {
                        "id": str(p["id"]),
                        "channelId": str(p["channel_id"]),
                        "authorId": str(p["author_id"]),
                        "authorName": p["display_name"] or "GetWhet",
                        "author": {
                            "uid": str(p["author_id"]),
                            "displayName": p["display_name"] or "GetWhet",
                            "username": p["username"] or "",
                            "photoURL": p["photo_url"] or "",
                        },
                        "text": p["text"],
                        "mediaUrl": p["media_url"] or "",
                        "mediaType": p["media_type"] or "",
                        "isSilent": bool(p["is_silent"]),
                        "isPinned": bool(p["is_pinned"]) if "is_pinned" in p.keys() else False,
                        "viewsCount": max(1, int(p["views_count"] or 1)),
                        "reactions": counts,
                        "myReaction": my_react,
                        "editedAt": p["edited_at"] if "edited_at" in p.keys() else None,
                        "createdAt": p["created_at"],
                    }
                )
            return self._ok(
                {
                    "channel": format_channel(conn, ch, uid),
                    "posts": post_items,
                }
            )

        if action == "channels_subscribe":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            role = "owner" if int(ch["owner_id"]) == int(uid) else "member"
            conn.execute("INSERT OR IGNORE INTO channel_members (channel_id, user_id, role, created_at) VALUES (?, ?, ?, ?)", (chid, uid, role, now))
            cnt = conn.execute("SELECT COUNT(*) FROM channel_members WHERE channel_id = ?", (chid,)).fetchone()[0]
            conn.execute("UPDATE channels SET subscribers_count = ? WHERE id = ?", (max(1, int(cnt)), chid))
            conn.commit()
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            return self._ok({"channel": format_channel(conn, ch, uid) if ch else None})

        if action == "channels_unsubscribe":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            if int(ch["owner_id"]) == int(uid):
                return self._err(400, "OWNER_CANNOT_UNSUBSCRIBE", {"channel": format_channel(conn, ch, uid)})
            conn.execute("DELETE FROM channel_members WHERE channel_id = ? AND user_id = ? AND role != 'owner'", (chid, uid))
            cnt = conn.execute("SELECT COUNT(*) FROM channel_members WHERE channel_id = ?", (chid,)).fetchone()[0]
            conn.execute("UPDATE channels SET subscribers_count = ? WHERE id = ?", (max(1, int(cnt)), chid))
            conn.commit()
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            return self._ok({"unsubscribed": True, "channel": format_channel(conn, ch, uid) if ch else None})

        if action == "channels_post":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            is_owner = int(ch["owner_id"]) == int(uid)
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
            if not is_owner and (not mem or (ch["kind"] == "channel" and mem["role"] not in ("owner", "admin"))):
                return self._err(403, "FORBIDDEN")
            text = str(body.get("text") or "").strip()[:4000]
            media_url = ""
            media_type = ""
            if files.get("media"):
                media_url, err = save_uploaded_file(files["media"], "channel")
                if err:
                    return self._err(400, err)
                media_type = "video" if str(files["media"].get("mime", "")).startswith("video/") else "image"
            if not text and not media_url:
                return self._err(400, "EMPTY_POST")
            cur = conn.execute(
                "INSERT INTO channel_posts (channel_id, author_id, text, media_url, media_type, is_silent, views_count, is_pinned, reactions_json, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, 0, '{}', ?)",
                (chid, uid, text, media_url or "", media_type, 1 if body.get("isSilent") else 0, now),
            )
            conn.commit()
            post_obj = {
                "id": str(cur.lastrowid),
                "channelId": str(chid),
                "authorId": str(uid),
                "authorName": me["display_name"] or "GetWhet",
                "text": text,
                "mediaUrl": media_url or "",
                "mediaType": media_type,
                "isSilent": bool(body.get("isSilent")),
                "isPinned": False,
                "viewsCount": 1,
                "reactions": {},
                "myReaction": None,
                "editedAt": None,
                "createdAt": now,
            }
            return self._ok({"id": str(cur.lastrowid), "post": post_obj})

        if action == "channels_delete_post":
            pid = int(body.get("postId") or 0)
            row = conn.execute("SELECT channel_id, author_id FROM channel_posts WHERE id = ?", (pid,)).fetchone()
            if not row:
                return self._err(404, "POST_NOT_FOUND")
            ch = conn.execute("SELECT owner_id FROM channels WHERE id = ?", (row["channel_id"],)).fetchone()
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (row["channel_id"], uid)).fetchone()
            allowed = int(row["author_id"]) == int(uid) or (ch and int(ch["owner_id"]) == int(uid)) or (mem and mem["role"] in ("owner", "admin"))
            if not allowed:
                return self._err(403, "FORBIDDEN")
            conn.execute("UPDATE channel_posts SET is_deleted = 1 WHERE id = ?", (pid,))
            conn.commit()
            return self._ok({"deleted": True})

        if action == "channels_edit_post":
            pid = int(body.get("postId") or 0)
            text = str(body.get("text") or "").strip()[:4000]
            row = conn.execute("SELECT * FROM channel_posts WHERE id = ? AND is_deleted = 0", (pid,)).fetchone()
            if not row:
                return self._err(404, "POST_NOT_FOUND")
            ch = conn.execute("SELECT owner_id FROM channels WHERE id = ?", (row["channel_id"],)).fetchone()
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (row["channel_id"], uid)).fetchone()
            allowed = int(row["author_id"]) == int(uid) or (ch and int(ch["owner_id"]) == int(uid)) or (mem and mem["role"] in ("owner", "admin"))
            if not allowed:
                return self._err(403, "FORBIDDEN")
            conn.execute("UPDATE channel_posts SET text = ?, edited_at = ? WHERE id = ?", (text, now, pid))
            conn.commit()
            return self._ok({"post": {"id": str(pid), "text": text, "editedAt": now}})

        if action == "channels_pin_post":
            chid = int(body.get("channelId") or 0)
            pid = int(body.get("postId") or 0)
            pinned = 1 if body.get("pinned", True) else 0
            ch = conn.execute("SELECT owner_id FROM channels WHERE id = ?", (chid,)).fetchone()
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
            if not ch or (int(ch["owner_id"]) != int(uid) and not (mem and mem["role"] in ("owner", "admin"))):
                return self._err(403, "FORBIDDEN")
            conn.execute("UPDATE channel_posts SET is_pinned = 0 WHERE channel_id = ?", (chid,))
            if pinned:
                conn.execute("UPDATE channel_posts SET is_pinned = 1 WHERE id = ? AND channel_id = ?", (pid, chid))
            conn.commit()
            return self._ok({"pinned": bool(pinned), "postId": str(pid)})

        if action == "channels_react_post":
            pid = int(body.get("postId") or 0)
            emoji = str(body.get("emoji") or "👍").strip()[:8]
            row = conn.execute("SELECT reactions_json FROM channel_posts WHERE id = ? AND is_deleted = 0", (pid,)).fetchone()
            if not row:
                return self._err(404, "POST_NOT_FOUND")
            try:
                rmap = json.loads(row["reactions_json"] or "{}")
            except Exception:
                rmap = {}
            uid_s = str(uid)
            prev_em = None
            for k, v in list(rmap.items()):
                if isinstance(v, list) and uid_s in v:
                    prev_em = k
                    v.remove(uid_s)
                    if not v:
                        rmap.pop(k, None)
            my_react = None
            if prev_em != emoji:
                arr = rmap.get(emoji) if isinstance(rmap.get(emoji), list) else []
                arr.append(uid_s)
                rmap[emoji] = arr
                my_react = emoji
            conn.execute("UPDATE channel_posts SET reactions_json = ? WHERE id = ?", (json.dumps(rmap), pid))
            conn.commit()
            counts = {k: len(v) for k, v in rmap.items() if isinstance(v, list) and len(v) > 0}
            return self._ok({"reactions": counts, "myReaction": my_react})

        if action == "channels_stats":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            rows = conn.execute(
                "SELECT id, text, views_count, reactions_json FROM channel_posts WHERE channel_id = ? AND is_deleted = 0",
                (chid,),
            ).fetchall()
            posts_cnt = len(rows)
            total_views = sum(max(1, int(r["views_count"] or 1)) for r in rows)
            total_reactions = 0
            top_post = None
            best_v = -1
            for r in rows:
                v = max(1, int(r["views_count"] or 1))
                if v > best_v:
                    best_v = v
                    top_post = {"id": str(r["id"]), "text": r["text"] or "", "viewsCount": v}
                try:
                    rmap = json.loads(r["reactions_json"] or "{}")
                    for val in rmap.values():
                        total_reactions += len(val) if isinstance(val, list) else int(val or 0)
                except Exception:
                    pass
            return self._ok(
                {
                    "subscribersCount": max(1, int(ch["subscribers_count"] or 1)),
                    "postsCount": posts_cnt,
                    "totalViews": total_views,
                    "avgViews": int(round(total_views / posts_cnt)) if posts_cnt else 0,
                    "totalReactions": total_reactions,
                    "topPost": top_post,
                }
            )

        if action == "channels_update":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            is_owner = int(ch["owner_id"]) == int(uid)
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
            if not is_owner and not (mem and mem["role"] in ("owner", "admin")):
                return self._err(403, "FORBIDDEN")

            name = str(body.get("name")).strip()[:80] if body.get("name") is not None else ch["name"]
            if len(name) < 2:
                return self._err(400, "INVALID_CHANNEL_NAME")
            description = str(body.get("description")).strip()[:400] if body.get("description") is not None else (ch["description"] or "")
            is_private = (1 if str(body.get("isPrivate")).lower() in ("1", "true", "yes") else 0) if "isPrivate" in body else int(ch["is_private"] or 0)
            username = ch["username"]
            username_lower = ch["username_lower"]
            if body.get("username") is not None:
                raw_un = re.sub(r"[^a-zA-Z0-9_]", "", str(body.get("username") or "").lstrip("@").strip())[:32]
                if len(raw_un) >= 3:
                    cand_low = raw_un.lower()
                    dup = conn.execute(
                        "SELECT id FROM channels WHERE username_lower = ? AND id != ?",
                        (cand_low, chid),
                    ).fetchone()
                    if dup:
                        return self._err(409, "USERNAME_TAKEN")
                    username = raw_un
                    username_lower = cand_low

            invite_token = ch["invite_token"]
            if str(body.get("regenerateInvite") or "").lower() in ("1", "true", "yes") or (is_private and not invite_token):
                invite_token = secrets.token_urlsafe(12)

            avatar_url = ch["avatar_url"] or ""
            if files.get("avatar"):
                saved_url, err = save_uploaded_file(files["avatar"], "chav")
                if err:
                    return self._err(400, err)
                avatar_url = saved_url or avatar_url

            conn.execute(
                """
                UPDATE channels
                SET name = ?, description = ?, is_private = ?, username = ?, username_lower = ?,
                    invite_token = ?, avatar_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, description, is_private, username, username_lower, invite_token, avatar_url, now, chid),
            )
            conn.commit()
            ch_updated = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            return self._ok({"channel": format_channel(conn, ch_updated, uid)})

        if action == "channels_members":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            if int(ch["is_private"] or 0):
                is_mem = int(ch["owner_id"]) == int(uid) or bool(
                    conn.execute("SELECT 1 FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
                )
                if not is_mem:
                    return self._err(403, "FORBIDDEN")
            rows = conn.execute(
                """
                SELECT cm.role, cm.created_at AS joined_at, u.id, u.display_name, u.username, u.photo_url, u.is_online, u.last_seen
                FROM channel_members cm
                JOIN users u ON u.id = cm.user_id
                WHERE cm.channel_id = ?
                ORDER BY CASE cm.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, cm.created_at ASC
                LIMIT 200
                """,
                (chid,),
            ).fetchall()
            members = [
                {
                    "uid": str(r["id"]),
                    "displayName": r["display_name"] or r["username"] or f"User #{r['id']}",
                    "username": r["username"] or "",
                    "photoURL": r["photo_url"] or "",
                    "isOnline": bool(r["is_online"]),
                    "lastSeen": r["last_seen"],
                    "role": "owner" if int(r["id"]) == int(ch["owner_id"]) else (r["role"] or "member"),
                    "joinedAt": r["joined_at"],
                }
                for r in rows
            ]
            return self._ok({"members": members})

        if action == "channels_add_members":
            chid = int(body.get("channelId") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            is_owner = int(ch["owner_id"]) == int(uid)
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
            if not is_owner and not (mem and mem["role"] in ("owner", "admin")):
                return self._err(403, "FORBIDDEN")
            raw_ids = body.get("memberIds")
            if not isinstance(raw_ids, list):
                raw_ids = []
            for raw_mid in raw_ids[:50]:
                try:
                    mid = int(raw_mid)
                except (TypeError, ValueError):
                    continue
                if mid <= 0:
                    continue
                exists = conn.execute("SELECT id FROM users WHERE id = ? AND is_banned = 0", (mid,)).fetchone()
                if exists:
                    role = "owner" if mid == int(ch["owner_id"]) else "member"
                    conn.execute(
                        "INSERT OR IGNORE INTO channel_members (channel_id, user_id, role, created_at) VALUES (?, ?, ?, ?)",
                        (chid, mid, role, now),
                    )
            cnt = conn.execute("SELECT COUNT(*) FROM channel_members WHERE channel_id = ?", (chid,)).fetchone()[0]
            conn.execute("UPDATE channels SET subscribers_count = ?, updated_at = ? WHERE id = ?", (max(1, int(cnt)), now, chid))
            conn.commit()
            ch_updated = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            return self._ok({"channel": format_channel(conn, ch_updated, uid)})

        if action == "channels_set_role":
            chid = int(body.get("channelId") or 0)
            tid = int(body.get("targetUid") or 0)
            role = "admin" if str(body.get("role") or "").strip().lower() == "admin" else "member"
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            if int(ch["owner_id"]) != int(uid):
                return self._err(403, "OWNER_ONLY")
            if tid == int(ch["owner_id"]):
                return self._err(400, "CANNOT_CHANGE_OWNER_ROLE")
            cur = conn.execute(
                "UPDATE channel_members SET role = ? WHERE channel_id = ? AND user_id = ?",
                (role, chid, tid),
            )
            conn.commit()
            if cur.rowcount == 0:
                return self._err(404, "MEMBER_NOT_FOUND")
            return self._ok({"updated": True, "role": role})

        if action == "channels_remove_member":
            chid = int(body.get("channelId") or 0)
            tid = int(body.get("targetUid") or 0)
            ch = conn.execute("SELECT * FROM channels WHERE id = ?", (chid,)).fetchone()
            if not ch:
                return self._err(404, "CHANNEL_NOT_FOUND")
            is_owner = int(ch["owner_id"]) == int(uid)
            mem = conn.execute("SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?", (chid, uid)).fetchone()
            if not is_owner and not (mem and mem["role"] in ("owner", "admin")):
                return self._err(403, "FORBIDDEN")
            if tid == int(ch["owner_id"]):
                return self._err(400, "CANNOT_REMOVE_OWNER")
            conn.execute("DELETE FROM channel_members WHERE channel_id = ? AND user_id = ? AND role != 'owner'", (chid, tid))
            cnt = conn.execute("SELECT COUNT(*) FROM channel_members WHERE channel_id = ?", (chid,)).fetchone()[0]
            conn.execute("UPDATE channels SET subscribers_count = ?, updated_at = ? WHERE id = ?", (max(1, int(cnt)), now, chid))
            conn.commit()
            return self._ok({"removed": True})

        if action == "channels_delete":
            chid = int(body.get("channelId") or 0)
            cur = conn.execute("DELETE FROM channels WHERE id = ? AND owner_id = ?", (chid, uid))
            conn.commit()
            if cur.rowcount == 0:
                return self._err(403, "FORBIDDEN")
            return self._ok({"deleted": True})

        # ---------- STARS & TELEGRAM-STYLE STORE (LIMITED NFT & GIFTS) ----------
        if action == "store_catalog":
            me_row = conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()
            balance = int(me_row["stars_balance"] or 0) if me_row else 0
            minted_rows = conn.execute(
                "SELECT item_key, COUNT(*) AS cnt FROM user_collectibles WHERE kind = 'nft' GROUP BY item_key"
            ).fetchall()
            minted_map = {r["item_key"]: int(r["cnt"] or 0) for r in minted_rows}
            nft_stock = {}
            for key, cfg in NFT_CATALOG_SERVER.items():
                supply = int(cfg["supply"])
                minted = minted_map.get(key, 0)
                remaining = max(0, supply - minted)
                nft_stock[key] = {
                    "supply": supply,
                    "minted": minted,
                    "remaining": remaining,
                    "soldOut": remaining <= 0,
                    "stars": int(cfg["stars"]),
                }
            gift_prices = {key: {"stars": int(cfg["stars"])} for key, cfg in GIFT_CATALOG_SERVER.items()}
            return self._ok({
                "starsBalance": balance,
                "nfts": nft_stock,
                "gifts": gift_prices,
            })

        if action == "stars_buy":
            pack_id = str(body.get("packId") or "").strip()
            pack = STAR_PACKS_SERVER.get(pack_id)
            if not pack:
                return self._err(400, "INVALID_STAR_PACK")
            add_stars = int(pack["stars"])
            with DB_LOCK:
                conn.execute(
                    "UPDATE users SET stars_balance = COALESCE(stars_balance, 0) + ?, updated_at = ? WHERE id = ?",
                    (add_stars, now, uid),
                )
                conn.execute(
                    "INSERT INTO star_transactions (user_id, delta, reason, meta_json, created_at) VALUES (?, ?, 'purchase_pack', ?, ?)",
                    (uid, add_stars, json.dumps({"packId": pack_id}), now),
                )
                conn.commit()
                new_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
            return self._ok({"starsBalance": new_bal, "added": add_stars, "packId": pack_id})

        if action == "store_buy_collectible":
            kind = "nft" if body.get("kind") == "nft" else "gift"
            item_key = str(body.get("itemKey") or "").strip()
            raw_tid = body.get("targetUid")
            tid = int(raw_tid) if raw_tid else uid
            note = str(body.get("note") or "").strip()[:140]
            if kind == "nft":
                cfg = NFT_CATALOG_SERVER.get(item_key)
                if not cfg:
                    return self._err(400, "INVALID_NFT")
            else:
                cfg = GIFT_CATALOG_SERVER.get(item_key)
                if not cfg:
                    return self._err(400, "INVALID_GIFT")
            target = conn.execute("SELECT id FROM users WHERE id = ? AND is_banned = 0", (tid,)).fetchone()
            if not target:
                return self._err(404, "USER_NOT_FOUND")
            if tid != uid:
                blocked = conn.execute(
                    "SELECT 1 FROM blocks WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
                    (uid, tid, tid, uid),
                ).fetchone()
                if blocked:
                    return self._err(403, "USER_BLOCKED")
            price = int(cfg["stars"])
            with DB_LOCK:
                me_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
                if me_bal < price:
                    return self._err(400, "INSUFFICIENT_STARS")
                serial = None
                remaining = None
                if kind == "nft":
                    supply = int(cfg["supply"])
                    minted = int(conn.execute(
                        "SELECT COUNT(*) FROM user_collectibles WHERE kind = 'nft' AND item_key = ?",
                        (item_key,),
                    ).fetchone()[0] or 0)
                    if minted >= supply:
                        return self._err(409, "NFT_SOLD_OUT")
                    mx = int(conn.execute(
                        "SELECT COALESCE(MAX(serial_num), 0) FROM user_collectibles WHERE kind = 'nft' AND item_key = ?",
                        (item_key,),
                    ).fetchone()[0] or 0)
                    serial = mx + 1
                    remaining = max(0, supply - (minted + 1))
                conn.execute(
                    "UPDATE users SET stars_balance = stars_balance - ?, updated_at = ? WHERE id = ?",
                    (price, now, uid),
                )
                cur = conn.execute(
                    "INSERT INTO user_collectibles (user_id, from_user_id, kind, item_key, serial_num, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tid, uid, kind, item_key, serial, note, now),
                )
                conn.execute(
                    "INSERT INTO star_transactions (user_id, delta, reason, meta_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (uid, -price, f"buy_{kind}", json.dumps({"itemKey": item_key, "targetUid": str(tid), "serialNum": serial}), now),
                )
                conn.commit()
                new_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
            return self._ok({
                "starsBalance": new_bal,
                "remaining": remaining,
                "item": {
                    "id": str(cur.lastrowid),
                    "kind": kind,
                    "itemKey": item_key,
                    "serialNum": serial,
                    "note": note,
                    "isHidden": False,
                    "fromUid": str(uid),
                    "createdAt": now,
                },
            })

        # ---------- COLLECTIBLES (ANIMATED NFT & GIFTS) ----------
        if action == "collectibles_list":
            tid = int(body.get("targetUid") or body.get("uid") or uid)
            target = conn.execute("SELECT * FROM users WHERE id = ?", (tid,)).fetchone()
            if not target:
                return self._err(404, "USER_NOT_FOUND")
            if tid == uid:
                rows = conn.execute(
                    """
                    SELECT uc.*, fu.display_name AS from_name, fu.username AS from_username, fu.photo_url AS from_photo
                    FROM user_collectibles uc
                    LEFT JOIN users fu ON fu.id = uc.from_user_id
                    WHERE uc.user_id = ?
                    ORDER BY uc.id DESC
                    """,
                    (tid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT uc.*, fu.display_name AS from_name, fu.username AS from_username, fu.photo_url AS from_photo
                    FROM user_collectibles uc
                    LEFT JOIN users fu ON fu.id = uc.from_user_id
                    WHERE uc.user_id = ? AND uc.is_hidden = 0
                    ORDER BY uc.id DESC
                    """,
                    (tid,),
                ).fetchall()
            me_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
            return self._ok(
                {
                    "pinnedNftKey": target["pinned_nft_key"],
                    "flameDays": int(target["flame_days"] or 0),
                    "flameName": target["flame_name"] or "",
                    "starsBalance": me_bal,
                    "items": [
                        {
                            "id": str(r["id"]),
                            "kind": r["kind"],
                            "itemKey": r["item_key"],
                            "serialNum": r["serial_num"] if r["kind"] == "nft" else None,
                            "note": r["note"] or "",
                            "isHidden": bool(r["is_hidden"]),
                            "fromUid": str(r["from_user_id"]) if r["from_user_id"] else None,
                            "fromDisplayName": r["from_name"] or "GetWhet",
                            "fromUsername": r["from_username"] or "",
                            "fromPhotoURL": r["from_photo"] or "",
                            "createdAt": r["created_at"],
                        }
                        for r in rows
                    ],
                }
            )

        if action == "collectibles_send_gift":
            tid = int(body.get("targetUid") or 0)
            item_key = str(body.get("itemKey") or "").strip()
            note = str(body.get("note") or "").strip()[:140]
            if not tid or item_key not in GIFT_KEYS:
                return self._err(400, "INVALID_GIFT")
            blocked = conn.execute(
                "SELECT 1 FROM blocks WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
                (uid, tid, tid, uid),
            ).fetchone()
            if blocked:
                return self._err(403, "USER_BLOCKED")
            price = int(GIFT_CATALOG_SERVER[item_key]["stars"])
            with DB_LOCK:
                me_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
                if me_bal < price:
                    return self._err(400, "INSUFFICIENT_STARS")
                conn.execute("UPDATE users SET stars_balance = stars_balance - ?, updated_at = ? WHERE id = ?", (price, now, uid))
                cur = conn.execute(
                    "INSERT INTO user_collectibles (user_id, from_user_id, kind, item_key, serial_num, note, created_at) VALUES (?, ?, 'gift', ?, NULL, ?, ?)",
                    (tid, uid, item_key, note, now),
                )
                conn.commit()
                new_bal = int(conn.execute("SELECT stars_balance FROM users WHERE id = ?", (uid,)).fetchone()["stars_balance"] or 0)
            return self._ok({"id": str(cur.lastrowid), "starsBalance": new_bal})

        if action == "collectibles_pin_nft":
            key = str(body.get("itemKey") or "").strip() or None
            if key:
                owned = conn.execute(
                    "SELECT 1 FROM user_collectibles WHERE user_id = ? AND kind = 'nft' AND item_key = ?",
                    (uid, key),
                ).fetchone()
                if not owned:
                    return self._err(403, "NFT_NOT_OWNED")
            conn.execute("UPDATE users SET pinned_nft_key = ?, updated_at = ? WHERE id = ?", (key, now, uid))
            conn.commit()
            return self._ok({"pinnedNftKey": key})

        if action == "collectibles_toggle_hide":
            cid = int(body.get("collectibleId") or 0)
            hidden_raw = body.get("hidden") if "hidden" in body else body.get("isHidden")
            hidden = 1 if hidden_raw else 0
            cur = conn.execute("UPDATE user_collectibles SET is_hidden = ? WHERE id = ? AND user_id = ?", (hidden, cid, uid))
            conn.commit()
            if cur.rowcount == 0:
                return self._err(403, "FORBIDDEN")
            return self._ok({"isHidden": bool(hidden)})

        if action == "collectibles_set_flame_name":
            fname = str(body.get("flameName") or "").strip()[:32]
            conn.execute("UPDATE users SET flame_name = ?, updated_at = ? WHERE id = ?", (fname, now, uid))
            conn.commit()
            return self._ok({"flameName": fname})

        # ---------- UNIVERSAL SEARCH, MODERATION & PREMIUM ----------
        if action == "universal_search":
            q = str(body.get("q") or body.get("query") or "").strip().lower().lstrip("@")
            like = f"%{q}%"
            users_rows = conn.execute(
                "SELECT * FROM users WHERE id != ? AND is_banned = 0 AND username != '' AND (lower(display_name) LIKE ? OR username_lower LIKE ?) LIMIT 20",
                (uid, like, like),
            ).fetchall()
            ch_rows = conn.execute(
                "SELECT * FROM channels WHERE is_private = 0 AND (lower(name) LIKE ? OR username_lower LIKE ?) LIMIT 20",
                (like, like),
            ).fetchall()
            bot_rows = conn.execute(
                "SELECT * FROM bots WHERE is_active = 1 AND (lower(name) LIKE ? OR username_lower LIKE ? OR lower(about) LIKE ?) ORDER BY is_system DESC, id DESC LIMIT 20",
                (like, like, like),
            ).fetchall()
            origin = self._request_origin_url()
            people_fmt = [format_profile(conn, u, uid) for u in users_rows]
            return self._ok(
                {
                    "people": people_fmt,
                    "users": people_fmt,
                    "channels": [format_channel(conn, c, uid) for c in ch_rows],
                    "bots": [format_bot(conn, b, uid, origin) for b in bot_rows],
                    "chats": [],
                }
            )

        if action == "get_blocked":
            rows = conn.execute("SELECT blocked_id FROM blocks WHERE blocker_id = ?", (uid,)).fetchall()
            return self._ok({"blockedUids": [str(r["blocked_id"]) for r in rows]})

        if action == "block_user":
            tid = int(body.get("targetUid") or 0)
            if tid and tid != uid:
                conn.execute("INSERT OR IGNORE INTO blocks (blocker_id, blocked_id, created_at) VALUES (?, ?, ?)", (uid, tid, now))
                conn.commit()
            return self._ok({"blocked": True})

        if action == "unblock_user":
            tid = int(body.get("targetUid") or 0)
            conn.execute("DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?", (uid, tid))
            conn.commit()
            return self._ok({"unblocked": True})

        if action == "report_content":
            conn.execute(
                """
                INSERT INTO reports (reporter_id, reported_uid, chat_id, message_id, target_type, target_id, reason, text_snapshot, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    int(body.get("reportedUid") or 0),
                    str(body.get("chatId") or "") or None,
                    int(body["messageId"]) if body.get("messageId") else None,
                    str(body.get("targetType") or "message")[:24],
                    int(body["targetId"]) if body.get("targetId") else None,
                    str(body.get("reason") or "spam")[:40],
                    str(body.get("textSnapshot") or "")[:500],
                    now,
                ),
            )
            conn.commit()
            return self._ok({"reported": True})

        if action == "delete_account":
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            conn.commit()
            return self._ok({"deleted": True})

        if action == "premium_status":
            st = conn.execute("SELECT * FROM premium_settings WHERE id = 1").fetchone()
            return self._ok(
                {
                    "isPremium": is_user_premium(me),
                    "premiumUntil": me["premium_until"],
                    "badgeColor": me["premium_badge_color"] or "#3B82F6",
                    "enabled": bool(st["enabled"]) if st else True,
                    "plans": [
                        {"id": "1m", "months": 1, "price": int(st["price_1m"])},
                        {"id": "3m", "months": 3, "price": int(st["price_3m"])},
                        {"id": "12m", "months": 12, "price": int(st["price_12m"])},
                    ],
                    "currency": st["currency"] if st else "RUB",
                }
            )

        if action == "premium_set_badge_color":
            color = str(body.get("color") or "").strip()
            if not re.match(r"^#[0-9a-fA-F]{6}$", color):
                return self._err(400, "INVALID_COLOR")
            conn.execute("UPDATE users SET premium_badge_color = ?, updated_at = ? WHERE id = ?", (color, now, uid))
            conn.commit()
            return self._ok({"badgeColor": color})

        if action == "premium_create_payment":
            st = conn.execute("SELECT * FROM premium_settings WHERE id = 1").fetchone()
            if not st or not int(st["enabled"] or 0):
                return self._err(400, "PREMIUM_PAYMENTS_DISABLED")
            receiver = str(st["yoomoney_receiver"] or "").strip()
            if not receiver:
                return self._err(400, "YOOMONEY_NOT_CONFIGURED")
            plan_id = str(body.get("planId") or "1m").strip()
            plan_map = {
                "1m": (1, int(st["price_1m"] or 199)),
                "3m": (3, int(st["price_3m"] or 499)),
                "12m": (12, int(st["price_12m"] or 1490)),
            }
            if plan_id not in plan_map:
                return self._err(400, "INVALID_PLAN")
            months, amount_rub = plan_map[plan_id]
            pay_type = "PC" if str(body.get("paymentType") or "AC").upper() == "PC" else "AC"
            label = f"gw_{uid}_{plan_id}_{secrets.token_hex(6)}"
            cur = conn.execute(
                """
                INSERT INTO premium_payments (user_id, plan_id, months, amount_rub, label, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (uid, plan_id, months, float(amount_rub), label, now, now),
            )
            conn.commit()
            return self._ok(
                {
                    "paymentId": str(cur.lastrowid),
                    "label": label,
                    "planId": plan_id,
                    "months": months,
                    "amountRub": amount_rub,
                    "checkoutAction": "https://yoomoney.ru/quickpay/confirm",
                    "checkoutFields": {
                        "receiver": receiver,
                        "quickpay-form": "button",
                        "paymentType": pay_type,
                        "sum": str(amount_rub),
                        "label": label,
                        "targets": f"GetWhet Premium ({months}m)",
                    },
                }
            )

        # ---------- ADMIN ROUTES (SERVER-VERIFIED) ----------
        if action.startswith("admin_"):
            if not is_user_admin(me):
                return self._err(403, "ADMIN_ONLY")

            if action == "admin_overview":
                online_cutoff = (utc_now() - timedelta(seconds=ONLINE_WINDOW_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
                users_cnt = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] or 0)
                online_cnt = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_online = 1 AND last_seen >= ?", (online_cutoff,)).fetchone()[0] or 0)
                premium_cnt = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_premium = 1").fetchone()[0] or 0)
                messages_cnt = int(conn.execute("SELECT COUNT(*) FROM messages WHERE deleted = 0").fetchone()[0] or 0)
                reals_cnt = int(conn.execute("SELECT COUNT(*) FROM reels_posts WHERE is_deleted = 0").fetchone()[0] or 0)
                channels_cnt = int(conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0] or 0)
                collectibles_cnt = int(conn.execute("SELECT COUNT(*) FROM user_collectibles").fetchone()[0] or 0)
                open_reports_cnt = int(conn.execute("SELECT COUNT(*) FROM reports WHERE status = 'open'").fetchone()[0] or 0)
                banned_cnt = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0] or 0)
                return self._ok(
                    {
                        "stats": {
                            "users": users_cnt,
                            "online": online_cnt,
                            "premium": premium_cnt,
                            "messages": messages_cnt,
                            "reals": reals_cnt,
                            "channels": channels_cnt,
                            "collectibles": collectibles_cnt,
                            "openReports": open_reports_cnt,
                            "banned": banned_cnt,
                        },
                        "usersCount": users_cnt,
                        "reelsCount": reals_cnt,
                        "messagesCount": messages_cnt,
                        "openReports": open_reports_cnt,
                    }
                )

            if action == "admin_list_users":
                q = str(body.get("query") or "").strip().lower()
                like = f"%{q}%"
                rows = conn.execute(
                    "SELECT * FROM users WHERE ? = '' OR lower(email) LIKE ? OR lower(display_name) LIKE ? OR username_lower LIKE ? ORDER BY id DESC LIMIT 100",
                    (q, like, like, like),
                ).fetchall()
                admin_users = []
                for r in rows:
                    prof = format_profile(conn, r, int(r["id"]))
                    prof["email"] = r["email"] or ""
                    prof["starsBalance"] = int(r["stars_balance"] or 0)
                    prof["isBanned"] = bool(r["is_banned"])
                    admin_users.append(prof)
                return self._ok({"users": admin_users})

            if action == "admin_set_user_banned":
                tid = int(body.get("targetUid") or 0)
                banned = 1 if body.get("banned") else 0
                conn.execute("UPDATE users SET is_banned = ?, updated_at = ? WHERE id = ?", (banned, now, tid))
                if banned:
                    conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (tid,))
                conn.commit()
                return self._ok({"banned": bool(banned)})

            if action == "admin_set_user_premium":
                tid = int(body.get("targetUid") or 0)
                raw_active = body.get("premium") if "premium" in body else body.get("isPremium")
                active = 1 if raw_active else 0
                months = max(1, min(60, int(body.get("months") or 1)))
                until = (utc_now() + timedelta(days=30 * months)).strftime("%Y-%m-%dT%H:%M:%SZ") if active else None
                conn.execute("UPDATE users SET is_premium = ?, premium_until = ?, updated_at = ? WHERE id = ?", (active, until, now, tid))
                conn.commit()
                return self._ok({"isPremium": bool(active), "premiumUntil": until})

            if action == "admin_grant_collectible":
                tid = int(body.get("targetUid") or 0)
                kind = "nft" if body.get("kind") == "nft" else "gift"
                item_key = str(body.get("itemKey") or "").strip()
                note = str(body.get("note") or "").strip()[:140]
                if kind == "nft" and item_key not in NFT_KEYS:
                    return self._err(400, "INVALID_NFT")
                if kind == "gift" and item_key not in GIFT_KEYS:
                    return self._err(400, "INVALID_GIFT")
                serial = None
                if kind == "nft":
                    supply = int(NFT_CATALOG_SERVER[item_key]["supply"])
                    minted = int(conn.execute(
                        "SELECT COUNT(*) FROM user_collectibles WHERE kind = 'nft' AND item_key = ?",
                        (item_key,),
                    ).fetchone()[0] or 0)
                    if minted >= supply:
                        return self._err(409, "NFT_SOLD_OUT")
                    mx = conn.execute(
                        "SELECT COALESCE(MAX(serial_num), 0) FROM user_collectibles WHERE kind = 'nft' AND item_key = ?",
                        (item_key,),
                    ).fetchone()[0]
                    serial = int(mx) + 1
                cur = conn.execute(
                    "INSERT INTO user_collectibles (user_id, from_user_id, kind, item_key, serial_num, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tid, uid, kind, item_key, serial, note, now),
                )
                conn.commit()
                return self._ok({"id": str(cur.lastrowid), "serialNum": serial, "item": {"id": str(cur.lastrowid), "serialNum": serial}})

            if action == "admin_set_user_flame":
                tid = int(body.get("targetUid") or 0)
                raw_days = body.get("days") if body.get("days") is not None else body.get("flameDays")
                days = max(0, min(99999, int(raw_days or 0)))
                fname = body.get("flameName")
                if fname is not None:
                    conn.execute("UPDATE users SET flame_days = ?, flame_name = ?, updated_at = ? WHERE id = ?", (days, str(fname).strip()[:32], now, tid))
                else:
                    conn.execute("UPDATE users SET flame_days = ?, updated_at = ? WHERE id = ?", (days, now, tid))
                conn.commit()
                return self._ok({"flameDays": days})

            if action == "admin_grant_stars":
                tid = int(body.get("targetUid") or 0)
                stars = max(1, min(1_000_000, int(body.get("stars") or 0)))
                conn.execute("UPDATE users SET stars_balance = COALESCE(stars_balance, 0) + ?, updated_at = ? WHERE id = ?", (stars, now, tid))
                bal_row = conn.execute("SELECT stars_balance FROM users WHERE id = ?", (tid,)).fetchone()
                conn.commit()
                return self._ok({"uid": str(tid), "added": stars, "starsBalance": int(bal_row["stars_balance"] or 0) if bal_row else stars})

            if action == "admin_list_reports":
                rows = conn.execute(
                    """
                    SELECT r.*, u1.email AS reporter_email, u2.email AS reported_email
                    FROM reports r
                    LEFT JOIN users u1 ON u1.id = r.reporter_id
                    LEFT JOIN users u2 ON u2.id = r.reported_uid
                    ORDER BY r.id DESC LIMIT 100
                    """
                ).fetchall()
                return self._ok({"reports": [dict(r) for r in rows]})

            if action == "admin_resolve_report":
                rep_id = int(body.get("reportId") or 0)
                status = str(body.get("status") or "resolved").strip().lower()
                if status not in ("reviewed", "dismissed", "resolved"):
                    status = "resolved"
                rep = conn.execute("SELECT * FROM reports WHERE id = ?", (rep_id,)).fetchone()
                if rep and body.get("deleteTarget"):
                    ttype = str(rep["target_type"] or "")
                    tid_target = int(rep["target_id"] or 0)
                    if ttype == "reel" and tid_target > 0:
                        conn.execute("UPDATE reels_posts SET is_deleted = 1, updated_at = ? WHERE id = ?", (now, tid_target))
                    elif ttype == "reel_comment" and tid_target > 0:
                        conn.execute("UPDATE reels_comments SET is_deleted = 1 WHERE id = ?", (tid_target,))
                conn.execute("UPDATE reports SET status = ? WHERE id = ?", (status, rep_id))
                conn.commit()
                return self._ok({"resolved": True, "status": status})

            if action == "admin_get_premium_settings":
                st = conn.execute("SELECT * FROM premium_settings WHERE id = 1").fetchone()
                d = dict(st) if st else {}
                base = PUBLIC_BASE_URL or f"http://localhost:{PORT}"
                return self._ok(
                    {
                        "enabled": bool(d.get("enabled", 1)),
                        "yoomoneyReceiver": d.get("yoomoney_receiver") or "",
                        "hasSecret": bool(d.get("yoomoney_secret")),
                        "price1m": int(d.get("price_1m") or 199),
                        "price3m": int(d.get("price_3m") or 499),
                        "price12m": int(d.get("price_12m") or 1490),
                        "currency": d.get("currency") or "RUB",
                        "webhookUrl": f"{base}/api/yoomoney_webhook.php",
                        "settings": d,
                    }
                )

            if action == "admin_save_premium_settings":
                new_secret = str(body.get("yoomoneySecret") or "").strip()[:255]
                if new_secret:
                    conn.execute(
                        """
                        UPDATE premium_settings SET enabled = ?, yoomoney_receiver = ?, yoomoney_secret = ?,
                        price_1m = ?, price_3m = ?, price_12m = ?, updated_at = ? WHERE id = 1
                        """,
                        (
                            1 if body.get("enabled", True) else 0,
                            str(body.get("yoomoneyReceiver") or "").strip()[:64],
                            new_secret,
                            max(1, int(body.get("price1m") or 199)),
                            max(1, int(body.get("price3m") or 499)),
                            max(1, int(body.get("price12m") or 1490)),
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE premium_settings SET enabled = ?, yoomoney_receiver = ?,
                        price_1m = ?, price_3m = ?, price_12m = ?, updated_at = ? WHERE id = 1
                        """,
                        (
                            1 if body.get("enabled", True) else 0,
                            str(body.get("yoomoneyReceiver") or "").strip()[:64],
                            max(1, int(body.get("price1m") or 199)),
                            max(1, int(body.get("price3m") or 499)),
                            max(1, int(body.get("price12m") or 1490)),
                            now,
                        ),
                    )
                conn.commit()
                return self._ok({"saved": True})

            if action == "admin_list_payments":
                rows = conn.execute(
                    """
                    SELECT p.*, u.display_name, u.username, u.email
                    FROM premium_payments p
                    LEFT JOIN users u ON u.id = p.user_id
                    ORDER BY p.id DESC LIMIT 100
                    """
                ).fetchall()
                payments = [
                    {
                        "id": r["id"],
                        "userId": str(r["user_id"]),
                        "displayName": r["display_name"] or r["username"] or f"User #{r['user_id']}",
                        "username": r["username"] or "",
                        "email": r["email"] or "",
                        "planId": r["plan_id"],
                        "months": int(r["months"] or 1),
                        "amountRub": float(r["amount_rub"] or 0),
                        "label": r["label"],
                        "status": r["status"],
                        "paidAt": r["paid_at"],
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
                return self._ok({"payments": payments})

            if action == "admin_approve_payment":
                pid = int(body.get("paymentId") or 0)
                decision = str(body.get("decision") or "paid")
                pay = conn.execute("SELECT * FROM premium_payments WHERE id = ?", (pid,)).fetchone()
                if not pay:
                    return self._err(404, "PAYMENT_NOT_FOUND")
                if decision == "paid":
                    until = (utc_now() + timedelta(days=30 * int(pay["months"] or 1))).strftime("%Y-%m-%dT%H:%M:%SZ")
                    conn.execute(
                        "UPDATE premium_payments SET status = 'paid', paid_at = ?, updated_at = ? WHERE id = ?",
                        (now, now, pid),
                    )
                    conn.execute(
                        "UPDATE users SET is_premium = 1, premium_until = ?, updated_at = ? WHERE id = ?",
                        (until, now, pay["user_id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE premium_payments SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (now, pid),
                    )
                conn.commit()
                return self._ok({"updated": True})

        # --- WebRTC Audio & Video Calls Signaling + Privacy Enforcement ---
        if action == "call_start":
            tid = int(body.get("targetUid") or 0)
            media_type = "video" if str(body.get("mediaType") or "audio") == "video" else "audio"
            target = conn.execute("SELECT * FROM users WHERE id = ?", (tid,)).fetchone()
            if not target:
                return self._err(404, "USER_NOT_FOUND")
            if not _can_user_call(conn, uid, target):
                return self._err(403, "CALLS_RESTRICTED")
            # End any stale ringing calls by this caller
            conn.execute(
                "UPDATE calls SET status = 'ended', ended_at = ?, updated_at = ? WHERE (caller_id = ? OR callee_id = ?) AND status IN ('ringing', 'active')",
                (now, now, uid, uid),
            )
            cur = conn.execute(
                """
                INSERT INTO calls (caller_id, callee_id, media_type, status, started_at, updated_at)
                VALUES (?, ?, ?, 'ringing', ?, ?)
                """,
                (uid, tid, media_type, now, now),
            )
            call_id = cur.lastrowid
            conn.commit()
            return self._ok({
                "call": {
                    "id": str(call_id),
                    "callerId": str(uid),
                    "calleeId": str(tid),
                    "mediaType": media_type,
                    "status": "ringing",
                    "peer": {
                        "uid": str(target["id"]),
                        "displayName": target["display_name"] or target["username"] or "GetWhet",
                        "username": target["username"] or "",
                        "photoURL": target["photo_url"] or "",
                    },
                    "startedAt": now,
                }
            })

        if action == "call_poll":
            since_id = int(body.get("sinceSignalId") or 0)
            # Expire unanswered calls older than 60s
            cutoff = (utc_now() - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "UPDATE calls SET status = 'missed', ended_at = ?, updated_at = ? WHERE status = 'ringing' AND started_at < ?",
                (now, now, cutoff),
            )
            conn.commit()
            active_call = conn.execute(
                """
                SELECT * FROM calls
                WHERE (caller_id = ? OR callee_id = ?) AND status IN ('ringing', 'active')
                ORDER BY id DESC LIMIT 1
                """,
                (uid, uid),
            ).fetchone()
            call_payload = None
            signals = []
            if active_call:
                peer_id = int(active_call["callee_id"]) if int(active_call["caller_id"]) == uid else int(active_call["caller_id"])
                peer = conn.execute("SELECT * FROM users WHERE id = ?", (peer_id,)).fetchone()
                call_payload = {
                    "id": str(active_call["id"]),
                    "callerId": str(active_call["caller_id"]),
                    "calleeId": str(active_call["callee_id"]),
                    "direction": "outgoing" if int(active_call["caller_id"]) == uid else "incoming",
                    "mediaType": active_call["media_type"] or "audio",
                    "status": active_call["status"],
                    "startedAt": active_call["started_at"],
                    "answeredAt": active_call["answered_at"],
                    "peer": {
                        "uid": str(peer["id"]) if peer else str(peer_id),
                        "displayName": (peer["display_name"] or peer["username"] or "GetWhet") if peer else "GetWhet",
                        "username": (peer["username"] or "") if peer else "",
                        "photoURL": (peer["photo_url"] or "") if peer else "",
                    },
                }
                sig_rows = conn.execute(
                    """
                    SELECT * FROM call_signals
                    WHERE call_id = ? AND target_id = ? AND id > ?
                    ORDER BY id ASC LIMIT 50
                    """,
                    (active_call["id"], uid, since_id),
                ).fetchall()
                for s in sig_rows:
                    try:
                        pl = json.loads(s["payload_json"] or "{}")
                    except Exception:
                        pl = {}
                    signals.append({
                        "id": int(s["id"]),
                        "type": s["signal_type"],
                        "senderId": str(s["sender_id"]),
                        "payload": pl,
                    })
            return self._ok({"call": call_payload, "signals": signals})

        if action == "call_accept":
            cid = int(body.get("callId") or 0)
            c = conn.execute("SELECT * FROM calls WHERE id = ? AND callee_id = ?", (cid, uid)).fetchone()
            if not c:
                return self._err(404, "CALL_NOT_FOUND")
            conn.execute(
                "UPDATE calls SET status = 'active', answered_at = ?, updated_at = ? WHERE id = ?",
                (now, now, cid),
            )
            conn.commit()
            return self._ok({"accepted": True, "callId": str(cid)})

        if action in ("call_reject", "call_end"):
            cid = int(body.get("callId") or 0)
            c = conn.execute("SELECT * FROM calls WHERE id = ? AND (caller_id = ? OR callee_id = ?)", (cid, uid, uid)).fetchone()
            if c:
                new_status = "rejected" if action == "call_reject" else "ended"
                conn.execute(
                    "UPDATE calls SET status = ?, ended_at = ?, updated_at = ? WHERE id = ?",
                    (new_status, now, now, cid),
                )
                conn.commit()
            return self._ok({"ended": True})

        if action == "call_signal":
            cid = int(body.get("callId") or 0)
            sig_type = str(body.get("type") or "").strip()[:24]
            payload_obj = body.get("payload")
            c = conn.execute("SELECT * FROM calls WHERE id = ? AND (caller_id = ? OR callee_id = ?)", (cid, uid, uid)).fetchone()
            if not c or not sig_type:
                return self._err(404, "CALL_NOT_FOUND")
            target_id = int(c["callee_id"]) if int(c["caller_id"]) == uid else int(c["caller_id"])
            conn.execute(
                """
                INSERT INTO call_signals (call_id, sender_id, target_id, signal_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cid, uid, target_id, sig_type, json.dumps(payload_obj if payload_obj is not None else {}), now),
            )
            conn.commit()
            return self._ok({"sent": True})

        # --- Personal Media & Storage Inventory for Full-Screen Cache/Storage Manager ---
        if action == "list_my_media":
            media_items: List[Dict[str, Any]] = []
            seen_urls = set()

            def _size_for_url(u_str: str) -> int:
                if not u_str:
                    return 0
                idx = u_str.find("/uploads/")
                rel = u_str[idx + len("/uploads/"):] if idx >= 0 else (u_str[len("uploads/"):] if u_str.startswith("uploads/") else "")
                if not rel:
                    return 0
                fname = os.path.basename(urllib.parse.unquote(rel))
                p = (UPLOAD_DIR / fname).resolve()
                if str(p).startswith(str(UPLOAD_DIR) + os.sep) and p.is_file():
                    return int(p.stat().st_size)
                return 0

            def _cat_for(mime_or_type: str, u_str: str) -> str:
                low = f"{mime_or_type} {u_str}".lower()
                if any(x in low for x in ("video", ".mp4", ".webm", ".mov", ".m4v")):
                    return "video"
                if any(x in low for x in ("audio", "voice", ".mp3", ".m4a", ".ogg", ".wav")):
                    return "audio"
                if any(x in low for x in ("image", "photo", ".jpg", ".jpeg", ".png", ".webp", ".gif")):
                    return "photo"
                return "file"

            # 1. User's Reels
            for r in conn.execute("SELECT id, caption, video_url, cover_url, created_at FROM reels_posts WHERE author_id = ? AND is_deleted = 0 ORDER BY id DESC LIMIT 60", (uid,)).fetchall():
                vu = r["video_url"] or ""
                if vu and vu not in seen_urls:
                    seen_urls.add(vu)
                    media_items.append({
                        "id": f"reel_{r['id']}",
                        "source": "reel",
                        "refId": str(r["id"]),
                        "category": "video",
                        "name": (r["caption"] or f"Reals #{r['id']}").strip()[:64],
                        "url": vu,
                        "thumbUrl": r["cover_url"] or "",
                        "sizeBytes": _size_for_url(vu),
                        "createdAt": r["created_at"],
                    })

            # 2. Attachments from user's chats
            chat_rows = conn.execute("SELECT id FROM chats WHERE member_a = ? OR member_b = ?", (uid, uid)).fetchall()
            chat_ids = [r["id"] for r in chat_rows]
            if chat_ids:
                placeholders = ",".join("?" * len(chat_ids))
                msg_rows = conn.execute(
                    f"SELECT id, attachments_json, created_at FROM messages WHERE chat_id IN ({placeholders}) AND deleted = 0 AND attachments_json != '[]' ORDER BY id DESC LIMIT 120",
                    chat_ids,
                ).fetchall()
                for m in msg_rows:
                    try:
                        atts = json.loads(m["attachments_json"] or "[]")
                    except Exception:
                        atts = []
                    for att in atts:
                        u_str = str(att.get("url") or "")
                        if not u_str or u_str in seen_urls:
                            continue
                        seen_urls.add(u_str)
                        cat = _cat_for(str(att.get("type") or att.get("mime") or ""), u_str)
                        media_items.append({
                            "id": f"msg_{m['id']}_{len(media_items)}",
                            "source": "chat",
                            "refId": str(m["id"]),
                            "category": cat,
                            "name": str(att.get("name") or os.path.basename(u_str) or "Файл")[:64],
                            "url": u_str,
                            "thumbUrl": u_str if cat == "photo" else "",
                            "sizeBytes": int(att.get("size") or 0) or _size_for_url(u_str),
                            "createdAt": m["created_at"],
                        })
            return self._ok({"items": media_items})

        # ---------- REMASTERBOT & BOTS PLATFORM ----------
        if action == "bots_list":
            origin = self._request_origin_url()
            rows = conn.execute(
                """
                SELECT DISTINCT b.* FROM bots b
                LEFT JOIN bot_messages bm ON bm.bot_id = b.id AND bm.user_id = ?
                WHERE b.is_active = 1 AND (b.is_system = 1 OR b.owner_id = ? OR bm.id IS NOT NULL)
                ORDER BY b.is_system DESC, b.updated_at DESC, b.id DESC
                LIMIT 60
                """,
                (uid, uid),
            ).fetchall()
            all_public = conn.execute(
                "SELECT * FROM bots WHERE is_active = 1 ORDER BY is_system DESC, id DESC LIMIT 40"
            ).fetchall()
            return self._ok(
                {
                    "bots": [format_bot(conn, r, uid, origin) for r in rows],
                    "discover": [format_bot(conn, r, uid, origin) for r in all_public],
                }
            )

        if action == "bots_get":
            origin = self._request_origin_url()
            bid = int(body.get("botId") or 0)
            uname = str(body.get("username") or "").strip().lstrip("@").lower()
            row = None
            if bid > 0:
                row = conn.execute("SELECT * FROM bots WHERE id = ? AND is_active = 1", (bid,)).fetchone()
            elif uname:
                row = conn.execute("SELECT * FROM bots WHERE username_lower = ? AND is_active = 1", (uname,)).fetchone()
            if not row:
                return self._err(404, "BOT_NOT_FOUND")
            return self._ok({"bot": format_bot(conn, row, uid, origin)})

        if action == "bots_create":
            origin = self._request_origin_url()
            created, err = _create_bot_record(
                conn,
                uid,
                str(body.get("name") or ""),
                str(body.get("username") or ""),
                str(body.get("about") or ""),
                str(body.get("welcomeMessage") or ""),
            )
            if not created:
                return self._err(400, err or "BOT_CREATE_FAILED")
            return self._ok({"bot": format_bot(conn, created, uid, origin)})

        if action == "bots_update":
            origin = self._request_origin_url()
            bid = int(body.get("botId") or 0)
            row = conn.execute("SELECT * FROM bots WHERE id = ? AND owner_id = ? AND is_system = 0", (bid, uid)).fetchone()
            if not row:
                return self._err(403, "FORBIDDEN")
            new_name = str(body.get("name") if body.get("name") is not None else row["name"]).strip()[:48]
            if len(new_name) < 2:
                return self._err(400, "BOT_NAME_TOO_SHORT")
            new_about = str(body.get("about") if body.get("about") is not None else row["about"]).strip()[:180]
            new_welcome = str(body.get("welcomeMessage") if body.get("welcomeMessage") is not None else row["welcome_message"]).strip()[:1000]
            new_webhook = str(body.get("webhookUrl") if body.get("webhookUrl") is not None else row["webhook_url"]).strip()[:512]
            if new_webhook and not _is_safe_webhook_url(new_webhook):
                return self._err(400, "INVALID_WEBHOOK_URL")
            new_cmds_json = row["commands_json"]
            if isinstance(body.get("commands"), list):
                cleaned_cmds = []
                for item in body["commands"][:20]:
                    if not isinstance(item, dict):
                        continue
                    c = re.sub(r"[^a-z0-9_]", "", str(item.get("command") or "").strip().lstrip("/").lower())[:32]
                    d = str(item.get("description") or "").strip()[:120]
                    if c:
                        cleaned_cmds.append({"command": c, "description": d})
                new_cmds_json = json.dumps(cleaned_cmds, ensure_ascii=False)
            conn.execute(
                """
                UPDATE bots SET name = ?, about = ?, description = ?, welcome_message = ?,
                webhook_url = ?, commands_json = ?, updated_at = ? WHERE id = ?
                """,
                (new_name, new_about, new_about, new_welcome, new_webhook, new_cmds_json, now, bid),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM bots WHERE id = ?", (bid,)).fetchone()
            return self._ok({"bot": format_bot(conn, updated, uid, origin)})

        if action == "bots_regenerate_token":
            origin = self._request_origin_url()
            bid = int(body.get("botId") or 0)
            row = conn.execute("SELECT * FROM bots WHERE id = ? AND owner_id = ? AND is_system = 0", (bid, uid)).fetchone()
            if not row:
                return self._err(403, "FORBIDDEN")
            token = f"{bid}:{secrets.token_urlsafe(24)}"
            conn.execute("UPDATE bots SET token = ?, token_hash = ?, updated_at = ? WHERE id = ?", (token, sha256_hex(token), now, bid))
            conn.commit()
            updated = conn.execute("SELECT * FROM bots WHERE id = ?", (bid,)).fetchone()
            return self._ok({"bot": format_bot(conn, updated, uid, origin)})

        if action == "bots_delete":
            bid = int(body.get("botId") or 0)
            row = conn.execute("SELECT * FROM bots WHERE id = ? AND owner_id = ? AND is_system = 0", (bid, uid)).fetchone()
            if not row:
                return self._err(403, "FORBIDDEN")
            conn.execute("DELETE FROM bot_messages WHERE bot_id = ?", (bid,))
            conn.execute("DELETE FROM bots WHERE id = ?", (bid,))
            conn.commit()
            return self._ok({"deleted": True})

        if action == "bots_messages":
            origin = self._request_origin_url()
            bid = int(body.get("botId") or 0)
            uname = str(body.get("username") or "").strip().lstrip("@").lower()
            bot = (
                conn.execute("SELECT * FROM bots WHERE id = ? AND is_active = 1", (bid,)).fetchone()
                if bid > 0
                else conn.execute("SELECT * FROM bots WHERE username_lower = ? AND is_active = 1", (uname,)).fetchone()
            )
            if not bot:
                return self._err(404, "BOT_NOT_FOUND")
            rows = conn.execute(
                "SELECT * FROM bot_messages WHERE bot_id = ? AND user_id = ? ORDER BY id ASC LIMIT 200",
                (bot["id"], uid),
            ).fetchall()
            if not rows:
                btns = (
                    [
                        {"label": "+ Создать бота", "command": "/newbot"},
                        {"label": "Мои боты", "command": "/mybots"},
                        {"label": "Помощь", "command": "/help"},
                    ]
                    if bot["is_system"]
                    else [{"label": "/start", "command": "/start"}, {"label": "/help", "command": "/help"}]
                )
                _insert_bot_message(conn, int(bot["id"]), uid, "bot", bot["welcome_message"] or f"Привет! Я @{bot['username']}.", btns)
                conn.commit()
                rows = conn.execute(
                    "SELECT * FROM bot_messages WHERE bot_id = ? AND user_id = ? ORDER BY id ASC LIMIT 200",
                    (bot["id"], uid),
                ).fetchall()
            return self._ok({"bot": format_bot(conn, bot, uid, origin), "messages": [_format_bot_msg(r) for r in rows]})

        if action == "bots_send":
            origin = self._request_origin_url()
            bid = int(body.get("botId") or 0)
            uname = str(body.get("username") or "").strip().lstrip("@").lower()
            bot = (
                conn.execute("SELECT * FROM bots WHERE id = ? AND is_active = 1", (bid,)).fetchone()
                if bid > 0
                else conn.execute("SELECT * FROM bots WHERE username_lower = ? AND is_active = 1", (uname,)).fetchone()
            )
            if not bot:
                return self._err(404, "BOT_NOT_FOUND")
            text = str(body.get("text") or "").strip()
            if not text:
                return self._err(400, "EMPTY_MESSAGE")
            user_msg = _insert_bot_message(conn, int(bot["id"]), uid, "user", text)
            if bot["is_system"] and bot["username_lower"] == "remasterbot":
                reply_text, reply_btns = _handle_remasterbot_message(conn, bot, uid, text, origin)
            else:
                reply_text, reply_btns = _handle_user_bot_message(conn, bot, uid, text)
            bot_msg = _insert_bot_message(conn, int(bot["id"]), uid, "bot", reply_text, reply_btns)
            conn.commit()
            return self._ok({"userMessage": user_msg, "botMessage": bot_msg, "bot": format_bot(conn, bot, uid, origin)})

        if action == "resolve_link":
            origin = self._request_origin_url()
            kind_hint = str(body.get("type") or "auto").strip().lower()
            value = str(body.get("value") or body.get("target") or "").strip().lstrip("@")
            start_param = str(body.get("startParam") or "").strip()[:64]
            if not value:
                return self._err(400, "MISSING_TARGET")
            low = value.lower()

            if kind_hint == "invite":
                ch = conn.execute("SELECT * FROM channels WHERE invite_token = ?", (value,)).fetchone()
                if not ch:
                    return self._err(404, "LINK_TARGET_NOT_FOUND")
                conn.execute(
                    "INSERT OR IGNORE INTO channel_members (channel_id, user_id, role, created_at) VALUES (?, ?, 'member', ?)",
                    (ch["id"], uid, now),
                )
                cnt = conn.execute("SELECT COUNT(*) FROM channel_members WHERE channel_id = ?", (ch["id"],)).fetchone()[0]
                conn.execute("UPDATE channels SET subscribers_count = ? WHERE id = ?", (cnt, ch["id"]))
                conn.commit()
                return self._ok({"type": "channel", "channel": format_channel(conn, ch, uid)})

            if kind_hint in ("bot", "auto"):
                bot = conn.execute("SELECT * FROM bots WHERE username_lower = ? AND is_active = 1", (low,)).fetchone()
                if bot:
                    return self._ok({"type": "bot", "bot": format_bot(conn, bot, uid, origin), "startParam": start_param})

            if kind_hint in ("channel", "group", "auto"):
                ch = conn.execute("SELECT * FROM channels WHERE username_lower = ? AND is_private = 0", (low,)).fetchone()
                if ch:
                    return self._ok({"type": "channel", "channel": format_channel(conn, ch, uid)})

            if kind_hint in ("user", "auto"):
                u = conn.execute("SELECT * FROM users WHERE username_lower = ? AND is_banned = 0", (low,)).fetchone()
                if u:
                    return self._ok({"type": "user", "user": format_profile(conn, u, uid)})

            return self._err(404, "LINK_TARGET_NOT_FOUND")

        return self._err(400, f"UNSUPPORTED_ACTION_{action}")


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def run_server() -> None:
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    init_db()
    server = ReusableThreadingHTTPServer((HOST, PORT), GetWhetHandler)
    print(
        f"[GetWhet Python API v2.6] Python {sys.version.split()[0]} | Listening on http://{HOST}:{PORT} "
        f"(mail={_mail_mode()}, SQLite={DB_PATH})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
