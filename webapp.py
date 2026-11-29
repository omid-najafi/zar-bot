# -*- coding: utf-8 -*-
"""
🎲 سرور مینی‌اپ کازینو زر + پنل مدیریت
─────────────────────────────────────────────
- مینی‌اپ: بازی‌ها از games/*.py import می‌شوند (casino, rps, ttt, quiz, penalty)
- پنل مدیریت: http(s)://دامنه/admin  (ورود با نام کاربری/رمز — پیش‌فرض admin / admin)
    • جستجوی کاربر با آیدی عددی / یوزرنیم / نام / شماره کارت
    • کم و زیاد کردن پول، بانک، XP، لول، ملک، کارگر، آیتم‌های بازار سیاه
    • ساخت کد هدیه با محدودیت (تعداد، لول، تاریخ انقضا)
- ربات: «هدیه زر کد» برای فعال‌سازی کد هدیه
- منوی اصلی: دکمه «🎮 بازی‌ها» حذف و «🎰 کازینو» (باز کردن مینی‌اپ) جایگزین شد
- بازار سیاه: از هر سیستم دفاعی فقط ۱ عدد | هر وسیله شلیک بعد از شلیک ۱ ساعت خنک می‌شود
"""
import asyncio
import base64
import decimal
import hashlib
import hmac
import json
import logging
import html
import math
import os
import random
import re
import secrets
import time
import urllib.parse
from pathlib import Path

import aiomysql
from aiohttp import web

import config
import db
import redis_client
from games import casino, rps, ttt, quiz, penalty

try:
    import utils as _utils
except Exception:  # pragma: no cover
    _utils = None

logger = logging.getLogger("zarcoin.webapp")

# ═══════════ مسیرها ═══════════
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
MINIAPP_HTML = TEMPLATES_DIR / "miniapp.html"
ADMIN_HTML = TEMPLATES_DIR / "admin.html"

# ═══════════ تنظیمات ═══════════
COMMISSION_RATE = float(getattr(config, "MINIAPP_COMMISSION_RATE", 0.05))
MATCH_TIMEOUT = int(getattr(config, "MATCHMAKING_TIMEOUT", 60))
TURN_TIMEOUT = int(getattr(config, "MINIAPP_TURN_TIMEOUT", 45))
MAX_BET = int(os.getenv("MINIAPP_MAX_BET") or getattr(config, "MINIAPP_MAX_BET", 30_000_000))  # حداکثر شرط کازینو
FINISHED_GAME_TTL = 180
SOLO_SESSION_TTL = 3600
SWEEP_INTERVAL = 3
LAUNCH_COOLDOWN = int(getattr(config, "LAUNCH_COOLDOWN_SECONDS", 3600))  # خنک شدن هر وسیله شلیک
MAX_LEVEL = 50
MIN_BET = int(os.getenv("MINIAPP_MIN_BET") or getattr(config, "MINIAPP_MIN_BET", 10_000))  # حداقل شرط کازینو
LAUNCHER_MAX = int(os.getenv("LAUNCHER_MAX_PER_ITEM") or 3)  # از هر وسیله شلیک حداکثر ۳ عدد
VIP_LAUNCHER_MAX = 6                                          # برای کاربران VIP: حداکثر ۶ عدد از هر وسیله شلیک
DEFENSE_MAX = 1                                               # از هر سیستم دفاعی فقط ۱ عدد
WAREHOUSE_MAX_LEVEL = 10                                      # حداکثر لول انبار (لول ۱ = ۲ تا → لول ۱۰ = ۲۰ تا)
WAREHOUSE_UPGRADE_BASE = 1_000_000                            # مبلغ پایه ارتقای انبار (قابل تغییر از پنل)
VIP_AMMO_BONUS = 5                                            # +۵ ظرفیت برای هر مهمات در هر لول انبار برای VIP
VIP_INCOME_BONUS = 0.10                                       # +۱۰٪ سود بیشتر از ملک و کارگر برای VIP
VIP_BANK_RATE = 0.05                                          # سود روزانه ۵٪ بانک برای VIP
BANK_LOCK_SECS = 5 * 3600                                     # قفل ۵ ساعته برداشت بانک پس از واریز

_banned: set = set()                                          # کاربران بن‌شده (کش حافظه)
_bot_off = False                                              # حالت خاموشی بات (از پنل مدیریت)
_admins: set = set()                                          # ادمین‌های افزوده‌شده از پنل (کش حافظه)
_vip_expires: dict[int, float] = {}                           # user_id -> زمان انقضای VIP
_warehouse_lvl: dict[int, int] = {}                           # user_id -> لول انبار (۱..۱۰)
_bank_unlock: dict[int, float] = {}                           # user_id -> زمان باز شدن برداشت بانک

# ─── محصولات ساعتی (حمله خودکار) ───
HITLER_KEY = "hitler"                                         # فرمانده هیتلر (ضدحمله خودکار)
SHIELD_KEY = "super_shield"                                   # ابر سپر (دفع ۸۵٪ حملات)
SHIELD_DEFLECT_CHANCE = 0.85                                  # احتمال دفع ابر سپر
WAREHOUSE_DAMAGE_CHANCE = 0.03                                # احتمال آسیب به انبار در هر حمله
WAREHOUSE_REPAIR_RATE = 0.5                                   # هزینه تعمیر انبار = ۵۰٪ آسیب
_timed_expires: dict = {}                                     # (user_id, item_key) -> زمان انقضا
_warehouse_dmg: dict[int, int] = {}                           # user_id -> آسیب انبار (قابل تعمیر)

# تزریق محصولات ساعتی به بازار سیاه (تا در پنل آیتم‌ها هم قابل ویرایش باشند)
config.BLACKMARKET_ITEMS.setdefault(HITLER_KEY, {
    "name": "فرمانده هیتلر", "emoji": "👑", "price": 5_000_000_000, "type": "timed", "timed_kind": "hitler",
})
config.BLACKMARKET_ITEMS.setdefault(SHIELD_KEY, {
    "name": "ابر سپر", "emoji": "🛡️", "price": 10_000_000_000, "type": "timed", "timed_kind": "shield",
})

BOT_SECTIONS = {
    "casino": "🎰 کازینو (مینی‌اپ)",
    "bank": "🏦 بانک",
    "properties": "🏠 ملک‌ها",
    "workers": "👷 کارگرها",
    "missions": "🎯 ماموریت‌ها",
    "transfer": "💸 انتقال زرکوین",
    "kabareh": "🎭 کاباره زر",
    "leaderboard": "🏆 لیدربورد",
    "blackmarket": "💀 بازار سیاه و شلیک",
    "shop": "💎 فروشگاه (کوین، لول و VIP)",
    "auto": "⚔️ حمله خودکار (هیتلر و ابر سپر)",
    "zar": "💰 دستور «زر»",
    "gifts": "🎁 کد هدیه",
}
_DEFAULT_DESIGN = {
    "btn_primary": "#e11d48",
    "btn_gold": "#f5c451",
    "btn_green": "#10b981",
    "btn_blue": "#38bdf8",
    "btn_gold_text": "#1b1200",
    "bg_color": "#07070c",
}
_controls: dict = {"disabled_games": [], "disabled_sections": [], "texts": {}}
_design: dict = dict(_DEFAULT_DESIGN)

# سبک‌های رسمی رنگ دکمه اینلاین تلگرام (Bot API 9.4).
MENU_COLORS = ("", "primary", "success", "danger")
_OLD_MENU_COLORS = {"🔵": "primary", "🟢": "success", "🔴": "danger"}
MENU_BUTTONS = [
    ("btn_bank", "🏦 بانک"),
    ("btn_prop", "🏠 ملک‌ها"),
    ("btn_worker", "👷 کارگرها"),
    ("btn_casino", "🎰 کازینو"),
    ("btn_mission", "🎯 ماموریت‌ها"),
    ("btn_transfer", "💸 انتقال"),
    ("btn_kabareh", "🎭 کاباره زر"),
    ("btn_lb", "🏆 لیدربورد"),
    ("btn_bm", "💀 بازار سیاه"),
    ("btn_shop", "💎 خرید کوین و لول"),
    ("btn_auto", "⚔️ حمله خودکار"),
    ("btn_help", "📚 راهنما"),
]
_menu_colors: dict = {}


def _mc(key: str, default: str) -> str:
    """متن دکمه بدون ایموجی رنگ؛ رنگ واقعی از فیلد style تلگرام می‌آید."""
    return _ctrl_text(key, default)


def _menu_button(key: str, default: str, **kwargs):
    from telegram import InlineKeyboardButton
    style = _menu_colors.get(key, "")
    return InlineKeyboardButton(_mc(key, default), api_kwargs={"style": style} if style else None, **kwargs)


def _menu_casino_button():
    from telegram import InlineKeyboardButton
    btn = casino.miniapp_button(_mc("btn_casino", "🎰 کازینو"))
    style = _menu_colors.get("btn_casino", "")
    return InlineKeyboardButton(btn.text, url=btn.url, web_app=btn.web_app,
                                callback_data=btn.callback_data,
                                api_kwargs={"style": style} if style else None)

ADMIN_USERNAME = (os.getenv("ADMIN_USERNAME") or getattr(config, "ADMIN_USERNAME", "") or "admin").strip()
ADMIN_PASSWORD = (os.getenv("ADMIN_PASSWORD") or getattr(config, "ADMIN_PASSWORD", "") or "admin").strip()
ADMIN_COOKIE = "zar_admin"

# ═══════════ لیست بازی‌ها ═══════════
_DEFAULT_GAMES = {
    # ─── تک‌نفره ───
    "wheel": {"name": "چرخ شانس", "emoji": "🎡", "type": "1p", "min_bet": 1_000, "desc": "چرخ را بچرخان — تا ۵ برابر جایزه"},
    "crash": {"name": "موشک", "emoji": "🚀", "type": "1p", "min_bet": 1_000, "desc": "ضریب هدف را انتخاب کن؛ قبل از انفجار برس"},
    "mines": {"name": "مین‌یاب", "emoji": "💣", "type": "1p", "min_bet": 1_000, "desc": "خانه‌های امن را باز کن و به‌موقع برداشت کن"},
    "hilo": {"name": "بالا پایین", "emoji": "🎴", "type": "1p", "min_bet": 1_000, "desc": "کارت بعدی بالاتر است یا پایین‌تر؟"},
    "roulette": {"name": "رولت", "emoji": "🎯", "type": "1p", "min_bet": 1_000, "desc": "رنگ، زوج/فرد، دسته یا عدد — تا ۳۶ برابر"},
    "card": {"name": "کارت شانس", "emoji": "🃏", "type": "1p", "min_bet": 1_000, "desc": "رنگ (×۱٫۹) یا خال (×۳٫۸) کارت را حدس بزن"},
    "penalty": {"name": "پنالتی", "emoji": "⚽", "type": "1p", "min_bet": 1_000, "desc": "یک گوشه را انتخاب کن و دروازه‌بان را فریب بده"},
    "coin": {"name": "شیر یا خط", "emoji": "🪙", "type": "1p", "min_bet": 1_000, "desc": "۵۰/۵۰ — برد ۱٫۹ برابر"},
    # ─── دونفره ───
    "holdem": {"name": "پوکر تگزاس هولدم", "emoji": "♠️", "type": "2p", "min_bet": 10_000, "desc": "هدز‌آپ با رِیز آزاد و آل‌این"},
    "hokm": {"name": "حکم", "emoji": "👑", "type": "2p", "min_bet": 10_000, "desc": "حکم دونفره — هر کس ۷ دست ببرد"},
    "blackjack": {"name": "بلک‌جک", "emoji": "🂡", "type": "2p", "min_bet": 5_000, "desc": "نزدیک‌تر به ۲۱ بدون سوختن"},
    "quiz": {"name": "کوییز", "emoji": "🧠", "type": "2p", "min_bet": 1_000, "desc": "۵ سوال هم‌زمان — جواب درست بیشتر برنده"},
    "connect4": {"name": "چهار در یک ردیف", "emoji": "🔴", "type": "2p", "min_bet": 5_000, "desc": "اولین نفری که ۴ مهره پشت‌سرهم بچیند"},
    "rps": {"name": "سنگ کاغذ قیچی", "emoji": "✊", "type": "2p", "min_bet": 1_000, "desc": "سه دست — هر کس ۲ دست ببرد"},
    "ttt": {"name": "دوز", "emoji": "⭕", "type": "2p", "min_bet": 1_000, "desc": "سه در یک خط — کلاسیک دونفره"},
    "othello": {"name": "اتللو", "emoji": "⚫", "type": "2p", "min_bet": 5_000, "desc": "مهره‌های حریف را محاصره و برعکس کن"},
}


def _build_games() -> dict:
    games = {}
    for key, g in _DEFAULT_GAMES.items():
        merged = dict(g)
        merged["min_bet"] = MIN_BET
        merged["max_bet"] = max(MAX_BET, MIN_BET)
        games[key] = merged
    return games


GAMES = _build_games()
MINIAPP_GAMES = GAMES

GAME_IMPL = {}
for _m in (casino, rps, ttt, quiz):
    GAME_IMPL.update(_m.MINIAPP_GAMES)
SOLO_INSTANT = dict(casino.SOLO_INSTANT)
SOLO_INSTANT.update(penalty.SOLO_INSTANT)
_MISSION_KEYS = {"rps": "rps", "ttt": "ttt", "quiz": "quiz", "penalty": "penalty"}

# ═══════════ حافظه ═══════════
_match_queues: dict[str, dict[int, "MatchEntry"]] = {}
_waiting: dict[int, dict] = {}
_active_games: dict[str, "GameState"] = {}
_user_games: dict[int, str] = {}
_solo_sessions: dict[int, dict] = {}
_user_locks: dict[int, asyncio.Lock] = {}
_matchmaking_lock = asyncio.Lock()
_bg_tasks: set = set()


def _ulock(uid: int) -> asyncio.Lock:
    lk = _user_locks.get(uid)
    if lk is None:
        lk = _user_locks[uid] = asyncio.Lock()
    return lk


class MatchEntry:
    __slots__ = ("user_id", "name", "balance", "bet", "joined_at", "avatar")

    def __init__(self, user_id, name, balance, bet, avatar=""):
        self.user_id, self.name, self.balance, self.bet, self.avatar = user_id, name, balance, bet, avatar
        self.joined_at = time.time()


class GameState:
    """حالت یک بازی دونفره — منطق بازی در games/*.py است"""
    __slots__ = ("game_id", "game_key", "players", "bet", "contrib", "data", "waiting", "deadline", "created_at",
                 "updated_at", "finished", "finished_at", "winner", "reason", "payout", "lock", "version", "outcome")

    def __init__(self, game_id, game_key, players, bet):
        now = time.time()
        self.game_id, self.game_key, self.players, self.bet = game_id, game_key, players, bet
        self.contrib = {p["user_id"]: bet for p in players}
        self.data, self.waiting = {}, set()
        self.deadline = now + TURN_TIMEOUT
        self.created_at = self.updated_at = now
        self.finished, self.finished_at = False, 0.0
        self.winner, self.reason, self.payout = None, "", 0
        self.lock = asyncio.Lock()
        self.version = 0
        self.outcome = None

    @property
    def pot(self) -> int:
        return sum(self.contrib.values())

    def uids(self) -> list:
        return [p["user_id"] for p in self.players]

    def opp(self, uid: int) -> int:
        a, b = self.uids()
        return b if uid == a else a

    def name(self, uid: int) -> str:
        return next((p["name"] for p in self.players if p["user_id"] == uid), "بازیکن")

    def finish(self, winner, reason: str):
        """توسط ماژول بازی صدا زده می‌شود — پرداخت در webapp انجام می‌شود"""
        if self.outcome is None and not self.finished:
            self.outcome = (winner, reason)
            self.waiting = set()

    def touch(self):
        now = time.time()
        self.updated_at, self.deadline = now, now + TURN_TIMEOUT
        self.version += 1


# ═══════════ ابزار ═══════════
_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _to_int(v, default=None):
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v == v and abs(v) < 1e15 else default
    if isinstance(v, str):
        s = v.translate(_FA_DIGITS).replace(",", "").replace("،", "").replace("_", "").strip()
        if 0 < len(s) <= 16 and s.lstrip("-").isdigit():
            return int(s)
    return default


def _fmt(n) -> str:
    try:
        return f"{int(n):,}"
    except Exception:
        return str(n)


def _json_default(o):
    if isinstance(o, decimal.Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    if isinstance(o, (set, frozenset)):
        return list(o)
    return str(o)


def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status,
                             dumps=lambda o: json.dumps(o, ensure_ascii=False, default=_json_default))


def _err(msg: str, status: int = 400, code: str = "error", **extra) -> web.Response:
    payload = {"ok": False, "error": msg, "code": code}
    payload.update(extra)
    return _json(payload, status)


async def _body(request: web.Request) -> dict:
    if "_json_body" in request:
        return request["_json_body"]
    try:
        data = await request.json()
        res = data if isinstance(data, dict) else {}
    except Exception:
        res = {}
    request["_json_body"] = res
    return res


async def _balance(uid: int) -> int:
    try:
        u = await db.get_user(uid)
        return int(u["balance"]) if u else 0
    except Exception:
        return 0


def _uname(user: dict) -> str:
    return ((user.get("first_name") or user.get("username") or "بازیکن").strip()[:32]) or "بازیکن"


def _redis_on() -> bool:
    try:
        return bool(redis_client.is_redis_available())
    except Exception:
        return False


def _spawn(coro):
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


def _invalidate(uid: int):
    if not _utils:
        return
    for fn in ("invalidate_cache", "invalidate_assets_cache"):
        f = getattr(_utils, fn, None)
        if f:
            try:
                f(uid)
            except Exception:
                pass


def _calc_level(xp: int) -> int:
    if _utils and hasattr(_utils, "calc_level"):
        return _utils.calc_level(int(xp))[0]
    level, cum = 1, 0
    while xp >= cum + (2 ** level) * 1000:
        cum += (2 ** level) * 1000
        level += 1
    return level


def _xp_for_level(level: int) -> int:
    return sum((2 ** lv) * 1000 for lv in range(1, max(1, level)))


MIN_WIN_XP = 15
MAX_WIN_XP = 2500


def _calc_win_xp(bet: int) -> int:
    """XP فقط در صورت برد؛ متناسب با مبلغ بازی از ۱۵ تا حداکثر ۲۵۰۰"""
    b = max(0, int(bet or 0))
    if b <= 0:
        return 0
    if MAX_BET <= MIN_BET:
        return MAX_WIN_XP
    ratio = max(0.0, min(1.0, (b - MIN_BET) / (MAX_BET - MIN_BET)))
    return min(MAX_WIN_XP, max(MIN_WIN_XP, round(MIN_WIN_XP + ratio * (MAX_WIN_XP - MIN_WIN_XP))))


async def _track_async(uid: int, game_key: str, solo: bool, won: bool, bet: int = 0):
    try:
        mk = _MISSION_KEYS.get(game_key) or ("casino" if solo else None)
        # بازی بدون برد دیگر XP پایه نمی‌دهد؛ فقط ماموریت‌ها ثبت می‌شوند
        await db.progress_mission(uid, "play_any_game", 1, base_xp=0)
        if mk:
            await db.progress_mission(uid, f"play_{mk}", 1, base_xp=0)
        if won:
            win_xp = _calc_win_xp(bet)
            await db.progress_mission(uid, "win_any_game", 1, base_xp=win_xp)
            if mk:
                await db.progress_mission(uid, f"win_{mk}", 1, base_xp=0)
    except Exception as e:
        logger.debug(f"progress_mission ناموفق: {e}")


def _track(uid: int, game_key: str, solo: bool, won: bool, bet: int = 0):
    _spawn(_track_async(uid, game_key, solo, won, bet))


async def _take_bet(uid: int, game_key: str, bet) -> str | None:
    if (_bot_off or _section_disabled("casino")) and uid not in _owner_ids():
        return _ctrl_text("section_off", "⛔ کازینو موقتاً توسط مدیریت غیرفعال شده است.")
    if _game_disabled(game_key) and uid not in _owner_ids():
        return _ctrl_text("section_off", "⛔ این بازی موقتاً توسط مدیریت غیرفعال شده است.")
    g = GAMES.get(game_key)
    if not g:
        return "بازی نامعتبر است"
    if not isinstance(bet, int) or bet <= 0:
        return "مبلغ شرط نامعتبر است"
    if bet < g["min_bet"]:
        return f"حداقل شرط {_fmt(g['min_bet'])} است"
    if bet > g["max_bet"]:
        return f"حداکثر شرط {_fmt(g['max_bet'])} است"
    if not await db.deduct_balance(uid, bet):
        return "موجودی کافی نیست"
    return None


# ═══════════ دیتابیس (جداول جدید) ═══════════
_tables_ready = False
_tables_lock = asyncio.Lock()


async def _ensure_tables():
    global _tables_ready
    if _tables_ready:
        return
    async with _tables_lock:
        if _tables_ready:
            return
        if getattr(db, "db_pool", None) is None:
            raise RuntimeError("db pool آماده نیست")
        async with db.db_pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS gift_codes (code VARCHAR(64) PRIMARY KEY, rewards TEXT NOT NULL, "
                    "max_uses INT NOT NULL DEFAULT 0, used_count INT NOT NULL DEFAULT 0, min_level INT NOT NULL DEFAULT 0, "
                    "expires_at DOUBLE NULL, active TINYINT NOT NULL DEFAULT 1, note VARCHAR(255) NULL, "
                    "created_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS gift_redemptions (id INT PRIMARY KEY AUTO_INCREMENT, code VARCHAR(64) NOT NULL, "
                    "user_id BIGINT NOT NULL, redeemed_at DOUBLE NOT NULL, UNIQUE KEY uq_code_user (code, user_id), "
                    "INDEX idx_user (user_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS shop_products (id INT PRIMARY KEY AUTO_INCREMENT, title VARCHAR(64) NOT NULL, "
                    "description TEXT NULL, rewards TEXT NOT NULL, price_toman BIGINT NOT NULL DEFAULT 0, "
                    "price_stars INT NOT NULL DEFAULT 0, active TINYINT NOT NULL DEFAULT 1, sort INT NOT NULL DEFAULT 0, "
                    "created_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS shop_orders (id INT PRIMARY KEY AUTO_INCREMENT, user_id BIGINT NOT NULL, "
                    "product_id INT NOT NULL, title VARCHAR(64) NOT NULL, rewards TEXT NOT NULL, method VARCHAR(16) NOT NULL, "
                    "amount BIGINT NOT NULL, status VARCHAR(20) NOT NULL, receipt_file_id VARCHAR(255) NULL, "
                    "charge_id VARCHAR(255) NULL, created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL, "
                    "INDEX idx_user_status (user_id, status)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS zar_settings (k VARCHAR(64) PRIMARY KEY, v TEXT NULL) "
                    "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS banned_users (user_id BIGINT PRIMARY KEY, reason VARCHAR(255) NULL, "
                    "banned_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS bot_admins (user_id BIGINT PRIMARY KEY, note VARCHAR(255) NULL, "
                    "added_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS game_items (category VARCHAR(32) NOT NULL, item_key VARCHAR(64) NOT NULL, "
                    "data TEXT NOT NULL, active TINYINT NOT NULL DEFAULT 1, sort INT NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (category, item_key)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS timed_items (user_id BIGINT NOT NULL, item_key VARCHAR(64) NOT NULL, "
                    "expires_at DOUBLE NOT NULL, hours INT NOT NULL DEFAULT 0, created_at DOUBLE NOT NULL, "
                    "PRIMARY KEY (user_id, item_key)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS warehouse_damage (user_id BIGINT PRIMARY KEY, amount BIGINT NOT NULL DEFAULT 0, "
                    "updated_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS vip_users (user_id BIGINT PRIMARY KEY, expires_at DOUBLE NOT NULL, "
                    "note VARCHAR(255) NULL, updated_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS user_warehouse (user_id BIGINT PRIMARY KEY, level INT NOT NULL DEFAULT 1, "
                    "updated_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                await cur.execute(
                    "CREATE TABLE IF NOT EXISTS bank_locks (user_id BIGINT PRIMARY KEY, unlock_at DOUBLE NOT NULL) "
                    "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
                try:
                    await cur.execute("ALTER TABLE inventory ADD COLUMN last_used DOUBLE NULL DEFAULT NULL")
                except Exception:
                    pass  # ستون از قبل وجود دارد
            await conn.commit()
        _tables_ready = True
        logger.info("✅ جداول سیستم (فروشگاه، انبار، VIP، قفل بانک، کد هدیه) آماده است")


async def _fetch(sql: str, args=(), one: bool = False):
    async with db.db_pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, args)
            rows = await (cur.fetchone() if one else cur.fetchall())
        await conn.commit()
    return rows


async def _exec(sql: str, args=()) -> int:
    async with db.db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, args)
            n = cur.rowcount
        await conn.commit()
    return n


async def _tx(fn):
    async with db.db_pool.acquire() as conn:
        try:
            await conn.begin()
            async with conn.cursor(aiomysql.DictCursor) as cur:
                res = await fn(cur)
            await conn.commit()
            return res
        except Exception:
            await conn.rollback()
            raise


def _now_iso() -> str:
    if _utils and hasattr(_utils, "now_iso"):
        return _utils.now_iso()
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _bm_items() -> dict:
    return getattr(config, "BLACKMARKET_ITEMS", {}) or {}


def _defense_keys() -> set:
    return {k for k, v in _bm_items().items() if v.get("type") == "defense"}


def is_vip(uid: int) -> bool:
    try:
        return float(_vip_expires.get(int(uid), 0)) > time.time()
    except (TypeError, ValueError):
        return False


def vip_days_left(uid: int) -> int:
    rem = float(_vip_expires.get(int(uid), 0)) - time.time()
    return max(0, math.ceil(rem / 86400)) if rem > 0 else 0


def warehouse_upgrade_cost(cur_level: int) -> int:
    """قیمت ارتقا از لول فعلی به لول بعدی: (2 ** level) * WAREHOUSE_UPGRADE_BASE"""
    return (2 ** max(1, int(cur_level))) * WAREHOUSE_UPGRADE_BASE


async def get_warehouse_level(uid: int) -> int:
    uid = int(uid)
    if uid in _warehouse_lvl:
        return _warehouse_lvl[uid]
    try:
        await _ensure_tables()
        r = await _fetch("SELECT level FROM user_warehouse WHERE user_id=%s", (uid,), one=True)
        lvl = max(1, min(WAREHOUSE_MAX_LEVEL, int(r["level"]))) if r else 1
    except Exception:
        lvl = 1
    _warehouse_lvl[uid] = lvl
    return lvl


def ammo_cap(wh_level: int, vip: bool) -> int:
    """ظرفیت هر مهمات در انبار: لول × ۲ (برای VIP +۵ اضافه می‌شود)"""
    return max(1, min(WAREHOUSE_MAX_LEVEL, int(wh_level))) * 2 + (VIP_AMMO_BONUS if vip else 0)


def launcher_cap(vip: bool) -> int:
    return VIP_LAUNCHER_MAX if vip else LAUNCHER_MAX


def _item_cap(key: str) -> int:
    """سقف پایه یک آیتم بازار سیاه (بدون در نظر گرفتن کاربر)"""
    t = _bm_items().get(key, {}).get("type")
    if t == "defense":
        return DEFENSE_MAX
    if t == "launcher":
        return LAUNCHER_MAX
    if t == "projectile":
        return 2
    return 0


async def _item_cap_for(uid: int, key: str) -> int:
    """سقف دقیق یک آیتم برای کاربر مشخص (با لحاظ کردن لول انبار و اشتراک VIP)"""
    t = _bm_items().get(key, {}).get("type")
    vip = is_vip(uid)
    if t == "defense":
        return DEFENSE_MAX
    if t == "launcher":
        return launcher_cap(vip)
    if t == "projectile":
        return ammo_cap(await get_warehouse_level(uid), vip)
    return 0


def _ctrl_text(key: str, default: str = "") -> str:
    v = (_controls.get("texts") or {}).get(key)
    return str(v).strip() if isinstance(v, str) and v.strip() else default


def _game_disabled(game_key: str) -> bool:
    return game_key in (_controls.get("disabled_games") or [])


def _section_disabled(sec: str) -> bool:
    return sec in (_controls.get("disabled_sections") or [])


GRANT_KINDS = ("coins", "bank", "xp", "levels", "vip_days", "property", "worker", "item")


async def _grant(cur, uid: int, kind: str, key: str, n: int) -> int:
    """افزودن (داخل تراکنش). خروجی: مقدار واقعاً اعمال‌شده"""
    if n <= 0:
        return 0
    if kind == "coins":
        await cur.execute("UPDATE users SET balance = balance + %s WHERE user_id=%s", (n, uid))
        return n if cur.rowcount else 0
    if kind == "bank":
        await cur.execute("UPDATE users SET bank_balance = bank_balance + %s WHERE user_id=%s", (n, uid))
        return n if cur.rowcount else 0
    if kind in ("xp", "levels"):
        await cur.execute("SELECT total_xp FROM users WHERE user_id=%s FOR UPDATE", (uid,))
        row = await cur.fetchone()
        if not row:
            return 0
        xp = int(row["total_xp"] or 0)
        if kind == "xp":
            new_xp = xp + n
        else:
            new_xp = max(xp, _xp_for_level(min(MAX_LEVEL, _calc_level(xp) + n)))
        await cur.execute("UPDATE users SET total_xp=%s, level=%s WHERE user_id=%s", (new_xp, _calc_level(new_xp), uid))
        return n
    if kind in ("property", "worker"):
        store = config.PROPERTIES if kind == "property" else config.WORKERS
        info = store.get(key)
        if not info:
            return 0
        await cur.execute("SELECT COUNT(*) AS c FROM assets WHERE user_id=%s AND asset_type=%s AND asset_key=%s",
                          (uid, kind, key))
        have = int((await cur.fetchone())["c"])
        add = max(0, min(n, int(getattr(config, "MAX_PER_KEY", 5)) - have))
        for _ in range(add):
            await cur.execute(
                "INSERT INTO assets (user_id, asset_type, asset_key, purchase_price, daily_income, purchased_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)", (uid, kind, key, int(info["price"]), int(info["income"]), _now_iso()))
        return add
    if kind == "vip_days":
        days = min(n, 3650)
        now_t = time.time()
        await cur.execute("SELECT expires_at FROM vip_users WHERE user_id=%s FOR UPDATE", (uid,))
        row = await cur.fetchone()
        base = max(now_t, float(row["expires_at"])) if row else now_t
        new_exp = base + days * 86400
        await cur.execute(
            "INSERT INTO vip_users (user_id, expires_at, note, updated_at) VALUES (%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE expires_at=VALUES(expires_at), updated_at=VALUES(updated_at)",
            (uid, new_exp, "فعال‌شده خودکار", now_t))
        _vip_expires[int(uid)] = new_exp
        return days
    if kind == "item":
        info = _bm_items().get(key)
        if not info:
            return 0
        add = min(n, 100)
        t = info.get("type")
        vip = is_vip(uid)
        if t == "defense":
            cap = DEFENSE_MAX
        elif t == "launcher":
            cap = launcher_cap(vip)
        elif t == "projectile":
            await cur.execute("SELECT level FROM user_warehouse WHERE user_id=%s", (uid,))
            wr = await cur.fetchone()
            cap = ammo_cap(int(wr["level"]) if wr else 1, vip)
        else:
            cap = 0
        if cap:
            await cur.execute("SELECT COUNT(*) AS c FROM inventory WHERE user_id=%s AND item_key=%s", (uid, key))
            add = max(0, min(n, cap - int((await cur.fetchone())["c"])))
        for _ in range(add):
            await cur.execute("INSERT INTO inventory (user_id, item_key, purchased_at) VALUES (%s,%s,%s)",
                              (uid, key, _now_iso()))
        return add
    return 0


async def _revoke(cur, uid: int, kind: str, key: str, n: int) -> int:
    """کم کردن (داخل تراکنش). خروجی: مقدار واقعاً کم‌شده"""
    if n <= 0:
        return 0
    if kind in ("coins", "bank"):
        col = "balance" if kind == "coins" else "bank_balance"
        await cur.execute(f"SELECT {col} AS v FROM users WHERE user_id=%s FOR UPDATE", (uid,))
        row = await cur.fetchone()
        if not row:
            return 0
        take = min(n, int(row["v"] or 0))
        await cur.execute(f"UPDATE users SET {col} = {col} - %s WHERE user_id=%s", (take, uid))
        return take
    if kind in ("xp", "levels"):
        await cur.execute("SELECT total_xp FROM users WHERE user_id=%s FOR UPDATE", (uid,))
        row = await cur.fetchone()
        if not row:
            return 0
        xp = int(row["total_xp"] or 0)
        new_xp = max(0, xp - n) if kind == "xp" else _xp_for_level(max(1, _calc_level(xp) - n))
        new_xp = min(new_xp, xp)
        await cur.execute("UPDATE users SET total_xp=%s, level=%s WHERE user_id=%s", (new_xp, _calc_level(new_xp), uid))
        return n
    if kind in ("property", "worker"):
        await cur.execute("DELETE FROM assets WHERE user_id=%s AND asset_type=%s AND asset_key=%s ORDER BY id DESC LIMIT %s",
                          (uid, kind, key, n))
        return cur.rowcount
    if kind == "item":
        await cur.execute("DELETE FROM inventory WHERE user_id=%s AND item_key=%s ORDER BY id DESC LIMIT %s", (uid, key, n))
        return cur.rowcount
    return 0


def _kind_label(kind: str, key: str) -> str:
    if kind == "coins":
        return "💰 زرکوین"
    if kind == "bank":
        return "🏦 موجودی بانک"
    if kind == "xp":
        return "✨ XP"
    if kind == "levels":
        return "⭐ لول"
    if kind == "vip_days":
        return "👑 اشتراک VIP (روز)"
    store = {"property": config.PROPERTIES, "worker": config.WORKERS, "item": _bm_items()}.get(kind, {})
    info = store.get(key, {})
    return f"{info.get('emoji', '•')} {info.get('name', key)}"


# ═══════════ کد هدیه ═══════════
def _norm_code(s) -> str:
    s = str(s or "").translate(_FA_DIGITS).strip().upper()
    return re.sub(r"[^\w\-]", "", s)[:64]


def _rewards_list(rewards: dict) -> list:
    """تبدیل rewards ذخیره‌شده به لیست (kind, key, n)"""
    out = []
    for kind in ("coins", "bank", "xp", "levels", "vip_days"):
        n = _to_int(rewards.get(kind), 0) or 0
        if n > 0:
            out.append((kind, "", n))
    for kind, field in (("property", "properties"), ("worker", "workers"), ("item", "items")):
        for key, n in (rewards.get(field) or {}).items():
            n = _to_int(n, 0) or 0
            if n > 0:
                out.append((kind, key, n))
    return out


def _rewards_text(items) -> str:
    return "\n".join(f"• {_kind_label(k, key)}: {_fmt(n)}" for k, key, n in items) or "—"


async def redeem_gift(user_id: int, code_raw: str) -> tuple[bool, str]:
    code = _norm_code(code_raw)
    if not code:
        return False, "❌ کد هدیه نامعتبر است."
    await _ensure_tables()
    now = time.time()

    async def run(cur):
        await cur.execute("SELECT * FROM gift_codes WHERE code=%s FOR UPDATE", (code,))
        gc = await cur.fetchone()
        if not gc or not gc["active"]:
            return False, "❌ این کد هدیه وجود ندارد یا غیرفعال است."
        if gc["expires_at"] and float(gc["expires_at"]) < now:
            return False, "⌛ مهلت استفاده از این کد تمام شده."
        if gc["max_uses"] and int(gc["used_count"]) >= int(gc["max_uses"]):
            return False, "😔 ظرفیت این کد هدیه تکمیل شده."
        await cur.execute("SELECT total_xp FROM users WHERE user_id=%s", (user_id,))
        u = await cur.fetchone()
        if not u:
            return False, "❌ اول ربات را /start کن."
        lvl = _calc_level(int(u["total_xp"] or 0))
        if int(gc["min_level"] or 0) > lvl:
            return False, f"🔒 این کد برای لول {gc['min_level']} به بالاست (لول تو: {lvl})."
        await cur.execute("SELECT 1 FROM gift_redemptions WHERE code=%s AND user_id=%s", (code, user_id))
        if await cur.fetchone():
            return False, "⚠️ قبلاً از این کد هدیه استفاده کرده‌ای."
        await cur.execute("INSERT INTO gift_redemptions (code, user_id, redeemed_at) VALUES (%s,%s,%s)", (code, user_id, now))
        await cur.execute("UPDATE gift_codes SET used_count = used_count + 1 WHERE code=%s", (code,))
        try:
            rewards = json.loads(gc["rewards"] or "{}")
        except Exception:
            rewards = {}
        granted, skipped = [], []
        for kind, key, n in _rewards_list(rewards):
            done = await _grant(cur, user_id, kind, key, n)
            if done > 0:
                granted.append((kind, key, done))
            if done < n:
                skipped.append((kind, key, n - done))
        text = f"🎁 <b>کد هدیه فعال شد!</b>\n━━━━━━━━━━━━━━━━━━\n{_rewards_text(granted)}"
        if skipped:
            text += "\n\n⚠️ به‌خاطر سقف مجاز این موارد اضافه نشد:\n" + _rewards_text(skipped)
        return True, text

    try:
        ok, text = await _tx(run)
    except Exception:
        logger.exception("redeem_gift error")
        return False, "❌ خطا در فعال‌سازی کد — دوباره تلاش کن."
    if ok:
        _invalidate(user_id)
    return ok, text


# ═══════════ احراز هویت مینی‌اپ (سازگار با پروکسی و وب‌ویو) ═══════════
USER_COOKIE = "zar_u"
INIT_DATA_MAX_AGE = 7 * 86400  # ۷ روز (جلوگیری از خطا روی کش تلگرام با پروکسی)


def _check_init_data_once(raw: str) -> dict | None:
    try:
        parsed = urllib.parse.parse_qsl(raw, keep_blank_values=True)
    except Exception:
        return None
    pairs, received_hash = {}, None
    for k, v in parsed:
        if k == "hash":
            received_hash = v
        else:
            pairs[k] = v
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret_key = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None
    try:
        if pairs.get("auth_date") and time.time() - int(pairs["auth_date"]) > INIT_DATA_MAX_AGE:
            return None
        user = json.loads(pairs.get("user") or "null")
    except Exception:
        return None
    return user if isinstance(user, dict) else None


def validate_init_data(init_data_raw: str) -> dict | None:
    if not init_data_raw or not config.BOT_TOKEN:
        return None
    u = _check_init_data_once(init_data_raw)
    if u:
        return u
    # بعضی کلاینت‌ها/پروکسی‌ها tgWebAppData را یک بار اضافه URL-encode می‌کنند
    decoded = urllib.parse.unquote(init_data_raw)
    if decoded != init_data_raw:
        u = _check_init_data_once(decoded)
        if u:
            return u
    logger.warning("⚠️ initData نامعتبر — هش مطابقت ندارد")
    return None


def make_browser_token(uid: int, ttl: int = 30 * 86400) -> str:
    if not config.BOT_TOKEN:
        return ""
    payload = {"uid": int(uid), "exp": int(time.time()) + ttl}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(config.BOT_TOKEN.encode(), raw, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(raw).decode() + "." + sig


def validate_browser_token(token: str) -> int | None:
    if not token or "." not in token or not config.BOT_TOKEN:
        return None
    try:
        raw_b64, sig = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode((raw_b64 + "=" * (-len(raw_b64) % 4)).encode())
        expected = hmac.new(config.BOT_TOKEN.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(raw)
        if payload.get("exp", 0) < time.time():
            return None
        return int(payload.get("uid", 0)) or None
    except Exception:
        return None


def _set_user_cookie(request: web.Request, resp: web.StreamResponse, uid: int):
    tok = make_browser_token(uid)
    if not tok:
        return
    https = request.secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
    resp.set_cookie(USER_COOKIE, tok, max_age=30 * 86400, httponly=True,
                    samesite="None" if https else "Lax", secure=https, path="/")


async def _get_user_for_request(request: web.Request) -> dict | None:
    body = await _body(request) if request.method == "POST" else {}
    init_data = (
        request.headers.get("X-Telegram-Init-Data")
        or request.query.get("init_data")
        or (body.get("_init_data") if isinstance(body.get("_init_data"), str) else "")
        or ""
    )
    user_id, tg = None, None
    if init_data:
        tg = validate_init_data(init_data)
        if tg:
            user_id = tg.get("id")
    if not user_id:
        tok = (
            request.headers.get("X-Browser-Token")
            or request.query.get("token")
            or (body.get("_token") if isinstance(body.get("_token"), str) else "")
            or request.cookies.get(USER_COOKIE)
            or ""
        )
        user_id = validate_browser_token(tok)
    if not user_id:
        return None
    try:
        db_user = await db.get_user(int(user_id))
        if not db_user and tg:
            db_user = await db.ensure_user(type("U", (), {
                "id": int(user_id), "first_name": tg.get("first_name", ""), "last_name": tg.get("last_name", ""),
                "username": tg.get("username", ""), "language_code": tg.get("language_code", "fa"), "is_bot": False,
            })())
    except Exception as e:
        logger.exception(f"get/ensure user در مینی‌اپ ناموفق: {e}")
        return None
    if not db_user:
        return None
    user = dict(db_user)
    user["user_id"] = int(user_id)
    user["_banned"] = int(user_id) in _banned
    if tg and tg.get("first_name"):
        user["first_name"] = tg["first_name"]
    return user


def _auth(handler):
    async def wrapper(request: web.Request):
        user = await _get_user_for_request(request)
        if not user:
            return _err("احراز هویت ناموفق بود — مینی‌اپ را از داخل ربات باز کن", 401, "auth")
        if user.get("_banned"):
            return _err("🚫 شما از ربات محروم شده‌اید", 403, "banned")
        try:
            resp = await handler(request, user)
            # ست کردن کوکی نشست امضاشده برای پایداری ورود روی پروکسی‌ها
            if not request.cookies.get(USER_COOKIE):
                _set_user_cookie(request, resp, user["user_id"])
            return resp
        except Exception as e:
            logger.exception(f"❌ خطای مینی‌اپ در {request.path}: {e}")
            return _err("خطای داخلی سرور — دوباره تلاش کن", 500, "server")
    return wrapper


# ═══════════ تک‌نفره ═══════════
def _solo_view(s, reveal=False):
    if not s:
        return None
    return casino.mines_view(s, reveal) if s["type"] == "mines" else casino.hilo_view(s, reveal)


@_auth
async def api_solo_instant(request, user):
    key = request.match_info.get("game", "")
    fn = SOLO_INSTANT.get(key)
    if not fn or GAMES.get(key, {}).get("type") != "1p":
        return _err("بازی نامعتبر است", 404)
    uid = user["user_id"]
    body = await _body(request)
    bet = _to_int(body.get("bet"))
    async with _ulock(uid):
        try:
            res = fn(body)
        except ValueError as e:
            return _err(str(e))
        err = await _take_bet(uid, key, bet)
        if err:
            return _err(err)
        win = int(bet * float(res.get("mult") or 0))
        if win > 0:
            await db.add_balance(uid, win)
        _track(uid, key, True, win > bet, bet)
        out = {"ok": True}
        out.update(res)
        out.update({"win": win, "profit": win - bet, "balance": await _balance(uid)})
        return _json(out)


@_auth
async def api_solo_state(request, user):
    uid = user["user_id"]
    return _json({"ok": True, "session": _solo_view(_solo_sessions.get(uid)), "balance": await _balance(uid)})


async def _solo_begin(uid, key, bet, factory):
    if uid in _solo_sessions:
        return None, _err("یک بازی نیمه‌تمام داری — اول آن را تمام کن", code="active_session",
                          session=_solo_view(_solo_sessions[uid]))
    err = await _take_bet(uid, key, bet)
    if err:
        return None, _err(err)
    s = factory()
    s["created"] = time.time()
    _solo_sessions[uid] = s
    return s, None


async def _solo_payout(uid, s, amount, key):
    s["finished"] = True
    _solo_sessions.pop(uid, None)
    if amount > 0:
        await db.add_balance(uid, amount)
    _track(uid, key, True, amount > s["bet"], s["bet"])


@_auth
async def api_mines_start(request, user):
    uid = user["user_id"]
    body = await _body(request)
    bet, count = _to_int(body.get("bet")), _to_int(body.get("mines"), 3)
    if count not in casino.MINES_COUNTS:
        return _err("تعداد مین نامعتبر است")
    async with _ulock(uid):
        s, resp = await _solo_begin(uid, "mines", bet, lambda: casino.mines_start(bet, count))
        if resp:
            return resp
        return _json({"ok": True, "session": _solo_view(s), "balance": await _balance(uid)})


@_auth
async def api_mines_reveal(request, user):
    uid = user["user_id"]
    idx = _to_int((await _body(request)).get("idx"), -1)
    async with _ulock(uid):
        s = _solo_sessions.get(uid)
        if not s or s["type"] != "mines":
            return _err("بازی مین‌یاب فعالی نداری", code="no_session")
        try:
            result = casino.mines_reveal(s, idx)
        except ValueError as e:
            return _err(str(e))
        win = 0
        if result == "lose":
            await _solo_payout(uid, s, 0, "mines")
        elif result == "win":
            win = casino.mines_payout(s)
            await _solo_payout(uid, s, win, "mines")
        return _json({"ok": True, "session": _solo_view(s, reveal=bool(result)), "result": result, "win": win,
                      "balance": await _balance(uid)})


@_auth
async def api_mines_cashout(request, user):
    uid = user["user_id"]
    async with _ulock(uid):
        s = _solo_sessions.get(uid)
        if not s or s["type"] != "mines":
            return _err("بازی مین‌یاب فعالی نداری", code="no_session")
        if not s["revealed"]:
            return _err("حداقل یک خانه باز کن")
        win = casino.mines_payout(s)
        await _solo_payout(uid, s, win, "mines")
        return _json({"ok": True, "session": _solo_view(s, True), "result": "win", "win": win,
                      "balance": await _balance(uid)})


@_auth
async def api_hilo_start(request, user):
    uid = user["user_id"]
    bet = _to_int((await _body(request)).get("bet"))
    async with _ulock(uid):
        s, resp = await _solo_begin(uid, "hilo", bet, lambda: casino.hilo_start(bet))
        if resp:
            return resp
        return _json({"ok": True, "session": _solo_view(s), "balance": await _balance(uid)})


@_auth
async def api_hilo_guess(request, user):
    uid = user["user_id"]
    direction = (await _body(request)).get("dir")
    async with _ulock(uid):
        s = _solo_sessions.get(uid)
        if not s or s["type"] != "hilo":
            return _err("بازی بالا‌پایین فعالی نداری", code="no_session")
        try:
            won, nxt = casino.hilo_guess(s, direction)
        except ValueError as e:
            return _err(str(e))
        if not won:
            await _solo_payout(uid, s, 0, "hilo")
        return _json({"ok": True, "session": _solo_view(s), "result": None if won else "lose",
                      "next": casino.cj(nxt), "win": 0, "balance": await _balance(uid)})


@_auth
async def api_hilo_cashout(request, user):
    uid = user["user_id"]
    async with _ulock(uid):
        s = _solo_sessions.get(uid)
        if not s or s["type"] != "hilo":
            return _err("بازی بالا‌پایین فعالی نداری", code="no_session")
        if s["steps"] < 1:
            return _err("حداقل یک حدس درست لازم است")
        win = casino.hilo_payout(s)
        await _solo_payout(uid, s, win, "hilo")
        return _json({"ok": True, "session": _solo_view(s), "result": "win", "win": win,
                      "balance": await _balance(uid)})


async def _close_solo_session(uid: int):
    s = _solo_sessions.get(uid)
    if not s:
        return
    try:
        if s["type"] == "mines" and s["revealed"]:
            await _solo_payout(uid, s, casino.mines_payout(s), "mines")
        elif s["type"] == "hilo" and s["steps"] > 0:
            await _solo_payout(uid, s, casino.hilo_payout(s), "hilo")
        else:
            _solo_sessions.pop(uid, None)
            await db.add_balance(uid, s["bet"])
    except Exception:
        logger.exception("بستن سشن تک‌نفره ناموفق")


# ═══════════ دونفره ═══════════
async def _settle(g: GameState, winner, reason: str):
    if g.finished:
        return
    g.finished, g.finished_at = True, time.time()
    g.winner, g.reason, g.waiting = winner, reason, set()
    g.version += 1
    try:
        if winner is None:
            for uid, amount in g.contrib.items():
                if amount > 0:
                    await db.add_balance(uid, amount)
            g.payout = 0
        else:
            pot = g.pot
            g.payout = pot - int(pot * COMMISSION_RATE)
            await db.add_balance(winner, g.payout)
    except Exception:
        logger.exception(f"❌ پرداخت بازی {g.game_id} ناموفق")
    for uid in g.uids():
        if _user_games.get(uid) == g.game_id:
            _user_games.pop(uid, None)
        _track(uid, g.game_key, False, uid == winner, max(g.bet, g.pot // 2))


async def _apply_outcome(g: GameState):
    if g.outcome and not g.finished:
        await _settle(g, *g.outcome)


async def _prepare(g: GameState):
    prep = GAME_IMPL.get(g.game_key, {}).get("prepare")
    if prep and not g.finished:
        try:
            await prep(g)
        except Exception:
            logger.exception("prepare error")


def _game_view(g: GameState, uid: int) -> dict:
    o = g.opp(uid)
    meta = GAMES.get(g.game_key, {})
    result = None
    if g.finished:
        result = "draw" if g.winner is None else ("win" if g.winner == uid else "lose")
    try:
        state = GAME_IMPL[g.game_key]["view"](g, uid)
    except Exception:
        logger.exception("view error")
        state = {}
    return {"game_id": g.game_id, "game_key": g.game_key, "title": meta.get("name", g.game_key),
            "emoji": meta.get("emoji", "🎮"), "bet": g.bet, "pot": g.pot,
            "me": {"id": uid, "name": g.name(uid)}, "opp": {"id": o, "name": g.name(o)},
            "your_turn": uid in g.waiting, "opp_turn": o in g.waiting,
            "deadline_in": 0 if g.finished else max(0, int(g.deadline - time.time())),
            "turn_timeout": TURN_TIMEOUT, "finished": g.finished, "result": result, "reason": g.reason,
            "payout": g.payout if g.winner == uid else 0, "lost": g.contrib.get(uid, 0),
            "version": g.version, "state": state}


# ─── صف ───
async def _queue_add(game_key, bet, uid, name) -> bool:
    entry = MatchEntry(uid, name, 0, bet)
    if _redis_on():
        data = {"name": name, "balance": 0, "avatar": ""}
        ok = await redis_client.add_to_queue(game_key, bet, uid, data)
        if not ok:
            try:
                await redis_client.remove_from_queue(uid)
            except Exception:
                pass
            ok = await redis_client.add_to_queue(game_key, bet, uid, data)
        if not ok:
            return False
    else:
        _match_queues.setdefault(f"{game_key}:{bet}", {})[uid] = entry
    _waiting[uid] = {"game_key": game_key, "bet": bet, "joined_at": entry.joined_at, "name": name}
    return True


async def _queue_remove(uid) -> dict | None:
    w = _waiting.pop(uid, None)
    if _redis_on():
        try:
            await redis_client.remove_from_queue(uid)
        except Exception:
            pass
    if w:
        q = _match_queues.get(f"{w['game_key']}:{w['bet']}")
        if q:
            q.pop(uid, None)
    return w


async def _queue_pop_opponent(game_key, bet, uid) -> dict | None:
    now = time.time()
    if _redis_on():
        for _ in range(10):
            opp = await redis_client.find_opponent_and_remove(game_key, bet, uid)
            if not opp:
                return None
            oid = int(opp["user_id"])
            w = _waiting.pop(oid, None)
            joined = w["joined_at"] if w else float(opp.get("joined_at") or 0)
            if oid == uid or oid in _user_games or now - joined > MATCH_TIMEOUT:
                await db.add_balance(oid, bet)
                continue
            return {"user_id": oid, "name": (w or {}).get("name") or opp.get("name") or "بازیکن"}
        return None
    q = _match_queues.get(f"{game_key}:{bet}") or {}
    for oid, e in sorted(q.items(), key=lambda kv: kv[1].joined_at):
        if oid == uid:
            continue
        q.pop(oid, None)
        _waiting.pop(oid, None)
        if now - e.joined_at > MATCH_TIMEOUT or oid in _user_games:
            await db.add_balance(oid, e.bet)
            continue
        return {"user_id": oid, "name": e.name}
    return None


async def _reclaim_orphan(uid) -> int:
    if uid in _waiting or not _redis_on():
        return 0
    try:
        st = await redis_client.get_queue_status(uid)
    except Exception:
        st = None
    if not st:
        return 0
    try:
        await redis_client.remove_from_queue(uid)
    except Exception:
        pass
    bet = int(st.get("bet") or 0)
    if bet > 0:
        await db.add_balance(uid, bet)
    return bet


async def _create_game(game_key, players, bet) -> GameState:
    import random as _r
    _r.SystemRandom().shuffle(players)
    g = GameState(secrets.token_urlsafe(9), game_key, players, bet)
    _active_games[g.game_id] = g
    for p in players:
        _user_games[p["user_id"]] = g.game_id
    async with g.lock:
        await GAME_IMPL[game_key]["init"](g)
        g.touch()
        await _apply_outcome(g)
    return g


def _active_game_of(uid) -> GameState | None:
    gid = _user_games.get(uid)
    g = _active_games.get(gid) if gid else None
    if g and not g.finished:
        return g
    if gid:
        _user_games.pop(uid, None)
    return None


def _queue_info(uid) -> dict | None:
    w = _waiting.get(uid)
    if not w:
        return None
    meta = GAMES.get(w["game_key"], {})
    return {"game_key": w["game_key"], "bet": w["bet"], "title": meta.get("name", ""), "emoji": meta.get("emoji", ""),
            "remaining": max(0, int(MATCH_TIMEOUT - (time.time() - w["joined_at"])))}


@_auth
async def api_me(request, user):
    uid = user["user_id"]
    async with _matchmaking_lock:
        refunded = await _reclaim_orphan(uid)
    g = _active_game_of(uid)
    is_adm = uid in _owner_ids()
    casino_off = (_bot_off or _section_disabled("casino")) and not is_adm
    enabled_games = [dict(key=k, **v) for k, v in GAMES.items() if is_adm or not _game_disabled(k)]
    return _json({
        "ok": True,
        "user": {"id": uid, "name": _uname(user), "balance": await _balance(uid),
                 "level": _calc_level(int(user.get("total_xp", 0) or 0)),
                 "unlimited": is_adm,
                 "vip": is_vip(uid), "vip_days": vip_days_left(uid)},
        "games": enabled_games, "commission": COMMISSION_RATE,
        "match_timeout": MATCH_TIMEOUT, "turn_timeout": TURN_TIMEOUT, "max_bet": MAX_BET,
        "wheel_segments": casino.WHEEL_SEGMENTS, "queue": _queue_info(uid), "game_id": g.game_id if g else None,
        "solo": _solo_view(_solo_sessions.get(uid)), "refunded": refunded,
        "design": dict(_design),
        "casino_off": casino_off,
        "off_msg": _ctrl_text("section_off", "⛔ کازینو موقتاً توسط مدیریت غیرفعال شده است."),
        "texts": {
            "hero_title": _ctrl_text("miniapp_hero_title", ""),
            "hero_sub": _ctrl_text("miniapp_hero_sub", ""),
        },
    })


@_auth
async def api_balance(request, user):
    return _json({"ok": True, "balance": await _balance(user["user_id"])})


@_auth
async def api_match_join(request, user):
    uid = user["user_id"]
    body = await _body(request)
    game_key = body.get("game")
    if GAMES.get(game_key, {}).get("type") != "2p" or game_key not in GAME_IMPL:
        return _err("بازی دونفره نامعتبر است")
    bet = _to_int(body.get("bet"))
    name = _uname(user)
    async with _matchmaking_lock:
        g = _active_game_of(uid)
        if g:
            return _err("در یک بازی فعال هستی", code="in_game", game_id=g.game_id)
        if uid in _waiting:
            return _err("در صف انتظار هستی", code="in_queue", queue=_queue_info(uid))
        await _reclaim_orphan(uid)
        err = await _take_bet(uid, game_key, bet)
        if err:
            return _err(err)
        opp = await _queue_pop_opponent(game_key, bet, uid)
        if opp:
            g = await _create_game(game_key, [opp, {"user_id": uid, "name": name}], bet)
            return _json({"ok": True, "status": "matched", "game_id": g.game_id, "balance": await _balance(uid)})
        if not await _queue_add(game_key, bet, uid, name):
            await db.add_balance(uid, bet)
            return _err("ورود به صف ناموفق بود — دوباره تلاش کن")
        return _json({"ok": True, "status": "waiting", "queue": _queue_info(uid), "balance": await _balance(uid)})


@_auth
async def api_match_cancel(request, user):
    uid = user["user_id"]
    async with _matchmaking_lock:
        g = _active_game_of(uid)
        if g:
            return _json({"ok": True, "status": "matched", "game_id": g.game_id})
        w = await _queue_remove(uid)
        if w:
            await db.add_balance(uid, w["bet"])
            refunded = w["bet"]
        else:
            refunded = await _reclaim_orphan(uid)
    return _json({"ok": True, "status": "cancelled", "refunded": refunded, "balance": await _balance(uid)})


@_auth
async def api_match_status(request, user):
    uid = user["user_id"]
    async with _matchmaking_lock:
        g = _active_game_of(uid)
        if g:
            return _json({"ok": True, "status": "matched", "game_id": g.game_id})
        w = _waiting.get(uid)
        if w:
            if time.time() - w["joined_at"] >= MATCH_TIMEOUT:
                await _queue_remove(uid)
                await db.add_balance(uid, w["bet"])
                return _json({"ok": True, "status": "timeout", "refunded": w["bet"], "balance": await _balance(uid)})
            return _json({"ok": True, "status": "waiting", "queue": _queue_info(uid)})
        refunded = await _reclaim_orphan(uid)
    if refunded:
        return _json({"ok": True, "status": "timeout", "refunded": refunded, "balance": await _balance(uid)})
    return _json({"ok": True, "status": "idle", "balance": await _balance(uid)})


def _find_game(uid, gid) -> GameState | None:
    g = _active_games.get(gid) if isinstance(gid, str) else None
    if g is None:
        g = _active_games.get(_user_games.get(uid, ""))
    return g if g and uid in g.uids() else None


@_auth
async def api_game_state(request, user):
    uid = user["user_id"]
    g = _find_game(uid, (await _body(request)).get("game_id"))
    if not g:
        return _json({"ok": True, "game": None, "balance": await _balance(uid)})
    await _check_timeout(g)
    await _prepare(g)
    return _json({"ok": True, "game": _game_view(g, uid), "balance": await _balance(uid)})


@_auth
async def api_game_action(request, user):
    uid = user["user_id"]
    body = await _body(request)
    g = _find_game(uid, body.get("game_id"))
    if not g:
        return _err("بازی پیدا نشد", 404, "no_game")
    async with g.lock:
        if not g.finished:
            err = await GAME_IMPL[g.game_key]["action"](g, uid, body)
            await _apply_outcome(g)
            if err:
                await _prepare(g)
                return _err(err, game=_game_view(g, uid))
            if not g.finished:
                g.touch()
    await _prepare(g)
    return _json({"ok": True, "game": _game_view(g, uid), "balance": await _balance(uid)})


@_auth
async def api_game_leave(request, user):
    uid = user["user_id"]
    g = _find_game(uid, (await _body(request)).get("game_id"))
    if not g:
        return _json({"ok": True, "game": None, "balance": await _balance(uid)})
    async with g.lock:
        if not g.finished:
            await _settle(g, g.opp(uid), f"{g.name(uid)} بازی را ترک کرد")
    return _json({"ok": True, "game": _game_view(g, uid), "balance": await _balance(uid)})


async def _check_timeout(g: GameState):
    if g.finished or time.time() <= g.deadline:
        return
    async with g.lock:
        if g.finished or time.time() <= g.deadline:
            return
        stalled = list(g.waiting)
        if len(stalled) == 1:
            await _settle(g, g.opp(stalled[0]), f"⏰ زمان {g.name(stalled[0])} تمام شد")
        else:
            await _settle(g, None, "⏰ هر دو بازیکن غیرفعال بودند — مساوی")


async def _sweeper():
    while True:
        try:
            await asyncio.sleep(SWEEP_INTERVAL)
            now = time.time()
            async with _matchmaking_lock:
                for uid, w in list(_waiting.items()):
                    if now - w["joined_at"] >= MATCH_TIMEOUT + 15:
                        await _queue_remove(uid)
                        await db.add_balance(uid, w["bet"])
            for gid, g in list(_active_games.items()):
                if not g.finished:
                    await _check_timeout(g)
                elif now - g.finished_at > FINISHED_GAME_TTL:
                    _active_games.pop(gid, None)
            for uid, s in list(_solo_sessions.items()):
                if now - s.get("created", now) > SOLO_SESSION_TTL:
                    async with _ulock(uid):
                        await _close_solo_session(uid)
            for k, p in list(_pending_launch.items()):
                if now - p["t"] > 120:
                    _pending_launch.pop(k, None)
            for k, d in list(_last_damage.items()):
                if now - d["t"] > 120:
                    _last_damage.pop(k, None)
            for ip, fails in list(_admin_fails.items()):
                if not fails or now - fails[-1] > 600:
                    _admin_fails.pop(ip, None)
            for k, t in list(_ban_notified.items()):
                if now - t > 600:
                    _ban_notified.pop(k, None)
            if len(_user_locks) > 5000:
                for uid, lk in list(_user_locks.items()):
                    if not lk.locked():
                        _user_locks.pop(uid, None)
            await _sweep_admin_money(now)
            await _sweep_timed(now)   # پایان زمان ابر سپر / هیتلر → پیام در پیوی
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("sweeper error")


# ═══════════════════════════════════════════════
# ═══════════ پنل مدیریت ═══════════
# ═══════════════════════════════════════════════
_admin_fails: dict[str, list] = {}


def _client_ip(request) -> str:
    xff = request.headers.get("X-Forwarded-For", "")
    return (xff.split(",")[0].strip() if xff else request.remote) or "?"


def _admin_secret() -> bytes:
    return hashlib.sha256(f"zar-admin:{config.BOT_TOKEN}:{ADMIN_USERNAME}:{ADMIN_PASSWORD}".encode()).digest()


def _make_admin_cookie(ttl: int = 24 * 3600) -> str:
    payload = json.dumps({"u": ADMIN_USERNAME, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode()
    sig = hmac.new(_admin_secret(), payload, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload).decode() + "." + sig


def _valid_admin_cookie(tok: str) -> bool:
    if not tok or "." not in tok:
        return False
    try:
        raw_b64, sig = tok.rsplit(".", 1)
        raw = base64.urlsafe_b64decode((raw_b64 + "=" * (-len(raw_b64) % 4)).encode())
        expected = hmac.new(_admin_secret(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        p = json.loads(raw)
        return p.get("exp", 0) > time.time() and hmac.compare_digest(str(p.get("u", "")).encode(), ADMIN_USERNAME.encode())
    except Exception:
        return False


def _admin_ok(request) -> bool:
    if _valid_admin_cookie(request.cookies.get(ADMIN_COOKIE, "")):
        return True
    h = request.headers.get("Authorization", "")
    if not h.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(h[6:].strip()).decode("utf-8")
    except Exception:
        return False
    u, _, p = raw.partition(":")
    return hmac.compare_digest(u.encode(), ADMIN_USERNAME.encode()) and hmac.compare_digest(p.encode(), ADMIN_PASSWORD.encode())


def _admin(handler):
    async def wrapper(request: web.Request):
        ip = _client_ip(request)
        now = time.time()
        fails = [t for t in _admin_fails.get(ip, []) if now - t < 600]
        _admin_fails[ip] = fails
        if len(fails) >= 20:
            return _err("تلاش‌های ناموفق زیاد — ۱۰ دقیقه بعد امتحان کن", 429)
        if not _admin_ok(request):
            if request.headers.get("Authorization"):
                fails.append(now)
            return _err("نیاز به ورود", 401, "auth")
        try:
            if request.method == "POST":
                return await handler(request, await _body(request))
            return await handler(request, {})
        except Exception as e:
            logger.exception(f"admin error {request.path}: {e}")
            return _err(f"خطای سرور: {e}", 500)
    return wrapper


async def admin_login(request: web.Request):
    ip = _client_ip(request)
    now = time.time()
    fails = [t for t in _admin_fails.get(ip, []) if now - t < 600]
    _admin_fails[ip] = fails
    if len(fails) >= 15:
        return _err("تلاش‌های ناموفق زیاد — ۱۰ دقیقه بعد امتحان کن", 429)
    body = await _body(request)
    u = str(body.get("username") or "").strip()
    p = str(body.get("password") or "")
    ok = hmac.compare_digest(u.encode(), ADMIN_USERNAME.encode()) and hmac.compare_digest(p.encode(), ADMIN_PASSWORD.encode())
    if not ok:
        fails.append(now)
        await asyncio.sleep(0.5)
        return _err("نام کاربری یا رمز اشتباه است", 401)
    _admin_fails.pop(ip, None)
    resp = _json({"ok": True})
    https = request.secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
    resp.set_cookie(ADMIN_COOKIE, _make_admin_cookie(), max_age=24 * 3600, httponly=True,
                    samesite="Lax", secure=https, path="/")
    return resp


async def admin_logout(request: web.Request):
    resp = _json({"ok": True})
    resp.del_cookie(ADMIN_COOKIE, path="/")
    return resp


def _catalog() -> dict:
    return {
        "properties": [{"key": k, "name": v["name"], "emoji": v["emoji"], "price": v["price"]}
                       for k, v in config.PROPERTIES.items()],
        "workers": [{"key": k, "name": v["name"], "emoji": v["emoji"], "price": v["price"]}
                    for k, v in config.WORKERS.items()],
        "items": [{"key": k, "name": v["name"], "emoji": v["emoji"], "price": v["price"], "type": v.get("type")}
                  for k, v in _bm_items().items()],
        "max_per_key": int(getattr(config, "MAX_PER_KEY", 5)),
    }


async def _user_detail(uid: int) -> dict | None:
    u = await _fetch("SELECT user_id, username, first_name, balance, bank_balance, total_xp, level, card_number, "
                     "created_at FROM users WHERE user_id=%s", (uid,), one=True)
    if not u:
        return None
    assets = await _fetch("SELECT asset_type, asset_key, COUNT(*) AS c, SUM(daily_income) AS inc FROM assets "
                          "WHERE user_id=%s GROUP BY asset_type, asset_key", (uid,))
    inv = await _fetch("SELECT item_key, COUNT(*) AS c FROM inventory WHERE user_id=%s GROUP BY item_key", (uid,))
    try:
        await _ensure_tables()
        gifts = await _fetch("SELECT code, redeemed_at FROM gift_redemptions WHERE user_id=%s ORDER BY id DESC LIMIT 10", (uid,))
    except Exception:
        gifts = []
    xp = int(u["total_xp"] or 0)
    return {
        "user_id": int(u["user_id"]), "username": u["username"], "first_name": u["first_name"],
        "balance": int(u["balance"] or 0), "bank": int(u["bank_balance"] or 0), "xp": xp, "level": _calc_level(xp),
        "card": u["card_number"], "created_at": u["created_at"],
        "properties": {r["asset_key"]: int(r["c"]) for r in assets if r["asset_type"] == "property"},
        "workers": {r["asset_key"]: int(r["c"]) for r in assets if r["asset_type"] == "worker"},
        "daily_income": sum(int(r["inc"] or 0) for r in assets),
        "items": {r["item_key"]: int(r["c"]) for r in inv},
        "gifts": [{"code": g["code"], "at": float(g["redeemed_at"])} for g in gifts],
        "in_game": uid in _user_games, "in_queue": uid in _waiting, "banned": uid in _banned,
        "is_admin": uid in _owner_ids(),
        "vip": is_vip(uid), "vip_days": vip_days_left(uid),
        "vip_expires": float(_vip_expires.get(uid, 0)) if is_vip(uid) else None,
        "warehouse_level": await get_warehouse_level(uid),
    }


async def admin_page(request):
    try:
        html_txt = ADMIN_HTML.read_text(encoding="utf-8")
    except FileNotFoundError:
        return web.Response(text="templates/admin.html پیدا نشد", status=500)
    return web.Response(text=html_txt, content_type="text/html", charset="utf-8")


@_admin
async def admin_stats(request, body):
    adm = sorted(_owner_ids())                     # کیف پول «بی‌نهایتِ» ادمین‌ها در جمع کل حساب نمی‌شود
    cond = f"user_id NOT IN ({','.join(['%s'] * len(adm))})" if adm else "1=1"
    s = await _fetch(f"SELECT COUNT(*) AS users, COALESCE(SUM(IF({cond}, balance, 0)),0) AS bal, "
                     "COALESCE(SUM(bank_balance),0) AS bank FROM users", tuple(adm), one=True)
    try:
        await _ensure_tables()
        gc = await _fetch("SELECT COUNT(*) AS c FROM gift_codes WHERE active=1", one=True)
    except Exception:
        gc = {"c": 0}
    now_t = time.time()
    vip_cnt = sum(1 for exp in _vip_expires.values() if exp > now_t)
    return _json({"ok": True, "users": int(s["users"]), "balance": int(s["bal"]), "bank": int(s["bank"]),
                  "gifts": int(gc["c"]), "games": sum(1 for g in _active_games.values() if not g.finished),
                  "queue": len(_waiting), "redis": _redis_on(), "default_password": ADMIN_PASSWORD == "admin",
                  "bot_off": _bot_off, "vip_count": vip_cnt, "design": dict(_design),
                  "catalog": _catalog()})


@_admin
async def admin_search(request, body):
    q = str(body.get("q") or "").translate(_FA_DIGITS).strip().lstrip("@")
    if not q:
        return _json({"ok": True, "results": []})
    cols = "user_id, username, first_name, balance, bank_balance, total_xp"
    if q.isdigit() and len(q) <= 19:
        rows = await _fetch(f"SELECT {cols} FROM users WHERE user_id=%s OR card_number=%s LIMIT 20", (int(q), q))
    else:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = await _fetch(f"SELECT {cols} FROM users WHERE username LIKE %s OR first_name LIKE %s "
                            "ORDER BY balance DESC LIMIT 20", (like, like))
    return _json({"ok": True, "results": [{
        "user_id": int(r["user_id"]), "username": r["username"], "first_name": r["first_name"],
        "balance": int(r["balance"] or 0), "bank": int(r["bank_balance"] or 0),
        "level": _calc_level(int(r["total_xp"] or 0)), "banned": int(r["user_id"]) in _banned,
        "is_admin": int(r["user_id"]) in _owner_ids()} for r in rows]})


@_admin
async def admin_user(request, body):
    uid = _to_int(body.get("user_id"))
    d = await _user_detail(uid) if uid else None
    if not d:
        return _err("کاربر پیدا نشد", 404)
    return _json({"ok": True, "user": d})


@_admin
async def admin_adjust(request, body):
    uid = _to_int(body.get("user_id"))
    kind = body.get("kind")
    key = str(body.get("key") or "")
    amount = _to_int(body.get("amount"), 0) or 0
    if kind not in GRANT_KINDS:
        return _err("نوع تغییر نامعتبر است")
    if not amount or abs(amount) > 10 ** 15:
        return _err("مقدار نامعتبر است")
    if kind in ("property", "worker", "item"):
        store = {"property": config.PROPERTIES, "worker": config.WORKERS, "item": _bm_items()}[kind]
        if key not in store:
            return _err("آیتم نامعتبر است")
    if not uid or not await _fetch("SELECT user_id FROM users WHERE user_id=%s", (uid,), one=True):
        return _err("کاربر پیدا نشد", 404)
    fn = _grant if amount > 0 else _revoke
    done = await _tx(lambda cur: fn(cur, uid, kind, key, abs(amount)))
    _invalidate(uid)
    logger.warning(f"🛠 ادمین: {kind}:{key} {'+' if amount > 0 else '-'}{done} برای {uid}")
    msg = f"{_kind_label(kind, key)}: {'+' if amount > 0 else '−'}{_fmt(done)}"
    if done < abs(amount):
        msg += " (بیشتر از این ممکن نبود — سقف/موجودی)"
    return _json({"ok": True, "done": done, "message": msg, "user": await _user_detail(uid)})


@_admin
async def admin_gifts_list(request, body):
    await _ensure_tables()
    rows = await _fetch("SELECT * FROM gift_codes ORDER BY created_at DESC LIMIT 300")
    out = []
    for r in rows:
        try:
            rewards = json.loads(r["rewards"] or "{}")
        except Exception:
            rewards = {}
        out.append({"code": r["code"], "rewards": rewards,
                    "rewards_text": _rewards_text(_rewards_list(rewards)).replace("• ", ""),
                    "max_uses": int(r["max_uses"]), "used": int(r["used_count"]), "min_level": int(r["min_level"]),
                    "expires_at": float(r["expires_at"]) if r["expires_at"] else None, "active": bool(r["active"]),
                    "note": r["note"] or "", "created_at": float(r["created_at"])})
    return _json({"ok": True, "gifts": out})


@_admin
async def admin_gifts_create(request, body):
    await _ensure_tables()
    code = _norm_code(body.get("code")) or secrets.token_hex(4).upper()
    raw = body.get("rewards") or {}
    rewards = {}
    for k in ("coins", "bank", "xp", "levels"):
        n = _to_int(raw.get(k), 0) or 0
        if n < 0 or n > 10 ** 15:
            return _err("مقدار جایزه نامعتبر است")
        if n:
            rewards[k] = min(n, MAX_LEVEL) if k == "levels" else n
    for field, store in (("properties", config.PROPERTIES), ("workers", config.WORKERS), ("items", _bm_items())):
        sub = {}
        for key, n in (raw.get(field) or {}).items():
            n = _to_int(n, 0) or 0
            if key not in store:
                return _err(f"آیتم نامعتبر: {key}")
            if n > 0:
                sub[key] = min(n, 100)
        if sub:
            rewards[field] = sub
    if not rewards:
        return _err("حداقل یک جایزه تعیین کن")
    max_uses = max(0, _to_int(body.get("max_uses"), 0) or 0)
    min_level = max(0, _to_int(body.get("min_level"), 0) or 0)
    hours = max(0, _to_int(body.get("expires_hours"), 0) or 0)
    expires = time.time() + hours * 3600 if hours else None
    note = str(body.get("note") or "")[:255]
    if await _fetch("SELECT code FROM gift_codes WHERE code=%s", (code,), one=True):
        return _err("این کد قبلاً ساخته شده")
    await _exec("INSERT INTO gift_codes (code, rewards, max_uses, used_count, min_level, expires_at, active, note, created_at) "
                "VALUES (%s,%s,%s,0,%s,%s,1,%s,%s)",
                (code, json.dumps(rewards, ensure_ascii=False), max_uses, min_level, expires, note, time.time()))
    return _json({"ok": True, "code": code})


@_admin
async def admin_gifts_toggle(request, body):
    await _ensure_tables()
    n = await _exec("UPDATE gift_codes SET active = 1 - active WHERE code=%s", (_norm_code(body.get("code")),))
    return _json({"ok": bool(n)})


@_admin
async def admin_gifts_delete(request, body):
    await _ensure_tables()
    code = _norm_code(body.get("code"))
    n = await _exec("DELETE FROM gift_codes WHERE code=%s", (code,))
    await _exec("DELETE FROM gift_redemptions WHERE code=%s", (code,))
    return _json({"ok": bool(n)})


# ═══════════════════════════════════════════════
# ═══════════ اتصال به ربات تلگرام ═══════════
# ═══════════════════════════════════════════════
_setup_apps: set = set()
_pending_launch: dict = {}


def casino_text() -> str:
    custom = _ctrl_text("casino_text", "")
    if custom:
        return _esc(custom)
    n1 = sum(1 for k, g in GAMES.items() if g["type"] == "1p" and not _game_disabled(k))
    n2 = sum(1 for k, g in GAMES.items() if g["type"] == "2p" and not _game_disabled(k))
    return ("🎰 <b>کازینو زر</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"🎯 {n1} بازی تک‌نفره | ⚔️ {n2} بازی دونفره آنلاین\n"
            f"💰 شرط: از {_fmt(MIN_BET)} تا {_fmt(MAX_BET)}\n\n👇 برای ورود به کازینو بزن:")


_orig_bank_deposit = None
_orig_bank_withdraw = None
_orig_peek_income = None
_orig_accrue_income = None
_orig_hourly_payout = None
_orig_daily_payout = None


def _fmt_rem(secs: float) -> str:
    s = max(1, int(secs))
    h, m = divmod(s // 60, 60)
    if h and m:
        return f"{h} ساعت و {m} دقیقه"
    if h:
        return f"{h} ساعت"
    return f"{max(1, m)} دقیقه"


async def _bank_lock_remaining(uid: int) -> float:
    uid = int(uid)
    now_t = time.time()
    ua = _bank_unlock.get(uid)
    if ua is None:
        try:
            await _ensure_tables()
            r = await _fetch("SELECT unlock_at FROM bank_locks WHERE user_id=%s", (uid,), one=True)
            ua = float(r["unlock_at"]) if r else 0.0
        except Exception:
            ua = 0.0
        _bank_unlock[uid] = ua
    return max(0.0, ua - now_t)


async def _bank_deposit_wrapped(user_id: int, amount: int, *args, **kwargs):
    ok = await _orig_bank_deposit(user_id, amount, *args, **kwargs)
    if ok:
        ua = time.time() + BANK_LOCK_SECS
        _bank_unlock[int(user_id)] = ua
        try:
            await _ensure_tables()
            await _exec("INSERT INTO bank_locks (user_id, unlock_at) VALUES (%s,%s) "
                        "ON DUPLICATE KEY UPDATE unlock_at=VALUES(unlock_at)", (int(user_id), ua))
        except Exception:
            logger.exception("ثبت قفل ۵ ساعته بانک ناموفق")
    return ok


_bank_deposit_wrapped._zar = True


async def _bank_withdraw_wrapped(user_id: int, amount: int, *args, **kwargs):
    if await _bank_lock_remaining(user_id) > 0:
        return False
    return await _orig_bank_withdraw(user_id, amount, *args, **kwargs)


_bank_withdraw_wrapped._zar = True


async def _peek_income_vip(user_id: int, *args, **kwargs):
    a_inc, b_int, tot = await _orig_peek_income(user_id, *args, **kwargs)
    if is_vip(user_id):
        base_rate = max(0.0001, float(getattr(config, "BANK_RATE", 0.02)))
        a_inc = int(a_inc * (1.0 + VIP_INCOME_BONUS))
        b_int = int(b_int * (VIP_BANK_RATE / base_rate))
        tot = a_inc + b_int
    return a_inc, b_int, tot


_peek_income_vip._zar = True


async def _accrue_income_vip(user_id: int, *args, **kwargs):
    a_inc, b_int, tot = await _orig_accrue_income(user_id, *args, **kwargs)
    if is_vip(user_id) and (a_inc > 0 or b_int > 0):
        base_rate = max(0.0001, float(getattr(config, "BANK_RATE", 0.02)))
        extra_a = int(a_inc * VIP_INCOME_BONUS)
        extra_b = int(b_int * max(0.0, VIP_BANK_RATE / base_rate - 1.0))
        extra = extra_a + extra_b
        if extra > 0:
            await db.add_balance(user_id, extra)
        return a_inc + extra_a, b_int + extra_b, tot + extra
    return a_inc, b_int, tot


_accrue_income_vip._zar = True


async def _credit_vip_bonuses(orig_fn, *args, **kwargs):
    """قبل از پرداخت خودکار، سهم اضافه VIP را محاسبه و پس از پرداخت اصلی واریز می‌کند"""
    now_t = time.time()
    bonuses = {}
    base_rate = max(0.0001, float(getattr(config, "BANK_RATE", 0.02)))
    if _orig_peek_income:
        for uid, exp in list(_vip_expires.items()):
            if exp <= now_t:
                continue
            try:
                a_inc, b_int, _ = await _orig_peek_income(uid)
                ex = int(a_inc * VIP_INCOME_BONUS) + int(b_int * max(0.0, VIP_BANK_RATE / base_rate - 1.0))
                if ex > 0:
                    bonuses[uid] = ex
            except Exception:
                pass
    res = await orig_fn(*args, **kwargs)
    for uid, ex in bonuses.items():
        try:
            await db.add_balance(uid, ex)
        except Exception:
            pass
    return res


async def _hourly_payout_vip(*args, **kwargs):
    return await _credit_vip_bonuses(_orig_hourly_payout, *args, **kwargs)


_hourly_payout_vip._zar = True


async def _daily_payout_vip(*args, **kwargs):
    return await _credit_vip_bonuses(_orig_daily_payout, *args, **kwargs)


_daily_payout_vip._zar = True


def _patch_blackmarket_kb():
    """تغییر متن دکمه‌ی «اینونتوری من» در بازار سیاه به «🏭 انبار من»"""
    try:
        import blackmarket as _bm_mod
    except Exception:
        return
    orig = getattr(_bm_mod, "_menu_kb", None)
    if not orig or getattr(orig, "_zar", False):
        return
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M

    def _menu_kb_wrapped(*args, **kwargs):
        kb = orig(*args, **kwargs)
        rows = []
        for row in kb.inline_keyboard:
            new_row = []
            for btn in row:
                if btn.callback_data == "bm:inventory":
                    new_row.append(B("🏭 انبار من", callback_data="bm:inventory"))
                else:
                    new_row.append(btn)
            rows.append(new_row)
        return M(rows)

    _menu_kb_wrapped._zar = True
    _bm_mod._menu_kb = _menu_kb_wrapped


def _patch_blackmarket_inventory():
    """نمایش انبار ۱۰ لولی به‌جای اینونتوری قدیمی در بازار سیاه (پشتیبان: حتی اگر هندلر جدا کار نکند)"""
    try:
        import blackmarket as _bm_mod
    except Exception:
        return
    orig = getattr(_bm_mod, "handle_callback", None)
    if not orig or getattr(orig, "_zar", False):
        return

    async def handle_callback_wrapped(query, context, data, user_id):
        parts = (data or "").split(":")
        if len(parts) > 1 and parts[1] == "inventory":
            try:
                await db.ensure_user(query.from_user)
                text, kb = await _build_warehouse_view(user_id)
                msg = await _utils.safe_edit(query, text, kb) if _utils else None
                if msg and _utils:
                    _utils.remember_owner(msg, user_id)
                if _utils:
                    await _utils.safe_answer(query)
            except Exception:
                logger.exception("warehouse via blackmarket patch error")
            return
        return await orig(query, context, data, user_id)

    handle_callback_wrapped._zar = True
    _bm_mod.handle_callback = handle_callback_wrapped


def patch_bot_ui():
    """منوی اصلی + قفل ۵ ساعته بانک + مزایای VIP + انبار ۱۰ لولی + تخریب حمله"""
    if _utils:
        from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M

        def build_main_menu_kb():
            return M([
                [_menu_button("btn_bank", "🏦 بانک", callback_data="bank:menu"),
                 _menu_button("btn_prop", "🏠 ملک‌ها", callback_data="prop:menu")],
                [_menu_button("btn_worker", "👷 کارگرها", callback_data="worker:menu"),
                 _menu_casino_button()],
                [_menu_button("btn_mission", "🎯 ماموریت‌ها", callback_data="mission:menu"),
                 _menu_button("btn_transfer", "💸 انتقال", callback_data="transfer:start")],
                [_menu_button("btn_kabareh", "🎭 کاباره زر", callback_data="kabareh:menu"),
                 _menu_button("btn_lb", "🏆 لیدربورد", callback_data="lb:menu")],
                [_menu_button("btn_bm", "💀 بازار سیاه", callback_data="bm:menu:0"),
                 _menu_button("btn_shop", "💎 خرید کوین و لول", callback_data="shop:menu")],
                [_menu_button("btn_auto", "⚔️ حمله خودکار", callback_data="auto:menu")],
                [_menu_button("btn_help", "📚 راهنما", callback_data="help:menu")],
            ])

        _utils.build_main_menu_kb = build_main_menu_kb
        _utils.MAIN_MENU_KB = build_main_menu_kb()
        _utils.GAMES_MENU_KB = casino.miniapp_keyboard()
        _utils.BACK_GAMES_KB = M([[B("🔙 بازگشت", callback_data="menu:main")]])
    _patch_blackmarket_kb()
    _patch_blackmarket_inventory()
    _patch_blackmarket_hide()
    global _orig_apply_damage, _orig_transfer, _orig_bank_deposit, _orig_bank_withdraw
    global _orig_peek_income, _orig_accrue_income, _orig_hourly_payout, _orig_daily_payout
    if not getattr(getattr(db, "apply_damage", None), "_zar", False):
        _orig_apply_damage = getattr(db, "apply_damage", None)
        db.apply_damage = apply_damage_split
    if hasattr(db, "transfer_coins") and not getattr(db.transfer_coins, "_zar", False):
        _orig_transfer = db.transfer_coins
        db.transfer_coins = _transfer_guarded
    global _orig_admin_get_user, _orig_admin_ensure_user, _orig_admin_deduct_balance
    if hasattr(db, "get_user") and not getattr(db.get_user, "_zar_admin", False):
        _orig_admin_get_user = db.get_user
        db.get_user = _get_user_with_admin_wallet
    if hasattr(db, "ensure_user") and not getattr(db.ensure_user, "_zar_admin", False):
        _orig_admin_ensure_user = db.ensure_user
        db.ensure_user = _ensure_user_with_admin_wallet
    if hasattr(db, "deduct_balance") and not getattr(db.deduct_balance, "_zar_admin", False):
        _orig_admin_deduct_balance = db.deduct_balance
        db.deduct_balance = _deduct_with_admin_wallet
    if hasattr(db, "bank_deposit") and not getattr(db.bank_deposit, "_zar", False):
        _orig_bank_deposit = db.bank_deposit
        db.bank_deposit = _bank_deposit_wrapped
    if hasattr(db, "bank_withdraw") and not getattr(db.bank_withdraw, "_zar", False):
        _orig_bank_withdraw = db.bank_withdraw
        db.bank_withdraw = _bank_withdraw_wrapped
    if hasattr(db, "peek_income") and not getattr(db.peek_income, "_zar", False):
        _orig_peek_income = db.peek_income
        db.peek_income = _peek_income_vip
    if hasattr(db, "accrue_income") and not getattr(db.accrue_income, "_zar", False):
        _orig_accrue_income = db.accrue_income
        db.accrue_income = _accrue_income_vip
    if hasattr(db, "hourly_payout") and not getattr(db.hourly_payout, "_zar", False):
        _orig_hourly_payout = db.hourly_payout
        db.hourly_payout = _hourly_payout_vip
    if hasattr(db, "daily_payout") and not getattr(db.daily_payout, "_zar", False):
        _orig_daily_payout = db.daily_payout
        db.daily_payout = _daily_payout_vip
    if _utils and not getattr(getattr(_utils, "verify_membership", None), "_zar", False):
        _utils.verify_membership = verify_membership_owned
    t = getattr(config, "HELP_TEXT", "") or ""
    if t and "کازینو (مینی‌اپ)" not in t:
        block = ("🎰 کازینو (مینی‌اپ) : از منوی اصلی روی «🎰 کازینو» بزن\n"
                 "   تک‌نفره: چرخ شانس، موشک، مین‌یاب، بالا پایین، رولت، کارت شانس، پنالتی، شیر یا خط\n"
                 "   دونفره: پوکر تگزاس هولدم، حکم، بلک‌جک، کوییز، چهار در یک ردیف، سنگ کاغذ قیچی، دوز\n"
                 f"   حداکثر شرط {_fmt(MAX_BET)} | کارمزد برنده‌ی دونفره ۵٪\n"
                 "🎁 کد هدیه : بنویس «هدیه زر کد»\n")
        s, e = t.find("🎮"), t.find("💸 انتقال")
        t = t[:s] + block + t[e:] if 0 <= s < e else t + "\n" + block
        t = t.replace("• هر شلیک یک مهمات رو مصرف می‌کنه",
                      "• هر شلیک یک مهمات رو مصرف می‌کنه\n"
                      " • هر وسیله شلیک بعد از شلیک ۱ ساعت خنک می‌شه (با خرید وسیله بیشتر می‌تونی زودتر شلیک کنی)\n"
                      " • از هر سیستم دفاعی فقط ۱ عدد می‌تونی داشته باشی")
        config.HELP_TEXT = t


def _stop():
    from telegram.ext import ApplicationHandlerStop
    return ApplicationHandlerStop()


async def _h_gift(update, context):
    msg = update.effective_message
    if not msg or not msg.text:
        return
    if _utils:
        _utils.log_group_chat_id(update)
    m = re.match(r"^\s*هدیه\s*زر\s+(\S+)\s*$", msg.text)
    if not m:
        await msg.reply_text("🎁 برای استفاده از کد هدیه بنویس:\n<code>هدیه زر کد</code>", parse_mode="HTML")
        raise _stop()
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    await db.ensure_user(update.effective_user)
    ok, text = await redeem_gift(update.effective_user.id, m.group(1))
    await msg.reply_text(text, parse_mode="HTML")
    raise _stop()


async def _h_casino_text(update, context):
    msg = update.effective_message
    if _utils:
        _utils.log_group_chat_id(update)
        if not await _utils.verify_membership(update, context):
            raise _stop()
    # فقط در چت خصوصی دکمه‌ی ورود مستقیم با توکن شخصی (برای پروکسی‌ها) نمایش داده می‌شود
    uid = update.effective_user.id if (msg and msg.chat.type == "private" and update.effective_user) else None
    await msg.reply_text(casino_text(), parse_mode="HTML", reply_markup=casino.miniapp_keyboard(back=False, user_id=uid))
    raise _stop()


async def _h_legacy_cb(update, context):
    q = update.callback_query
    uid = q.from_user.id
    owner = (not q.message) or (not _utils) or _utils.is_menu_owner(q.message.chat_id, q.message.message_id, uid)
    if owner and q.data in ("game:menu", "game:casino") and _utils:
        await _utils.safe_answer(q)
        pv_uid = uid if (q.message and q.message.chat.type == "private") else None
        m = await _utils.safe_edit(q, casino_text(), casino.miniapp_keyboard(user_id=pv_uid))
        if m:
            _utils.remember_owner(m, uid)
    else:
        try:
            await q.answer(casino.MOVED_TEXT, show_alert=True)
        except Exception:
            pass
    raise _stop()


async def _count_items(uid: int, key: str) -> int:
    r = await _fetch("SELECT COUNT(*) AS c FROM inventory WHERE user_id=%s AND item_key=%s", (uid, key), one=True)
    return int(r["c"]) if r else 0


def _cap_text(key: str, cap: int = 0, vip: bool = False, wh_lvl: int = 1) -> str:
    t = _bm_items().get(key, {}).get("type")
    if t == "defense":
        return f"🛡️ از هر سیستم دفاعی فقط {DEFENSE_MAX} عدد می‌تونی داشته باشی!"
    if t == "launcher":
        c = cap or launcher_cap(vip)
        tip = "" if vip else f"\n👑 با اشتراک VIP می‌تونی تا {VIP_LAUNCHER_MAX} عدد داشته باشی!"
        return f"🚀 از هر وسیله شلیک حداکثر {c} عدد می‌تونی داشته باشی!{tip}"
    if t == "projectile":
        c = cap or ammo_cap(wh_lvl, vip)
        tip = "\n⬆️ برای ظرفیت بیشتر، «🏭 انبار من» را ارتقا بده" + ("" if vip else " یا اشتراک 👑 VIP بگیر (+۵ ظرفیت)!")
        return f"🏭 ظرفیت انبارت برای این مهمات پر شده ({c} عدد)!{tip}"
    return "❌ به سقف مجاز رسیدی!"


async def _h_bm_guard(update, context):
    """سقف خرید بازار سیاه: پدافند ۱ | وسیله شلیک ۳ (VIP: ۶) | مهمات طبق لول انبار (VIP: +۵)"""
    q = update.callback_query
    parts = (q.data or "").split(":")
    key = parts[2] if len(parts) > 2 else ""
    if _not_owner(q):
        return
    uid = q.from_user.id
    # محصولات ساعتی (هیتلر / ابر سپر) از بخش «حمله خودکار» خریداری می‌شوند
    if _bm_items().get(key, {}).get("type") == "timed":
        await _utils.safe_answer(q, "⏱ این محصول ساعتی است و از بخش «⚔️ حمله خودکار» خریداری می‌شود.", show_alert=True)
        text, kb = await _build_auto_view(uid)
        m = await _utils.safe_edit(q, text, kb)
        if m:
            _utils.remember_owner(m, uid)
        raise _stop()
    cap = await _item_cap_for(uid, key)
    if not cap:
        return
    try:
        have = await _count_items(uid, key)
    except Exception:
        return
    if have >= cap:
        wh = await get_warehouse_level(uid)
        try:
            await q.answer(_cap_text(key, cap, is_vip(uid), wh) + f"\n(الان {have}/{cap} داری)", show_alert=True)
        except Exception:
            pass
        raise _stop()


async def _h_bm_post(update, context):
    """اطمینان نهایی: اگر به هر دلیلی بیش از سقف ثبت شد، اضافه حذف و پولش برمی‌گردد"""
    q = update.callback_query
    parts = (q.data or "").split(":")
    key = parts[2] if len(parts) > 2 else ""
    uid = q.from_user.id
    cap = await _item_cap_for(uid, key)
    if not cap:
        return
    try:
        have = await _count_items(uid, key)
        if have > cap:
            removed = await _exec("DELETE FROM inventory WHERE user_id=%s AND item_key=%s ORDER BY id DESC LIMIT %s",
                                  (uid, key, have - cap))
            refund = removed * int(_bm_items()[key]["price"])
            if refund:
                await db.add_balance(uid, refund)
                wh = await get_warehouse_level(uid)
                await context.bot.send_message(q.message.chat_id if q.message else uid,
                                               f"{_cap_text(key, cap, is_vip(uid), wh)}\n↩️ {_fmt(refund)} برگشت داده شد.")
    except Exception:
        logger.exception("bm post-check error")


async def _build_warehouse_view(uid: int):
    """متن و کیبورد «🏭 انبار من» (۱۰ لول؛ جایگزین اینونتوری در بازار سیاه)"""
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    lvl = await get_warehouse_level(uid)
    vip = is_vip(uid)
    a_cap = ammo_cap(lvl, vip)
    l_cap = launcher_cap(vip)
    rows = await _fetch("SELECT item_key, COUNT(*) AS c FROM inventory WHERE user_id=%s GROUP BY item_key", (uid,))
    counts = {r["item_key"]: int(r["c"]) for r in rows}
    vip_note = f" (شامل +{VIP_AMMO_BONUS} 👑 VIP)" if vip else ""
    dmg = await _get_warehouse_damage(uid)
    lines = [
        "🏭 <b>انبار من</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"📊 لول انبار: <b>{lvl} / {WAREHOUSE_MAX_LEVEL}</b>" + ("  ·  👑 VIP فعال" if vip else ""),
        f"💥 ظرفیت هر مهمات: <b>{a_cap} عدد</b>{vip_note}",
        f"🚀 ظرفیت هر وسیله شلیک: <b>{l_cap} عدد</b>",
        f"🛡️ ظرفیت هر پدافند: <b>{DEFENSE_MAX} عدد</b>",
        "",
    ]
    if dmg > 0:
        lines.append(f"🔧 <b>آسیب انبار:</b> {_fmt(dmg)} زرکوین")
        lines.append(f"💰 هزینه تعمیر (۵۰٪): <b>{_fmt(dmg // 2)}</b> زرکوین")
        lines.append("")
    cats = [("launcher", "🚀 وسایل شلیک", l_cap), ("projectile", "💥 مهمات", a_cap), ("defense", "🛡️ سیستم‌های دفاعی", DEFENSE_MAX)]
    any_item = False
    for ctype, ctitle, ccap in cats:
        found = [(k, v) for k, v in _bm_items().items() if v.get("type") == ctype and counts.get(k, 0) > 0]
        if found:
            any_item = True
            lines.append(f"<b>{ctitle}:</b>")
            for k, v in found:
                shop_only = v.get("market") is False
                lines.append(f"  {v['emoji']} {v['name']}: <b>{counts[k]}" + ("</b> 🛒" if shop_only else f" / {ccap}</b>"))
            lines.append("")
    if not any_item:
        lines.append("📭 انبارت فعلاً خالی است.")
        lines.append("")
    btns = []
    if dmg > 0:
        btns.append([B(f"🔧 تعمیر انبار (💰 {_fmt(dmg // 2)})", callback_data="bm:wh_repair")])
    if lvl < WAREHOUSE_MAX_LEVEL:
        cost = warehouse_upgrade_cost(lvl)
        nxt_cap = ammo_cap(lvl + 1, vip)
        lines.append(f"⬆️ <b>ارتقا به لول {lvl + 1}:</b> ظرفیت هر مهمات به <b>{nxt_cap}</b> می‌رسد")
        lines.append(f"💰 هزینه ارتقا: <b>{_fmt(cost)}</b> زرکوین")
        btns.append([B(f"⬆️ ارتقا انبار به لول {lvl + 1} (💰 {_fmt(cost)})", callback_data="bm:wh_upgrade")])
    else:
        lines.append("🏆 انبارت در حداکثر لول (۱۰) است!")
    btns.append([B("🔙 بازگشت به بازار سیاه", callback_data="bm:menu:0")])
    return "\n".join(lines), M(btns)


async def _h_warehouse_cb(update, context):
    q = update.callback_query
    uid = q.from_user.id
    try:
        if _not_owner(q):
            await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        elif _utils and not await _utils.verify_membership(update, context):
            pass  # عضویت تأیید نشد → پیام جوین اجباری نمایش داده شده
        else:
            await db.ensure_user(q.from_user)
            if q.data == "bm:wh_repair":
                async with _ulock(uid):
                    dmg = await _get_warehouse_damage(uid)
                    if dmg <= 0:
                        await _utils.safe_answer(q, "✅ انبارت سالم است و نیازی به تعمیر ندارد!", show_alert=True)
                    else:
                        cost = dmg // 2
                        if not await db.deduct_balance(uid, cost):
                            await _utils.safe_answer(q, f"❌ برای تعمیر انبار {_fmt(cost)} زرکوین لازم داری.", show_alert=True)
                        else:
                            await _exec("UPDATE warehouse_damage SET amount=0, updated_at=%s WHERE user_id=%s",
                                        (time.time(), uid))
                            _warehouse_dmg[uid] = 0
                            await _utils.safe_answer(q, f"✅ انبار تعمیر شد! {_fmt(cost)} زرکوین پرداخت شد.", show_alert=True)
            elif q.data == "bm:wh_upgrade":
                async with _ulock(uid):
                    lvl = await get_warehouse_level(uid)
                    if lvl >= WAREHOUSE_MAX_LEVEL:
                        await _utils.safe_answer(q, "🏆 انبارت همین الان در حداکثر لول (۱۰) است!", show_alert=True)
                    else:
                        cost = warehouse_upgrade_cost(lvl)
                        if not await db.deduct_balance(uid, cost):
                            await _utils.safe_answer(q, f"❌ موجودی کافی نیست!\nنیاز به {_fmt(cost)} زرکوین داری.", show_alert=True)
                        else:
                            new_lvl = lvl + 1
                            await _ensure_tables()
                            await _exec("INSERT INTO user_warehouse (user_id, level, updated_at) VALUES (%s,%s,%s) "
                                        "ON DUPLICATE KEY UPDATE level=VALUES(level), updated_at=VALUES(updated_at)",
                                        (uid, new_lvl, time.time()))
                            _warehouse_lvl[uid] = new_lvl
                            await _utils.safe_answer(q, f"✅ انبار به لول {new_lvl} ارتقا یافت! ظرفیت هر مهمات: {ammo_cap(new_lvl, is_vip(uid))}", show_alert=True)
            else:
                await _utils.safe_answer(q)
            text, kb = await _build_warehouse_view(uid)
            m = await _utils.safe_edit(q, text, kb)
            if m:
                _utils.remember_owner(m, uid)
    except Exception:
        logger.exception("warehouse cb error")
    finally:
        # در هر صورت پردازش متوقف می‌شود تا هندلر قدیمی بازار سیاه پیام را دوباره ویرایش نکند
        raise _stop()


async def _h_bank_cb(update, context):
    """نمایش سود واقعی (۲٪ عادی / ۵٪ VIP) و اعمال قفل ۵ ساعته برداشت بانک"""
    q = update.callback_query
    uid = q.from_user.id
    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    if q.data == "bank:withdraw":
        rem = await _bank_lock_remaining(uid)
        if rem > 0:
            await _utils.safe_answer(q, f"🔒 برداشت از بانک قفل است!\nتا {_fmt_rem(rem)} دیگر نمی‌تونی برداشت کنی (قفل ۵ ساعته پس از واریز).", show_alert=True)
            raise _stop()
        return  # آزاد است → هندلر اصلی bot.py اجرا شود
    await _utils.safe_answer(q)
    await db.ensure_user(q.from_user)
    u = await db.get_user(uid)
    bal = int(u["balance"]) if u else 0
    bank = int(u["bank_balance"]) if u else 0
    card = _utils.format_card(u["card_number"]) if (u and _utils) else "-"
    vip = is_vip(uid)
    rate = VIP_BANK_RATE if vip else float(getattr(config, "BANK_RATE", 0.02))
    interest = int(bank * rate)
    rem = await _bank_lock_remaining(uid)
    lock_line = f"\n🔒 قفل برداشت: <b>تا {_fmt_rem(rem)} دیگر</b>" if rem > 0 else "\n🔓 برداشت: <b>آزاد</b> (پس از هر واریز ۵ ساعت قفل می‌شود)"
    rate_lbl = f"{int(rate * 100)}٪ 👑 VIP" if vip else f"{int(rate * 100)}٪"
    text = (f"🏦 <b>بانک زرکوین</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"💳 <code>{card}</code>\n\n"
            f"💰 کیف پول: <b>{_fmt(bal)}</b>\n"
            f"🏦 بانک: <b>{_fmt(bank)}</b>\n"
            f"📈 سود روزانه ({rate_lbl}): <b>{_fmt(interest)}</b>{lock_line}")
    m = await _utils.safe_edit(q, text, _utils.BANK_MENU_KB if _utils else None)
    if m and _utils:
        _utils.remember_owner(m, uid)
    raise _stop()


def _cmd_map() -> dict:
    return {v["command"]: k for k, v in _bm_items().items() if v.get("type") == "projectile" and v.get("command")}


async def _h_attack_pre(update, context):
    """خنک شدن ۱ ساعته‌ی هر وسیله شلیک (هر واحد جداگانه)"""
    msg = update.effective_message
    if not msg or not msg.text or not msg.reply_to_message:
        return
    proj = _cmd_map().get(msg.text.strip())
    if not proj:
        return
    target = msg.reply_to_message.from_user
    if target and target.id in _banned:
        await msg.reply_text("🚫 این کاربر از ربات محروم است و نمی‌توان به او حمله کرد.")
        raise _stop()
    launchers = [k for k, v in _bm_items().items() if v.get("type") == "launcher" and proj in v.get("launches", [])]
    if not launchers:
        return
    uid = update.effective_user.id
    try:
        await _ensure_tables()
        ph = ",".join(["%s"] * len(launchers))
        rows = await _fetch(f"SELECT id, item_key, last_used FROM inventory WHERE user_id=%s AND item_key IN ({ph})",
                            (uid, *launchers))
        proj_count = await _count_items(uid, proj) if rows else 0
        if not rows or proj_count <= 0:
            return  # هندلر اصلی پیام «وسیله/مهمات نداری» را می‌دهد
    except Exception:
        logger.exception("attack pre-check error")
        return
    now = time.time()
    ready = [r for r in rows if not r["last_used"] or now - float(r["last_used"]) >= LAUNCH_COOLDOWN]
    if not ready:
        wait = min(float(r["last_used"]) + LAUNCH_COOLDOWN for r in rows) - now
        mins = max(1, math.ceil(wait / 60))
        names = "، ".join(f"{_bm_items()[k]['emoji']} {_bm_items()[k]['name']}" for k in launchers)
        await msg.reply_text(
            f"⏳ <b>وسیله شلیک در حال خنک شدن است</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"🚀 وسایل تو ({len(rows)} عدد) همه در ۱ ساعت گذشته شلیک کرده‌اند.\n"
            f"⏰ زمان باقی‌مانده: <b>{mins} دقیقه</b>\n\n"
            f"💡 با خرید یک وسیله دیگر از بازار سیاه می‌تونی همین الان شلیک کنی:\n{names}",
            parse_mode="HTML")
        raise _stop()
    # ابر سپر: ۸۵٪ احتمال دفع کامل حمله (مهمات مصرف و وسیله خنک می‌شود)
    if target and await _has_active_timed(target.id, SHIELD_KEY) and _rng.random() < SHIELD_DEFLECT_CHANCE:
        try:
            await db.consume_item(uid, proj)
        except Exception:
            pass
        try:
            await _exec("UPDATE inventory SET last_used=%s WHERE id=%s", (time.time(), ready[0]["id"]))
        except Exception:
            pass
        await msg.reply_text(
            f"🛡️ <b>ابر سپر فعال شد!</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"🚀 مهاجم: {_esc(update.effective_user.first_name)}\n"
            f"🛡️ هدف: {_esc(target.first_name)}\n"
            f"💥 حمله با <b>ابر سپر</b> دفع شد و هیچ خسارتی وارد نشد!\n"
            f"مهمات مصرف شد و وسیله شلیک خنک می‌شود.",
            parse_mode="HTML")
        raise _stop()
    _pending_launch[update.update_id] = {"row": ready[0]["id"], "uid": uid, "proj": proj, "count": proj_count, "t": now}


async def _hitler_buy(uid: int, item_key: str) -> bool:
    """خرید خودکار یک آیتم توسط هیتلر (اگر موجودی کافی باشد)"""
    price = int(_bm_items().get(item_key, {}).get("price", 0))
    if price <= 0:
        return False
    try:
        if not await db.deduct_balance(uid, price):
            return False
        await _exec("INSERT INTO inventory (user_id, item_key, purchased_at) VALUES (%s,%s,%s)",
                    (uid, item_key, _now_iso()))
        return True
    except Exception:
        logger.exception("hitler buy error")
        return False


async def _hitler_pick_weapon(uid: int, incoming_proj: str, incoming_dmg: float):
    """انتخاب سلاح ضدحمله هیتلر. خروجی: (proj_key, damage) یا (None, 0)"""
    items = _bm_items()
    rows = await _fetch("SELECT item_key, COUNT(*) AS c FROM inventory WHERE user_id=%s GROUP BY item_key", (uid,))
    counts = {r["item_key"]: int(r["c"]) for r in rows}
    launchers = {k: v for k, v in items.items() if v.get("type") == "launcher" and counts.get(k, 0) > 0}

    def launcher_for(proj):
        return any(proj in l.get("launches", []) for l in launchers.values())

    # ۱) همان مهمات ورودی (موجود + لانچر موجود)
    if counts.get(incoming_proj, 0) > 0 and launcher_for(incoming_proj):
        await db.consume_item(uid, incoming_proj)
        return incoming_proj, incoming_dmg

    # ۲) خرید همان مهمات و/یا لانچر اگر موجودی کافی است
    suitable = [k for k, v in items.items() if v.get("type") == "launcher" and incoming_proj in v.get("launches", [])]
    need_ammo = counts.get(incoming_proj, 0) <= 0
    need_launcher = not any(counts.get(k, 0) > 0 for k in suitable)
    if suitable and (need_ammo or need_launcher):
        cost = 0
        if need_ammo:
            cost += int(items.get(incoming_proj, {}).get("price", 0))
        cheapest = min(suitable, key=lambda k: int(items[k].get("price", 0)))
        if need_launcher:
            cost += int(items[cheapest].get("price", 0))
        if cost > 0 and await _balance(uid) >= cost:
            if need_ammo:
                if await _hitler_buy(uid, incoming_proj):
                    counts[incoming_proj] = counts.get(incoming_proj, 0) + 1
            if need_launcher and counts.get(cheapest, 0) <= 0:
                if await _hitler_buy(uid, cheapest):
                    counts[cheapest] = counts.get(cheapest, 0) + 1
                    launchers[cheapest] = items[cheapest]
            if counts.get(incoming_proj, 0) > 0 and launcher_for(incoming_proj):
                await db.consume_item(uid, incoming_proj)
                return incoming_proj, incoming_dmg

    # ۳) نزدیک‌ترین مهمات موجود (با لانچر) از نظر درصد تخریب
    best = None
    for k, v in items.items():
        if v.get("type") != "projectile" or counts.get(k, 0) <= 0 or not launcher_for(k):
            continue
        d = float(v.get("damage", 0))
        diff = abs(d - incoming_dmg)
        if best is None or diff < best[0]:
            best = (diff, k, d)
    if best:
        _, k, d = best
        await db.consume_item(uid, k)
        return k, d
    return None, 0


async def _hitler_counter(target_uid: int, attacker_uid: int, incoming_proj: str, context):
    """ضدحمله خودکار فرمانده هیتلر به مهاجم"""
    if target_uid == attacker_uid:
        return
    items = _bm_items()
    incoming = items.get(incoming_proj)
    if not incoming:
        return
    proj_key, dmg = await _hitler_pick_weapon(target_uid, incoming_proj, float(incoming.get("damage", 0)))
    if not proj_key:
        return
    await apply_damage_split(attacker_uid, dmg)
    w = items.get(proj_key, {})
    d = _last_damage.get(attacker_uid, {})
    dmg_txt = _fmt(d.get("total", 0)) if d else "۰"
    try:
        msg = f"👑 <b>ضدحمله فرمانده هیتلر!</b>\n━━━━━━━━━━━━━━━━━━\n"
        msg += f"🚀 هیتلر از طرف هدف با {w.get('emoji', '🚀')} <b>{w.get('name', proj_key)}</b> به مهاجم حمله کرد!\n"
        msg += f"💥 خسارت واردشده: <b>{dmg_txt}</b> زرکوین"
        await context.bot.send_message(attacker_uid, msg, parse_mode="HTML")
    except Exception:
        pass


async def _h_attack_post(update, context):
    p = _pending_launch.pop(update.update_id, None)
    if p:
        try:
            if await _count_items(p["uid"], p["proj"]) < p["count"]:  # شلیک واقعاً انجام شد
                await _exec("UPDATE inventory SET last_used=%s WHERE id=%s", (time.time(), p["row"]))
        except Exception:
            logger.exception("attack post error")
    # گزارش ملک/کارگرهای نابودشده
    try:
        msg = update.effective_message
        rep = msg.reply_to_message if msg else None
        tgt = rep.from_user.id if rep and rep.from_user else None
        d = _last_damage.pop(tgt, None) if tgt else None
        if d and time.time() - d["t"] < 60 and d["total"] > 0:
            report = _damage_report(d)
            await msg.reply_text(f"🏚 <b>جزئیات خسارت</b>\n━━━━━━━━━━━━━━━━━━\n{report}\n\n💥 مجموع خسارت مالی: <b>{_fmt(d['total'])}</b>",
                                 parse_mode="HTML")
            if d["assets"]:
                try:
                    await context.bot.send_message(tgt, f"🏚 <b>در حمله این موارد از دست رفت:</b>\n{report}",
                                                   parse_mode="HTML")
                except Exception:
                    pass
    except Exception:
        logger.exception("damage report error")
    # ضدحمله خودکار فرمانده هیتلر (اگر هدف هیتلر فعال داشته باشد)
    try:
        msg = update.effective_message
        rep = msg.reply_to_message if msg else None
        tgt = rep.from_user.id if rep and rep.from_user else None
        if tgt and p and await _has_active_timed(tgt, HITLER_KEY):
            await _hitler_counter(tgt, p["uid"], p["proj"], context)
    except Exception:
        logger.exception("hitler counter error")


def _timed_status(exp: float) -> str:
    now_t = time.time()
    if exp <= now_t:
        return "❌ غیرفعال"
    rem = exp - now_t
    if rem >= 86400:
        return f"✅ فعال — {rem / 86400:.1f}".rstrip("0").rstrip(".") + " روز باقی‌مانده"
    return f"✅ فعال — {rem / 3600:.1f}".rstrip("0").rstrip(".") + " ساعت باقی‌مانده"


async def _build_auto_view(uid: int):
    """منوی «⚔️ حمله خودکار» (فرمانده هیتلر و ابر سپر)"""
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    items = _bm_items()
    hitler = items.get(HITLER_KEY, {})
    shield = items.get(SHIELD_KEY, {})
    hitler_price = int(hitler.get("price", 5_000_000_000))
    shield_price = int(shield.get("price", 10_000_000_000))
    hitler_exp = await _get_timed_expiry(uid, HITLER_KEY)
    shield_exp = await _get_timed_expiry(uid, SHIELD_KEY)
    intro = _ctrl_text("auto_text", "")
    lines = [
        "⚔️ <b>حمله خودکار</b>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if intro:
        lines.append(_esc(intro))
        lines.append("")
    lines += [
        f"👑 <b>فرمانده هیتلر</b> — ساعتی {_fmt(hitler_price)} زرکوین",
        f"   وضعیت: {_timed_status(hitler_exp)}",
        "   وقتی به تو حمله شود، هیتلر خودکار با <b>همان سلاح</b> به مهاجم حمله می‌کند.",
        "   اگر آن مهمات یا وسیله‌اش را نداشته باشی، با موجودی‌ات می‌خرد و می‌زند؛",
        "   اگر موجودی نداشته باشی، نزدیک‌ترین سلاح موجودت را می‌زند.",
        "",
        f"🛡️ <b>ابر سپر</b> — ساعتی {_fmt(shield_price)} زرکوین",
        f"   وضعیت: {_timed_status(shield_exp)}",
        f"   <b>{int(SHIELD_DEFLECT_CHANCE * 100)}٪</b> از حملات به تو توسط ابر سپر دفع می‌شود.",
        "",
        "🔧 در هر حمله <b>۳٪</b> احتمال دارد انبارت آسیب ببیند؛ تعمیرش در بخش «🏭 انبار من» با ۵۰٪ هزینه ممکن است.",
    ]
    btns = [
        [B("👑 خرید فرمانده هیتلر", callback_data="auto:buy_hitler")],
        [B("🛡️ خرید ابر سپر", callback_data="auto:buy_shield")],
        [B("🔙 بازگشت", callback_data="menu:main")],
    ]
    return "\n".join(lines), M(btns)


async def _h_auto_cb(update, context):
    q = update.callback_query
    uid = q.from_user.id
    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    await db.ensure_user(q.from_user)
    if q.data == "auto:menu":
        await _utils.safe_answer(q)
        text, kb = await _build_auto_view(uid)
        m = await _utils.safe_edit(q, text, kb)
        if m:
            _utils.remember_owner(m, uid)
    elif q.data in ("auto:buy_hitler", "auto:buy_shield"):
        key = HITLER_KEY if q.data == "auto:buy_hitler" else SHIELD_KEY
        item = _bm_items().get(key, {})
        price = int(item.get("price", 0))
        _utils.user_states[uid] = {"action": f"buy_timed:{key}"}
        await _utils.safe_answer(q)
        m = await _utils.safe_edit(
            q,
            f"⏰ <b>{item.get('emoji', '')} {item.get('name', key)}</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"💰 قیمت ساعتی: <b>{_fmt(price)}</b> زرکوین\n\n"
            "چند ساعت می‌خوای بخری؟ (عدد بفرست)",
            _utils.BACK_MAIN_KB)
        if m:
            _utils.remember_owner(m, uid)
    raise _stop()


async def _h_buy_timed_text(update, context):
    """دریافت تعداد ساعت برای خرید محصولات ساعتی (هیتلر / ابر سپر)"""
    msg = update.effective_message
    if not msg or not msg.text:
        return
    uid = update.effective_user.id
    state = _utils.user_states.get(uid) if _utils else None
    if not state or not str(state.get("action", "")).startswith("buy_timed:"):
        return
    key = str(state["action"]).split(":", 1)[1]
    hours = _utils.parse_amount(msg.text) if (_utils and hasattr(_utils, "parse_amount")) else _to_int(msg.text, 0)
    if not hours or hours <= 0 or hours > 8760:
        await msg.reply_text("❌ تعداد ساعت نامعتبر است (۱ تا ۸۷۶۰ ساعت).")
        raise _stop()
    item = _bm_items().get(key, {})
    price = int(item.get("price", 0))
    total = hours * price
    _utils.user_states.pop(uid, None)
    if not await db.deduct_balance(uid, total):
        await msg.reply_text(f"❌ موجودی کافی نیست!\nنیاز به {_fmt(total)} زرکوین داری.")
        raise _stop()
    await _activate_timed(uid, key, hours)
    await msg.reply_text(
        f"✅ <b>{item.get('emoji', '')} {item.get('name', key)}</b> برای <b>{hours} ساعت</b> فعال شد!\n"
        f"💰 پرداخت: {_fmt(total)} زرکوین",
        parse_mode="HTML")
    raise _stop()


def setup_bot(app):
    """ثبت امکانات جدید روی اپلیکیشن ربات (یک بار)"""
    if id(app) in _setup_apps:
        return
    _setup_apps.add(id(app))
    global _bot_app
    _bot_app = app
    from telegram import Update
    from telegram.ext import (CallbackQueryHandler, CommandHandler, MessageHandler, PreCheckoutQueryHandler,
                              TypeHandler, filters)
    patch_bot_ui()
    app.add_handler(TypeHandler(Update, _h_bot_gate), group=-100)  # حالت خاموشی/بن → ربات جواب نمی‌دهد
    app.add_handler(CallbackQueryHandler(_h_check_membership, pattern=r"^check_membership$"), group=-2)
    app.add_handler(CallbackQueryHandler(_h_lb_cb, pattern=r"^lb:"), group=-2)
    app.add_handler(CommandHandler("start", _h_start_shop, filters=filters.ChatType.PRIVATE), group=-2)
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^\s*هدیه\s*زر(\s+\S+)?\s*$"), _h_gift), group=-2)
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^\s*(کازینو\s*زربات|زر\s*بازی)\s*$"),
                                   _h_casino_text), group=-2)
    app.add_handler(CallbackQueryHandler(_h_help_cb, pattern=r"^help:(menu|p:\d+)$"), group=-2)
    app.add_handler(CallbackQueryHandler(_h_shop_cb, pattern=r"^shop:"), group=-2)
    app.add_handler(PreCheckoutQueryHandler(_h_precheckout), group=-2)
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, _h_paid), group=-2)
    app.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, _h_receipt), group=-2)
    app.add_handler(CallbackQueryHandler(
        _h_legacy_cb, pattern=r"^(game:(menu|casino|rps|ttt|quiz|penalty)$|casino:|rps:|ttt:|quiz:|penalty:|pen:)"),
        group=-2)
    app.add_handler(CallbackQueryHandler(_h_warehouse_cb, pattern=r"^bm:(inventory|warehouse|wh_upgrade|wh_repair)$"), group=-2)
    app.add_handler(CallbackQueryHandler(_h_bank_cb, pattern=r"^bank:(menu|withdraw)$"), group=-2)
    app.add_handler(CallbackQueryHandler(_h_auto_cb, pattern=r"^auto:"), group=-2)
    # ⚠️ در هر گروه فقط «اولین» هندلرِ منطبق اجرا می‌شود؛ برای همین هندلرهای متنیِ عمومی هر کدام گروه جدا دارند
    app.add_handler(CallbackQueryHandler(_h_clear_timed_state), group=-5)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _h_buy_timed_text), group=-4)
    app.add_handler(CallbackQueryHandler(_h_bm_guard, pattern=r"^bm:buy:"), group=-2)
    app.add_handler(CallbackQueryHandler(_h_bm_post, pattern=r"^bm:buy:"), group=1)
    # دستورهای شلیک پویا هستند: تغییر/افزودن/حذف از پنل مدیریت بدون ری‌استارت و بدون ثبت دوباره
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _h_attack_dynamic), group=-3)
    app.add_handler(CallbackQueryHandler(_h_bm_select_guard, pattern=r"^bm:select:"), group=-2)

    old_init = getattr(app, "post_init", None)
    old_shutdown = getattr(app, "post_shutdown", None)

    async def _post_init(application):
        if old_init:
            await old_init(application)
        try:
            await start_webapp()
        except Exception:
            logger.exception("start_webapp ناموفق")
        try:
            await _ensure_tables()
            await _load_bans()
        except Exception:
            logger.exception("ساخت جداول جدید / بارگذاری بن‌ها ناموفق")
        try:
            await _load_admins()
            await _sync_admin_money_safe()
            await _load_vips()
            await _load_bank_locks()
            await _load_controls_and_design()
            await _seed_vip_products()
            await _load_game_items()
            await _load_game_settings()
            await _load_timed_items()
            await _load_warehouse_damage()
        except Exception:
            logger.exception("بارگذاری ادمین/VIP/تنظیمات ناموفق")

    async def _post_shutdown(application):
        try:
            await stop_webapp()
        except Exception:
            logger.exception("stop_webapp ناموفق")
        if old_shutdown:
            await old_shutdown(application)

    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    logger.info("✅ کازینو، کد هدیه، پنل مدیریت و قوانین بازار سیاه فعال شد")


# ═══════════════════════════════════════════════
# ═══════════ تخریب حمله: پول + ملک/کارگر تصادفی ═══════════
# ═══════════════════════════════════════════════
_rng = random.SystemRandom()
_last_damage: dict = {}
_orig_apply_damage = None
_bot_app = None


def _esc(s) -> str:
    return html.escape(str(s or ""))


async def apply_damage_split(target_id, damage_percent, *args, **kwargs) -> int:
    """
    همان درصد تخریب وسیله از پول هدف (کیف پول + بانک) و از «تعداد» ملک‌ها و کارگرهایش کم می‌شود.
    XP و لول هدف هرگز کم نمی‌شود.
    ملک/کارگرهای نابودشده تصادفی انتخاب می‌شوند. گرد کردن احتمالی است (مثلاً ۲۰٪ از ۳ ملک = ۰٫۶ → با احتمال ۶۰٪ یکی)
    و با درصد کمتر از ۱۰۰ هیچ‌وقت همه‌ی دارایی‌ها یک‌جا صفر نمی‌شود.
    خروجی: ارزش کل خسارت (برای پیام bot.py)
    """
    try:
        pct = max(0.0, min(float(damage_percent), 1.0))
        target_id = int(target_id)
    except (TypeError, ValueError):
        return 0
    if pct <= 0 or target_id in _banned:
        return 0

    async def run(cur):
        await cur.execute("SELECT balance, bank_balance FROM users WHERE user_id=%s FOR UPDATE",
                          (target_id,))
        u = await cur.fetchone()
        if not u:
            return None
        bal, bank = max(0, int(u["balance"] or 0)), max(0, int(u["bank_balance"] or 0))
        if target_id in _owner_ids():
            bal = 0                                # کیف پول ادمین «بی‌نهایت» است و در خسارت حمله حساب نمی‌شود
        await cur.execute("SELECT id, asset_type, asset_key, purchase_price FROM assets WHERE user_id=%s FOR UPDATE",
                          (target_id,))
        assets = list(await cur.fetchall())
        money_part = int((bal + bank) * pct)
        n = len(assets)
        k = 0
        if n:
            exact = n * pct
            k = int(exact)
            if _rng.random() < exact - k:
                k += 1
            if pct < 1 and n > 1:
                k = min(k, n - 1)
        removed = _rng.sample(assets, k) if k else []
        if money_part <= 0 and not removed:
            return None
        from_bal = min(bal, money_part)
        from_bank = min(bank, money_part - from_bal)
        money_part = from_bal + from_bank
        await cur.execute(
            "UPDATE users SET balance = balance - %s, bank_balance = bank_balance - %s WHERE user_id=%s",
            (from_bal, from_bank, target_id))
        if removed:
            ids = [int(a["id"]) for a in removed]
            await cur.execute(f"DELETE FROM assets WHERE id IN ({','.join(['%s'] * len(ids))})", ids)
        asset_value = sum(int(a["purchase_price"] or 0) for a in removed)
        return {"money": money_part, "assets": [(a["asset_type"], a["asset_key"]) for a in removed],
                "asset_value": asset_value, "total": money_part + asset_value}

    try:
        res = await _tx(run)
    except Exception:
        logger.exception("apply_damage_split error — استفاده از نسخه قدیمی")
        if _orig_apply_damage:
            return await _orig_apply_damage(target_id, damage_percent, *args, **kwargs)
        return 0
    _invalidate(target_id)
    if not res:
        return 0
    res["t"] = time.time()
    _last_damage[target_id] = res
    # ۳٪ احتمال آسیب به انبار هدف در هر حمله (قابل تعمیر با ۵۰٪ هزینه)
    if res["total"] > 0 and _rng.random() < WAREHOUSE_DAMAGE_CHANCE:
        try:
            await _add_warehouse_damage(target_id, res["total"])
        except Exception:
            logger.exception("warehouse damage error")
    return res["total"]


apply_damage_split._zar = True


def _damage_report(d: dict) -> str:
    lines = [f"💰 پول: {_fmt(d['money'])}"]
    counts = {}
    for t, k in d["assets"]:
        counts[(t, k)] = counts.get((t, k), 0) + 1
    for (t, k), n in counts.items():
        lines.append(f"{_kind_label(t, k)} × {n}")
    if not d["assets"]:
        lines.append("🏠 ملک یا کارگری نابود نشد")
    return "\n".join(lines)


# ═══════════════════════════════════════════════
# ═══════════ راهنمای صفحه‌بندی‌شده ═══════════
# ═══════════════════════════════════════════════
def _help_pages() -> list:
    c = config
    bm = _bm_items()
    one = [g for g in GAMES.values() if g["type"] == "1p"]
    two = [g for g in GAMES.values() if g["type"] == "2p"]

    def items(t):
        out = []
        for v in bm.values():
            if v.get("type") != t:
                continue
            extra = ""
            if t == "projectile":
                extra = f" — {int(v.get('damage', 0) * 100)}٪ تخریب"
            elif t == "defense":
                extra = f" — {int(v.get('defense_chance', 0) * 100)}٪ دفاع"
            price_txt = "🛒 فقط از فروشگاه" if v.get("market") is False else _fmt(v["price"])
            out.append(f" • {v['emoji']} {v['name']} ({price_txt}){extra}")
        return "\n".join(out) or " —"

    cmds = "\n".join(f" • <code>{v['command']}</code> ← {v['emoji']} {v['name']}"
                     for v in bm.values() if v.get("type") == "projectile" and v.get("command"))
    extra_h = _ctrl_text("help_extra", "")
    extra_block = f"\n\n📢 {_esc(extra_h)}" if extra_h else ""
    p1 = ("📚 <b>راهنما — اقتصاد و پیشرفت</b>\n━━━━━━━━━━━━━━━━━━\n"
          "⭐ <b>لول:</b> هر لول نیاز به 2^level × 1000 XP دارد (برد در بازی‌های کازینو بر اساس مبلغ شرط تا ۲٬۵۰۰ XP می‌دهد)\n"
          f"🎯 <b>ماموریت‌ها:</b> هر روز {getattr(c, 'DAILY_MISSION_COUNT', 6)} ماموریت جدید با جایزه XP\n"
          "💰 <b>زر:</b> هر ۵ دقیقه بنویس «زر» و زرکوین رایگان بگیر\n"
          f"🏦 <b>بانک:</b> سود روزانه {int(getattr(c, 'BANK_RATE', 0.02) * 100)}٪ (👑 VIP: {int(VIP_BANK_RATE * 100)}٪) — پس از هر واریز تا ۵ ساعت قفل برداشت دارد\n"
          f"🏠 <b>ملک‌ها</b> و 👷 <b>کارگرها:</b> حداکثر {getattr(c, 'MAX_PER_KEY', 5)} از هر نوع — سود روزانه ۳۵٪ (👑 VIP: +۱۰٪ بیشتر)\n"
          "💸 <b>برداشت درآمد:</b> از بخش ملک یا کارگر، درآمد انباشته را برداشت کن\n"
          "💸 <b>انتقال:</b> بالای ۱ میلیون کارمزد ۱٪\n"
          "🔒 هر کاربر فقط می‌تواند از منوی خودش استفاده کند" + extra_block)
    p2 = ("🎰 <b>راهنما — کازینو (مینی‌اپ)</b>\n━━━━━━━━━━━━━━━━━━\n"
          "از منوی اصلی روی «🎰 کازینو» بزن یا بنویس <b>کازینو زربات</b>\n\n"
          f"🎯 <b>تک‌نفره ({len(one)}):</b>\n" + "، ".join(f"{g['emoji']} {g['name']}" for g in one) + "\n\n"
          f"⚔️ <b>دونفره آنلاین ({len(two)}):</b>\n" + "، ".join(f"{g['emoji']} {g['name']}" for g in two) + "\n\n"
          f"💰 حداقل شرط: {_fmt(MIN_BET)} | حداکثر: {_fmt(MAX_BET)} زرکوین\n"
          f"⏳ یافتن حریف: حداکثر {MATCH_TIMEOUT} ثانیه (وگرنه پول برمی‌گردد)\n"
          f"⏰ زمان هر نوبت: {TURN_TIMEOUT} ثانیه\n"
          f"💵 کارمزد برنده‌ی دونفره: {int(COMMISSION_RATE * 100)}٪ — مساوی = برگشت کامل پول")
    p3 = ("💎 <b>راهنما — فروشگاه، هدیه و سرگرمی</b>\n━━━━━━━━━━━━━━━━━━\n"
          "💎 <b>خرید کوین و لول:</b> از منوی اصلی محصول را انتخاب کن و با ⭐ استارز تلگرام یا 💳 کارت به کارت بپرداز. "
          "خرید کارت به کارت بعد از تأیید رسید توسط مدیر تحویل می‌شود.\n\n"
          "🎁 <b>کد هدیه:</b> بنویس <code>هدیه زر کد</code> — از هر کد فقط یک بار\n\n"
          f"🎭 <b>کاباره زر:</b> نیاز به لول {getattr(c, 'KABAREH_MIN_LEVEL', 4)}+ | "
          f"باز کردن با {_fmt(getattr(c, 'KABAREH_UNLOCK_COST', 0))} | روزی یک بار\n\n"
          "🏆 <b>لیدربورد:</b> رتبه‌بندی بر اساس ثروت (موجودی + بانک)")
    p4 = ("💀 <b>راهنما — بازار سیاه و انبار</b>\n━━━━━━━━━━━━━━━━━━\n"
          f"🏭 <b>انبار (۱۰ لول):</b> در لول ۱ از هر مهمات فقط ۲ عدد جا می‌گیرد تا لول ۱۰ که ۲۰ عدد می‌شود (👑 VIP: +۵ عدد در هر لول).\n"
          "💰 هزینه ارتقای انبار: <code>2^لول فعلی × 1,000,000</code>\n"
          "🔧 در هر حمله <b>۳٪</b> احتمال دارد انبارت آسیب ببیند؛ تعمیرش در «🏭 انبار من» با <b>۵۰٪ هزینه</b> ممکن است.\n\n"
          f"🚀 <b>وسایل شلیک</b> (از هر کدام حداکثر {LAUNCHER_MAX} عدد — 👑 VIP: {VIP_LAUNCHER_MAX} عدد):\n{items('launcher')}\n\n"
          f"💥 <b>مهمات</b> (مصرفی):\n{items('projectile')}\n\n"
          f"🛡️ <b>دفاعی</b> (از هر کدام فقط ۱ عدد):\n{items('defense')}")
    p_auto = ("⚔️ <b>راهنما — حمله خودکار</b>\n━━━━━━━━━━━━━━━━━━\n"
              "از منوی اصلی روی «⚔️ حمله خودکار» بزن و محصولات ساعتی را بخر (قیمت‌ها ساعتی هستند و هنگام خرید تعداد ساعت را وارد می‌کنی):\n\n"
              f"👑 <b>فرمانده هیتلر</b> — ساعتی {_fmt(int(_bm_items().get(HITLER_KEY, {}).get('price', 5_000_000_000)))} زرکوین\n"
              "   وقتی به تو حمله شود، هیتلر خودکار با <b>همان سلاح</b> به مهاجم حمله می‌کند.\n"
              "   اگر آن مهمات یا وسیله‌اش را نداشته باشی، با موجودی‌ات می‌خرد و می‌زند؛\n"
              "   اگر موجودی نداشته باشی، نزدیک‌ترین سلاح موجودت را می‌زند.\n\n"
              f"🛡️ <b>ابر سپر</b> — ساعتی {_fmt(int(_bm_items().get(SHIELD_KEY, {}).get('price', 10_000_000_000)))} زرکوین\n"
              f"   <b>{int(SHIELD_DEFLECT_CHANCE * 100)}٪</b> از حملات به تو توسط ابر سپر دفع می‌شود (مهمات مهاجم مصرف و وسیله‌اش خنک می‌شود).\n\n"
              "🔧 <b>آسیب انبار:</b> در هر حمله ۳٪ احتمال دارد انبارت آسیب ببیند؛ تعمیرش در «🏭 انبار من» با ۵۰٪ هزینه ممکن است.")
    p_vip = ("👑 <b>راهنما — اشتراک VIP</b>\n━━━━━━━━━━━━━━━━━━\n"
             "با فعال کردن اشتراک VIP از این امکانات ویژه برخوردار می‌شوی:\n\n"
             f"🚀 <b>وسایل شلیک:</b> خرید تا <b>{VIP_LAUNCHER_MAX} عدد</b> از هر وسیله (به‌جای {LAUNCHER_MAX} عدد)\n"
             f"🏭 <b>انبار مهمات:</b> <b>+{VIP_AMMO_BONUS} ظرفیت اضافه</b> برای هر نوع مهمات در هر لول انبار\n"
             f"🏠 <b>ملک‌ها و کارگرها:</b> <b>+{int(VIP_INCOME_BONUS * 100)}٪ سود بیشتر</b> از درآمد روزانه\n"
             f"🏦 <b>بانک:</b> سود روزانه به <b>{int(VIP_BANK_RATE * 100)}٪</b> افزایش می‌یابد (به‌جای ۲٪)\n\n"
             "💳 <b>پلن‌های ماهانه (از منوی «💎 خرید کوین و لول»):</b>\n"
             " • یک‌ماهه: ۸۰٬۰۰۰ تومان\n"
             " • سه‌ماهه: ۲۲۰٬۰۰۰ تومان\n"
             " • شش‌ماهه: ۴۵۰٬۰۰۰ تومان\n\n"
             "✅ بلافاصله پس از تأیید رسید توسط مدیر، اشتراک VIP برایت فعال می‌شود.")
    p5 = ("🎯 <b>راهنما — حمله و دفاع</b>\n━━━━━━━━━━━━━━━━━━\n"
          "۱. وسیله شلیک و مهمات را از بازار سیاه بخر\n۲. روی پیام هدف ریپلای کن\n۳. دستور شلیک را بفرست:\n"
          + cmds + "\n\n⚠️ <b>قوانین:</b>\n"
          f" • هر وسیله شلیک بعد از شلیک {LAUNCH_COOLDOWN // 60} دقیقه خنک می‌شود؛ با چند وسیله می‌توانی پشت‌سرهم شلیک کنی\n"
          " • همان درصد تخریب وسیله از پول (کیف + بانک) و تعداد ملک‌ها و کارگرهای هدف کم می‌شود (XP و لول کم نمی‌شود)؛ "
          "ملک و کارگرهای نابودشده تصادفی انتخاب می‌شوند\n"
          " • به کاربران بن‌شده نمی‌توان حمله کرد یا پول انتقال داد\n"
          " • بمب‌ها قابل دفاع نیستند، فقط موشک و پهپاد\n"
          " • هر شلیک یک مهمات مصرف می‌کند")
    return [p1, p2, p3, p_vip, p4, p_auto, p5]


def _not_owner(q) -> bool:
    return bool(q.message and _utils and not _utils.is_menu_owner(q.message.chat_id, q.message.message_id, q.from_user.id))


async def _h_help_cb(update, context):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    q = update.callback_query
    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()
    pages = _help_pages()
    page = 0 if q.data == "help:menu" else max(0, min(int(q.data.split(":")[2]), len(pages) - 1))
    nav = []
    if page > 0:
        nav.append(B("➡️ قبلی", callback_data=f"help:p:{page - 1}"))
    nav.append(B(f"📄 {page + 1}/{len(pages)}", callback_data=f"help:p:{page}"))
    if page < len(pages) - 1:
        nav.append(B("بعدی ⬅️", callback_data=f"help:p:{page + 1}"))
    await _utils.safe_answer(q)
    m = await _utils.safe_edit(q, pages[page], M([nav, [B("🔙 بازگشت", callback_data="menu:main")]]))
    if m:
        _utils.remember_owner(m, q.from_user.id)
    raise _stop()


# ═══════════════════════════════════════════════
# ═══════════ فروشگاه: خرید کوین و لول ═══════════
# ═══════════════════════════════════════════════
def _env_admin_ids() -> set:
    """مالک (OWNER_ID) + آیدی‌های SHOP_ADMIN_IDS — از تنظیمات سرور می‌آیند و از پنل قابل حذف نیستند"""
    ids = {int(getattr(config, "OWNER_ID", 0) or 0)}
    for x in (os.getenv("SHOP_ADMIN_IDS") or "").split(","):
        if x.strip().isdigit():
            ids.add(int(x.strip()))
    ids.discard(0)
    return ids


def _owner_ids() -> set:
    """همه‌ی ادمین‌های ربات: مالک + تنظیمات سرور + ادمین‌های افزوده‌شده از پنل"""
    return _env_admin_ids() | _admins


async def _get_setting(k: str, default: str = "") -> str:
    await _ensure_tables()
    r = await _fetch("SELECT v FROM zar_settings WHERE k=%s", (k,), one=True)
    return (r["v"] if r else "") or default


async def _set_setting(k: str, v: str):
    await _ensure_tables()
    await _exec("INSERT INTO zar_settings (k, v) VALUES (%s,%s) ON DUPLICATE KEY UPDATE v=VALUES(v)", (k, v))


def _clean_rewards(raw) -> tuple:
    raw = raw if isinstance(raw, dict) else {}
    rewards = {}
    for k in ("coins", "bank", "xp", "levels", "vip_days"):
        n = _to_int(raw.get(k), 0) or 0
        if n < 0 or n > 10 ** 15:
            return None, "مقدار جایزه نامعتبر است"
        if n:
            rewards[k] = min(n, MAX_LEVEL) if k == "levels" else (min(n, 3650) if k == "vip_days" else n)
    for field, store in (("properties", config.PROPERTIES), ("workers", config.WORKERS), ("items", _bm_items())):
        sub = {}
        for key, n in (raw.get(field) or {}).items():
            n = _to_int(n, 0) or 0
            if key not in store:
                return None, f"آیتم نامعتبر: {key}"
            if n > 0:
                sub[key] = min(n, 100)
        if sub:
            rewards[field] = sub
    if not rewards:
        return None, "حداقل یک مورد (پول/لول/ملک/...) تعیین کن"
    return rewards, None


def _loads(s) -> dict:
    try:
        d = json.loads(s or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _price_line(p) -> str:
    parts = []
    if int(p["price_stars"] or 0):
        parts.append(f"⭐ {_fmt(p['price_stars'])} استارز")
    if int(p["price_toman"] or 0):
        parts.append(f"💳 {_fmt(p['price_toman'])} تومان")
    return " | ".join(parts) or "—"


async def _shop_products(active_only: bool = True):
    await _ensure_tables()
    where = " WHERE active=1" if active_only else ""
    return await _fetch(f"SELECT * FROM shop_products{where} ORDER BY sort ASC, id ASC")


async def _create_order(uid: int, p: dict, method: str, amount: int, status: str) -> int:
    now = time.time()
    async with db.db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO shop_orders (user_id, product_id, title, rewards, method, amount, status, created_at, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (uid, int(p["id"]), p["title"], p["rewards"], method, amount, status, now, now))
            oid = cur.lastrowid
        await conn.commit()
    return int(oid)


async def _deliver_order(oid: int, allowed: tuple, charge_id=None):
    """تحویل سفارش (اتمیک). خروجی: (user_id یا None, متن)"""
    now = time.time()

    async def run(cur):
        await cur.execute("SELECT * FROM shop_orders WHERE id=%s FOR UPDATE", (oid,))
        o = await cur.fetchone()
        if not o:
            return None, "سفارش پیدا نشد"
        if o["status"] not in allowed:
            return None, f"وضعیت فعلی سفارش: {o['status']}"
        granted, skipped = [], []
        for kind, key, n in _rewards_list(_loads(o["rewards"])):
            done = await _grant(cur, int(o["user_id"]), kind, key, n)
            if done:
                granted.append((kind, key, done))
            if done < n:
                skipped.append((kind, key, n - done))
        await cur.execute("UPDATE shop_orders SET status='paid', charge_id=%s, updated_at=%s WHERE id=%s",
                          (charge_id, now, oid))
        text = f"✅ <b>خرید تحویل شد!</b>\n━━━━━━━━━━━━━━━━━━\n🛒 {_esc(o['title'])} (سفارش #{oid})\n{_rewards_text(granted)}"
        if skipped:
            text += "\n\n⚠️ به‌خاطر سقف مجاز اضافه نشد:\n" + _rewards_text(skipped)
        return int(o["user_id"]), text

    uid, text = await _tx(run)
    if uid:
        _invalidate(uid)
    return uid, text


async def _notify(uid: int, text: str, bot=None):
    bot = bot or (_bot_app.bot if _bot_app else None)
    if not bot:
        return
    try:
        await bot.send_message(uid, text, parse_mode="HTML")
    except Exception:
        pass


async def _h_shop_cb(update, context):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M, LabeledPrice
    q = update.callback_query
    uid = q.from_user.id
    parts = (q.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "menu"
    arg = _to_int(parts[2], 0) if len(parts) > 2 else 0
    await _ensure_tables()

    # ─── تأیید / رد رسید توسط مدیر ───
    if act in ("ok", "no"):
        if uid not in _owner_ids():
            await _utils.safe_answer(q, "❌ فقط مدیر می‌تواند رسید را بررسی کند", show_alert=True)
            raise _stop()
        if act == "ok":
            buyer, text = await _deliver_order(arg, ("review", "awaiting_receipt"))
            note = "✅ تأیید و تحویل شد" if buyer else "⚠️ " + text
            if buyer:
                await _notify(buyer, text, context.bot)
        else:
            o = await _fetch("SELECT user_id FROM shop_orders WHERE id=%s", (arg,), one=True)
            n = await _exec("UPDATE shop_orders SET status='rejected', updated_at=%s WHERE id=%s "
                            "AND status IN ('review','awaiting_receipt')", (time.time(), arg))
            note = "❌ رد شد" if n else "⚠️ این سفارش قابل رد نیست"
            if n and o:
                await _notify(int(o["user_id"]), f"❌ رسید سفارش #{arg} تأیید نشد. در صورت مشکل با پشتیبانی تماس بگیر.",
                              context.bot)
        try:
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n" + note)
        except Exception:
            pass
        await _utils.safe_answer(q, note)
        raise _stop()

    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()

    async def edit(text, rows):
        m = await _utils.safe_edit(q, text, M(rows))
        if m:
            _utils.remember_owner(m, uid)

    # خرید فقط از پیوی ربات
    if act in ("menu", "p", "stars", "card") and q.message and q.message.chat.type != "private":
        un = context.bot.username
        rows = [[B("🛒 ورود به فروشگاه در پیوی ربات", url=f"https://t.me/{un}?start=shop")]] if un else []
        rows.append([B("🔙 بازگشت", callback_data="menu:main")])
        await _utils.safe_answer(q, "🛒 خرید فقط از پیوی ربات امکان‌پذیر است", show_alert=True)
        await edit("💎 <b>خرید کوین و لول</b>\n━━━━━━━━━━━━━━━━━━\n🔒 برای امنیت پرداخت، خرید فقط از "
                   "<b>پیوی ربات</b> امکان‌پذیر است.\n👇 روی دکمه زیر بزن:", rows)
        raise _stop()

    if act == "menu":
        if not await _utils.verify_membership(update, context):
            raise _stop()
        text, rows = await _shop_menu_content()
        await _utils.safe_answer(q)
        await edit(text, rows)
        raise _stop()

    p = None
    if act in ("p", "stars", "card"):
        p = await _fetch("SELECT * FROM shop_products WHERE id=%s AND active=1", (arg,), one=True)
        if not p:
            await _utils.safe_answer(q, "❌ این محصول دیگر موجود نیست", show_alert=True)
            raise _stop()

    if act == "p":
        card = await _get_setting("card_number")
        desc = (_esc(p["description"]) + "\n\n") if p["description"] else ""
        text = (f"💎 <b>{_esc(p['title'])}</b>\n━━━━━━━━━━━━━━━━━━\n{desc}🎁 <b>شامل:</b>\n"
                f"{_rewards_text(_rewards_list(_loads(p['rewards'])))}\n\n💰 <b>قیمت:</b> {_price_line(p)}\n\n👇 روش پرداخت:")
        rows = []
        if int(p["price_stars"] or 0):
            rows.append([B(f"⭐ پرداخت با استارز ({_fmt(p['price_stars'])})", callback_data=f"shop:stars:{p['id']}")])
        if int(p["price_toman"] or 0) and card:
            rows.append([B(f"💳 کارت به کارت ({_fmt(p['price_toman'])} تومان)", callback_data=f"shop:card:{p['id']}")])
        if not rows:
            text += "\n⚠️ فعلاً روش پرداختی فعال نیست."
        rows.append([B("🔙 بازگشت به فروشگاه", callback_data="shop:menu")])
        await _utils.safe_answer(q)
        await edit(text, rows)
        raise _stop()

    if act == "stars":
        stars = int(p["price_stars"] or 0)
        if stars <= 0:
            await _utils.safe_answer(q, "❌ پرداخت با استارز برای این محصول فعال نیست", show_alert=True)
            raise _stop()
        oid = await _create_order(uid, p, "stars", stars, "pending")
        desc = (p["description"] or _rewards_text(_rewards_list(_loads(p["rewards"]))))[:250] or p["title"]
        kw = dict(title=p["title"][:32], description=desc, payload=f"zarshop:{oid}", provider_token="",
                  currency="XTR", prices=[LabeledPrice(p["title"][:32], stars)])
        try:
            await context.bot.send_invoice(chat_id=uid, **kw)
            await _utils.safe_answer(q, "🧾 فاکتور پرداخت ارسال شد 👇")
        except Exception as e:
            logger.warning(f"send_invoice ناموفق: {e}")
            await _exec("UPDATE shop_orders SET status='cancelled', updated_at=%s WHERE id=%s", (time.time(), oid))
            await _utils.safe_answer(q, "❌ ارسال فاکتور ناموفق بود — دوباره تلاش کن", show_alert=True)
        raise _stop()

    if act == "card":
        card, holder = await _get_setting("card_number"), await _get_setting("card_holder")
        if not card or not int(p["price_toman"] or 0):
            await _utils.safe_answer(q, "❌ پرداخت کارت به کارت فعال نیست", show_alert=True)
            raise _stop()
        await _exec("UPDATE shop_orders SET status='cancelled', updated_at=%s WHERE user_id=%s AND status='awaiting_receipt'",
                    (time.time(), uid))
        oid = await _create_order(uid, p, "card", int(p["price_toman"]), "awaiting_receipt")
        text = (f"💳 <b>پرداخت کارت به کارت</b>\n━━━━━━━━━━━━━━━━━━\n🛒 محصول: <b>{_esc(p['title'])}</b>\n"
                f"💰 مبلغ: <b>{_fmt(p['price_toman'])} تومان</b>\n💳 شماره کارت: <code>{_esc(card)}</code>\n"
                + (f"👤 به نام: {_esc(holder)}\n" if holder else "")
                + f"🧾 کد سفارش: <b>#{oid}</b>\n\n📸 بعد از واریز، <b>عکس رسید</b> را در <b>پیوی ربات</b> بفرست.\n"
                  "سفارش بعد از تأیید مدیر خودکار تحویل می‌شود.")
        rows = [[B("❌ لغو سفارش", callback_data=f"shop:cancel:{oid}")]]
        rows.append([B("🔙 بازگشت به فروشگاه", callback_data="shop:menu")])
        await _utils.safe_answer(q)
        await edit(text, rows)
        raise _stop()

    if act == "cancel":
        n = await _exec("UPDATE shop_orders SET status='cancelled', updated_at=%s WHERE id=%s AND user_id=%s "
                        "AND status IN ('awaiting_receipt','pending')", (time.time(), arg, uid))
        await _utils.safe_answer(q, "✅ سفارش لغو شد" if n else "این سفارش قابل لغو نیست", show_alert=True)
        await edit("❌ سفارش لغو شد.", [[B("🔙 بازگشت به فروشگاه", callback_data="shop:menu")]])
        raise _stop()

    await _utils.safe_answer(q)
    raise _stop()


async def _h_precheckout(update, context):
    pq = update.pre_checkout_query
    payload = pq.invoice_payload or ""
    if not payload.startswith("zarshop:"):
        return
    ok = False
    try:
        await _ensure_tables()
        o = await _fetch("SELECT * FROM shop_orders WHERE id=%s", (int(payload.split(":")[1]),), one=True)
        ok = bool(o and o["status"] == "pending" and int(o["user_id"]) == pq.from_user.id
                  and int(o["amount"]) == pq.total_amount and pq.currency == "XTR")
    except Exception:
        logger.exception("precheckout error")
    try:
        if ok:
            await pq.answer(ok=True)
        else:
            await pq.answer(ok=False, error_message="این سفارش معتبر نیست یا قبلاً پرداخت شده.")
    except Exception:
        pass
    raise _stop()


async def _h_paid(update, context):
    msg = update.effective_message
    sp = msg.successful_payment
    if not sp or not (sp.invoice_payload or "").startswith("zarshop:"):
        return
    oid = int(sp.invoice_payload.split(":")[1])
    try:
        buyer, text = await _deliver_order(oid, ("pending", "cancelled"), charge_id=sp.telegram_payment_charge_id)
    except Exception:
        logger.exception("deliver stars order failed")
        buyer, text = None, "خطا در تحویل"
    if buyer:
        await msg.reply_text(text, parse_mode="HTML")
    else:
        await msg.reply_text("⚠️ پرداخت انجام شد ولی تحویل خودکار ناموفق بود — به پشتیبانی پیام بده. کد سفارش: #" + str(oid))
    for admin_id in _owner_ids():
        await _notify(admin_id, f"💎 <b>خرید با استارز</b>\n👤 {_esc(update.effective_user.first_name)} ({update.effective_user.id})\n"
                                f"🧾 سفارش #{oid} — ⭐ {sp.total_amount}\n{'✅ تحویل شد' if buyer else '⚠️ ' + _esc(text)}",
                      context.bot)
    raise _stop()


async def _h_receipt(update, context):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    msg = update.effective_message
    uid = update.effective_user.id
    try:
        await _ensure_tables()
        o = await _fetch("SELECT * FROM shop_orders WHERE user_id=%s AND status='awaiting_receipt' AND created_at > %s "
                         "ORDER BY id DESC LIMIT 1", (uid, time.time() - 86400), one=True)
    except Exception:
        return
    if not o:
        return  # عکس مربوط به فروشگاه نیست
    file_id = msg.photo[-1].file_id
    await _exec("UPDATE shop_orders SET status='review', receipt_file_id=%s, updated_at=%s WHERE id=%s",
                (file_id, time.time(), o["id"]))
    caption = (f"🧾 رسید جدید — سفارش #{o['id']}\n👤 {update.effective_user.first_name} ({uid})\n"
               f"🛒 {o['title']}\n💰 {_fmt(o['amount'])} تومان")
    kb = M([[B("✅ تأیید و تحویل", callback_data=f"shop:ok:{o['id']}"), B("❌ رد", callback_data=f"shop:no:{o['id']}")]])
    sent = False
    for admin_id in _owner_ids():
        try:
            await context.bot.send_photo(admin_id, file_id, caption=caption, reply_markup=kb)
            sent = True
        except Exception:
            pass
    await msg.reply_text(f"✅ رسید سفارش #{o['id']} ثبت شد و برای بررسی ارسال شد.\nبعد از تأیید، خرید خودکار تحویل می‌شود."
                         + ("" if sent else "\n(مدیر می‌تواند از پنل مدیریت هم بررسی کند)"))
    raise _stop()


# ─── API پنل: فروشگاه ───
@_admin
async def admin_shop_products(request, body):
    prods = await _shop_products(active_only=False)
    sold = await _fetch("SELECT product_id, COUNT(*) AS c FROM shop_orders WHERE status='paid' GROUP BY product_id")
    sold_map = {int(r["product_id"]): int(r["c"]) for r in sold}
    out = []
    for p in prods:
        rw = _loads(p["rewards"])
        out.append({"id": int(p["id"]), "title": p["title"], "description": p["description"] or "", "rewards": rw,
                    "rewards_text": _rewards_text(_rewards_list(rw)).replace("• ", ""),
                    "price_toman": int(p["price_toman"] or 0), "price_stars": int(p["price_stars"] or 0),
                    "active": bool(p["active"]), "sort": int(p["sort"] or 0), "sold": sold_map.get(int(p["id"]), 0)})
    return _json({"ok": True, "products": out, "card_number": await _get_setting("card_number"),
                  "card_holder": await _get_setting("card_holder")})


@_admin
async def admin_shop_save(request, body):
    await _ensure_tables()
    pid = _to_int(body.get("id"), 0) or 0
    title = str(body.get("title") or "").strip()[:64]
    if not title:
        return _err("عنوان محصول را وارد کن")
    rewards, e = _clean_rewards(body.get("rewards"))
    if e:
        return _err(e)
    toman = max(0, _to_int(body.get("price_toman"), 0) or 0)
    stars = max(0, min(100_000, _to_int(body.get("price_stars"), 0) or 0))
    if not toman and not stars:
        return _err("حداقل یکی از قیمت‌ها (تومان یا استارز) را وارد کن")
    desc = str(body.get("description") or "")[:500]
    sort = _to_int(body.get("sort"), 0) or 0
    rj = json.dumps(rewards, ensure_ascii=False)
    if pid:
        await _exec("UPDATE shop_products SET title=%s, description=%s, rewards=%s, price_toman=%s, price_stars=%s, sort=%s "
                    "WHERE id=%s", (title, desc, rj, toman, stars, sort, pid))
    else:
        await _exec("INSERT INTO shop_products (title, description, rewards, price_toman, price_stars, active, sort, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,1,%s,%s)", (title, desc, rj, toman, stars, sort, time.time()))
    return _json({"ok": True})


@_admin
async def admin_shop_toggle(request, body):
    await _ensure_tables()
    n = await _exec("UPDATE shop_products SET active = 1 - active WHERE id=%s", (_to_int(body.get("id"), 0),))
    return _json({"ok": bool(n)})


@_admin
async def admin_shop_delete(request, body):
    await _ensure_tables()
    n = await _exec("DELETE FROM shop_products WHERE id=%s", (_to_int(body.get("id"), 0),))
    return _json({"ok": bool(n)})


@_admin
async def admin_shop_settings(request, body):
    card = re.sub(r"[^\d\-\s]", "", str(body.get("card_number") or "").translate(_FA_DIGITS)).strip()[:30]
    await _set_setting("card_number", card)
    await _set_setting("card_holder", str(body.get("card_holder") or "").strip()[:64])
    return _json({"ok": True})


@_admin
async def admin_shop_orders(request, body):
    await _ensure_tables()
    status = str(body.get("status") or "")
    args, where = (), ""
    if status in ("pending", "awaiting_receipt", "review", "paid", "rejected", "cancelled"):
        where, args = "WHERE o.status=%s", (status,)
    rows = await _fetch("SELECT o.*, u.first_name, u.username FROM shop_orders o LEFT JOIN users u ON u.user_id=o.user_id "
                        f"{where} ORDER BY o.id DESC LIMIT 200", args)
    rev = await _fetch("SELECT COUNT(*) AS c FROM shop_orders WHERE status='review'", one=True)
    return _json({"ok": True, "review_count": int(rev["c"]), "orders": [{
        "id": int(r["id"]), "user_id": int(r["user_id"]), "name": r["first_name"] or "", "username": r["username"] or "",
        "title": r["title"], "method": r["method"], "amount": int(r["amount"]), "status": r["status"],
        "receipt": bool(r["receipt_file_id"]), "created_at": float(r["created_at"])} for r in rows]})


@_admin
async def admin_shop_approve(request, body):
    oid = _to_int(body.get("id"), 0)
    buyer, text = await _deliver_order(oid, ("review", "awaiting_receipt", "pending"))
    if not buyer:
        return _err(re.sub(r"<[^>]+>", "", text))
    await _notify(buyer, text)
    return _json({"ok": True})


@_admin
async def admin_shop_reject(request, body):
    oid = _to_int(body.get("id"), 0)
    o = await _fetch("SELECT user_id FROM shop_orders WHERE id=%s", (oid,), one=True)
    n = await _exec("UPDATE shop_orders SET status='rejected', updated_at=%s WHERE id=%s "
                    "AND status IN ('review','awaiting_receipt','pending')", (time.time(), oid))
    if not n:
        return _err("این سفارش قابل رد نیست")
    if o:
        await _notify(int(o["user_id"]), f"❌ سفارش #{oid} تأیید نشد. در صورت مشکل با پشتیبانی تماس بگیر.")
    return _json({"ok": True})


@_admin
async def admin_receipt(request, body):
    oid = _to_int(request.match_info.get("oid"), 0)
    o = await _fetch("SELECT receipt_file_id FROM shop_orders WHERE id=%s", (oid,), one=True)
    if not o or not o["receipt_file_id"] or not _bot_app:
        return web.Response(status=404, text="رسید پیدا نشد")
    f = await _bot_app.bot.get_file(o["receipt_file_id"])
    data = await f.download_as_bytearray()
    return web.Response(body=bytes(data), content_type="image/jpeg")


# ═══════════════════════════════════════════════
# ═══════════ بن کاربر ═══════════
# ═══════════════════════════════════════════════
_ban_notified: dict = {}
_orig_transfer = None


async def _load_bans():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id FROM banned_users")
    _banned.clear()
    _banned.update(int(r["user_id"]) for r in rows)
    logger.info(f"🚫 {len(_banned)} کاربر بن‌شده بارگذاری شد")


def _detect_section(update) -> str | None:
    """تشخیص بخش مربوط به هر کلیک یا پیام برای اعمال خاموش/روشن کردن بخش‌ها"""
    q = update.callback_query
    if q and q.data:
        d = q.data
        if d.startswith("bank:"):
            return "bank"
        if d.startswith("prop:"):
            return "properties"
        if d.startswith("worker:"):
            return "workers"
        if d.startswith("mission:"):
            return "missions"
        if d.startswith(("transfer:", "tr:")):
            return "transfer"
        if d.startswith("kabareh:"):
            return "kabareh"
        if d.startswith("lb:"):
            return "leaderboard"
        if d.startswith("bm:"):
            return "blackmarket"
        if d.startswith("shop:") and not d.startswith(("shop:ok:", "shop:no:")):
            return "shop"
        if d.startswith("auto:"):
            return "auto"
        if d.startswith(("game:", "casino:")):
            return "casino"
        return None
    msg = update.effective_message
    if msg and msg.text:
        t = msg.text.strip()
        if re.match(r"^زر$", t):
            return "zar"
        if re.match(r"^\s*هدیه\s*زر(\s+\S+)?\s*$", t):
            return "gifts"
        if re.match(r"^\s*(کازینو\s*زربات|زر\s*بازی)\s*$", t):
            return "casino"
        if t in _cmd_map():
            return "blackmarket"
        if _utils and update.effective_user:
            st = (_utils.user_states.get(update.effective_user.id) or {}).get("action", "")
            if st.startswith("bank_"):
                return "bank"
            if st.startswith("transfer_"):
                return "transfer"
    return None


async def _h_bot_gate(update, context):
    """اولین هندلر: حالت خاموشی کل بات، خاموشی بخش‌ها و کاربران بن‌شده"""
    u = update.effective_user
    if not u:
        return
    is_adm = u.id in _owner_ids()
    if _bot_off and not is_adm:
        off_msg = _ctrl_text("bot_off_msg", "")
        if off_msg:
            try:
                if update.callback_query:
                    await update.callback_query.answer(off_msg[:190], show_alert=True)
                elif update.effective_chat and update.effective_chat.type == "private" and update.effective_message:
                    await update.effective_message.reply_text(off_msg)
            except Exception:
                pass
        raise _stop()
    if u.id in _banned:
        pass
    else:
        if not is_adm and _controls.get("disabled_sections"):
            sec = _detect_section(update)
            if sec and _section_disabled(sec):
                msg_txt = _ctrl_text("section_off", "⛔ این بخش موقتاً توسط مدیریت غیرفعال شده است.")
                try:
                    if update.callback_query:
                        await update.callback_query.answer(msg_txt[:190], show_alert=True)
                    elif update.effective_message:
                        await update.effective_message.reply_text(msg_txt)
                except Exception:
                    pass
                raise _stop()
        return
    try:
        if update.pre_checkout_query:
            await update.pre_checkout_query.answer(ok=False, error_message="🚫 شما از ربات محروم شده‌اید")
        elif update.callback_query:
            await update.callback_query.answer("🚫 شما از ربات محروم شده‌اید", show_alert=True)
        elif update.effective_chat and update.effective_chat.type == "private" and update.effective_message:
            if time.time() - _ban_notified.get(u.id, 0) > 600:
                _ban_notified[u.id] = time.time()
                await update.effective_message.reply_text("🚫 شما از ربات محروم شده‌اید.")
    except Exception:
        pass
    raise _stop()


async def _transfer_guarded(sender_id, recipient_id, *args, **kwargs):
    try:
        if int(recipient_id) in _banned or int(sender_id) in _banned:
            return False
    except (TypeError, ValueError):
        pass
    return await _orig_transfer(sender_id, recipient_id, *args, **kwargs)


_transfer_guarded._zar = True


async def _kick_from_games(uid: int):
    async with _matchmaking_lock:
        w = await _queue_remove(uid)
        if w:
            await db.add_balance(uid, w["bet"])
    g = _active_game_of(uid)
    if g:
        async with g.lock:
            if not g.finished:
                await _settle(g, g.opp(uid), f"{g.name(uid)} از ربات محروم شد")
    async with _ulock(uid):
        await _close_solo_session(uid)


# ═══════════ ادمین‌های ربات (افزودن از پنل با آیدی عددی) ═══════════
async def _load_admins():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id FROM bot_admins")
    _admins.clear()
    _admins.update(int(r["user_id"]) for r in rows)
    logger.info(f"🛡 {len(_admins)} ادمین (افزوده‌شده از پنل) بارگذاری شد")


@_admin
async def admin_admins_list(request, body):
    await _ensure_tables()
    owner = int(getattr(config, "OWNER_ID", 0) or 0)
    fixed = sorted(_env_admin_ids(), key=lambda x: (x != owner, x))
    names = {}
    if fixed:
        ph = ",".join(["%s"] * len(fixed))
        for r in await _fetch(f"SELECT user_id, first_name, username FROM users WHERE user_id IN ({ph})", tuple(fixed)):
            names[int(r["user_id"])] = r
    out = []
    for uid in fixed:
        r = names.get(uid) or {}
        out.append({"user_id": uid, "name": r.get("first_name") or "", "username": r.get("username") or "",
                    "role": "owner" if uid == owner else "env", "note": "", "added_at": None, "removable": False})
    rows = await _fetch("SELECT a.user_id, a.note, a.added_at, u.first_name, u.username FROM bot_admins a "
                        "LEFT JOIN users u ON u.user_id = a.user_id ORDER BY a.added_at ASC")
    for r in rows:
        uid = int(r["user_id"])
        if uid in fixed:
            continue
        out.append({"user_id": uid, "name": r["first_name"] or "", "username": r["username"] or "", "role": "panel",
                    "note": r["note"] or "", "added_at": float(r["added_at"]), "removable": True})
    return _json({"ok": True, "admins": out})


@_admin
async def admin_admins_add(request, body):
    uid = _to_int(body.get("user_id"), 0) or 0
    if uid <= 0:
        return _err("آیدی عددی نامعتبر است")
    if uid in _owner_ids():
        return _err("این کاربر از قبل ادمین است")
    if uid in _banned:
        return _err("این کاربر بن است — اول رفع بن کن")
    u = await _fetch("SELECT first_name FROM users WHERE user_id=%s", (uid,), one=True)
    if not u:
        return _err("کاربری با این آیدی در ربات پیدا نشد — باید اول ربات را استارت کرده باشد", 404)
    await _ensure_tables()
    await _exec("INSERT INTO bot_admins (user_id, note, added_at) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE note=VALUES(note)", (uid, str(body.get("note") or "")[:255], time.time()))
    _admins.add(uid)
    await _sync_admin_money_safe()                 # کیف پول ادمین جدید «بی‌نهایت» می‌شود
    await _notify(uid, "🛡 شما <b>ادمین ربات</b> شدید.\n• رسیدهای خرید برای تأیید یا رد به شما هم ارسال می‌شود\n"
                       "• در حالت خاموشی، ربات برای شما کار می‌کند")
    logger.warning(f"🛡 ادمین جدید از پنل اضافه شد: {uid}")
    return _json({"ok": True, "name": u["first_name"] or ""})


@_admin
async def admin_admins_remove(request, body):
    uid = _to_int(body.get("user_id"), 0) or 0
    if uid in _env_admin_ids():
        return _err("این ادمین از تنظیمات سرور (OWNER_ID یا SHOP_ADMIN_IDS) است و از پنل قابل حذف نیست")
    await _ensure_tables()
    n = await _exec("DELETE FROM bot_admins WHERE user_id=%s", (uid,))
    _admins.discard(uid)
    await _sync_admin_money_safe()                 # موجودی واقعیِ قبل از ادمین شدن برمی‌گردد
    if not n:
        return _err("این کاربر ادمین نیست")
    await _notify(uid, "ℹ️ دسترسی ادمین شما برداشته شد.")
    logger.warning(f"🛡 ادمین از پنل حذف شد: {uid}")
    return _json({"ok": True})


# ═══════════ VIP + قفل بانک + کنترل بخش‌ها + دیزاین ═══════════
_DEFAULT_VIP_PLANS = [
    ("👑 اشتراک VIP یک‌ماهه", 80_000, 30, -30,
     "مزایا: ۶ عدد از هر وسیله شلیک | +۵ ظرفیت مهمات در هر لول انبار | +۱۰٪ سود ملک و کارگر | سود روزانه ۵٪ بانک"),
    ("👑 اشتراک VIP سه‌ماهه", 220_000, 90, -20,
     "مزایا: ۶ عدد از هر وسیله شلیک | +۵ ظرفیت مهمات در هر لول انبار | +۱۰٪ سود ملک و کارگر | سود روزانه ۵٪ بانک"),
    ("👑 اشتراک VIP شش‌ماهه", 450_000, 180, -10,
     "مزایا: ۶ عدد از هر وسیله شلیک | +۵ ظرفیت مهمات در هر لول انبار | +۱۰٪ سود ملک و کارگر | سود روزانه ۵٪ بانک"),
]


async def _load_vips():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id, expires_at FROM vip_users WHERE expires_at > %s", (time.time(),))
    _vip_expires.clear()
    for r in rows:
        _vip_expires[int(r["user_id"])] = float(r["expires_at"])
    logger.info(f"👑 {len(_vip_expires)} کاربر VIP فعال بارگذاری شد")


async def _load_bank_locks():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id, unlock_at FROM bank_locks WHERE unlock_at > %s", (time.time(),))
    _bank_unlock.clear()
    for r in rows:
        _bank_unlock[int(r["user_id"])] = float(r["unlock_at"])


async def _seed_vip_products():
    """افزودن خودکار ۳ محصول VIP (یک‌ماهه ۸۰ ت، سه‌ماهه ۲۲۰ ت، شش‌ماهه ۴۵۰ ت) اگر هنوز ثبت نشده باشند"""
    await _ensure_tables()
    if await _get_setting("vip_seeded") == "1":
        return
    prods = await _fetch("SELECT rewards FROM shop_products")
    existing_days = set()
    for p in prods:
        d = _to_int(_loads(p["rewards"]).get("vip_days"), 0) or 0
        if d:
            existing_days.add(d)
    now_t = time.time()
    for title, price, days, sort, desc in _DEFAULT_VIP_PLANS:
        if days in existing_days:
            continue
        await _exec(
            "INSERT INTO shop_products (title, description, rewards, price_toman, price_stars, active, sort, created_at) "
            "VALUES (%s,%s,%s,%s,0,1,%s,%s)",
            (title, desc, json.dumps({"vip_days": days}, ensure_ascii=False), price, sort, now_t))
    await _set_setting("vip_seeded", "1")
    logger.info("👑 محصولات اشتراک VIP در فروشگاه ثبت شد")


def _clean_hex(v, default: str) -> str:
    s = str(v or "").strip()
    return s if re.fullmatch(r"#[0-9a-fA-F]{6}", s) else default


async def _load_controls_and_design():
    await _ensure_tables()
    raw_c = _loads(await _get_setting("bot_controls", "{}"))
    _controls["disabled_games"] = [k for k in (raw_c.get("disabled_games") or []) if k in GAMES]
    _controls["disabled_sections"] = [k for k in (raw_c.get("disabled_sections") or []) if k in BOT_SECTIONS]
    texts = raw_c.get("texts") if isinstance(raw_c.get("texts"), dict) else {}
    _controls["texts"] = {str(k)[:40]: str(v)[:1000] for k, v in texts.items() if isinstance(v, str)}
    raw_d = _loads(await _get_setting("design", "{}"))
    for k, dv in _DEFAULT_DESIGN.items():
        _design[k] = _clean_hex(raw_d.get(k), dv)
    raw_mc = _loads(await _get_setting("menu_colors", "{}"))
    valid_keys = {k for k, _ in MENU_BUTTONS}
    _menu_colors.clear()
    for key, value in raw_mc.items():
        if not isinstance(value, str):
            continue
        style = _OLD_MENU_COLORS.get(value, value)
        if key in valid_keys and style in MENU_COLORS and style:
            _menu_colors[key] = style
    if _utils and hasattr(_utils, "build_main_menu_kb"):
        _utils.MAIN_MENU_KB = _utils.build_main_menu_kb()


# ═══════════ آیتم‌ها و قیمت‌های بازی (قابل ویرایش از پنل) ═══════════
GAME_ITEM_CATS = ("property", "worker", "item")


def _item_store(cat: str) -> dict:
    return {"property": config.PROPERTIES, "worker": config.WORKERS, "item": config.BLACKMARKET_ITEMS}[cat]


def _apply_item_to_config(cat: str, key: str, data: dict, active: bool):
    """اعمال فوری تغییر آیتم روی config (بدون نیاز به ری‌استارت)"""
    store = _item_store(cat)
    if active:
        store[key] = data
    else:
        store.pop(key, None)


async def _load_game_items():
    """بارگذاری آیتم‌های بازی از دیتابیس و جایگزینی در config (ثبت اولیه از config.py در اولین اجرا)"""
    await _ensure_tables()
    rows = await _fetch("SELECT category, item_key FROM game_items")
    existing = {(r["category"], r["item_key"]) for r in rows}
    # افزودن آیتم‌های جدید config.py که هنوز در دیتابیس نیستند (آیتم حذف‌شده با active=0 دوباره اضافه نمی‌شود)
    for cat in GAME_ITEM_CATS:
        for k, v in _item_store(cat).items():
            if (cat, k) not in existing:
                await _exec("INSERT INTO game_items (category, item_key, data, active, sort) VALUES (%s,%s,%s,1,0)",
                            (cat, k, json.dumps(v, ensure_ascii=False)))
    rows = await _fetch("SELECT category, item_key, data, active FROM game_items")
    stores = {"property": {}, "worker": {}, "item": {}}
    for r in rows:
        if not r["active"]:
            continue
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        if r["category"] in stores and isinstance(d, dict):
            stores[r["category"]][r["item_key"]] = d
    for cat in GAME_ITEM_CATS:
        store = _item_store(cat)
        store.clear()
        store.update(stores[cat])
    logger.info(f"🎮 آیتم‌های بازی بارگذاری شد: ملک {len(stores['property'])} | کارگر {len(stores['worker'])} | بازار سیاه {len(stores['item'])}")


async def _load_game_settings():
    """بارگذاری تنظیمات عمومی قیمت‌ها (حداقل/حداکثر شرط، سود بانک، پایه ارتقای انبار)"""
    global MIN_BET, MAX_BET, WAREHOUSE_UPGRADE_BASE
    raw = _loads(await _get_setting("game_settings", "{}"))
    if not raw:
        return
    MIN_BET = _to_int(raw.get("min_bet"), MIN_BET)
    MAX_BET = _to_int(raw.get("max_bet"), MAX_BET)
    try:
        config.BANK_RATE = float(raw.get("bank_rate", getattr(config, "BANK_RATE", 0.02)))
    except (TypeError, ValueError):
        pass
    WAREHOUSE_UPGRADE_BASE = _to_int(raw.get("warehouse_base"), WAREHOUSE_UPGRADE_BASE)
    for g in GAMES.values():
        g["min_bet"] = MIN_BET
        g["max_bet"] = max(MAX_BET, MIN_BET)


# ═══════════ محصولات ساعتی و آسیب انبار ═══════════
async def _get_timed_expiry(uid: int, key: str) -> float:
    ck = (int(uid), key)
    if ck in _timed_expires:
        return _timed_expires[ck]
    try:
        await _ensure_tables()
        r = await _fetch("SELECT expires_at FROM timed_items WHERE user_id=%s AND item_key=%s", (uid, key), one=True)
        exp = float(r["expires_at"]) if r else 0.0
    except Exception:
        exp = 0.0
    _timed_expires[ck] = exp
    return exp


async def _has_active_timed(uid: int, key: str) -> bool:
    return await _get_timed_expiry(uid, key) > time.time()


async def _activate_timed(uid: int, key: str, hours: int):
    now_t = time.time()
    cur = await _get_timed_expiry(uid, key)
    new_exp = max(now_t, cur) + int(hours) * 3600
    await _ensure_tables()
    await _exec("INSERT INTO timed_items (user_id, item_key, expires_at, hours, created_at) VALUES (%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE expires_at=VALUES(expires_at), hours=hours+VALUES(hours), created_at=VALUES(created_at)",
                (int(uid), key, new_exp, int(hours), now_t))
    _timed_expires[(int(uid), key)] = new_exp
    return new_exp


async def _load_timed_items():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id, item_key, expires_at FROM timed_items WHERE expires_at > %s", (time.time(),))
    _timed_expires.clear()
    for r in rows:
        _timed_expires[(int(r["user_id"]), r["item_key"])] = float(r["expires_at"])


async def _get_warehouse_damage(uid: int) -> int:
    uid = int(uid)
    if uid in _warehouse_dmg:
        return _warehouse_dmg[uid]
    try:
        await _ensure_tables()
        r = await _fetch("SELECT amount FROM warehouse_damage WHERE user_id=%s", (uid,), one=True)
        amt = int(r["amount"]) if r else 0
    except Exception:
        amt = 0
    _warehouse_dmg[uid] = amt
    return amt


async def _add_warehouse_damage(uid: int, amount: int):
    amount = int(amount)
    if amount <= 0:
        return
    await _ensure_tables()
    await _exec("INSERT INTO warehouse_damage (user_id, amount, updated_at) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE amount = amount + VALUES(amount), updated_at=VALUES(updated_at)",
                (int(uid), amount, time.time()))
    _warehouse_dmg[int(uid)] = _warehouse_dmg.get(int(uid), 0) + amount


async def _load_warehouse_damage():
    await _ensure_tables()
    rows = await _fetch("SELECT user_id, amount FROM warehouse_damage WHERE amount > 0")
    _warehouse_dmg.clear()
    for r in rows:
        _warehouse_dmg[int(r["user_id"])] = int(r["amount"])


@_admin
async def admin_vip_list(request, body):
    await _ensure_tables()
    rows = await _fetch("SELECT v.user_id, v.expires_at, v.note, v.updated_at, u.first_name, u.username "
                        "FROM vip_users v LEFT JOIN users u ON u.user_id=v.user_id ORDER BY v.expires_at DESC LIMIT 300")
    now_t = time.time()
    out = []
    for r in rows:
        exp = float(r["expires_at"])
        rem = max(0, math.ceil((exp - now_t) / 86400)) if exp > now_t else 0
        out.append({"user_id": int(r["user_id"]), "name": r["first_name"] or "", "username": r["username"] or "",
                    "expires_at": exp, "days_left": rem, "active": exp > now_t, "note": r["note"] or ""})
    return _json({"ok": True, "vips": out})


@_admin
async def admin_vip_set(request, body):
    uid = _to_int(body.get("user_id"), 0) or 0
    days = _to_int(body.get("days"), 0) or 0
    if uid <= 0:
        return _err("آیدی عددی نامعتبر است")
    if days <= 0 or days > 3650:
        return _err("تعداد روز نامعتبر است")
    u = await _fetch("SELECT first_name FROM users WHERE user_id=%s", (uid,), one=True)
    if not u:
        return _err("کاربری با این آیدی در ربات پیدا نشد", 404)
    note = str(body.get("note") or "")[:255]
    now_t = time.time()
    await _ensure_tables()
    cur_exp = float(_vip_expires.get(uid, 0))
    base = max(now_t, cur_exp) if not body.get("reset") else now_t
    new_exp = base + days * 86400
    await _exec("INSERT INTO vip_users (user_id, expires_at, note, updated_at) VALUES (%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE expires_at=VALUES(expires_at), note=VALUES(note), updated_at=VALUES(updated_at)",
                (uid, new_exp, note, now_t))
    _vip_expires[uid] = new_exp
    await _notify(uid, f"👑 <b>اشتراک VIP شما فعال شد!</b>\n━━━━━━━━━━━━━━━━━━\n"
                       f"⏳ مدت: <b>{days} روز</b> (باقی‌مانده: {vip_days_left(uid)} روز)\n"
                       f"🚀 تا {VIP_LAUNCHER_MAX} عدد از هر وسیله شلیک\n"
                       f"🏭 +{VIP_AMMO_BONUS} ظرفیت مهمات در هر لول انبار\n"
                       f"🏠 +{int(VIP_INCOME_BONUS * 100)}٪ سود ملک و کارگر\n"
                       f"🏦 سود روزانه {int(VIP_BANK_RATE * 100)}٪ بانک")
    logger.warning(f"👑 VIP فعال شد: uid={uid} days={days}")
    return _json({"ok": True, "days_left": vip_days_left(uid)})


@_admin
async def admin_vip_remove(request, body):
    uid = _to_int(body.get("user_id"), 0) or 0
    if uid <= 0:
        return _err("آیدی نامعتبر است")
    await _ensure_tables()
    await _exec("DELETE FROM vip_users WHERE user_id=%s", (uid,))
    _vip_expires.pop(uid, None)
    await _notify(uid, "ℹ️ اشتراک VIP شما توسط مدیریت غیرفعال شد.")
    return _json({"ok": True})


@_admin
async def admin_controls_get(request, body):
    await _load_controls_and_design()
    return _json({
        "ok": True,
        "games": [{"key": k, "name": v["name"], "emoji": v["emoji"], "type": v["type"],
                   "disabled": k in _controls["disabled_games"]} for k, v in GAMES.items()],
        "sections": [{"key": k, "name": v, "disabled": k in _controls["disabled_sections"]}
                     for k, v in BOT_SECTIONS.items()],
        "texts": dict(_controls["texts"]),
    })


@_admin
async def admin_controls_save(request, body):
    dg = [k for k in (body.get("disabled_games") or []) if k in GAMES]
    ds = [k for k in (body.get("disabled_sections") or []) if k in BOT_SECTIONS]
    raw_t = body.get("texts") if isinstance(body.get("texts"), dict) else {}
    texts = {str(k)[:40]: str(v).strip()[:1000] for k, v in raw_t.items() if isinstance(v, str) and str(v).strip()}
    _controls["disabled_games"] = dg
    _controls["disabled_sections"] = ds
    _controls["texts"] = texts
    await _set_setting("bot_controls", json.dumps(_controls, ensure_ascii=False))
    if _utils and hasattr(_utils, "build_main_menu_kb"):
        _utils.MAIN_MENU_KB = _utils.build_main_menu_kb()
    return _json({"ok": True})


@_admin
async def admin_design_get(request, body):
    await _load_controls_and_design()
    return _json({"ok": True, "design": dict(_design), "defaults": dict(_DEFAULT_DESIGN),
                  "menu_colors": dict(_menu_colors),
                  "menu_buttons": [{"key": k, "label": v} for k, v in MENU_BUTTONS],
                  "colors": MENU_COLORS})


@_admin
async def admin_design_save(request, body):
    raw = body.get("design") if isinstance(body.get("design"), dict) else body
    if body.get("reset"):
        new_d = dict(_DEFAULT_DESIGN)
    else:
        new_d = {k: _clean_hex(raw.get(k), dv) for k, dv in _DEFAULT_DESIGN.items()}
    _design.update(new_d)
    await _set_setting("design", json.dumps(_design, ensure_ascii=False))
    # رنگ دکمه‌های منوی اصلی بات
    raw_mc = body.get("menu_colors") if isinstance(body.get("menu_colors"), dict) else None
    if body.get("reset"):
        _menu_colors.clear()
        await _set_setting("menu_colors", "{}")
    elif raw_mc is not None:
        valid_keys = {k for k, _ in MENU_BUTTONS}
        new_mc = {k: v for k, v in raw_mc.items() if k in valid_keys and v in MENU_COLORS and v}
        _menu_colors.clear()
        _menu_colors.update(new_mc)
        await _set_setting("menu_colors", json.dumps(_menu_colors, ensure_ascii=False))
    if _utils and hasattr(_utils, "build_main_menu_kb"):
        _utils.MAIN_MENU_KB = _utils.build_main_menu_kb()
    return _json({"ok": True, "design": dict(_design), "menu_colors": dict(_menu_colors)})


@_admin
async def admin_gameitems_list(request, body):
    await _load_game_items()
    rows = await _fetch("SELECT category, item_key, data, active, sort FROM game_items ORDER BY sort, item_key")
    out = {"property": [], "worker": [], "item": []}
    for r in rows:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        d["_key"] = r["item_key"]
        d["_active"] = bool(r["active"])
        d["_sort"] = int(r["sort"] or 0)
        out[r["category"]].append(d)
    return _json({"ok": True, "items": out})


@_admin
async def admin_gameitems_save(request, body):
    cat = str(body.get("category") or "")
    key = str(body.get("key") or "").strip()
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if cat not in GAME_ITEM_CATS:
        return _err("دسته نامعتبر است")
    if not re.fullmatch(r"[a-zA-Z0-9_]{2,64}", key):
        return _err("کلید آیتم باید حروف/عدد/آندرلاین انگلیسی باشد (۲ تا ۶۴ کاراکتر)")
    await _ensure_tables()
    existing = await _fetch("SELECT data FROM game_items WHERE category=%s AND item_key=%s", (cat, key), one=True)
    base = json.loads(existing["data"]) if existing else {}
    name = str(data.get("name") or base.get("name") or "").strip()[:100]
    if not name:
        return _err("نام آیتم را وارد کن")
    emoji = str(data.get("emoji") or base.get("emoji") or "•").strip()[:16]
    price = _to_int(data.get("price", base.get("price", 0)), 0) or 0
    if price < 0 or price > 10 ** 15:
        return _err("قیمت نامعتبر است")
    merged = dict(base)
    merged.update({"name": name, "emoji": emoji, "price": price})
    if cat in ("property", "worker"):
        income = _to_int(data.get("income", base.get("income", 0)), 0) or 0
        if income < 0 or income > 10 ** 15:
            return _err("درآمد نامعتبر است")
        merged["income"] = income
    else:
        itype = str(data.get("type") or base.get("type") or "projectile")
        if itype not in ("launcher", "projectile", "defense", "timed"):
            return _err("نوع آیتم نامعتبر است")
        merged["type"] = itype
        if itype == "timed":
            merged["timed_kind"] = str(data.get("timed_kind") or base.get("timed_kind") or "").strip()[:32]
        elif itype == "projectile":
            try:
                dmg = float(data.get("damage", base.get("damage", 0)))
            except (TypeError, ValueError):
                return _err("درصد تخریب نامعتبر است")
            if dmg < 0 or dmg > 1:
                return _err("درصد تخریب باید بین ۰ تا ۱ باشد (مثلاً 0.2 = ۲۰٪)")
            merged["damage"] = dmg
            if data.get("command"):
                merged["command"] = str(data["command"])[:100]
            merged["defense_type"] = str(data.get("defense_type") or base.get("defense_type") or "") or None
        elif itype == "defense":
            try:
                dc = float(data.get("defense_chance", base.get("defense_chance", 0)))
            except (TypeError, ValueError):
                return _err("احتمال دفاع نامعتبر است")
            if dc < 0 or dc > 1:
                return _err("احتمال دفاع باید بین ۰ تا ۱ باشد")
            merged["defense_chance"] = dc
            merged["defends_against"] = str(data.get("defends_against") or base.get("defends_against") or "") or None
        elif itype == "launcher":
            launches = data.get("launches", base.get("launches", []))
            if isinstance(launches, str):
                launches = [x.strip() for x in launches.split(",") if x.strip()]
            if not isinstance(launches, list):
                return _err("لیست مهمات نامعتبر است")
            valid_proj = {k for k, v in _bm_items().items() if v.get("type") == "projectile"}
            merged["launches"] = [str(x) for x in launches if str(x) in valid_proj]
    sort = _to_int(body.get("sort", 0), 0) or 0
    await _exec("INSERT INTO game_items (category, item_key, data, active, sort) VALUES (%s,%s,%s,1,%s) "
                "ON DUPLICATE KEY UPDATE data=VALUES(data), active=1, sort=VALUES(sort)",
                (cat, key, json.dumps(merged, ensure_ascii=False), sort))
    _apply_item_to_config(cat, key, merged, True)
    logger.warning(f"🛠 آیتم بازی ذخیره شد: {cat}:{key} price={price}")
    return _json({"ok": True})


@_admin
async def admin_gameitems_toggle(request, body):
    cat = str(body.get("category") or "")
    key = str(body.get("key") or "")
    if cat not in GAME_ITEM_CATS or not key:
        return _err("آیتم نامعتبر است")
    await _ensure_tables()
    n = await _exec("UPDATE game_items SET active = 1 - active WHERE category=%s AND item_key=%s", (cat, key))
    if not n:
        return _err("آیتم پیدا نشد", 404)
    r = await _fetch("SELECT data, active FROM game_items WHERE category=%s AND item_key=%s", (cat, key), one=True)
    if r:
        _apply_item_to_config(cat, key, json.loads(r["data"]), bool(r["active"]))
    return _json({"ok": True})


@_admin
async def admin_gamesettings_get(request, body):
    return _json({"ok": True, "settings": {
        "min_bet": MIN_BET, "max_bet": MAX_BET,
        "bank_rate": float(getattr(config, "BANK_RATE", 0.02)),
        "warehouse_base": WAREHOUSE_UPGRADE_BASE,
    }})


@_admin
async def admin_gamesettings_save(request, body):
    global MIN_BET, MAX_BET, WAREHOUSE_UPGRADE_BASE
    s = body.get("settings") if isinstance(body.get("settings"), dict) else body
    min_bet = _to_int(s.get("min_bet"), MIN_BET)
    max_bet = _to_int(s.get("max_bet"), MAX_BET)
    wh_base = _to_int(s.get("warehouse_base"), WAREHOUSE_UPGRADE_BASE)
    try:
        bank_rate = float(s.get("bank_rate", getattr(config, "BANK_RATE", 0.02)))
    except (TypeError, ValueError):
        return _err("سود بانک نامعتبر است")
    if min_bet is None or min_bet < 0 or max_bet is None or max_bet < min_bet:
        return _err("حداقل/حداکثر شرط نامعتبر است")
    if bank_rate < 0 or bank_rate > 1:
        return _err("سود بانک باید بین ۰ تا ۱ باشد (مثلاً 0.02 = ۲٪)")
    if wh_base is None or wh_base <= 0:
        return _err("مبلغ پایه ارتقای انبار نامعتبر است")
    MIN_BET, MAX_BET = min_bet, max_bet
    config.BANK_RATE = bank_rate
    WAREHOUSE_UPGRADE_BASE = wh_base
    for g in GAMES.values():
        g["min_bet"] = MIN_BET
        g["max_bet"] = max(MAX_BET, MIN_BET)
    await _set_setting("game_settings", json.dumps({
        "min_bet": MIN_BET, "max_bet": MAX_BET, "bank_rate": bank_rate, "warehouse_base": wh_base
    }, ensure_ascii=False))
    logger.warning(f"🛠 تنظیمات بازی ذخیره شد: min={MIN_BET} max={MAX_BET} bank={bank_rate} wh={wh_base}")
    return _json({"ok": True})


@_admin
async def admin_bot_toggle(request, body):
    """خاموش/روشن کردن بات از پنل مدیریت"""
    global _bot_off
    if isinstance(body.get("off"), bool):
        _bot_off = body["off"]
    else:
        _bot_off = not _bot_off
    logger.warning(f"🤖 بات {'🔴 خاموش' if _bot_off else '🟢 روشن'} شد (از پنل مدیریت)")
    for admin_id in _owner_ids():
        await _notify(admin_id, f"🤖 وضعیت ربات تغییر کرد:\n{'🔴 <b>خاموش</b> — ربات به جز ادمین‌ها جواب نمی‌دهد' if _bot_off else '🟢 <b>روشن</b>'}")
    return _json({"ok": True, "off": _bot_off})


@_admin
async def admin_ban(request, body):
    uid = _to_int(body.get("user_id"), 0)
    if not uid:
        return _err("آیدی نامعتبر است")
    if uid in _owner_ids():
        return _err("این کاربر مالک یا ادمین ربات است — اول از تب «ادمین‌ها» حذفش کن")
    if not await _fetch("SELECT user_id FROM users WHERE user_id=%s", (uid,), one=True):
        return _err("کاربر پیدا نشد", 404)
    await _ensure_tables()
    await _exec("INSERT INTO banned_users (user_id, reason, banned_at) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE reason=VALUES(reason), banned_at=VALUES(banned_at)",
                (uid, str(body.get("reason") or "")[:255], time.time()))
    _banned.add(uid)
    await _kick_from_games(uid)
    await _notify(uid, "🚫 شما از ربات محروم شدید.")
    logger.warning(f"🚫 ادمین کاربر {uid} را بن کرد")
    return _json({"ok": True, "user": await _user_detail(uid)})


@_admin
async def admin_unban(request, body):
    uid = _to_int(body.get("user_id"), 0)
    await _ensure_tables()
    await _exec("DELETE FROM banned_users WHERE user_id=%s", (uid,))
    _banned.discard(uid)
    await _notify(uid, "✅ محرومیت شما برداشته شد. خوش برگشتی!")
    return _json({"ok": True, "user": await _user_detail(uid)})


# ═══════════ جوین اجباری (رفع باگ مالکیت پیام) ═══════════
async def verify_membership_owned(update, context) -> bool:
    """مثل utils.verify_membership ولی پیام جوین به نام همان کاربر ثبت می‌شود و نتیجه مثبت کش می‌شود"""
    user = update.effective_user
    if not user:
        return False
    is_joined, missing = await _utils.check_membership_quiet(context.bot, user.id)
    if is_joined:
        return True
    text, kb = _utils.get_join_text(missing), _utils.get_join_keyboard()
    q = update.callback_query
    m = None
    if q:
        await _utils.safe_answer(q, "❌ هنوز عضو نشدی!", show_alert=True)
        if not _not_owner(q):
            m = await _utils.safe_edit(q, text, kb)
        if m is None:
            try:
                m = await q.from_user.send_message(text, parse_mode="HTML", reply_markup=kb)
            except Exception:
                m = None
    elif update.effective_message:
        try:
            m = await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logger.warning(f"ارسال پیام جوین ناموفق: {e}")
    if m:
        _utils.remember_owner(m, user.id)
    return False


verify_membership_owned._zar = True


async def _h_check_membership(update, context):
    """دکمه «عضو شدم»: فقط صاحب پیام جوین منو را می‌بیند؛ بقیه فقط نتیجه‌ی عضویت خودشان را"""
    q = update.callback_query
    if not q.message or not _utils:
        return
    owners = _utils.menu_owners.get((q.message.chat_id, q.message.message_id))
    if owners is not None and q.from_user.id in owners:
        return  # صاحب پیام → هندلر اصلی bot.py
    is_joined, missing = await _utils.check_membership_force(context.bot, q.from_user.id)
    if is_joined:
        await _utils.safe_answer(q, "✅ عضویتت تأیید شد!\nبرای باز شدن منوی خودت /menu را بفرست.", show_alert=True)
    else:
        await _utils.safe_answer(q, "❌ هنوز عضو نشدی:\n" + "\n".join(f"• {x}" for x in missing), show_alert=True)
    raise _stop()


# ═══════════ لیدربورد (۵ نفر اول + رتبه خودت) ═══════════
async def _leaderboard_text(uid: int) -> str:
    excl, args = "", ()
    hidden = set(_banned) | set(_owner_ids())      # بن‌شده‌ها و ادمین‌ها (پول بی‌نهایت) در رتبه‌بندی نیستند
    if hidden:
        ids = list(hidden)[:2000]
        excl = f" WHERE user_id NOT IN ({','.join(['%s'] * len(ids))})"
        args = tuple(ids)
    top = await _fetch(f"SELECT user_id, first_name, balance + bank_balance AS w FROM users{excl} "
                       "ORDER BY w DESC LIMIT 5", args)
    me = await _fetch("SELECT balance + bank_balance AS w FROM users WHERE user_id=%s", (uid,), one=True)
    my_w = int(me["w"] or 0) if me else 0
    where = "WHERE balance + bank_balance > %s" + (excl.replace(" WHERE", " AND") if excl else "")
    r = await _fetch(f"SELECT COUNT(*) AS c FROM users {where}", (my_w, *args), one=True)
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    lines = [f"{medals[i]} {_esc((row['first_name'] or 'بی‌نام')[:20])}{' 👈' if int(row['user_id']) == uid else ''}"
             f" — <b>{_fmt(row['w'])}</b>" for i, row in enumerate(top)]
    return ("🏆 <b>ثروتمندترین‌های زرکوین</b>\n━━━━━━━━━━━━━━━━━━\n" + ("\n".join(lines) or "—")
            + f"\n━━━━━━━━━━━━━━━━━━\n👤 رتبه‌ی تو: <b>{_fmt(int(r['c']) + 1)}</b>\n💰 ثروت تو: <b>{_fmt(my_w)}</b>"
            "\n<i>(ثروت = موجودی + بانک)</i>")


async def _h_lb_cb(update, context):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    q = update.callback_query
    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()
    if not await _utils.verify_membership(update, context):
        raise _stop()
    text = await _leaderboard_text(q.from_user.id)
    await _utils.safe_answer(q)
    m = await _utils.safe_edit(q, text, M([[B("🔄 بروزرسانی", callback_data="lb:menu")],
                                           [B("🔙 بازگشت", callback_data="menu:main")]]))
    if m:
        _utils.remember_owner(m, q.from_user.id)
    raise _stop()


# ═══════════ فروشگاه: منو و ورود از پیوی ═══════════
async def _shop_menu_content():
    from telegram import InlineKeyboardButton as B
    prods = await _shop_products()
    intro = _ctrl_text("shop_text", "")
    intro_line = f"{_esc(intro)}\n\n" if intro else ""
    if prods:
        text = ("💎 <b>خرید کوین، لول و VIP</b>\n━━━━━━━━━━━━━━━━━━\n" + intro_line
                + "\n".join(f"• <b>{_esc(p['title'])}</b> — {_price_line(p)}" for p in prods)
                + "\n\n👇 محصول مورد نظر را انتخاب کن:")
        rows = [[B(f"💎 {p['title'][:40]}", callback_data=f"shop:p:{p['id']}")] for p in prods]
    else:
        text = "💎 <b>خرید کوین و لول</b>\n━━━━━━━━━━━━━━━━━━\n😔 فعلاً محصولی برای فروش موجود نیست."
        rows = []
    rows.append([B("🔙 بازگشت", callback_data="menu:main")])
    return text, rows


async def _h_start_shop(update, context):
    """/start shop در پیوی → مستقیم فروشگاه"""
    if not context.args or context.args[0].lower() != "shop":
        return
    from telegram import InlineKeyboardMarkup as M
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    await db.ensure_user(update.effective_user)
    text, rows = await _shop_menu_content()
    m = await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=M(rows))
    if _utils:
        _utils.remember_owner(m, update.effective_user.id)
    raise _stop()


# ═══════════ سرور ═══════════
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; "
        "img-src 'self' data: https:; connect-src 'self'")


@web.middleware
async def _security_mw(request: web.Request, handler):
    resp = web.Response(status=204) if request.method == "OPTIONS" else await handler(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith(("/api/", "/admin")):
        resp.headers["Cache-Control"] = "no-store"
    if request.path.startswith("/admin"):
        resp.headers["X-Frame-Options"] = "DENY"
    if not request.path.startswith("/api/"):
        resp.headers["Content-Security-Policy"] = _CSP
    return resp


async def handle_index(request):
    try:
        html_txt = MINIAPP_HTML.read_text(encoding="utf-8")
    except FileNotFoundError:
        return web.Response(text="miniapp.html not found", status=500)
    resp = web.Response(text=html_txt, content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})
    # اگر کاربر با توکن مستقیم یا init_data در query وارد شده، همان ابتدا کوکی نشست ست کن
    uid = validate_browser_token(request.query.get("token") or "")
    if not uid and request.query.get("init_data"):
        tg = validate_init_data(request.query.get("init_data") or "")
        uid = int(tg["id"]) if tg and tg.get("id") else None
    if uid:
        _set_user_cookie(request, resp, uid)
    return resp


async def handle_health(request):
    return _json({"ok": True, "redis": _redis_on(), "games": len(_active_games), "queue": len(_waiting)})


def create_app() -> web.Application:
    app = web.Application(middlewares=[_security_mw], client_max_size=128 * 1024)
    for path in ("/", "/miniapp", "/webapp", "/casino", "/app"):
        app.router.add_get(path, handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/admin", admin_page)
    app.router.add_get("/admin/", admin_page)
    app.router.add_post("/admin/api/login", admin_login)
    app.router.add_post("/admin/api/logout", admin_logout)
    admin_routes = {
        "stats": admin_stats, "search": admin_search, "user": admin_user, "adjust": admin_adjust,
        "gifts/list": admin_gifts_list, "gifts/create": admin_gifts_create,
        "gifts/toggle": admin_gifts_toggle, "gifts/delete": admin_gifts_delete,
        "shop/products": admin_shop_products, "shop/save": admin_shop_save, "shop/toggle": admin_shop_toggle,
        "shop/delete": admin_shop_delete, "shop/orders": admin_shop_orders, "shop/approve": admin_shop_approve,
        "shop/reject": admin_shop_reject, "shop/settings": admin_shop_settings,
        "ban": admin_ban, "unban": admin_unban, "bot/toggle": admin_bot_toggle,
        "admins/list": admin_admins_list, "admins/add": admin_admins_add, "admins/remove": admin_admins_remove,
        "vip/list": admin_vip_list, "vip/set": admin_vip_set, "vip/remove": admin_vip_remove,
        "controls/get": admin_controls_get, "controls/save": admin_controls_save,
        "design/get": admin_design_get, "design/save": admin_design_save,
        "gameitems/list": admin_gameitems_list, "gameitems/save": admin_gameitems_save,
        "gameitems/toggle": admin_gameitems_toggle, "gameitems/delete": admin_gameitems_delete,
        "gameitems/toshop": admin_gameitems_toshop, "db/info": admin_db_info,
        "gamesettings/get": admin_gamesettings_get, "gamesettings/save": admin_gamesettings_save,
    }
    for p, h in admin_routes.items():
        app.router.add_post(f"/admin/api/{p}", h)
    app.router.add_get("/admin/receipt/{oid}", admin_receipt)
    app.router.add_get("/admin/db/export", admin_db_export)     # دانلود فایل دیتابیس
    app.router.add_post("/admin/db/import", admin_db_import)    # وارد کردن فایل دیتابیس
    routes = {
        "/api/me": api_me, "/api/balance": api_balance, "/api/solo/state": api_solo_state,
        "/api/solo/mines/start": api_mines_start, "/api/solo/mines/reveal": api_mines_reveal,
        "/api/solo/mines/cashout": api_mines_cashout, "/api/solo/hilo/start": api_hilo_start,
        "/api/solo/hilo/guess": api_hilo_guess, "/api/solo/hilo/cashout": api_hilo_cashout,
        "/api/match/join": api_match_join, "/api/match/cancel": api_match_cancel,
        "/api/match/status": api_match_status, "/api/game/state": api_game_state,
        "/api/game/action": api_game_action, "/api/game/leave": api_game_leave,
    }
    for p, h in routes.items():
        app.router.add_post(p, h)
    app.router.add_post("/api/solo/{game}", api_solo_instant)  # چرخ، موشک، سکه، کارت، رولت، پنالتی
    return app


_runner: web.AppRunner | None = None
_sweeper_task: asyncio.Task | None = None


def _find_tg_app():
    """پیدا کردن Application تلگرام از فریم‌های فراخوانی (برای ثبت خودکار هندلرها)"""
    import sys
    frame = sys._getframe(1)
    while frame is not None:
        for v in frame.f_locals.values():
            if v is not None and hasattr(v, "add_handler") and hasattr(v, "handlers") and hasattr(v, "bot"):
                return v
        frame = frame.f_back
    return None


async def start_webapp(*args, **kwargs):
    global _runner, _sweeper_task
    if _runner is not None:
        return _runner
    # ثبت خودکار هندلرهای ربات (انبار، بانک، فروشگاه و...) اگر bot.py خودش setup_bot را صدا نزده باشد
    try:
        tg_app = _find_tg_app()
        if tg_app is not None and id(tg_app) not in _setup_apps:
            logger.info("🤖 setup_bot به‌صورت خودکار روی Application ربات اعمال شد")
            setup_bot(tg_app)
            await _ensure_tables()
            await _load_bans()
            await _load_admins()
            await _sync_admin_money_safe()
            await _load_vips()
            await _load_bank_locks()
            await _load_controls_and_design()
            await _seed_vip_products()
            await _load_game_items()
            await _load_game_settings()
            await _load_timed_items()
            await _load_warehouse_damage()
    except Exception:
        logger.exception("setup_bot خودکار ناموفق")
    try:
        if not _redis_on():
            await redis_client.init_redis()
    except Exception as e:
        logger.warning(f"⚠️ init_redis ناموفق: {e}")
    port = int(kwargs.get("port") or os.environ.get("PORT") or getattr(config, "WEBAPP_PORT", 8080))
    runner = web.AppRunner(create_app(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, kwargs.get("host") or "0.0.0.0", port).start()
    except OSError as e:
        await runner.cleanup()
        logger.error(f"❌ پورت {port} آزاد نیست (احتمالاً سرور قبلاً بالا آمده): {e}")
        if _sweeper_task is None:
            _sweeper_task = asyncio.create_task(_sweeper())
        return None
    _runner = runner
    _sweeper_task = asyncio.create_task(_sweeper())
    if ADMIN_PASSWORD == "admin":
        logger.warning("⚠️ رمز پنل مدیریت پیش‌فرض (admin) است — متغیر ADMIN_PASSWORD را تنظیم کن!")
    logger.info(f"🎲 مینی‌اپ و پنل مدیریت روی پورت {port} اجرا شد (Redis: {'✅' if _redis_on() else '❌'})")
    return _runner


async def stop_webapp(*args, **kwargs):
    global _runner, _sweeper_task
    if _sweeper_task:
        _sweeper_task.cancel()
        try:
            await _sweeper_task
        except (asyncio.CancelledError, Exception):
            pass
        _sweeper_task = None
    try:
        for uid, w in list(_waiting.items()):
            await _queue_remove(uid)
            await db.add_balance(uid, w["bet"])
        for g in list(_active_games.values()):
            if not g.finished:
                await _settle(g, None, "سرور ری‌استارت شد — پول برگشت داده شد")
        for uid in list(_solo_sessions):
            await _close_solo_session(uid)
    except Exception:
        logger.exception("refund on shutdown failed")
    if _runner is not None:
        try:
            await _runner.cleanup()
        except Exception:
            pass
        _runner = None


# نام‌های جایگزین برای سازگاری با bot.py
start_server = start_webapp_server = run_webapp = init_webapp = start_webapp
stop_server = stop_webapp_server = shutdown_webapp = close_webapp = stop_webapp
build_app = make_app = create_app


def __getattr__(name):
    """هر تابع قدیمی دیگری که bot.py صدا بزند → بی‌اثر (به‌جای کرش)"""
    if name.startswith("__"):
        raise AttributeError(name)

    async def _noop(*a, **k):
        logger.warning(f"webapp.{name} دیگر وجود ندارد — نادیده گرفته شد")
    return _noop


# ═══════════════════════════════════════════════════════════════════
# ═══════════ نسخه‌ی نهایی: آیتم‌ها، ساعت‌ها، حمله و دستورهای شلیک ═══════════
# این بخش توابع قبلی را بازنویسی می‌کند؛ نسخه‌ی آخرِ هر تابع در زمان اجرا استفاده می‌شود.
# ═══════════════════════════════════════════════════════════════════
GAME_ITEM_CATS = ("property", "worker", "item", "auto")   # auto = حمله خودکار (ساعتی)
_LEGACY_CMDS = {"شلیک موشک کروز", "شلیک موشک بالستیک", "شلیک موشک هایپرسونیک", "مادر همه بمب ها", "بمب هسته ای",
                "کمی بکنش", "پهپاد شاهد", "پهباد شاهد", "شلیک پهپاد MQ", "شلیک پهباد MQ"}
_TIMED_DESC = {
    "hitler": "👑 هر حمله به تو با همان سلاح به مهاجم برمی‌گردد (اگر نداشته باشی، از موجودی می‌خرد یا نزدیک‌ترین سلاحت را می‌زند)",
    "shield": f"🛡️ {int(SHIELD_DEFLECT_CHANCE * 100)}٪ حملات به تو کاملاً دفع می‌شود",
}


def _timed_items_list():
    return [(k, v) for k, v in _bm_items().items() if v.get("type") == "timed"]


def _active_timed_kind(uid, kind) -> bool:
    """آیا کاربر محصول ساعتی فعال از نوع kind (hitler / shield) دارد؟"""
    now_t = time.time()
    uid = int(uid)
    for (u, k), exp in list(_timed_expires.items()):
        if u == uid and exp > now_t and _bm_items().get(k, {}).get("timed_kind") == kind:
            return True
    return False


async def _timed_info(uid, key):
    r = await _fetch("SELECT expires_at, hours FROM timed_items WHERE user_id=%s AND item_key=%s", (int(uid), key), one=True)
    if not r:
        return 0.0, 0
    exp = float(r["expires_at"])
    return exp, (int(r["hours"] or 0) if exp > time.time() else 0)   # دوره‌ی تمام‌شده = صفر ساعت


async def _timed_add_cur(cur, uid, key, hours):
    """افزودن ساعت (داخل تراکنش). ساعت‌ها روی زمان انقضای فعلی اضافه می‌شوند."""
    now_t = time.time()
    await cur.execute("SELECT expires_at FROM timed_items WHERE user_id=%s AND item_key=%s FOR UPDATE", (int(uid), key))
    r = await cur.fetchone()
    active = bool(r) and float(r["expires_at"]) > now_t
    new_exp = (float(r["expires_at"]) if active else now_t) + int(hours) * 3600
    # اگر دوره‌ی قبلی تمام شده باشد، «ساعت خریداری‌شده» دوباره از صفر شروع می‌شود
    await cur.execute(
        "INSERT INTO timed_items (user_id, item_key, expires_at, hours, created_at) VALUES (%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE expires_at=VALUES(expires_at), hours=IF(%s=1, hours, 0)+VALUES(hours)",
        (int(uid), key, new_exp, int(hours), now_t, 1 if active else 0))
    _timed_expires[(int(uid), key)] = new_exp
    return int(hours)


async def _timed_sub_cur(cur, uid, key, hours):
    """کم کردن ساعت (داخل تراکنش)"""
    now_t = time.time()
    await cur.execute("SELECT expires_at FROM timed_items WHERE user_id=%s AND item_key=%s FOR UPDATE", (int(uid), key))
    r = await cur.fetchone()
    if not r:
        return 0
    new_exp = max(now_t, float(r["expires_at"]) - int(hours) * 3600)
    await cur.execute("UPDATE timed_items SET expires_at=%s, hours=GREATEST(hours-%s,0) WHERE user_id=%s AND item_key=%s",
                      (new_exp, int(hours), int(uid), key))
    _timed_expires[(int(uid), key)] = new_exp
    return int(hours)


async def _consume_item(uid, key) -> bool:
    """مصرف یک عدد از یک آیتم انبار (هر کجا لازم شد)"""
    n = await _exec("DELETE FROM inventory WHERE user_id=%s AND item_key=%s ORDER BY id LIMIT 1", (int(uid), key))
    return bool(n)


db.consume_item = _consume_item  # فرمانده هیتلر و شلیک‌ها از همین تابع استفاده می‌کنند


# ─── دارایی‌ها: پشتیبانی از ساعت هیتلر / ابر سپر در همه‌ی جایزه‌ها ───
_grant_base = _grant


async def _grant(cur, uid, kind, key, n):
    if kind == "timed":
        if n <= 0 or _bm_items().get(key, {}).get("type") != "timed":
            return 0
        return await _timed_add_cur(cur, uid, key, min(int(n), 10 ** 6))
    if kind == "item" and n > 0 and _bm_items().get(key, {}).get("market") is False:
        # آیتم «فقط فروشگاه»: خریدار پول واقعی داده، پس سقف انبار جلوی تحویل را نمی‌گیرد
        add = min(int(n), 1000)
        for _ in range(add):
            await cur.execute("INSERT INTO inventory (user_id, item_key, purchased_at) VALUES (%s,%s,%s)",
                              (uid, key, _now_iso()))
        return add
    return await _grant_base(cur, uid, kind, key, n)


_kind_label_base = _kind_label


def _kind_label(kind, key):
    if kind == "timed":
        info = _bm_items().get(key, {})
        return f"{info.get('emoji', '⏱')} {info.get('name', key)} (ساعت)"
    return _kind_label_base(kind, key)


_rewards_list_base = _rewards_list


def _rewards_list(rewards):
    out = list(_rewards_list_base(rewards))
    for key, n in ((rewards or {}).get("timed") or {}).items():
        n = _to_int(n, 0) or 0
        if n > 0 and _bm_items().get(key, {}).get("type") == "timed":
            out.append(("timed", key, n))
    return out


_clean_rewards_base = _clean_rewards


def _clean_rewards(raw):
    raw0 = raw if isinstance(raw, dict) else {}
    timed = {}
    for key, n in (raw0.get("timed") or {}).items():
        n = _to_int(n, 0) or 0
        if n <= 0:
            continue
        if _bm_items().get(key, {}).get("type") != "timed":
            return None, f"آیتم ساعتی نامعتبر: {key}"
        timed[key] = min(n, 10 ** 6)
    rest = {k: v for k, v in raw0.items() if k != "timed"}
    rewards, err = _clean_rewards_base(rest)
    if err:
        if timed and err.startswith("حداقل"):
            rewards = {}
        else:
            return None, err
    if timed:
        rewards["timed"] = timed
    if not rewards:
        return None, "حداقل یک مورد تعیین کن"
    return rewards, None


_catalog_base = _catalog


def _catalog():
    c = _catalog_base()
    c["items"] = [i for i in c["items"] if i.get("type") != "timed"]
    c["timed"] = [{"key": k, "name": v.get("name", k), "emoji": v.get("emoji", "⏱"), "price": v.get("price", 0),
                   "type": "timed", "timed_kind": v.get("timed_kind", "")} for k, v in _timed_items_list()]
    return c


_user_detail_base = _user_detail


async def _user_detail(uid):
    d = await _user_detail_base(uid)
    if not d:
        return d
    rows = await _fetch("SELECT item_key, expires_at, hours FROM timed_items WHERE user_id=%s", (int(uid),))
    now_t = time.time()
    d["timed"] = []
    for r in rows:
        info = _bm_items().get(r["item_key"], {})
        if info.get("type") != "timed":
            continue
        exp = float(r["expires_at"])
        d["timed"].append({"key": r["item_key"], "name": info.get("name", r["item_key"]), "emoji": info.get("emoji", "⏱"),
                           "active": exp > now_t, "hours_left": round(max(0.0, exp - now_t) / 3600, 2),
                           "hours_bought": int(r["hours"] or 0) if exp > now_t else 0})
    return d


_admin_adjust_base = admin_adjust


@_admin
async def admin_adjust(request, body):
    if str(body.get("kind") or "") != "timed":
        return await _admin_adjust_base(request)   # نسخه‌ی پایه خودش body را (از کش) می‌خواند
    uid = _to_int(body.get("user_id"), 0) or 0
    key = str(body.get("key") or "")
    hours = _to_int(body.get("amount"), 0) or 0
    if not uid or not hours or abs(hours) > 10 ** 6:
        return _err("مقدار ساعت نامعتبر است")
    if _bm_items().get(key, {}).get("type") != "timed":
        return _err("آیتم ساعتی نامعتبر است")
    if not await _fetch("SELECT user_id FROM users WHERE user_id=%s", (uid,), one=True):
        return _err("کاربر پیدا نشد", 404)
    if hours > 0:
        done = await _tx(lambda cur: _timed_add_cur(cur, uid, key, hours))
    else:
        done = await _tx(lambda cur: _timed_sub_cur(cur, uid, key, -hours))
    _invalidate(uid)
    info = _bm_items()[key]
    msg = f"{info.get('emoji', '⏱')} {info.get('name', key)}: {'+' if hours > 0 else '−'}{_fmt(abs(hours))} ساعت"
    if hours < 0 and not done:
        msg += " (ساعتی برای کم کردن وجود نداشت)"
    return _json({"ok": True, "done": done, "message": msg, "user": await _user_detail(uid)})


@_admin
async def admin_gifts_create(request, body):
    await _ensure_tables()
    code = _norm_code(body.get("code")) or secrets.token_hex(4).upper()
    rewards, err = _clean_rewards(body.get("rewards") or {})
    if err:
        return _err(err)
    max_uses = max(0, _to_int(body.get("max_uses"), 0) or 0)
    min_level = max(0, _to_int(body.get("min_level"), 0) or 0)
    hours = max(0, _to_int(body.get("expires_hours"), 0) or 0)
    expires = time.time() + hours * 3600 if hours else None
    note = str(body.get("note") or "")[:255]
    if await _fetch("SELECT code FROM gift_codes WHERE code=%s", (code,), one=True):
        return _err("این کد قبلاً ساخته شده")
    await _exec("INSERT INTO gift_codes (code, rewards, max_uses, used_count, min_level, expires_at, active, note, created_at) "
                "VALUES (%s,%s,%s,0,%s,%s,1,%s,%s)",
                (code, json.dumps(rewards, ensure_ascii=False), max_uses, min_level, expires, note, time.time()))
    return _json({"ok": True, "code": code})


# ─── آیتم‌ها (ملک / کارگر / بازار سیاه / حمله خودکار) ───
async def _deleted_set() -> set:
    try:
        return set(json.loads(await _get_setting("deleted_items", "[]") or "[]"))
    except Exception:
        return set()


async def _save_deleted(s: set):
    await _set_setting("deleted_items", json.dumps(sorted(s)))


def _apply_item_to_config(cat, key, data, active):
    store = {"property": config.PROPERTIES, "worker": config.WORKERS}.get(cat, config.BLACKMARKET_ITEMS)
    if active:
        store[key] = data
    else:
        store.pop(key, None)


async def _load_game_items():
    """بارگذاری همه آیتم‌ها از دیتابیس؛ آیتم‌های پیش‌فرض config.py فقط یک‌بار (اگر حذف نشده باشند) ثبت می‌شوند"""
    await _ensure_tables()
    rows = await _fetch("SELECT category, item_key FROM game_items")
    keys = {r["item_key"] for r in rows}
    dels = await _deleted_set()
    for cat, store in (("property", config.PROPERTIES), ("worker", config.WORKERS), ("item", config.BLACKMARKET_ITEMS)):
        for k, v in list(store.items()):
            if k in keys or k in dels or not isinstance(v, dict):
                continue
            c = "auto" if v.get("type") == "timed" else cat
            await _exec("INSERT INTO game_items (category, item_key, data, active, sort) VALUES (%s,%s,%s,1,0)",
                        (c, k, json.dumps(v, ensure_ascii=False)))
            keys.add(k)
    rows = await _fetch("SELECT category, item_key, data, active FROM game_items")
    props, workers, bm = {}, {}, {}
    for r in rows:
        if not r["active"]:
            continue
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        if r["category"] == "property":
            props[r["item_key"]] = d
        elif r["category"] == "worker":
            workers[r["item_key"]] = d
        else:
            bm[r["item_key"]] = d
    for store, new in ((config.PROPERTIES, props), (config.WORKERS, workers), (config.BLACKMARKET_ITEMS, bm)):
        store.clear()
        store.update(new)


@_admin
async def admin_gameitems_list(request, body):
    await _load_game_items()
    rows = await _fetch("SELECT category, item_key, data, active, sort FROM game_items ORDER BY sort, item_key")
    out = {"property": [], "worker": [], "item": [], "auto": []}
    for r in rows:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        d["_key"] = r["item_key"]
        d["_active"] = bool(r["active"])
        d["_sort"] = int(r["sort"] or 0)
        if r["category"] in ("property", "worker"):
            out[r["category"]].append(d)
        elif d.get("type") == "timed":
            out["auto"].append(d)
        else:
            out["item"].append(d)
    return _json({"ok": True, "items": out})


@_admin
async def admin_gameitems_save(request, body):
    cat = str(body.get("category") or "")
    key = str(body.get("key") or "").strip()
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if cat not in GAME_ITEM_CATS:
        return _err("دسته نامعتبر است")
    if not re.fullmatch(r"[a-zA-Z0-9_]{2,64}", key):
        return _err("کلید آیتم باید حروف/عدد/آندرلاین انگلیسی باشد (۲ تا ۶۴ کاراکتر)")
    await _ensure_tables()
    existing = await _fetch("SELECT category, data FROM game_items WHERE item_key=%s", (key,), one=True)
    if not existing and len(key) > 40:
        return _err("کلید آیتم جدید حداکثر ۴۰ کاراکتر باشد (محدودیت دکمه‌های تلگرام)")
    shop_cats = ("item", "auto")
    if existing and not (existing["category"] == cat or (existing["category"] in shop_cats and cat in shop_cats)):
        return _err("این کلید قبلاً برای دسته‌ی دیگری استفاده شده")
    base = json.loads(existing["data"]) if existing else {}
    name = str(data.get("name") or base.get("name") or "").strip()[:100]
    if not name:
        return _err("نام آیتم را وارد کن")
    emoji = str(data.get("emoji") or base.get("emoji") or "•").strip()[:16]
    price = _to_int(data.get("price", base.get("price", 0)), 0) or 0
    if price < 0 or price > 10 ** 15:
        return _err("قیمت نامعتبر است")
    merged = dict(base)
    merged.update({"name": name, "emoji": emoji, "price": price})
    mk = data.get("market", base.get("market", True))
    merged["market"] = False if mk in (False, "false", "0", 0) else True

    if cat in ("property", "worker"):
        income = _to_int(data.get("income", base.get("income", 0)), 0) or 0
        if income < 0 or income > 10 ** 15:
            return _err("درآمد نامعتبر است")
        merged["income"] = income
        for f in ("type", "timed_kind", "command", "damage", "launches"):
            merged.pop(f, None)
    elif cat == "auto":
        kind = str(data.get("timed_kind") or base.get("timed_kind") or "").strip()
        if kind not in ("hitler", "shield"):
            return _err("نوع اثر ساعتی باید hitler یا shield باشد")
        place = str(data.get("place") or base.get("place") or ("market" if kind == "shield" else "auto"))
        merged.update({"type": "timed", "timed_kind": kind, "market": True,
                       "place": place if place in ("auto", "market") else "auto"})
        for f in ("damage", "defense_chance", "launches", "command", "defense_type", "defends_against", "income"):
            merged.pop(f, None)
    else:
        itype = str(data.get("type") or base.get("type") or "projectile")
        if itype not in ("launcher", "projectile", "defense"):
            return _err("نوع آیتم نامعتبر است")
        merged["type"] = itype
        merged.pop("timed_kind", None)
        merged.pop("income", None)
        if itype == "projectile":
            try:
                dmg = float(data.get("damage", base.get("damage", 0)))
            except (TypeError, ValueError):
                return _err("درصد تخریب نامعتبر است")
            if dmg < 0 or dmg > 1:
                return _err("درصد تخریب باید بین ۰ تا ۱ باشد (مثلاً 0.2 = ۲۰٪)")
            cmd = str(data.get("command") or base.get("command") or "").strip()[:100]
            if not cmd:
                return _err("دستور شلیک را وارد کن (این دستور در ربات به‌صورت خودکار فعال می‌شود)")
            if (len(cmd) < 3 or cmd.startswith("/") or cmd in _RESERVED_CMDS or cmd.startswith("هدیه زر")
                    or cmd.translate(_FA_DIGITS).replace(",", "").replace("،", "").strip().isdigit()):
                return _err("این متن برای دستور شلیک مناسب نیست (خیلی کوتاه است، فقط عدد است یا با دستورهای اصلی ربات یکی است)")
            for k2, v2 in _bm_items().items():
                if k2 != key and v2.get("type") == "projectile" and v2.get("command") == cmd:
                    return _err("این دستور شلیک قبلاً برای آیتم دیگری ثبت شده")
            merged.update({"damage": dmg, "command": cmd,
                           "defense_type": str(data.get("defense_type") or base.get("defense_type") or "") or None})
            merged.pop("launches", None)
            merged.pop("defense_chance", None)
            merged.pop("defends_against", None)
        elif itype == "defense":
            try:
                dc = float(data.get("defense_chance", base.get("defense_chance", 0)))
            except (TypeError, ValueError):
                return _err("احتمال دفاع نامعتبر است")
            if dc < 0 or dc > 1:
                return _err("احتمال دفاع باید بین ۰ تا ۱ باشد")
            merged.update({"defense_chance": dc,
                           "defends_against": str(data.get("defends_against") or base.get("defends_against") or "") or None})
            for f in ("damage", "command", "launches", "defense_type"):
                merged.pop(f, None)
        else:
            launches = data.get("launches", base.get("launches", []))
            if isinstance(launches, str):
                launches = [x.strip() for x in launches.split(",") if x.strip()]
            if not isinstance(launches, list):
                return _err("لیست مهمات نامعتبر است")
            valid_proj = {k2 for k2, v2 in _bm_items().items() if v2.get("type") == "projectile"} | {
                k2 for k2 in [key]}
            merged["launches"] = [str(x) for x in launches if str(x) in valid_proj]
            for f in ("damage", "command", "defense_type", "defense_chance", "defends_against"):
                merged.pop(f, None)

    sort = _to_int(body.get("sort", 0), 0) or 0
    if existing:
        await _exec("DELETE FROM game_items WHERE item_key=%s", (key,))
    await _exec("INSERT INTO game_items (category, item_key, data, active, sort) VALUES (%s,%s,%s,1,%s)",
                (cat, key, json.dumps(merged, ensure_ascii=False), sort))
    dels = await _deleted_set()
    if key in dels:
        dels.discard(key)
        await _save_deleted(dels)
    _apply_item_to_config(cat, key, merged, True)
    logger.warning(f"🛠 آیتم ذخیره شد: {cat}:{key}")
    if cat == "item" and merged.get("type") == "projectile":
        # مهمات جدید/ویرایش‌شده خودکار به وسیله‌های شلیکِ انتخاب‌شده وصل می‌شود تا دستورش همان لحظه کار کند
        if isinstance(data.get("launchers"), list):
            await _link_launchers(key, [str(x) for x in data["launchers"]])
        if not any(v.get("type") == "launcher" and key in (v.get("launches") or []) for v in _bm_items().values()):
            return _json({"ok": True, "warn": "هیچ وسیله‌ی شلیکی برای این مهمات انتخاب نشده؛ تا وقتی انتخاب نکنی قابل شلیک نیست"})
    return _json({"ok": True})


@_admin
async def admin_gameitems_delete(request, body):
    """حذف کامل آیتم از همه‌جا: کاتالوگ، فروشگاه، کد هدیه و (با purge) دارایی کاربران"""
    key = str(body.get("key") or "").strip()
    purge = body.get("purge", True) is not False
    await _ensure_tables()
    row = await _fetch("SELECT category, data FROM game_items WHERE item_key=%s", (key,), one=True)
    if not row:
        return _err("آیتم پیدا نشد", 404)
    cat = row["category"]
    try:
        d = json.loads(row["data"])
    except Exception:
        d = {}
    await _exec("DELETE FROM game_items WHERE item_key=%s", (key,))
    if cat == "property":
        config.PROPERTIES.pop(key, None)
    elif cat == "worker":
        config.WORKERS.pop(key, None)
    else:
        config.BLACKMARKET_ITEMS.pop(key, None)
    stats = {"users": 0, "shop": 0, "gifts": 0}
    if purge:
        if cat in ("property", "worker"):
            stats["users"] = await _exec("DELETE FROM assets WHERE asset_key=%s AND asset_type=%s", (key, cat))
            field = "properties" if cat == "property" else "workers"
        else:
            stats["users"] = await _exec("DELETE FROM inventory WHERE item_key=%s", (key,))
            await _exec("DELETE FROM timed_items WHERE item_key=%s", (key,))
            for k in list(_timed_expires):
                if k[1] == key:
                    _timed_expires.pop(k, None)
            field = "timed" if d.get("type") == "timed" else "items"
        stats["shop"] = await _strip_rewards("shop_products", "id", field, key)
        stats["gifts"] = await _strip_rewards("gift_codes", "code", field, key)
    dels = await _deleted_set()
    dels.add(key)
    await _save_deleted(dels)
    logger.warning(f"🗑 آیتم حذف شد: {cat}:{key} stats={stats}")
    return _json({"ok": True, "stats": stats})


async def _strip_rewards(table, pk, field, key) -> int:
    rows = await _fetch(f"SELECT {pk} AS pk, rewards FROM {table}")
    n = 0
    for r in rows:
        rw = _loads(r["rewards"])
        sub = rw.get(field)
        if isinstance(sub, dict) and key in sub:
            sub.pop(key, None)
            if not sub:
                rw.pop(field, None)
            if table == "shop_products" and not rw:
                await _exec("UPDATE shop_products SET active=0 WHERE id=%s", (r["pk"],))
            await _exec(f"UPDATE {table} SET rewards=%s WHERE {pk}=%s", (json.dumps(rw, ensure_ascii=False), r["pk"]))
            n += 1
    return n


# ─── حمله خودکار: منو و خرید ساعتی ───
async def _build_auto_view(uid: int):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    lines = ["⚔️ <b>حمله خودکار</b>", "━━━━━━━━━━━━━━━━━━"]
    intro = _ctrl_text("auto_text", "")
    if intro:
        lines += [_esc(intro), ""]
    btns = []
    for k, v in _timed_items_list():
        if _timed_place(v) != "auto":
            continue                               # مثل ابر سپر که در بازار سیاه فروخته می‌شود
        exp, bought = await _timed_info(uid, k)
        lines.append(f"{v.get('emoji', '⏱')} <b>{_esc(v.get('name', k))}</b> — ساعتی <b>{_fmt(v.get('price', 0))}</b> زرکوین")
        lines.append(f"   وضعیت: {_timed_status(exp)}")
        lines.append(f"   🕒 مجموع ساعت خریداری‌شده: <b>{_fmt(bought)}</b>")
        desc = _TIMED_DESC.get(v.get("timed_kind"), "")
        if desc:
            lines.append(f"   {desc}")
        lines.append("")
        btns.append([B(f"{v.get('emoji', '⏱')} خرید {v.get('name', k)}", callback_data=f"auto:buy:{k}")])
    if not btns:
        lines.append("📭 فعلاً محصول ساعتی فعالی وجود ندارد.")
    lines.append(f"🔧 در هر حمله {int(WAREHOUSE_DAMAGE_CHANCE * 100)}٪ احتمال آسیب به انبار؛ تعمیر در «🏭 انبار من».")
    btns.append([B("🔙 بازگشت", callback_data="menu:main")])
    return "\n".join(lines), M(btns)


async def _h_auto_cb(update, context):
    q = update.callback_query
    uid = q.from_user.id
    if _not_owner(q):
        await _utils.safe_answer(q, "❌ این منو برای شما نیست!\nبرای منوی خودت /menu را بفرست.", show_alert=True)
        raise _stop()
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    await db.ensure_user(q.from_user)
    if q.data.startswith("auto:buy:"):
        key = q.data.split(":", 2)[2]
        item = _bm_items().get(key, {})
        if item.get("type") != "timed":
            await _utils.safe_answer(q, "❌ این محصول دیگر موجود نیست", show_alert=True)
        else:
            _utils.user_states[uid] = {"action": f"buy_timed:{key}", "t": time.time()}
            await _utils.safe_answer(q)
            m = await _utils.safe_edit(
                q,
                f"⏰ <b>{item.get('emoji', '')} {item.get('name', key)}</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"💰 قیمت هر ساعت: <b>{_fmt(item.get('price', 0))}</b> زرکوین\n\n"
                "🕒 چند ساعت می‌خواهی بخری؟ (بدون محدودیت — فقط عدد را بفرست)",
                _utils.BACK_MAIN_KB)
            if m:
                _utils.remember_owner(m, uid)
    else:
        await _utils.safe_answer(q)
        text, kb = await _build_auto_view(uid)
        m = await _utils.safe_edit(q, text, kb)
        if m:
            _utils.remember_owner(m, uid)
    raise _stop()


async def _h_buy_timed_text(update, context):
    """دریافت تعداد ساعت برای خرید (بدون محدودیت زمانی)"""
    msg = update.effective_message
    if not msg or not msg.text or not update.effective_user or not _utils:
        return
    uid = update.effective_user.id
    action = str((_utils.user_states.get(uid) or {}).get("action", ""))
    if not action.startswith("buy_timed:"):
        return
    key = action.split(":", 1)[1]
    item = _bm_items().get(key, {})
    started = float((_utils.user_states.get(uid) or {}).get("t") or 0)
    _utils.user_states.pop(uid, None)
    if time.time() - started > 300:
        return                                     # درخواست خرید قدیمی است؛ این پیام خرید حساب نمی‌شود
    if item.get("type") != "timed":
        await msg.reply_text("❌ این محصول دیگر موجود نیست.")
        raise _stop()
    hours = _utils.parse_amount(msg.text)
    if not hours or hours < 1 or hours > 10 ** 6:
        await msg.reply_text("❌ تعداد ساعت نامعتبر است (عدد صحیح و مثبت بفرست).")
        raise _stop()
    price = int(item.get("price", 0))
    total = hours * price
    if not await db.deduct_balance(uid, total):
        await msg.reply_text(f"❌ موجودی کافی نیست!\nنیاز به {_fmt(total)} زرکوین داری.")
        raise _stop()
    try:
        await _activate_timed(uid, key, hours)
    except Exception:
        logger.exception("activate timed failed")
        await db.add_balance(uid, total)
        await msg.reply_text("❌ خطا در فعال‌سازی — مبلغ برگشت داده شد.")
        raise _stop()
    exp, bought = await _timed_info(uid, key)
    await msg.reply_text(
        f"✅ <b>{item.get('emoji', '')} {item.get('name', key)}</b> برای <b>{_fmt(hours)} ساعت</b> فعال شد!\n"
        f"💰 پرداخت: {_fmt(total)} زرکوین\n⏳ وضعیت: {_timed_status(exp)}\n"
        f"🕒 مجموع ساعت خریداری‌شده: <b>{_fmt(bought)}</b>",
        parse_mode="HTML")
    raise _stop()


# ─── بازار سیاه: آیتم‌های «فقط فروشگاه» و ساعتی ───
def _market_locked(key: str) -> bool:
    item = _bm_items().get(key, {})
    return item.get("type") != "timed" and item.get("market") is False


_h_bm_guard_base = _h_bm_guard


async def _h_bm_guard(update, context):
    q = update.callback_query
    parts = (q.data or "").split(":")
    key = parts[2] if len(parts) > 2 else ""
    item = _bm_items().get(key, {})
    if not _not_owner(q):
        if item.get("type") == "timed":            # ابر سپر و بقیه‌ی محصولات ساعتی: اول تعداد ساعت پرسیده می‌شود
            if _utils and not await _utils.verify_membership(update, context):
                raise _stop()
            await db.ensure_user(q.from_user)
            await _start_timed_buy(q, q.from_user.id, key)
            raise _stop()
        if item.get("market") is False:
            await _utils.safe_answer(q, "🔒 این آیتم فقط از طریق فروشگاه قابل دریافت است.", show_alert=True)
            raise _stop()
    return await _h_bm_guard_base(update, context)


async def _h_bm_select_guard(update, context):
    q = update.callback_query
    parts = (q.data or "").split(":")
    key = parts[2] if len(parts) > 2 else ""
    item = _bm_items().get(key, {})
    if _not_owner(q):
        return                                     # هندلر اصلی پیام «این منو برای شما نیست» را می‌دهد
    if item.get("type") == "timed":                # صفحه‌ی محصول ساعتی (مثل ابر سپر) در بازار سیاه
        if _utils and not await _utils.verify_membership(update, context):
            raise _stop()
        await db.ensure_user(q.from_user)
        await _utils.safe_answer(q)
        text, kb = await _timed_detail_view(q.from_user.id, key)
        m = await _utils.safe_edit(q, text, kb)
        if m:
            _utils.remember_owner(m, q.from_user.id)
        raise _stop()
    if item.get("market") is False:
        await _utils.safe_answer(q, "🔒 این آیتم فقط از طریق فروشگاه قابل دریافت است.", show_alert=True)
        raise _stop()


def _patch_blackmarket_hide():
    """پنهان کردن آیتم‌های «فقط فروشگاه» و ساعتی از صفحه‌ی بازار سیاه"""
    try:
        import blackmarket as _bm_mod
    except Exception:
        return
    orig = getattr(_bm_mod, "_page_items", None)
    if not orig or getattr(orig, "_zar", False):
        return
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M

    def _page_items_visible(page):
        per = int(getattr(config, "BLACKMARKET_PER_PAGE", 6))
        vis = _bm_visible()
        return vis[page * per:(page + 1) * per]

    def _total_pages_visible():
        per = int(getattr(config, "BLACKMARKET_PER_PAGE", 6))
        return max(1, (len(_bm_visible()) + per - 1) // per)

    _page_items_visible._zar = True
    _bm_mod._page_items = _page_items_visible
    _bm_mod._total_pages = _total_pages_visible
    kb_orig = getattr(_bm_mod, "_menu_kb", None)
    if kb_orig:
        def _menu_kb_timed(*args, **kwargs):
            """برچسب محصولات ساعتی (مثل ابر سپر) در لیست بازار سیاه: «ساعتی + قیمت هر ساعت»"""
            kb = kb_orig(*args, **kwargs)
            rows = []
            for row in kb.inline_keyboard:
                new_row = []
                for btn in row:
                    cd = btn.callback_data or ""
                    v = _bm_items().get(cd.split(":", 2)[2], {}) if cd.startswith("bm:select:") else {}
                    if v.get("type") == "timed":
                        btn = B(f"{v.get('emoji', '⏱')} {v.get('name', '')}\n⏱ ساعتی {_fmt(v.get('price', 0))}",
                                callback_data=cd)
                    new_row.append(btn)
                rows.append(new_row)
            return M(rows)

        _menu_kb_timed._zar = True
        _bm_mod._menu_kb = _menu_kb_timed


# ─── دستورهای شلیک: پویا، بدون ری‌استارت، و همه‌ی حملات از این مسیر ───
async def _h_attack_dynamic(update, context):
    msg = update.effective_message
    if not msg or not msg.text or not update.effective_user:
        return
    text = msg.text.strip()
    cmds = _cmd_map()
    if text not in cmds:
        if text in _LEGACY_CMDS:
            await msg.reply_text("⚠️ این دستور شلیک دیگر فعال نیست. دستور فعلی را در راهنما ببین.")
            raise _stop()
        return
    items = _bm_items()
    proj = cmds[text]
    pinfo = items.get(proj, {})
    pname = f"{pinfo.get('emoji', '')} {pinfo.get('name', proj)}"
    uid = update.effective_user.id
    rep = msg.reply_to_message
    if update.edited_message is not None:
        raise _stop()                              # ویرایشِ یک پیام، شلیک دوباره حساب نمی‌شود
    if _utils and not await _utils.verify_membership(update, context):
        raise _stop()
    await db.ensure_user(update.effective_user)
    if not rep or not rep.from_user:
        await msg.reply_text("🎯 برای شلیک باید روی پیام هدف ریپلای کنی.")
        raise _stop()
    target = rep.from_user
    tgt = target.id
    if target.is_bot:
        await msg.reply_text("🤖 نمی‌توانی به ربات شلیک کنی.")
        raise _stop()
    if tgt == uid:
        await msg.reply_text("😅 نمی‌توانی به خودت شلیک کنی.")
        raise _stop()
    if tgt in _banned:
        await msg.reply_text("🚫 این کاربر از ربات محروم است و نمی‌توان به او حمله کرد.")
        raise _stop()
    launchers = [k for k, v in items.items() if v.get("type") == "launcher" and proj in v.get("launches", [])]
    try:
        await _ensure_tables()
        rows = []
        if launchers:
            ph = ",".join(["%s"] * len(launchers))
            rows = await _fetch(f"SELECT id, item_key, last_used FROM inventory WHERE user_id=%s AND item_key IN ({ph}) "
                                "ORDER BY id", (uid, *launchers))
        proj_count = await _count_items(uid, proj)
    except Exception:
        logger.exception("attack check error")
        await msg.reply_text("❌ خطای داخلی — دوباره تلاش کن.")
        raise _stop()
    if not rows:
        names = "، ".join(f"{items[k].get('emoji', '')} {items[k].get('name', k)}" for k in launchers) or "—"
        places = " / ".join(sorted({_buy_place(k) for k in launchers})) or "💀 بازار سیاه"
        await msg.reply_text(f"🚀 برای شلیک {pname} اول یکی از این وسیله‌ها را تهیه کن ({places}):\n{names}")
        raise _stop()
    if proj_count <= 0:
        await msg.reply_text(f"💥 {pname} نداری! اول از {_buy_place(proj)} تهیه کن.")
        raise _stop()
    now = time.time()
    ready = [r for r in rows if not r["last_used"] or now - float(r["last_used"]) >= LAUNCH_COOLDOWN]
    if not ready:
        wait = min(float(r["last_used"]) + LAUNCH_COOLDOWN for r in rows) - now
        await msg.reply_text(
            f"⏳ <b>وسیله شلیک در حال خنک شدن است</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"⏰ زمان باقی‌مانده: <b>{max(1, math.ceil(wait / 60))} دقیقه</b>\n"
            "💡 با خرید یک وسیله دیگر از بازار سیاه می‌توانی همین الان شلیک کنی.",
            parse_mode="HTML")
        raise _stop()
    row = ready[0]
    async with _ulock(uid):
        if not await _consume_item(uid, proj):
            await msg.reply_text("💥 مهمات کافی نداری.")
            raise _stop()
        await _exec("UPDATE inventory SET last_used=%s WHERE id=%s", (now, row["id"]))
    a_name = _esc(update.effective_user.first_name)
    t_name = _esc(target.first_name)
    if _active_timed_kind(tgt, "shield") and _rng.random() < SHIELD_DEFLECT_CHANCE:
        await msg.reply_text(
            f"🛡️ <b>ابر سپر فعال شد!</b>\n━━━━━━━━━━━━━━━━━━\n🚀 مهاجم: {a_name}\n🎯 هدف: {t_name}\n"
            f"💥 حمله با {pname} دفع شد و هیچ خسارتی وارد نشد!", parse_mode="HTML")
        await _maybe_hitler(target, update.effective_user, proj, msg, context)
        raise _stop()
    dtype = pinfo.get("defense_type")
    if dtype:
        for dk, dv in items.items():
            if (dv.get("type") == "defense" and dv.get("defends_against") == dtype
                    and await _count_items(tgt, dk) > 0 and _rng.random() < float(dv.get("defense_chance", 0))):
                await msg.reply_text(f"🛡️ <b>حمله دفع شد!</b>\n{dv.get('emoji', '')} {dv.get('name', dk)} "
                                     f"{t_name} را محافظت کرد.", parse_mode="HTML")
                await _maybe_hitler(target, update.effective_user, proj, msg, context)
                raise _stop()
    pct = float(pinfo.get("damage", 0))
    total = await apply_damage_split(tgt, pct)
    d = _last_damage.pop(tgt, None) if total > 0 else None
    head = (f"{pinfo.get('emoji', '💥')} <b>حمله موفق!</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"🎯 مهاجم: {a_name}\n🎯 هدف: {t_name}\n🚀 سلاح: {pname}\n💥 درصد تخریب: {int(pct * 100)}%\n")
    if d and d.get("total", 0) > 0:
        report = _damage_report(d)
        await msg.reply_text(head + f"💰 خسارت مالی: <b>{_fmt(d['total'])}</b>\n\n🏚 <b>جزئیات:</b>\n{report}",
                             parse_mode="HTML")
        if d.get("assets"):
            try:
                await context.bot.send_message(tgt, f"🏚 <b>در حمله {a_name} این موارد از دست رفت:</b>\n{report}",
                                               parse_mode="HTML")
            except Exception:
                pass
    else:
        await msg.reply_text(head + "\n😶 هدف هیچ ثروتی نداشت که تخریب شود.", parse_mode="HTML")
    await _maybe_hitler(target, update.effective_user, proj, msg, context)
    raise _stop()


# ═══════════════════════════════════════════════════════════════════
# ═══════════ آیتم‌های فروشگاهی، ابر سپر در بازار سیاه، حمله خودکار و پایان زمان ═══════════
# ═══════════════════════════════════════════════════════════════════
PREMIUM_SHOP_DEFAULTS = (("nuclear_bomb", 50_000), ("mc130_transport", 60_000))   # (کلید آیتم، قیمت به تومان)
_last_timed_sweep = 0.0
_premium_checked = False


def _timed_place(v) -> str:
    """محل فروش محصول ساعتی: market = بازار سیاه | auto = منوی «حمله خودکار»"""
    v = v or {}
    if v.get("place") in ("auto", "market"):
        return v["place"]
    return "market" if v.get("timed_kind") == "shield" else "auto"


def _bm_visible() -> list:
    """آیتم‌هایی که در بازار سیاه دیده می‌شوند («فقط فروشگاه»‌ها و ساعتی‌های منوی حمله خودکار پنهان‌اند)"""
    out = []
    for k, v in _bm_items().items():
        if v.get("type") == "timed":
            if _timed_place(v) == "market":
                out.append((k, v))
        elif v.get("market") is not False:
            out.append((k, v))
    return out


def _buy_place(key: str) -> str:
    return "💎 فروشگاه" if _bm_items().get(key, {}).get("market") is False else "💀 بازار سیاه"


def _who(user) -> str:
    uname = f" (@{_esc(user.username)})" if getattr(user, "username", None) else ""
    return f'<a href="tg://user?id={int(user.id)}">{_esc(user.first_name)}</a>{uname} — آیدی <code>{int(user.id)}</code>'


async def _say(msg, context, text: str):
    try:
        await msg.reply_text(text, parse_mode="HTML")
    except Exception:
        try:
            await context.bot.send_message(msg.chat_id, text, parse_mode="HTML")
        except Exception:
            logger.exception("ارسال پیام حمله ناموفق")


# ─── «حذف برای عموم و افزودن به فروشگاه» ───
async def _move_item_to_shop(key: str, price_toman: int, price_stars: int = 0,
                             purge: bool = False, description: str = "") -> dict:
    """بستن خرید عمومی و ساخت محصول در یک تراکنش؛ دارایی قبلی فقط با تأیید جداگانه حذف می‌شود."""
    await _ensure_tables()
    price_toman = int(price_toman or 0)
    price_stars = int(price_stars or 0)
    if price_toman < 0 or not 0 <= price_stars <= 100_000 or (price_toman == 0 and price_stars == 0):
        raise ValueError("قیمت فروشگاه را به تومان یا استارز وارد کن")
    if price_toman > 10 ** 15:
        raise ValueError("قیمت بیش از حد مجاز است")
    description = (description or "").strip()[:500] or (
        "آیتم ویژه؛ پس از تأیید خرید به انبار اضافه می‌شود و قابل استفاده است.")

    async def save(cur):
        await cur.execute("SELECT category, data FROM game_items WHERE item_key=%s FOR UPDATE", (key,))
        row = await cur.fetchone()
        try:
            item = json.loads(row["data"]) if row else None
        except (TypeError, ValueError):
            item = None
        if not isinstance(item, dict) or row["category"] not in ("item", "auto"):
            raise ValueError("این آیتم در بازار سیاه پیدا نشد")
        if item.get("type") == "timed":
            raise ValueError("محصول ساعتی را از بخش محصولات فروشگاه اضافه کن")
        item["market"] = False
        title = f"{item.get('emoji', '')} {item.get('name', key)}".strip()[:64]
        rewards = {"items": {key: 1}}
        await cur.execute("SELECT id, rewards FROM shop_products FOR UPDATE")
        products = await cur.fetchall()
        pid = next((int(p["id"]) for p in products if _loads(p["rewards"]) == rewards), None)
        await cur.execute("UPDATE game_items SET data=%s, active=1 WHERE item_key=%s",
                          (json.dumps(item, ensure_ascii=False), key))
        if pid is None:
            await cur.execute(
                "INSERT INTO shop_products (title, description, rewards, price_toman, price_stars, active, sort, created_at) "
                "VALUES (%s,%s,%s,%s,%s,1,0,%s)",
                (title, description, json.dumps(rewards, ensure_ascii=False), price_toman, price_stars, time.time()))
        else:
            await cur.execute("UPDATE shop_products SET title=%s, description=%s, price_toman=%s, price_stars=%s, active=1 "
                              "WHERE id=%s", (title, description, price_toman, price_stars, pid))
        removed = 0
        if purge:
            await cur.execute("DELETE FROM inventory WHERE item_key=%s", (key,))
            removed = cur.rowcount
        return item, {"removed": int(removed), "updated": pid is not None, "title": title}

    item, result = await _tx(save)
    config.BLACKMARKET_ITEMS[key] = item
    return result


async def _migrate_premium_items():
    """فقط یک‌بار: بمب هسته‌ای و هواپیمای ترابری → حذف از بازار سیاه، افزودن به فروشگاه و پاک شدن از انبار همه"""
    if await _get_setting("premium_shop_v1") == "1":
        return
    for key, toman in PREMIUM_SHOP_DEFAULTS:
        try:
            res = await _move_item_to_shop(key, toman, 0, purge=True)
            logger.warning(f"🛒 {res['title']} به فروشگاه منتقل شد ({toman} تومان) — {res['removed']} عدد از انبار کاربران پاک شد")
        except ValueError as e:
            logger.warning(f"انتقال {key} به فروشگاه انجام نشد: {e}")
    await _set_setting("premium_shop_v1", "1")


_load_game_items_core = _load_game_items


async def _load_game_items():
    """بارگذاری آیتم‌ها + انتقال یک‌باره‌ی آیتم‌های ویژه به فروشگاه"""
    global _premium_checked
    await _load_game_items_core()
    if not _premium_checked:
        try:
            await _migrate_premium_items()
            await _migrate_gbu43_launcher()
            _premium_checked = True
        except Exception:
            logger.exception("انتقال آیتم‌های ویژه به فروشگاه ناموفق بود")


@_admin
async def admin_gameitems_toshop(request, body):
    """دکمه‌ی «حذف برای عموم و افزودن به فروشگاه» در پنل"""
    key = str(body.get("key") or "").strip()
    try:
        res = await _move_item_to_shop(key, _to_int(body.get("price_toman"), 0) or 0,
                                       _to_int(body.get("price_stars"), 0) or 0,
                                       purge=body.get("purge") is True,
                                       description=str(body.get("description") or ""))
    except ValueError as e:
        return _err(str(e))
    logger.warning(f"🛒 آیتم {key} برای عموم بسته و به فروشگاه اضافه شد: {res}")
    return _json(dict(ok=True, **res))


@_admin
async def admin_gameitems_toggle(request, body):
    key = str(body.get("key") or "").strip()
    await _ensure_tables()
    row = await _fetch("SELECT category, data, active FROM game_items WHERE item_key=%s", (key,), one=True)
    if not row:
        return _err("آیتم پیدا نشد", 404)
    active = not bool(row["active"])
    await _exec("UPDATE game_items SET active=%s WHERE item_key=%s", (1 if active else 0, key))
    try:
        _apply_item_to_config(row["category"], key, json.loads(row["data"]), active)
    except Exception:
        logger.exception("toggle item error")
    return _json({"ok": True, "active": active})


# ─── محصولات ساعتی: خرید، صفحه‌ی محصول و پایان زمان ───
async def _activate_timed(uid: int, key: str, hours: int):
    await _ensure_tables()
    await _tx(lambda cur: _timed_add_cur(cur, uid, key, hours))
    return _timed_expires.get((int(uid), key), 0.0)


async def _start_timed_buy(q, uid: int, key: str):
    """پرسیدن تعداد ساعت برای خرید محصول ساعتی (ابر سپر، فرمانده هیتلر و ...)"""
    item = _bm_items().get(key, {})
    _utils.user_states[uid] = {"action": f"buy_timed:{key}", "t": time.time()}
    await _utils.safe_answer(q)
    m = await _utils.safe_edit(
        q,
        f"⏰ <b>{item.get('emoji', '')} {_esc(item.get('name', key))}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"💰 قیمت هر ساعت: <b>{_fmt(item.get('price', 0))}</b> زرکوین\n\n"
        "🕒 چند ساعت می‌خواهی بخری؟ (بدون محدودیت — فقط عدد را بفرست)",
        _utils.BACK_MAIN_KB)
    if m:
        _utils.remember_owner(m, uid)


async def _timed_detail_view(uid: int, key: str):
    from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    v = _bm_items().get(key, {})
    exp, bought = await _timed_info(uid, key)
    desc = _TIMED_DESC.get(v.get("timed_kind"), "")
    text = (f"{v.get('emoji', '⏱')} <b>{_esc(v.get('name', key))}</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"💰 قیمت هر ساعت: <b>{_fmt(v.get('price', 0))}</b> زرکوین\n"
            f"⏳ وضعیت: {_timed_status(exp)}\n"
            f"🕒 ساعت خریداری‌شده: <b>{_fmt(bought)}</b>\n"
            + (f"\n{desc}\n" if desc else "")
            + "\n♾ تعداد و محدودیت زمانی ندارد؛ هر چند ساعت بخواهی می‌خری و با تمام شدنش در پیوی خبردار می‌شوی.")
    back = "bm:menu:0" if _timed_place(v) == "market" else "auto:menu"
    return text, M([[B("🕒 خرید / تمدید (وارد کردن ساعت)", callback_data=f"bm:buy:{key}")],
                    [B("🔙 بازگشت", callback_data=back)]])


async def _h_clear_timed_state(update, context):
    """با زدن هر دکمه، خریدِ ساعتیِ نیمه‌کاره لغو می‌شود تا عددِ بعدیِ کاربر اشتباهی خرید حساب نشود"""
    q = update.callback_query
    if not q or not _utils:
        return
    st = _utils.user_states.get(q.from_user.id)
    if st and str(st.get("action", "")).startswith("buy_timed:"):
        _utils.user_states.pop(q.from_user.id, None)


async def _sweep_timed(now: float = 0.0):
    """هر ۲۰ ثانیه: محصول ساعتیِ تمام‌شده → پیام در پیوی کاربر + صفر شدن ساعت خریداری‌شده"""
    global _last_timed_sweep
    now = now or time.time()
    if now - _last_timed_sweep < 20 or _bot_app is None or getattr(db, "db_pool", None) is None:
        return
    _last_timed_sweep = now
    await _ensure_tables()
    rows = await _fetch("SELECT user_id, item_key FROM timed_items WHERE expires_at <= %s LIMIT 200", (now,))
    for r in rows:
        uid, key = int(r["user_id"]), r["item_key"]
        if not await _exec("DELETE FROM timed_items WHERE user_id=%s AND item_key=%s AND expires_at <= %s", (uid, key, now)):
            continue                               # در همین فاصله تمدید شده
        _timed_expires.pop((uid, key), None)
        v = _bm_items().get(key)
        if not v:
            continue                               # خودِ محصول از بازی حذف شده
        where = "💀 بازار سیاه" if _timed_place(v) == "market" else "⚔️ حمله خودکار"
        await _notify(uid, f"⏰ <b>{v.get('emoji', '⏱')} {_esc(v.get('name', key))}</b> تو تمام شد!\n━━━━━━━━━━━━━━━━━━\n"
                           "زمانی که خریده بودی به پایان رسید و این قابلیت غیرفعال شد.\n"
                           "🕒 ساعت خریداری‌شده: <b>۰</b>\n\n"
                           f"برای فعال‌سازی دوباره از «{where}» بخر.")


# ─── حمله خودکار (فرمانده هیتلر) ───
async def _attack_blocked(target_uid: int, pinfo: dict):
    """اگر حمله دفع شود نام چیزی که دفعش کرده برمی‌گردد، وگرنه None"""
    items = _bm_items()
    if _active_timed_kind(target_uid, "shield") and _rng.random() < SHIELD_DEFLECT_CHANCE:
        for v in items.values():
            if v.get("type") == "timed" and v.get("timed_kind") == "shield":
                return f"{v.get('emoji', '🛡')} {_esc(v.get('name', 'ابر سپر'))}"
        return "ابر سپر"
    dtype = (pinfo or {}).get("defense_type")
    if dtype:
        for dk, dv in items.items():
            if (dv.get("type") == "defense" and dv.get("defends_against") == dtype
                    and await _count_items(target_uid, dk) > 0
                    and _rng.random() < float(dv.get("defense_chance", 0) or 0)):
                return f"{dv.get('emoji', '🛡')} {_esc(dv.get('name', dk))}"
    return None


async def _hitler_buy(uid: int, item_key: str) -> bool:
    """خرید خودکار توسط هیتلر از موجودی کاربر (آیتم‌های «فقط فروشگاه» با زرکوین قابل خرید نیستند)"""
    info = _bm_items().get(item_key, {})
    price = int(info.get("price", 0) or 0)
    if price <= 0 or info.get("market") is False or info.get("type") not in ("launcher", "projectile"):
        return False
    if not await db.deduct_balance(uid, price):
        return False
    try:
        await _exec("INSERT INTO inventory (user_id, item_key, purchased_at) VALUES (%s,%s,%s)",
                    (uid, item_key, _now_iso()))
        return True
    except Exception:
        logger.exception("hitler buy error")
        await db.add_balance(uid, price)
        return False


async def _hitler_pick_weapon(uid: int, incoming_proj: str, incoming_dmg: float):
    """سلاح جواب حمله را انتخاب و یک مهمات مصرف می‌کند. خروجی: (کلید مهمات یا None، لیست خریدهای خودکار)"""
    items = _bm_items()
    rows = await _fetch("SELECT item_key, COUNT(*) AS c FROM inventory WHERE user_id=%s GROUP BY item_key", (uid,))
    counts = {r["item_key"]: int(r["c"]) for r in rows}
    bought = []

    def has_launcher(proj):
        return any(v.get("type") == "launcher" and proj in v.get("launches", []) and counts.get(k, 0) > 0
                   for k, v in items.items())

    inc = items.get(incoming_proj, {})
    if inc.get("type") == "projectile":
        need_ammo = counts.get(incoming_proj, 0) <= 0
        need_launcher = not has_launcher(incoming_proj)
        if need_ammo or need_launcher:
            # همان سلاح موجود نیست → اگر موجودی کافی باشد خریده می‌شود
            buy, ok = [], True
            if need_ammo:
                if inc.get("market") is False:
                    ok = False
                else:
                    buy.append(incoming_proj)
            if ok and need_launcher:
                cands = [k for k, v in items.items() if v.get("type") == "launcher"
                         and incoming_proj in v.get("launches", []) and v.get("market") is not False]
                if cands:
                    buy.append(min(cands, key=lambda c: int(items[c].get("price", 0) or 0)))
                else:
                    ok = False
            cost = sum(int(items[k].get("price", 0) or 0) for k in buy)
            if ok and buy and cost > 0 and await _balance(uid) >= cost:
                for k in buy:
                    if await _hitler_buy(uid, k):
                        counts[k] = counts.get(k, 0) + 1
                        bought.append(k)
        if counts.get(incoming_proj, 0) > 0 and has_launcher(incoming_proj) and await _consume_item(uid, incoming_proj):
            return incoming_proj, bought
    # نزدیک‌ترین سلاحِ موجود از نظر درصد تخریب
    best = None
    for k, v in items.items():
        if v.get("type") != "projectile" or counts.get(k, 0) <= 0 or not has_launcher(k):
            continue
        diff = abs(float(v.get("damage", 0) or 0) - float(incoming_dmg or 0))
        if best is None or diff < best[0]:
            best = (diff, k)
    if best and await _consume_item(uid, best[1]):
        return best[1], bought
    return None, bought


async def _hitler_counter(target, attacker, incoming_proj: str, msg, context):
    """حمله خودکار فرمانده هیتلر: جواب حمله با همان سلاح (یا نزدیک‌ترین سلاح موجود) + پیام در همان چت"""
    tgt, atk = int(target.id), int(attacker.id)
    if tgt == atk:
        return
    items = _bm_items()
    inc = items.get(incoming_proj, {})
    async with _ulock(tgt):
        proj_key, bought = await _hitler_pick_weapon(tgt, incoming_proj, float(inc.get("damage", 0) or 0))
    if not proj_key:
        await _notify(tgt, f"👑 <b>فرمانده هیتلر</b> نتوانست جواب حمله‌ی {_esc(attacker.first_name)} را بدهد:\n"
                           "نه سلاح آماده‌ای (مهمات + وسیله شلیک) در انبارت بود و نه موجودی کافی برای خریدش.")
        return
    w = items.get(proj_key, {})
    pct = float(w.get("damage", 0) or 0)
    head = ("⚔️ <b>حمله خودکار!</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"👑 از طرف: {_who(target)}\n"
            f"🎯 به: {_who(attacker)}\n"
            f"🚀 سلاح: {w.get('emoji', '🚀')} {_esc(w.get('name', proj_key))}\n"
            f"💥 درصد تخریب: <b>{int(round(pct * 100))}٪</b>\n")
    if bought:
        head += "🛒 خرید خودکار: " + "، ".join(
            f"{items[k].get('emoji', '')} {_esc(items[k].get('name', k))}" for k in bought) + "\n"
    blocked = await _attack_blocked(atk, w)
    if blocked:
        await _say(msg, context, head + f"\n🛡 این حمله توسط <b>{blocked}</b> دفع شد و خسارتی وارد نشد.")
        return
    total = await apply_damage_split(atk, pct)
    d = _last_damage.pop(atk, None) if total > 0 else None
    if d and d.get("total", 0) > 0:
        await _say(msg, context, head + f"💰 خسارت واردشده: <b>{_fmt(d['total'])}</b> زرکوین\n\n"
                                        f"🏚 <b>جزئیات:</b>\n{_damage_report(d)}")
    else:
        await _say(msg, context, head + "\n😶 مهاجم ثروتی نداشت که تخریب شود.")


async def _maybe_hitler(target, attacker, proj: str, msg, context):
    """اگر هدف «فرمانده هیتلر» فعال دارد، حمله خودکار انجام می‌شود (خطایش مانع حمله‌ی اصلی نمی‌شود)"""
    try:
        if _active_timed_kind(target.id, "hitler"):
            await _hitler_counter(target, attacker, proj, msg, context)
    except Exception:
        logger.exception("hitler counter error")


# ─── راهنما: صفحه‌ی حمله خودکار / ابر سپر / آیتم‌های فروشگاهی ───
_help_pages_base = _help_pages


def _help_pages() -> list:
    pages = list(_help_pages_base())
    lines = ["⚔️ <b>راهنما — حمله خودکار و ابر سپر</b>", "━━━━━━━━━━━━━━━━━━",
             "این محصولات <b>ساعتی</b> هستند: هنگام خرید تعداد ساعت را می‌فرستی (بدون محدودیت تعداد و زمان) "
             "و وقتی زمانشان تمام شود در پیوی خبردار می‌شوی.", ""]
    for k, v in _timed_items_list():
        where = "💀 بازار سیاه" if _timed_place(v) == "market" else "⚔️ حمله خودکار"
        lines.append(f"{v.get('emoji', '⏱')} <b>{_esc(v.get('name', k))}</b> — ساعتی {_fmt(v.get('price', 0))} زرکوین "
                     f"(خرید از «{where}»)")
        if v.get("timed_kind") == "hitler":
            lines.append("   به هر حمله‌ای که به تو شود، ربات در همان چت اعلام می‌کند «حمله خودکار از طرف تو» و با "
                         "<b>همان سلاح</b> جواب مهاجم را می‌دهد. اگر آن مهمات یا وسیله‌اش را نداشته باشی و موجودی داشته باشی "
                         "خودش می‌خرد؛ وگرنه نزدیک‌ترین سلاح موجودت (از نظر درصد تخریب) را می‌زند و اگر هیچ سلاحی "
                         "نداشته باشی شلیک نمی‌کند.")
        else:
            lines.append(f"   {int(SHIELD_DEFLECT_CHANCE * 100)}٪ حمله‌هایی که به تو می‌شود کاملاً دفع می‌شود.")
        lines.append("")
    shop_only = [f"{v.get('emoji', '')} {_esc(v.get('name', k))}" for k, v in _bm_items().items()
                 if v.get("type") != "timed" and v.get("market") is False]
    if shop_only:
        lines += ["🛒 <b>آیتم‌های ویژه (فقط از «💎 خرید کوین و لول»):</b> " + "، ".join(shop_only),
                  "   در بازار سیاه فروخته نمی‌شوند؛ بعد از خرید به انبارت اضافه می‌شوند و مثل بقیه‌ی سلاح‌ها "
                  "با دستور شلیک استفاده می‌شوند.", ""]
    lines.append(f"🔧 در هر حمله {int(WAREHOUSE_DAMAGE_CHANCE * 100)}٪ احتمال دارد انبار آسیب ببیند؛ "
                 f"تعمیرش در «🏭 انبار من» با {int(WAREHOUSE_REPAIR_RATE * 100)}٪ هزینه ممکن است.")
    text = "\n".join(lines)
    for i, p in enumerate(pages):
        if p.startswith("⚔️ <b>راهنما — حمله خودکار"):
            pages[i] = text
            break
    else:
        pages.append(text)
    return pages


# ═══════════════════════════════════════════════════════════════════
# ═══════════ پول بی‌نهایت ادمین‌ها، اتصال مهمات به وسیله‌ی شلیک، پشتیبان دیتابیس ═══════════
# ═══════════════════════════════════════════════════════════════════
ADMIN_INF = 10 ** 17                  # موجودی «بی‌نهایت» ادمین‌ها (خیلی پایین‌تر از سقف BIGINT تا هیچ‌وقت سرریز نشود)
ADMIN_INF_SHOW = 9 * 10 ** 16         # از این مقدار به بالا «♾ بی‌نهایت» نمایش داده می‌شود
_RESERVED_CMDS = {"زر", "زربات", "زر بازی", "زربازی", "کازینو زربات", "لغو"}
_admin_wallet_ready = False
_last_admin_sync = 0.0
_fmt_plain = _fmt


def _fmt(n) -> str:
    """عدد با جداکننده؛ موجودی ادمین‌ها «♾ بی‌نهایت» نمایش داده می‌شود"""
    try:
        if int(n) >= ADMIN_INF_SHOW:
            return "♾ بی‌نهایت"
    except (TypeError, ValueError):
        pass
    return _fmt_plain(n)


if _utils is not None and hasattr(_utils, "fmt") and not getattr(_utils.fmt, "_zar", False):
    _utils_fmt_plain = _utils.fmt

    def _utils_fmt(amount):
        try:
            if int(amount) >= ADMIN_INF_SHOW:
                return "♾ بی‌نهایت"
        except (TypeError, ValueError):
            pass
        return _utils_fmt_plain(amount)

    _utils_fmt._zar = True
    _utils.fmt = _utils_fmt               # منوی اصلی و بقیه‌ی پیام‌های ربات هم «بی‌نهایت» را نشان می‌دهند


async def _sync_admin_money():
    """کیف پول ادمین‌ها همیشه «بی‌نهایت» می‌ماند؛ موجودی واقعی ذخیره و با برداشته شدنِ ادمینی برگردانده می‌شود"""
    global _admin_wallet_ready
    if getattr(db, "db_pool", None) is None:
        return
    if not _admin_wallet_ready:
        await _exec("CREATE TABLE IF NOT EXISTS admin_wallets (user_id BIGINT PRIMARY KEY, saved_balance BIGINT NOT NULL, "
                    "saved_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        _admin_wallet_ready = True
    admins = set(_owner_ids())
    rows = await _fetch("SELECT user_id, saved_balance FROM admin_wallets")
    saved = {int(r["user_id"]): int(r["saved_balance"]) for r in rows}
    for uid in set(saved) - admins:                # دیگر ادمین نیست → موجودی واقعی‌اش برمی‌گردد
        await _exec("UPDATE users SET balance=%s WHERE user_id=%s", (saved[uid], uid))
        await _exec("DELETE FROM admin_wallets WHERE user_id=%s", (uid,))
        _invalidate(uid)
    live = []
    for uid in admins:
        if uid not in saved:                       # ادمین جدید → اول موجودی واقعی‌اش ذخیره می‌شود
            u = await _fetch("SELECT balance FROM users WHERE user_id=%s", (uid,), one=True)
            if not u:
                continue                           # هنوز ربات را استارت نکرده
            bal = int(u["balance"] or 0)
            await _exec("INSERT IGNORE INTO admin_wallets (user_id, saved_balance, saved_at) VALUES (%s,%s,%s)",
                        (uid, bal if bal < ADMIN_INF_SHOW else 0, time.time()))
        live.append(uid)
    if live:
        ph = ",".join(["%s"] * len(live))
        if await _exec(f"UPDATE users SET balance=%s WHERE user_id IN ({ph}) AND balance<>%s", (ADMIN_INF, *live, ADMIN_INF)):
            for uid in live:
                _invalidate(uid)


async def _sync_admin_money_safe():
    try:
        await _sync_admin_money()
    except Exception:
        logger.exception("همگام‌سازی موجودی ادمین‌ها ناموفق بود")


_orig_admin_get_user = None
_orig_admin_ensure_user = None
_orig_admin_deduct_balance = None


async def _get_user_with_admin_wallet(user_id):
    row = await _orig_admin_get_user(user_id)
    if row and int(user_id) in _owner_ids() and int(row.get("balance", 0)) < ADMIN_INF_SHOW:
        await _sync_admin_money_safe()
        return await _orig_admin_get_user(user_id) or row
    return row


_get_user_with_admin_wallet._zar_admin = True


async def _ensure_user_with_admin_wallet(user):
    row = await _orig_admin_ensure_user(user)
    if int(user.id) in _owner_ids() and int(row.get("balance", 0)) < ADMIN_INF_SHOW:
        await _sync_admin_money_safe()
        return await db.get_user(int(user.id)) or row
    return row


_ensure_user_with_admin_wallet._zar_admin = True


async def _deduct_with_admin_wallet(user_id, amount):
    # قبل از خرید ادمین، موجودی مصنوعی را در صورت نیاز پر کن؛ بدهیِ بازیکنان عادی تغییر نمی‌کند.
    if int(user_id) in _owner_ids() and await _balance(int(user_id)) < ADMIN_INF_SHOW:
        await _sync_admin_money_safe()
    return await _orig_admin_deduct_balance(user_id, amount)


_deduct_with_admin_wallet._zar_admin = True


async def _sweep_admin_money(now: float = 0.0):
    """هر ۲۰ ثانیه: کیف پول ادمین‌ها دوباره روی «بی‌نهایت» تنظیم می‌شود"""
    global _last_admin_sync
    now = now or time.time()
    if _db_busy or now - _last_admin_sync < 20:    # وسط وارد کردن دیتابیس، چیزی دست نمی‌خورد
        return
    _last_admin_sync = now
    await _sync_admin_money_safe()


_leaderboard_text_base = _leaderboard_text


async def _leaderboard_text(uid: int) -> str:
    text = await _leaderboard_text_base(uid)
    if uid in _owner_ids():
        text += "\n👑 تو ادمین هستی؛ با موجودی بی‌نهایت در رتبه‌بندی حساب نمی‌شوی."
    return text


# ─── اتصال مهمات به وسیله‌ی شلیک ───
async def _link_launchers(proj_key: str, launcher_keys) -> None:
    """مهمات به وسیله‌های شلیکِ انتخاب‌شده وصل و از بقیه جدا می‌شود (دیتابیس + حافظه‌ی ربات)"""
    want = {str(x) for x in (launcher_keys or [])}
    rows = await _fetch("SELECT item_key, data, active FROM game_items WHERE category NOT IN ('property', 'worker')")
    for r in rows:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("type") != "launcher":
            continue
        cur_l = [str(x) for x in (d.get("launches") or [])]
        should = r["item_key"] in want
        if (proj_key in cur_l) == should:
            continue
        d["launches"] = (cur_l + [proj_key]) if should else [x for x in cur_l if x != proj_key]
        await _exec("UPDATE game_items SET data=%s WHERE item_key=%s", (json.dumps(d, ensure_ascii=False), r["item_key"]))
        if r["active"]:
            config.BLACKMARKET_ITEMS[r["item_key"]] = d


async def _migrate_gbu43_launcher():
    """فقط یک‌بار: وسیله‌ی پرتاب بمب GBU-43/B از هواپیمای ترابری به بمب‌افکن B-2 تغییر می‌کند"""
    if await _get_setting("gbu43_to_b2_v1") == "1":
        return
    types = {}
    for r in await _fetch("SELECT item_key, data FROM game_items WHERE item_key IN ('b2_bomber', 'gbu43_bomb')"):
        try:
            types[r["item_key"]] = (json.loads(r["data"]) or {}).get("type")
        except Exception:
            pass
    if types.get("b2_bomber") == "launcher" and types.get("gbu43_bomb") == "projectile":
        await _link_launchers("gbu43_bomb", ["b2_bomber"])
        logger.warning("🚀 وسیله‌ی پرتاب بمب GBU-43/B به بمب‌افکن B-2 تغییر کرد")
    else:
        logger.warning("تغییر وسیله‌ی پرتاب GBU-43/B انجام نشد: آیتم b2_bomber یا gbu43_bomb پیدا نشد")
    await _set_setting("gbu43_to_b2_v1", "1")


# ─── پشتیبان‌گیری و وارد کردن دیتابیس ───
DB_IMPORT_MAX = 256 * 1024 * 1024
_db_busy = False
_SQL_ESC = str.maketrans({"\\": "\\\\", "'": "\\'", '"': '\\"', "\0": "\\0", "\n": "\\n", "\r": "\\r", "\x1a": "\\Z"})
_SQL_TOKEN = re.compile(r"""['"`;#]|--|/\*""")
_SQL_QUOTE = {"'": re.compile(r"[\\']"), '"': re.compile(r'[\\"]'), "`": re.compile("`")}
_SQL_SKIP = re.compile(r"^\s*(?:/\*!\d*\s*)?(?:USE\s|SET\s+@@(?:GLOBAL|SESSION)\.)", re.I)
_SQL_FORBIDDEN = re.compile(
    r"^\s*(?:/\*!\d*\s*)?(?:CREATE\s+DATABASE|DROP\s+DATABASE|CREATE\s+USER|DROP\s+USER|ALTER\s+USER|GRANT|REVOKE)\b", re.I)
_SQL_USERS_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?users`?\s*\(", re.I)


def _sql_lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if v == v and abs(v) != float("inf") else "NULL"
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return ("0x" + bytes(v).hex()) if v else "''"
    return "'" + str(v).translate(_SQL_ESC) + "'"


def _split_sql(text: str) -> list:
    """جدا کردن دستورهای یک فایل SQL (رشته‌ها، کامنت‌ها و «;» داخل داده‌ها درست تشخیص داده می‌شوند)"""
    out, buf, i, n = [], [], 0, len(text)
    while i < n:
        m = _SQL_TOKEN.search(text, i)
        if not m:
            buf.append(text[i:])
            break
        s, tok = m.start(), m.group()
        buf.append(text[i:s])
        if tok == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf, i = [], s + 1
        elif tok in _SQL_QUOTE:                    # رشته یا نام داخل کوتیشن
            rx, j = _SQL_QUOTE[tok], s + 1
            while True:
                mm = rx.search(text, j)
                if not mm:
                    j = n
                    break
                j = mm.start()
                if text[j] == "\\":
                    j += 2
                elif j + 1 < n and text[j + 1] == tok:
                    j += 2
                else:
                    j += 1
                    break
            buf.append(text[s:j])
            i = j
        elif tok == "#" or (tok == "--" and (s + 2 >= n or text[s + 2] in " \t\r\n")):
            e = text.find("\n", s)                 # کامنت تک‌خطی
            buf.append("\n")
            i = n if e < 0 else e + 1
        elif tok == "--":
            buf.append("--")
            i = s + 2
        else:                                      # /* ... */  (کامنت‌های اجرایی mysqldump نگه داشته می‌شوند)
            e = text.find("*/", s + 2)
            e = n if e < 0 else e + 2
            buf.append(text[s:e] if text[s:s + 3] in ("/*!", "/*+") else " ")
            i = e
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out


async def _db_dump_sql() -> str:
    """پشتیبان کامل دیتابیس به‌صورت متن SQL (بدون نیاز به برنامه‌ی mysqldump)"""
    out = ["-- Zar-bot database backup", f"-- created: {time.strftime('%Y-%m-%d %H:%M:%S')}",
           "SET NAMES utf8mb4;", "SET FOREIGN_KEY_CHECKS=0;", ""]
    async with db.db_pool.acquire() as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
                await cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
                tables = [r[0] for r in await cur.fetchall()]
                for t in tables:
                    tq = "`" + str(t).replace("`", "``") + "`"
                    await cur.execute(f"SHOW CREATE TABLE {tq}")
                    out += [f"DROP TABLE IF EXISTS {tq};", (await cur.fetchone())[1] + ";"]
                    await cur.execute(f"SELECT * FROM {tq}")
                    cols = ", ".join("`" + str(d[0]).replace("`", "``") + "`" for d in cur.description)
                    rows = await cur.fetchall()
                    for i in range(0, len(rows), 200):
                        vals = ",\n".join("(" + ", ".join(_sql_lit(v) for v in row) + ")" for row in rows[i:i + 200])
                        out.append(f"INSERT INTO {tq} ({cols}) VALUES\n{vals};")
                        await asyncio.sleep(0)
                    out.append("")
        finally:
            await conn.commit()
    out += ["SET FOREIGN_KEY_CHECKS=1;", ""]
    return "\n".join(out)


async def _run_sql_statements(stmts) -> int:
    """اجرای دستورها روی یک اتصال جدا (تنظیمات سشنِ فایل روی اتصال‌های خودِ ربات اثر نمی‌گذارد)"""
    conn = await aiomysql.connect(host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
                                  password=config.DB_PASSWORD, db=config.DB_NAME, charset="utf8mb4", autocommit=True)
    done = 0
    try:
        async with conn.cursor() as cur:
            await cur.execute("SET FOREIGN_KEY_CHECKS=0")
            for st in stmts:
                try:
                    await cur.execute(st)
                except Exception as e:
                    if getattr(e, "args", None) and e.args[0] == 1065:      # Query was empty
                        continue
                    raise RuntimeError(f"دستور شماره {done + 1}: {e}") from e
                done += 1
                if done % 50 == 0:
                    await asyncio.sleep(0)
            await cur.execute("SET FOREIGN_KEY_CHECKS=1")
    finally:
        conn.close()
    return done


async def _clear_runtime_state():
    """قبل از جایگزینی دیتابیس: صف‌ها و بازی‌های نیمه‌تمام مینی‌اپ بسته می‌شوند (شرط‌ها مال دیتابیس قبلی بودند)"""
    try:
        async with _matchmaking_lock:
            for uid in list(_waiting):
                try:
                    await _queue_remove(uid)
                except Exception:
                    _waiting.pop(uid, None)
    except Exception:
        logger.exception("clear queue error")
    for g in list(_active_games.values()):
        if not g.finished:
            g.finished, g.finished_at = True, time.time()
            g.winner, g.reason, g.waiting = None, "دیتابیس ربات جایگزین شد — بازی بسته شد", set()
            g.version += 1
    _user_games.clear()
    _solo_sessions.clear()


async def _reload_after_import():
    """بعد از جایگزینی دیتابیس: ساخت جدول‌های جاافتاده و بارگذاری دوباره‌ی همه‌ی کش‌ها"""
    global _tables_ready, _admin_wallet_ready, _premium_checked
    _tables_ready = False
    _admin_wallet_ready = False
    _premium_checked = False
    try:
        await db.init_db()                         # جدول‌ها و ستون‌های پایه (اگر پشتیبان قدیمی باشد)
    except Exception:
        logger.exception("db.init_db بعد از وارد کردن دیتابیس ناموفق بود")
    await _ensure_tables()
    for cache in (_warehouse_lvl, _warehouse_dmg, _timed_expires, _bank_unlock, _vip_expires):
        cache.clear()
    for name in ("user_cache", "assets_summary_cache"):
        c = getattr(_utils, name, None) if _utils else None
        if c is not None:
            try:
                c.clear()
            except Exception:
                pass
    for fn in (_load_bans, _load_admins, _load_vips, _load_bank_locks, _load_controls_and_design,
               _load_game_items, _load_game_settings, _load_timed_items, _load_warehouse_damage):
        try:
            await fn()
        except Exception:
            logger.exception(f"بارگذاری دوباره‌ی {fn.__name__} ناموفق بود")
    await _sync_admin_money_safe()


@_admin
async def admin_db_info(request, body):
    out = []
    async with db.db_pool.acquire() as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
                for row in await cur.fetchall():
                    await cur.execute("SELECT COUNT(*) FROM `" + str(row[0]).replace("`", "``") + "`")
                    out.append({"name": row[0], "rows": int((await cur.fetchone())[0])})
        finally:
            await conn.commit()
    return _json({"ok": True, "tables": out, "database": config.DB_NAME})


@_admin
async def admin_db_export(request, body):
    """دانلود فایل پشتیبان دیتابیس (.sql)"""
    global _db_busy
    if _db_busy:
        return _err("یک عملیات دیتابیس در حال انجام است — چند لحظه بعد دوباره تلاش کن", 409)
    _db_busy = True
    try:
        sql = await _db_dump_sql()
    finally:
        _db_busy = False
    name = f"zarbot-backup-{time.strftime('%Y%m%d-%H%M')}.sql"
    logger.warning(f"🗄 پشتیبان دیتابیس از پنل دانلود شد ({len(sql)} کاراکتر)")
    return web.Response(body=sql.encode("utf-8"), headers={
        "Content-Type": "application/sql; charset=utf-8",
        "Content-Disposition": f'attachment; filename="{name}"'})


async def admin_db_import(request: web.Request):
    """وارد کردن فایل پشتیبان (.sql یا .sql.gz) — بدنه‌ی درخواست خودِ فایل است"""
    global _db_busy, _bot_off
    if not _admin_ok(request):
        return _err("نیاز به ورود", 401, "auth")
    if _db_busy:
        return _err("یک عملیات دیتابیس در حال انجام است — چند لحظه بعد دوباره تلاش کن", 409)
    _db_busy = True
    prev_off = _bot_off
    try:
        chunks, size = [], 0
        async for chunk in request.content.iter_chunked(1 << 16):
            size += len(chunk)
            if size > DB_IMPORT_MAX:
                return _err("فایل خیلی بزرگ است", 413)
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            return _err("فایلی ارسال نشد")
        try:
            if raw[:2] == b"\x1f\x8b":
                import gzip
                raw = gzip.decompress(raw)
            text = raw.decode("utf-8-sig")
        except Exception:
            return _err("فایل قابل خواندن نیست (باید فایل SQL با کدگذاری UTF-8 یا نسخه‌ی gz آن باشد)")
        if re.search(r"(?im)^\s*DELIMITER\s", text):
            return _err("این فایل شامل DELIMITER (روال یا تریگر) است و از پنل قابل وارد کردن نیست")
        stmts = [s for s in _split_sql(text) if not _SQL_SKIP.match(s)]
        bad = next((s for s in stmts if _SQL_FORBIDDEN.match(s)), None)
        if bad:
            return _err("این فایل دستور غیرمجاز دارد و وارد نشد: " + bad[:60])
        if not any(_SQL_USERS_TABLE.search(s[:400]) for s in stmts):
            return _err("این فایل پشتیبان ربات نیست (ساخت جدول users در آن پیدا نشد)")
        snapshot = await _db_dump_sql()            # برای برگرداندن خودکار در صورت خطا
        _bot_off = True                            # تا پایان کار، ربات به کاربران جواب نمی‌دهد
        await _clear_runtime_state()
        try:
            done = await _run_sql_statements(stmts)
        except Exception as e:
            logger.exception("وارد کردن دیتابیس ناموفق بود")
            try:
                await _run_sql_statements(_split_sql(snapshot))
                back = "دیتابیس قبلی برگردانده شد."
            except Exception:
                logger.exception("برگرداندن دیتابیس قبلی هم ناموفق بود")
                back = "⚠️ برگرداندن خودکار دیتابیس قبلی هم ناموفق بود — فایل پشتیبان خودت را دوباره وارد کن."
            await _reload_after_import()
            return _err(f"وارد کردن ناموفق بود ({str(e)[:200]}). {back}", 500)
        await _reload_after_import()
        logger.warning(f"🗄 دیتابیس از پنل وارد شد: {done} دستور")
        return _json({"ok": True, "statements": done})
    except Exception as e:
        logger.exception("db import error")
        return _err(f"خطای سرور: {e}", 500)
    finally:
        _bot_off = prev_off
        _db_busy = False
