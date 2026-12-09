"""Quản lý phiên và bot TKGame trong chat riêng Telegram."""

import os
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import asyncio
import io
import json
import logging
import math
import os
import re
import secrets
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from getpass import getpass
from html import escape
from pathlib import Path

import aiohttp
import qrcode
from telethon.errors import SessionPasswordNeededError
import yaml

import xu_ly_cuoc as access_key
from xu_ly_cuoc import AutoBetBot, BotState, send_withdraw_and_watch
from tu_dong_nhan_code import AutoCodeManager
from xu_ly_cuoc import SharedSyncHub
from xu_ly_cuoc import Ledger
from xu_ly_cuoc import PROVIDERS
from xu_ly_cuoc import SESSIONS_DIR, SessionManager
CONFIG_FILE = Path(__file__).resolve().with_name("cau_hinh.yaml")

def load_config():
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}

COMMANDS = {
    "start": "Mở menu quản lý TKGame",
    "add": "Thêm phiên Telegram bằng QR",
    "sessions": "Danh sách phiên Telegram",
    "games": "Quản lý nhiều phòng cùng lúc",
    "autocode": "Auto nhập code OCR từ kênh TKGame",
    "tools": "Tiện ích & lệnh nhanh TKGame / ET88",
    "status": "Xem trạng thái tự cược",
    "setbet": "Đổi mức cược của phiên đang chạy",
    "config": "Cấu hình cược và giới hạn dừng",
    "id": "Xem Telegram ID của bạn",
    "room": "Chọn phòng để cấu hình",
    "key": "Nhận key miễn phí, kích hoạt hoặc gia hạn",
}
logger = logging.getLogger("tkgame.telegram")
INBOX_CHAT_ID = -1004342344108
INBOX_NOTICE = ("Tin nhắn và tệp bạn gửi cho bot được chuyển tiếp đến nhóm quản trị. "
                "Đừng gửi mã đăng nhập, mật khẩu hoặc tệp phiên Telegram.")
SIDES = {
    "T": "Tài", "X": "Xỉu", "C": "Chẵn", "L": "Lẻ",
    "TX": "Tài / Xỉu", "CL": "Chẵn / Lẻ", "XIEN": "Xiên (TC/TL/XC/XL)", "ALL": "Tất cả",
    "TL": "Tài+Lẻ", "TC": "Tài+Chẵn", "XL": "Xỉu+Lẻ", "XC": "Xỉu+Chẵn",
}
SETTINGS = {
    "base_bet": ("Tiền cược ban đầu (min 1.000đ)", 1000, int, 1000, 10_000_000),
    "stop_loss_balance": ("Giữ lại tối thiểu (0=tắt)", 0, int, 0, 1_000_000_000),
    "target_profit": ("Chốt lãi phiên (0=tắt)", 200000, int, 0, 1_000_000_000),
    "max_daily_loss": ("Dừng lỗ tối đa (0=tắt)", 500000, int, 0, 1_000_000_000),
    "auto_withdraw_at": ("Auto rút /rut all tại (0=tắt)", 200000, int, 0, 1_000_000_000),
    "martingale_multiplier": ("Hệ số gấp thếp", 2.0, float, 1, None),
    "payout_multiplier": ("Tỷ lệ trả thưởng", 1.95, float, 1, None),
    "max_martingale_steps": ("Số lần tăng cược tối đa", 8, int, 0, 20),
    "bet_delay_seconds": ("Chờ trước khi cược (giây)", 2, float, 0, 30),
    "round_check_timeout": ("Chờ kết quả (giây)", 120, int, 10, 600),
}
CONFIG_SECTIONS = {
    "bet": ("1. Tiền và cửa", ("base_bet",)),
    "progression": ("2. Sau khi thua", ("martingale_multiplier", "payout_multiplier", "max_martingale_steps")),
    "risk": ("3. Ví và dừng", ("stop_loss_balance", "target_profit", "max_daily_loss", "auto_withdraw_at")),
    "time": ("4. Thời gian", ("bet_delay_seconds", "round_check_timeout")),
}
FACTOR_PRESETS = {"1.5": 1.5, "2": 2.0, "2.2": 2.2, "2.5": 2.5, "3": 3.0}
PAYOUT_PRESETS = {"1.92": 1.92, "1.95": 1.95}
BET_PRESETS = [("1K", 1000), ("2K", 2000), ("5K", 5000), ("10K", 10000), ("20K", 20000), ("50K", 50000)]


def recovery_enabled(config):
    return config.get("recover_losses", config.get("recover_at_195", False))


def rate_text(value):
    return f"x{value}".removesuffix(".0").replace(".", ",")


ROOM_CODES = {"tkgame": "t", "et88": "e"}
ROOM_NAMES = {code: provider for provider, code in ROOM_CODES.items()}
ROLE_ICONS = {
    "home": "🎮",
    "config": "⚙️",
    "sessions": "👥",
    "confirm": "⚠️",
    "status": "📊",
    "result": "🎲",
    "wallet": "💸",
    "autocode": "🎁",
    "tools": "⚡",
    "phone": "📱",
}


def game_key(name, provider):
    return f"{ROOM_CODES[provider]}.{name}"


def split_game(key):
    code, separator, name = key.partition(".")
    if not separator or code not in ROOM_NAMES or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise ValueError("Phiên hoặc phòng không hợp lệ.")
    return name, ROOM_NAMES[code]


class APIError(Exception):
    def __init__(self, code, retry_after=0, description=""):
        self.code = code
        self.retry_after = retry_after
        self.description = description


class ControlBot:
    def __init__(self, http, token, owner_id=None, manager=None, ledger=None,
                 *, expires_at=None):
        self.http = http
        self.token = token
        self.owner_id = owner_id
        self.manager = manager
        self.ledger = ledger
        self.expires_at = expires_at
        self.report_tasks = set()
        self.report_entries = json.loads(ledger.setting("report_entries", "{}")) if ledger else {}
        self.report_message_id = int(ledger.setting("report_message_id", "0")) if ledger else 0
        self.report_worker = None
        self.report_revision = 0
        self.report_pinned_id = int(ledger.setting("report_pinned_id", "0")) if ledger else 0
        self.auto_code = None
        self.sync_hub = SharedSyncHub()
        self.tool_input = None
        self.ab_room = "both"
        self.ab_side = "TX"
        self.ab_bet = 1000
        self.account_snapshots = {}
        self.report_pin_known = False
        self.active = {}
        self.confirmation = None
        self.setting = None
        self.live_setting = None
        self.account_names = {}
        self.login_task = None
        self.phone_waiter = None
        self.last_menu_msg = {}
        self.prefix = secrets.token_hex(4)

    async def api(self, method, *, form=None, **data):
        body_arg = {"data": form} if form is not None else {"json": data}
        async with self.http.post(f"https://api.telegram.org/bot{self.token}/{method}", **body_arg) as response:
            try:
                body = await response.json(content_type=None)
            except ValueError:
                raise APIError(response.status if response.status >= 400 else 502) from None
            if not body.get("ok"):
                raise APIError(body.get("error_code", response.status),
                               body.get("parameters", {}).get("retry_after", 0), body.get("description", ""))
            return body["result"]

    def button(self, label, action, style="primary"):
        return {"text": label, "callback_data": f"{self.prefix}:{action}"}

    async def _delete_msg_safe(self, chat_id, msg_id):
        if not chat_id or not msg_id:
            return
        try:
            await self.api("deleteMessage", chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

    async def send(self, chat_id, text, rows=(), *, message_id=None, track_menu=True):
        heading, separator, body = text.partition("\n")
        role = "home"
        for prefix, candidate in (
            ("Cấu hình", "config"), ("Quản lý", "sessions"), ("Phiên", "sessions"),
            ("Xác nhận", "confirm"), ("Trạng thái", "status"), ("Báo cáo", "status"),
            ("Kết quả", "result"), ("Rút", "wallet"), ("Auto Code", "autocode"),
            ("Tiện ích", "tools"), ("Đăng nhập", "phone"),
        ):
            if heading.startswith(prefix) or (candidate == "result" and "| Phiên #" in heading):
                role = candidate
                break
        icon = ROLE_ICONS.get(role, "🎮")
        has_emoji = bool(heading) and ord(heading[0]) > 0x2600
        title_line = f"<b>{escape(heading)}</b>" if has_emoji else f"{icon} <b>{escape(heading)}</b>"
        paragraphs = []
        for paragraph in body.split("\n\n") if separator else ():
            fmt_lines = []
            for ln in paragraph.split("\n"):
                safe = escape(ln)
                safe = re.sub(r"^([•\-]?\s*)([^:\n]{2,34}:)", r"\1<b>\2</b>", safe)
                safe = re.sub(r"(?<![\w])([+-]?\d[\d.,]*\s*đ|x\d[\d.,]*)", r"<b>\1</b>", safe)
                safe = re.sub(r"(?<![\w])(@[A-Za-z0-9_]{5,32}|/[a-zA-Z0-9_]+(?:\s+all)?)", r"<code>\1</code>", safe)
                safe = re.sub(r"\b(WD[A-Z0-9]{8,}|TK[A-Z0-9-]{8,}|[A-Z0-9]{2,8}-[A-Z0-9]{4,8}-[A-Z0-9]{4,8})\b", r"<code>\1</code>", safe)
                if re.match(r"^(Chọn |Nhập |Chế độ |… )", ln.strip()):
                    safe = f"<i>{safe}</i>"
                fmt_lines.append(safe)
            paragraphs.append("\n".join(fmt_lines))
        if paragraphs:
            paragraphs[0] = f"<blockquote>{paragraphs[0]}</blockquote>"
        formatted = title_line + ("\n\n" + "\n\n".join(paragraphs) if paragraphs else "")
        data = {"chat_id": chat_id, "text": formatted, "parse_mode": "HTML"}
        if rows:
            data["reply_markup"] = {"inline_keyboard": rows}
        if message_id:
            data["message_id"] = message_id
            try:
                res = await self.api("editMessageText", **data)
                if track_menu:
                    self.last_menu_msg[chat_id] = message_id
                return res
            except APIError as error:
                if "message is not modified" in error.description.lower():
                    return
                await self._delete_msg_safe(chat_id, message_id)
                data.pop("message_id", None)

        old_id = self.last_menu_msg.get(chat_id) if track_menu else None
        if old_id and old_id != message_id:
            await self._delete_msg_safe(chat_id, old_id)
        res = await self.api("sendMessage", **data)
        if track_menu and isinstance(res, dict) and res.get("message_id"):
            self.last_menu_msg[chat_id] = res["message_id"]
        return res

    def report_owner(self, text, key=None):
        key = key or text.partition("|")[0].strip()
        self.report_entries[key] = text
        if self.ledger:
            self.ledger.set_setting("report_entries", json.dumps(self.report_entries))
        self.refresh_report()

    def refresh_report(self):
        self.report_revision += 1
        if self.report_worker is None or self.report_worker.done():
            task = asyncio.create_task(self._batched_report())
            self.report_worker = task
            self.report_tasks.add(task)
            task.add_done_callback(self.report_tasks.discard)

    async def _batched_report(self):
        await asyncio.sleep(3)
        revision = self.report_revision
        total = self.ledger.total() if self.ledger else 0
        sections = []
        for text in list(self.report_entries.values())[-6:]:
            lines = [line for line in text.splitlines() if line and not line.startswith("Toàn bộ đã ghi")]
            sections.append("\n".join(lines))
        body = f"Báo cáo chung\nTổng lãi/lỗ từ mốc đặt lại  {total:+,} đ\n\n" + "\n\n".join(sections)
        rows = [[self.button("Bảng điều khiển", "games"), self.button("Cấu hình nhanh", "config")]]
        for attempt in range(3):
            try:
                result = await self.send(self.owner_id, body[:3550], rows, message_id=self.report_message_id or None)
                if result and "message_id" in result:
                    self.report_message_id = result["message_id"]
                    if self.ledger:
                        self.ledger.set_setting("report_message_id", self.report_message_id)
                try:
                    await self.sync_report_pin()
                except (APIError, aiohttp.ClientError, TimeoutError):
                    logger.warning("Chưa đồng bộ được ghim báo cáo.")
                if self.report_revision != revision:
                    self.report_worker = None
                    self.refresh_report()
                return
            except APIError as error:
                if error.code == 400 and self.report_message_id:
                    self.report_message_id = 0
                elif error.code not in (429, 500, 502, 503):
                    break
                await asyncio.sleep(max(2, error.retry_after))
            except (aiohttp.ClientError, TimeoutError):
                await asyncio.sleep(2)
        logger.warning("Chưa cập nhật được báo cáo chung.")

    async def sync_report_pin(self):
        running = any(bot.state.state in (BotState.WAITING, BotState.BETTING) for bot in self.active.values())
        if running and self.report_message_id:
            if self.report_pin_known and self.report_pinned_id == self.report_message_id:
                return
            await self.api("pinChatMessage", chat_id=self.owner_id, message_id=self.report_message_id,
                           disable_notification=True)
            if self.report_pinned_id and self.report_pinned_id != self.report_message_id:
                try:
                    await self.api("unpinChatMessage", chat_id=self.owner_id, message_id=self.report_pinned_id)
                except APIError as error:
                    if error.code != 400:
                        raise
            self.report_pinned_id = self.report_message_id
        elif not running:
            target = self.report_pinned_id or (self.report_message_id if not self.report_pin_known else 0)
            if target:
                try:
                    await self.api("unpinChatMessage", chat_id=self.owner_id, message_id=target)
                except APIError as error:
                    if error.code != 400:
                        raise
            self.report_pinned_id = 0
        self.report_pin_known = True
        if self.ledger:
            self.ledger.set_setting("report_pinned_id", self.report_pinned_id)

    async def _report_owner(self, text):
        for attempt in range(3):
            try:
                await self.send(self.owner_id, text, [[self.button("📊 Xem trạng thái", "status")]], track_menu=False)
                return
            except APIError as error:
                if error.code < 500 and error.code != 429:
                    break
                delay = max(2, error.retry_after)
            except (aiohttp.ClientError, TimeoutError):
                delay = 2
            if attempt < 2:
                await asyncio.sleep(delay)
        logger.warning("Không gửi được báo cáo cho chủ bot. Kết quả cược đã ghi vào sổ.")

    def home(self):
        return [self.button("🏠 Về trang chính", "home")]

    def account_label(self, name):
        return self.account_names.get(name, "Tài khoản Telegram")

    def remember_account(self, name, user):
        if getattr(user, "username", None):
            self.account_names[name] = f"@{user.username}"
        else:
            full_name = " ".join(part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part)
            self.account_names[name] = full_name or f"Tài khoản #{user.id}"

    async def refresh_account(self, name):
        if name in self.account_names:
            return
        client = None
        opened = name not in self.manager.active_clients
        try:
            async with asyncio.timeout(12):
                client = await self.manager.login_with_session_file(name)
                self.remember_account(name, await client.get_me())
        except Exception as error:
            logger.warning("Chưa lấy được tên tài khoản (%s).", type(error).__name__)
        finally:
            in_autocode = self.auto_code and self.auto_code.running and any(w.client is client for w in self.auto_code.workers.values())
            if opened and client and not in_autocode and not any(bot.client is client for bot in self.active.values()):
                self.manager.active_clients.pop(name, None)
                await client.disconnect()

    def has_access(self):
        return self.expires_at is None or self.expires_at > time.time()

    def load_settings(self):
        if self.expires_at is None:
            return load_config()
        return json.loads(self.ledger.setting(
            "config", '{"tkgame_bot":{"base_bet":1000,"stop_loss_balance":0}}'
        ))

    def room_config(self, provider=None):
        settings = self.load_settings().get("tkgame_bot", {})
        provider = provider or settings.get("provider", "tkgame")
        merged = {key: value for key, value in settings.items() if key != "room_settings"}
        merged.update(settings.get("room_settings", {}).get(provider, {}))
        merged["provider"] = provider
        merged["config_scope"] = settings.get("config_scope", "room")
        return merged

    async def menu(self, chat_id, *, message_id=None):
        await self.send(chat_id, "🎮 Điều khiển TKGame & ET88\n\n" + " · ".join(room["label"] for room in PROVIDERS.values()) + "\n"
                        "Chọn phiên rồi bật từng phòng để chạy đồng thời.\n"
                        f"Mỗi phòng có cấu hình và báo cáo riêng.\n\n{INBOX_NOTICE}", [
            [self.button("🎲 Mở Auto Cược", "autobet", "success")],
            [self.button("👥 Các phòng của tôi", "sessions")],
            [self.button("🎁 Auto Code OCR (TKGame)", "autocode", "primary")],
            [self.button("⚡ Tiện ích & Lệnh nhanh", "tools", "primary")],
            [self.button("⚙️ Cấu hình", "config"), self.button("📊 Báo cáo tổng", "status")],
            [self.button("➕ Thêm tài khoản Telegram", "add")],
            [self.button("🔑 Key và thời hạn", "key")],
        ], message_id=message_id)

    async def settings(self, chat_id, section="bet", *, message_id=None):
        self.setting = None
        config = self.room_config()
        common = config.get("config_scope") == "all"
        provider = PROVIDERS[config["provider"]]
        rooms = [self.button(room["label"], f"provider:{key}",
                             "success" if key == config["provider"] else "primary")
                 for key, room in PROVIDERS.items()]
        rows = [[self.button("Sửa riêng từng phòng", "scope:room", "primary" if common else "success"),
                 self.button(f"Sửa chung cả {len(PROVIDERS)} phòng", "scope:all", "success" if common else "primary")], rooms]
        strategy = self.strategy_text(config)
        base = config.get("base_bet", 1000)
        if section == "home":
            text = (f"Cấu hình | {provider['label']}\n\n"
                    f"Tiền ban đầu  {base:,} đ\n"
                    f"Cửa cược  {SIDES[config.get('bet_side', 'X')]}\n"
                    f"Sau khi thua  {strategy}\n" +
                    f"Tỷ lệ trả  {rate_text(config.get('payout_multiplier', 1.95))}\n\n" +
                    "Chọn mục bên dưới để chỉnh. Lưu riêng cho phòng đang chọn.\n"
                    "Thay đổi áp dụng khi dừng và chạy lại phòng.")
            navigation = [self.button(label, f"config:{key}") for key, (label, _) in CONFIG_SECTIONS.items()]
            rows += [navigation[:2], navigation[2:]]
            total = self.ledger.total() if self.ledger else 0
            text += f"\n\nTổng lãi/lỗ đang hiển thị  {total:+,} đ"
            rows.append([self.button("Đặt lại tổng lãi/lỗ về 0", "reset_total", "danger")])
        else:
            title, keys = CONFIG_SECTIONS[section]
            text = f"Cấu hình | {provider['label']} · {title}\n\n"
            if section == "bet":
                text += f"Tiền ban đầu là mức cược đầu chuỗi và mức quay về sau khi thắng.\n"
                text += f"Phòng này đang nhận cược từ {provider.get('min_bet', 1000):,} đ.\n\nChọn cửa cố định hoặc random cho từng phiên."
                current = config.get("bet_side", "X")
                choices = [self.button(label, f"side:{side}", "success" if current == side else "primary")
                           for side, label in SIDES.items()]
                rows += [row for row in (choices[:4], choices[4:8], choices[8:12]) if row]
                rows.append([self.button(f"Cược {lbl}", f"presetbet:{val}") for lbl, val in BET_PRESETS])
            elif section == "progression":
                mode = self.strategy_mode(config)
                text += f"Đang dùng  {strategy}\n\n"
                if mode == "fixed":
                    text += f"Cả thắng và thua đều cược {base:,} đ."
                elif mode == "multiply":
                    factor = config.get("martingale_multiplier", 2)
                    text += f"Ví dụ thua {base:,} đ → tay sau {math.ceil(base * factor):,} đ.\nHệ số nhân tính trên tiền của tay vừa thua."
                else:
                    text += "Tay sau tính để bù tổng tiền đã thua trong chuỗi và đạt mục tiêu lãi của mức gốc.\nTỷ lệ trả dùng để tính số tiền này."
                text += "\n\nTỷ lệ trả gồm cả vốn. Ví dụ x1,92 là nhận 1.920 đ cho vé thắng 1.000 đ."
                modes = [("fixed", "Cược cố định"), ("multiply", "Nhân hệ số"), ("recover", "Bù lỗ theo tỷ lệ")]
                rows += [[self.button(label, f"mode:{value}", "success" if value == mode else "primary")]
                         for value, label in modes]
                if mode == "multiply":
                    rows.append([self.button(rate_text(value), f"factor:{key}",
                                             "success" if value == config.get("martingale_multiplier", 2) else "primary")
                                 for key, value in FACTOR_PRESETS.items()])
                rows.append([self.button(f"Trả {rate_text(value)}", f"payout:{key}",
                                         "success" if value == config.get("payout_multiplier", 1.95) else "primary")
                             for key, value in PAYOUT_PRESETS.items()])
                if mode == "fixed":
                    keys = ("payout_multiplier",)
                elif mode == "recover":
                    keys = ("payout_multiplier", "max_martingale_steps")
            elif section == "risk":
                use_max = config.get("max_when_short", False)
                text += ("Max nếu tay sau thiếu\n"
                         "Ví có 25.000 đ, tay này 15.000 đ. Nếu thua sẽ còn 10.000 đ, thấp hơn tiền tay kế tiếp → gửi max ngay tay này.\n"
                         "Max chỉ chạy khi số dư cần giữ bằng 0 và còn trong giới hạn lỗ.\n\n"
                         "Mục tiêu lãi tính theo lần chạy. Giới hạn lỗ tính trong ngày theo giờ Việt Nam.")
                use_wdtp = config.get("auto_withdraw_on_tp", True)
                rows.append([self.button(f"Max nếu tay sau thiếu · {'Bật' if use_max else 'Tắt'}",
                                         "toggle:max_when_short", "success" if use_max else "primary")])
                if provider["withdraw"]:
                    rows.append([self.button(f"💸 Auto rút /rut all khi chốt lãi · {'Bật' if use_wdtp else 'Tắt'}",
                                             "toggle:auto_withdraw_on_tp", "success" if use_wdtp else "primary")])
                if not provider["withdraw"]:
                    keys = tuple(key for key in keys if key != "auto_withdraw_at")
                    text += "\nRút tự động chưa hỗ trợ ở phòng này."
            else:
                text += "Chờ trước cược tính từ thông báo mở phiên.\nQuá thời gian chờ kết quả thì phòng tạm dừng để kiểm tra lịch sử."
            for key in keys:
                label, default, _, _, _ = SETTINGS[key]
                value = config.get(key, default)
                display = rate_text(value) if key in ("martingale_multiplier", "payout_multiplier") else f"{value:,}"
                rows.append([self.button(f"{label} · {display}", f"setting:{key}")])
            rows.append([self.button("Về tổng quan cấu hình", "config:home")])
        if common:
            text += f"\n\nChế độ sửa chung: lưu cho cả {len(PROVIDERS)} phòng (TKGame & ET88)."
        await self.send(chat_id, text, rows + [self.home()], **({"message_id": message_id} if message_id else {}))

    def strategy_mode(self, config):
        if config.get("max_martingale_steps", 8) == 0:
            return "fixed"
        return "recover" if recovery_enabled(config) else "multiply"

    def strategy_text(self, config):
        mode = self.strategy_mode(config)
        if mode == "fixed":
            return "Cược cố định"
        if mode == "recover":
            return f"Bù lỗ theo trả {rate_text(config.get('payout_multiplier', 1.95))}"
        return f"Nhân tay thua {rate_text(config.get('martingale_multiplier', 2))}"

    def save_setting(self, key, value):
        config = self.load_settings()
        settings = config.setdefault("tkgame_bot", {})
        if key in ("provider", "config_scope"):
            settings[key] = value
        else:
            profiles = settings.setdefault("room_settings", {})
            defaults = {key: value for key, value in settings.items() if key not in ("room_settings", "provider", "config_scope")}
            for provider in PROVIDERS:
                profiles.setdefault(provider, defaults.copy())
            selected = settings.get("provider", "tkgame")
            targets = list(PROVIDERS) if settings.get("config_scope") == "all" else [selected]
            for target in targets:
                if key == "mode":
                    values = {"recover_losses": value == "recover"}
                    if value == "fixed":
                        values["max_martingale_steps"] = 0
                    elif profiles[target].get("max_martingale_steps", 8) == 0:
                        values["max_martingale_steps"] = 8
                else:
                    values = {key: value}
                    if key == "martingale_multiplier":
                        values["recover_losses"] = False
                        if profiles[target].get("max_martingale_steps", 8) == 0:
                            values["max_martingale_steps"] = 8
                profiles[target].update(values)
                if target == selected:
                    settings.update(values)
        if self.expires_at is None:
            temp = CONFIG_FILE.with_suffix(".yaml.tmp")
            temp.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
            temp.replace(CONFIG_FILE)
        else:
            self.ledger.set_setting("config", json.dumps(config))
        self.confirmation = None

    async def edit_setting(self, chat_id, text):
        key, _, message_id = self.setting
        _, _, convert, minimum, maximum = SETTINGS[key]
        if key == "base_bet":
            provider = self.room_config()["provider"]
            if self.room_config().get("config_scope") == "all":
                minimum = max(minimum, *(room.get("min_bet", 1000) for room in PROVIDERS.values()))
            else:
                minimum = max(minimum, PROVIDERS[provider].get("min_bet", 1000))
        try:
            clean = text.strip()
            if key in ("martingale_multiplier", "payout_multiplier"):
                clean = clean.lower().removeprefix("x").strip()
            if convert is int and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+", clean):
                clean = clean.replace(".", "")
            value = convert(clean.replace(",", "."))
            if (not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum)
                    or (key == "payout_multiplier" and value == 1)):
                raise ValueError
        except (ValueError, OverflowError):
            await self.send(chat_id, self.setting_prompt(key))
            return
        try:
            self.save_setting(key, value)
        except OSError:
            await self.send(chat_id, "Chưa lưu được cấu hình trên máy chạy bot.")
            return
        section = next(section for section, (_, keys) in CONFIG_SECTIONS.items() if key in keys)
        await self.settings(chat_id, section, message_id=message_id)

    def setting_prompt(self, key):
        label, _, _, minimum, maximum = SETTINGS[key]
        if key == "martingale_multiplier":
            return "Hệ số gấp thếp\nNhập x1 trở lên, ví dụ x2,5. Lưu hệ số sẽ chọn chế độ nhân tiền tay thua."
        if key == "payout_multiplier":
            return "Tỷ lệ trả thưởng\nNhập tỷ lệ lớn hơn x1, ví dụ x1,92."
        if key == "base_bet":
            provider = PROVIDERS[self.room_config()["provider"]]
            if self.room_config().get("config_scope") == "all":
                minimum = max(room.get("min_bet", 1000) for room in PROVIDERS.values())
                return f"Tiền cược ban đầu | Chung {len(PROVIDERS)} phòng\nNhập từ {minimum:,} đ trở lên để đáp ứng mức tối thiểu của mọi phòng."
            return f"Tiền cược ban đầu | {provider['label']}\nNhập số tiền từ {provider.get('min_bet', 1000):,} đ trở lên, ví dụ 2000."
        if key == "max_martingale_steps":
            return "Số lần tăng cược tối đa\nNhập 0–20. Đặt 0 để cược cố định. Vượt số lần tăng đã chọn thì quay về tiền ban đầu."
        if key == "stop_loss_balance":
            return "Số dư tối thiểu cần giữ\nNhập số tiền bot phải giữ lại. Đặt 0 để cho phép dùng hết số dư khi bật Max."
        if key == "target_profit":
            return "Dừng khi lãi đạt\nNhập số tiền lãi mục tiêu của lần chạy phòng này, ví dụ 100000."
        if key == "max_daily_loss":
            return "Giới hạn lỗ trong ngày\nNhập số tiền lỗ tối đa cho phòng này. Tính từ 00:00 theo giờ Việt Nam."
        if key == "auto_withdraw_at":
            return "Rút theo mốc số dư\nNhập tổng số dư cần đạt để gửi /rut all rồi dừng cược. Đặt 0 để tắt."
        return f"Nhập «{label}» từ {minimum:g} đến {maximum:g}."

    async def add_menu(self, chat_id, *, message_id=None):
        self.phone_waiter = None
        if self.manager:
            text = (
                "➕ Thêm tài khoản Telegram\n\n"
                "Chọn 1 trong các cách kết nối bên dưới:\n"
                "• 🔑 Dán StringSession: Dán chuỗi session thẳng vào chat (tự xóa tin nhắn ngay khi xong).\n"
                "• 📱 SĐT + OTP + 2FA: Nhập số điện thoại trực tiếp trong chat.\n"
                "• 📷 Quét mã QR: Quét nhanh bằng app Telegram."
            )
        elif not self.owner_id:
            text = "Gửi /id rồi cấu hình chủ bot và thông tin Telethon."
        else:
            text = "Đã xác nhận chủ bot. Cần cấu hình TG_API_ID và TG_API_HASH để thêm phiên."
        row1 = [self.button("🔑 Dán StringSession", "strlogin", "success"), self.button("📱 SĐT (OTP + 2FA)", "phone", "primary")]
        rows = [row1, [self.button("📷 Quét QR", "qr", "primary")]]
        if self.expires_at is None:
            rows.append([self.button("📁 Nạp file .session", "file", "primary")])
        rows.append(self.home())
        await self.send(chat_id, text, rows, message_id=message_id)

    async def start_string_login(self, chat_id, *, message_id=None):
        if not self.manager:
            await self.send(chat_id, "Chưa cấu hình TG_API_ID / TG_API_HASH.", [self.home()], message_id=message_id)
            return
        if self.login_task and not self.login_task.done():
            self.login_task.cancel()
        loop = asyncio.get_running_loop()
        str_fut = loop.create_future()
        self.phone_waiter = {"step": "string", "future": str_fut, "chat_id": chat_id}
        await self.send(
            chat_id,
            "🔑 Đăng nhập bằng StringSession\n\n"
            "Dán chuỗi Telethon StringSession vào chat ngay bên dưới.\n"
            "Tin nhắn chứa chuỗi session sẽ tự động bị xóa ngay để bảo mật.",
            [[self.button("Hủy", "add", "danger")]],
            message_id=message_id,
        )

        async def _flow():
            try:
                sess_str = await asyncio.wait_for(str_fut, timeout=300)
                base_name, me, _ = await self.manager.login_with_session_string(sess_str)
                uname = f"@{me.username}" if getattr(me, "username", None) else (me.first_name or base_name)
                if hasattr(self, "accounts"):
                    self.accounts[base_name] = uname
                self.save_state()
                await self.send(
                    chat_id,
                    f"✅ Đăng nhập thành công!\n\nTài khoản: {uname} ({base_name})\n"
                    "Đã lưu file .session và xóa tin nhắn chứa chuỗi session.",
                    [[self.button("👤 Quản lý tài khoản", "sessions")], self.home()],
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                await self.send(
                    chat_id,
                    f"❌ Không đăng nhập được bằng StringSession: {exc}",
                    [[self.button("Thử lại", "strlogin")], self.home()],
                )
            finally:
                self.phone_waiter = None

        self.login_task = asyncio.create_task(_flow())

    async def start_phone_login(self, chat_id, *, message_id=None):
        if not self.manager:
            await self.send(chat_id, "Chưa cấu hình TG_API_ID / TG_API_HASH.", [self.home()], message_id=message_id)
            return
        if self.login_task and not self.login_task.done():
            self.login_task.cancel()
        loop = asyncio.get_running_loop()
        phone_fut = loop.create_future()
        self.phone_waiter = {"step": "phone", "future": phone_fut, "chat_id": chat_id}
        await self.send(
            chat_id,
            "📱 Đăng nhập bằng SĐT (OTP + 2FA)\n\n"
            "Nhập số điện thoại Telegram của bạn (VD: 0912345678 hoặc +84912345678):",
            [[self.button("❌ Hủy", "phone_cancel", "danger")]],
            message_id=message_id,
        )
        self.login_task = asyncio.create_task(self._run_phone_login_flow(chat_id, phone_fut))

    async def _run_phone_login_flow(self, chat_id, phone_fut):
        try:
            raw_phone = await asyncio.wait_for(phone_fut, timeout=180)
            phone = re.sub(r"[\s\-().]", "", raw_phone.strip())
            if phone.startswith("0") and len(phone) >= 9:
                phone = "+84" + phone[1:]
            elif not phone.startswith("+"):
                phone = "+" + phone
            name = f"sdt_{phone[-4:]}_{secrets.token_hex(2)}"

            async def otp_cb():
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                self.phone_waiter = {"step": "otp", "future": fut, "chat_id": chat_id}
                await self.send(
                    chat_id,
                    f"📩 Đã gửi mã OTP tới {phone}\n\n"
                    "Nhập mã OTP (gợi ý: nhập cách nhau bằng dấu cách VD: 1 2 3 4 5 để tránh Telegram tự hủy mã):",
                    [[self.button("❌ Hủy", "phone_cancel", "danger")]],
                )
                code = await asyncio.wait_for(fut, timeout=180)
                return re.sub(r"\s+", "", code.strip())

            async def pass_cb():
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                self.phone_waiter = {"step": "2fa", "future": fut, "chat_id": chat_id}
                await self.send(
                    chat_id,
                    "🔐 Xác thực 2 bước (2FA)\n\nNhập mật khẩu 2FA của tài khoản (tin nhắn sẽ tự xóa để bảo mật):",
                    [[self.button("❌ Hủy", "phone_cancel", "danger")]],
                )
                return (await asyncio.wait_for(fut, timeout=180)).strip()

            await self.manager.login_with_phone(name, phone, otp_callback=otp_cb, password_callback=pass_cb)
            await self.refresh_account(name)
            await self.send(
                chat_id,
                f"✅ Kết nối thành công!\n\nTài khoản: {self.account_label(name)} ({name})\n"
                "Đã lưu session, sẵn sàng chạy Auto Cược & Auto Code.",
                [
                    [self.button("📱 Thêm nick khác", "phone"), self.button("👥 Danh sách phiên", "sessions")],
                    self.home(),
                ],
            )
        except asyncio.CancelledError:
            pass
        except TimeoutError:
            await self.send(chat_id, "⌛ Hết thời gian chờ nhập thông tin.", [[self.button("🔄 Thử lại", "phone")], self.home()])
        except Exception as exc:
            await self.send(chat_id, f"❌ Đăng nhập thất bại\n\n{exc}", [[self.button("🔄 Thử lại", "phone")], self.home()])
        finally:
            self.phone_waiter = None

    async def add_qr(self, chat_id):
        name = f"qr_{secrets.token_hex(4)}"
        message_id = None

        async def show_qr(url):
            nonlocal message_id
            buffer = io.BytesIO()
            qrcode.make(url).save(buffer, format="PNG")
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            form.add_field("caption", "Trên điện thoại đã đăng nhập, vào Telegram → Cài đặt → Thiết bị → Liên kết thiết bị để quét mã này. QR có hiệu lực trong thời gian ngắn.")
            form.add_field("protect_content", "true")
            form.add_field("photo", buffer.getvalue(), filename="login.png", content_type="image/png")
            sent = await self.api("sendPhoto", form=form)
            message_id = sent["message_id"]

        try:
            await self.manager.login_with_qr(name, show_qr)
        except SessionPasswordNeededError:
            text = "Telegram yêu cầu 2FA cho lần đăng nhập này. Phiên hiện có vẫn có thể dùng qua /sessions."
        except TimeoutError:
            text = "Mã QR đã hết hạn. Mở /add để tạo mã mới."
        except ValueError:
            text = "Hãy quét QR bằng đúng tài khoản đã nhận key."
        except Exception as error:
            logger.warning("Đăng nhập QR thất bại (%s)", type(error).__name__)
            text = "Telegram chưa xác nhận được đăng nhập QR. Mở /add để thử lại."
        else:
            await self.refresh_account(name)
            text = f"Kết nối thành công\nTài khoản  {self.account_label(name)}\nMở Các phòng của tôi để bắt đầu."
        finally:
            if message_id:
                try:
                    await self.api("deleteMessage", chat_id=chat_id, message_id=message_id)
                except (APIError, aiohttp.ClientError, TimeoutError):
                    pass
        try:
            await self.send(chat_id, text, [[self.button("Danh sách phiên", "sessions", "primary")]])
        except (APIError, aiohttp.ClientError, TimeoutError):
            logger.warning("Không gửi được thông báo kết quả QR.")

    async def sessions(self, chat_id, page=0, *, message_id=None):
        names = sorted(name for name in self.manager.list_sessions() if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name))
        pages = max(1, (len(names) + 7) // 8)
        page = min(max(0, page), pages - 1)
        for name in names[page * 8:page * 8 + 8]:
            await self.refresh_account(name)
        rows = [[self.button(self.account_label(name) + f" · {sum(game_key(name, room) in self.active for room in PROVIDERS)}/{len(PROVIDERS)} phòng", f"view:{name}", "success" if any(game_key(name, room) in self.active for room in PROVIDERS) else "primary")]
                for name in names[page * 8:page * 8 + 8]]
        if pages > 1:
            nav = []
            if page:
                nav.append(self.button("‹ Trang trước", f"sessions:{page - 1}"))
            if page + 1 < pages:
                nav.append(self.button("Trang sau ›", f"sessions:{page + 1}"))
            rows.append(nav)
        rows += [[self.button("Thêm phiên", "add", "success")], self.home()]
        await self.send(chat_id, f"👥 Phiên Telegram · {page + 1}/{pages}" if names else "👥 Chưa có phiên Telegram.", rows, message_id=message_id)

    def details(self, name):
        if name not in self.active:
            return f"{name} · Đã dừng"
        stats = self.active[name].get_stats()
        state = {"waiting": "Chờ phiên", "betting": "Chờ kết quả", "paused": "Tạm dừng", "stopped": "Đã dừng"}
        reason = f"\nLý do: {stats['pause_reason']}" if stats.get("pause_reason") else ""
        recent = f"\nThông báo nhóm gần nhất: #{stats['last_round']}" if stats["last_round"] else "\nĐang chờ thông báo phiên mới trong nhóm."
        if stats["group_error"]:
            recent += f"\nLỗi đọc nhóm: {stats['group_error']}"
        if stats["last_sent"]:
            round_id, command = stats["last_sent"]
            recent += f"\nLệnh đã gửi: {command} · phiên #{round_id}"
        payout = rate_text(stats["payout_multiplier"])
        strategy = f"Bù lỗ theo {payout}" if stats["recover_losses"] else rate_text(stats["martingale_multiplier"])
        return (
            f"{stats.get('provider', 'TKGame')} | {stats['session']} · {state.get(stats['state'], stats['state'])}\n"
            f"Số dư: {stats['balance']:,} đ | Lãi/lỗ: {stats['profit']:+,} đ\n"
            f"Cửa: {SIDES[stats['bet_side']]} | Mức cược: {stats['current_bet']:,} đ\n"
            f"Gấp thếp: {strategy} | Trả: {payout}\n"
            f"Thắng/thua: {stats['wins']}/{stats['losses']}{reason}{recent}"
        )

    async def view(self, chat_id, name, *, message_id=None):
        await self.refresh_account(name)
        rows = []
        summaries = []
        for provider, info in PROVIDERS.items():
            key = game_key(name, provider)
            summaries.append(self.details(key) if key in self.active else f"{info['label']} · Đã dừng")
            bot = self.active.get(key)
            running = bot and bot.state.state in (BotState.WAITING, BotState.BETTING) and not bot.stop_after_round
            if running:
                rows.append([self.button(f"{info['label']} · Đang bật", f"game:{key}", "success"),
                             self.button("Tắt", f"stop:{key}", "danger"),
                             self.button("Cấu hình", f"roomcfg:{key}")])
            else:
                rows.append([self.button(f"Bật {info['label']}", f"quick:{key}", "success"),
                             self.button("Cấu hình", f"roomcfg:{key}")])
        rows.insert(0, [self.button("Bật tất cả", f"all_on:{name}", "success"),
                        self.button("Tắt tất cả", f"all_off:{name}", "danger")])
        rows += [[self.button("Làm mới", f"view:{name}"), self.button("Cấu hình phòng", "config:home")],
                 [self.button("Danh sách phiên", "sessions")], self.home()]
        snaps = self.account_snapshots.get(name, {})
        snap_lines = []
        for prov, label in (("tkgame", "TKGame"), ("et88", "ET88")):
            info = snaps.get(prov)
            if info:
                snap_lines.append(f"{label}: {info.balance_tk:,} đ · {info.vip_level or 'VIP'} · Cược ngày {info.bet_today:,} đ · Nạp {info.total_deposit:,} đ · Rút {info.total_withdraw:,} đ")
        snap_note = ("\n".join(snap_lines) + "\n\n") if snap_lines else ""
        text = f"👥 {self.account_label(name)}\n\n" + snap_note + "\n\n".join(summaries)
        await self.send(chat_id, text, rows, **({"message_id": message_id} if message_id else {}))

    async def game_view(self, chat_id, key, *, message_id=None):
        name, provider = split_game(key)
        rows = [[self.button("Làm mới", f"game:{key}"),
                 self.button("Dừng phòng", f"stop:{key}", "danger")],
                [self.button("Đổi tiền cược ban đầu", f"livebet:{key}")],
                [self.button("Các phòng của phiên", f"view:{name}")], self.home()]
        if key not in self.active:
            rows[0] = [self.button(f"Bật {PROVIDERS[provider]['label']}", f"quick:{key}", "success")]
            rows.pop(1)
        text = self.details(key) if key in self.active else f"{PROVIDERS[provider]['label']} | {self.account_label(name)}\nPhòng đã dừng."
        await self.send(chat_id, text, rows, **({"message_id": message_id} if message_id else {}))

    async def stop_game(self, key):
        name, _ = split_game(key)
        bot = self.active.get(key)
        if bot is None:
            return
        if bot.state.state == BotState.BETTING:
            bot.stop_after_round = True
            bot.pause_reason = "Đã yêu cầu dừng. Đang chờ chốt tay đã gửi."
            bot.save_state()
            self.refresh_report()
            return
        if self.ledger:
            self.ledger.enable_job(key, False)
        self.active.pop(key)
        await bot.stop()
        self.refresh_report()
        in_autocode = self.auto_code and self.auto_code.running and any(w.client is bot.client for w in self.auto_code.workers.values())
        if not in_autocode and not any(existing.client is bot.client for existing in self.active.values()):
            self.manager.active_clients.pop(name, None)
            await bot.client.disconnect()

    async def run_session(self, chat_id, name, config, *, checkpoint=None, quiet=False):
        if not self.has_access() and (checkpoint or {}).get("state") != BotState.BETTING.value:
            return
        provider = config.get("provider", "tkgame")
        key = game_key(name, provider)
        if key in self.active:
            if not quiet:
                await self.game_view(chat_id, key)
            return
        if name not in self.manager.list_sessions():
            await self.send(chat_id, "Phiên này không còn trong danh sách.")
            return
        client = None
        bot = None
        try:
            async with asyncio.timeout(35):
                client = await self.manager.login_with_session_file(name)
                user = await client.get_me()
                self.remember_account(name, user)
                for existing in self.active.values():
                    if existing.provider_key == provider and (await existing.client.get_me()).id == user.id:
                        raise ValueError("Tài khoản này đã chạy ở phòng này qua một phiên khác.")
                bot = AutoBetBot(client, name, config, ledger=self.ledger, report=self.report_owner,
                                 account_name=self.account_label(name),
                                 persistence_key=key if self.ledger else None,
                                 sync_hub=self.sync_hub)
                bot.report = lambda text, key=key: self.report_owner(text, key)
                bot.access_allowed = self.has_access
                await bot.start(checkpoint=checkpoint)
                if self.ledger:
                    self.ledger.enable_job(key)
        except Exception as error:
            if bot:
                await bot.stop()
            in_autocode = self.auto_code and self.auto_code.running and any(w.client is client for w in self.auto_code.workers.values())
            if client and not in_autocode and not any(existing.client is client for existing in self.active.values()):
                self.manager.active_clients.pop(name, None)
                await client.disconnect()
            logger.warning("Không mở được phiên %s (%s)", name, type(error).__name__)
            if isinstance(error, (RuntimeError, ValueError)):
                detail = str(error)
            elif isinstance(error, TimeoutError):
                detail = "Telegram phản hồi quá thời gian chờ."
            else:
                detail = f"Telegram trả về lỗi {type(error).__name__}."
            if not quiet:
                await self.send(chat_id, f"Không khởi động được phòng cho {self.account_label(name)}. {detail}")
            return
        self.active[key] = bot
        if self.active or self.report_message_id:
            self.refresh_report()
        if not quiet:
            await self.game_view(chat_id, key)

    async def restore_jobs(self):
        if not self.ledger:
            return
        for key, config, checkpoint in self.ledger.jobs():
            if not self.has_access() and (checkpoint or {}).get("state") != BotState.BETTING.value:
                self.ledger.enable_job(key, False)
                continue
            name, provider = split_game(key)
            config["provider"] = provider
            await self.run_session(self.owner_id, name, config, checkpoint=checkpoint, quiet=True)
        if self.active or self.report_message_id:
            self.refresh_report()

    async def turn_on(self, chat_id, name, provider):
        key = game_key(name, provider)
        existing = self.active.get(key)
        if existing and existing.stop_after_round and existing.state.state == BotState.BETTING:
            existing.stop_after_round = False
            existing.pause_reason = ""
            existing.save_state()
        if existing and existing.state.state == BotState.PAUSED and existing.state.current_round is None:
            await self.stop_game(key)
        await self.run_session(chat_id, name, self.room_config(provider), quiet=True)


    def _ensure_autocode(self):
        if self.auto_code is None and self.manager:
            cfg = self.load_settings().get("tkgame_bot", {}).get("auto_code", {})
            state_file = Path(self.manager.directory) / "autocode_state.json"
            self.auto_code = AutoCodeManager(
                self.manager,
                cfg,
                state_file=state_file,
                notify_cb=lambda text: self.report_owner(text, "autocode") if self.owner_id else None,
                active_bet_clients=lambda: {b.client for b in self.active.values()},
            )
        return self.auto_code

    async def autocode_menu(self, chat_id, *, message_id=None):
        if not self.manager:
            await self.send(chat_id, "Chưa cấu hình SessionManager.", [self.home()], **({"message_id": message_id} if message_id else {}))
            return
        ac = self._ensure_autocode()
        sessions = self.manager.list_sessions()
        status_txt = f"🟢 ĐANG CHẠY ({len(ac.workers)}/{len(sessions)} tài khoản)" if ac and ac.running else "⚪ ĐÃ DỪNG"
        max_c = ac.cfg.get("max_codes_per_account_per_drop", 2)
        ch_id = ac.cfg.get("channel_id", -1004461619286)
        bot_id = ac.cfg.get("bot_id", 8415539106)
        text = (
            f"🎁 Auto Code OCR (TKGame)\n\n"
            f"Trạng thái: {status_txt}\n"
            f"Kênh theo dõi: {ch_id}\n"
            f"Bot nhận code: @tkgame ({bot_id})\n"
            f"Giới hạn: {max_c} code / tài khoản / đợt\n"
            f"Tổng số tài khoản đã lưu: {len(sessions)}\n\n"
            "• Tự động đọc ảnh bằng OCR & bỏ qua mã đã gạch đỏ.\n"
            "• Quét realtime khi kênh cập nhật ảnh mới.\n"
            "• Tự chia code song song cho tất cả tài khoản Telegram."
        )
        rows = []
        if ac and ac.running:
            rows.append([self.button("Tắt Auto Code", "autocode:stop", "danger")])
        else:
            rows.append([self.button("Bật Auto Code (Tất cả TK)", "autocode:start", "success")])
        rows.append([self.button("Lịch sử nhận code", "autocode:stats"), self.button("Thêm tài khoản", "add")])
        rows.append([self.button("Làm mới", "autocode")])
        rows.append(self.home())
        await self.send(chat_id, text, rows, **({"message_id": message_id} if message_id else {}))

    async def autocode_stats(self, chat_id, *, message_id=None):
        ac = self._ensure_autocode()
        claims = ac.state.recent_claims(10) if ac else []
        if not claims:
            text = "🎁 Lịch sử nhận code\n\nChưa có code nào được nhận thành công."
        else:
            lines = ["🎁 10 code nhận thành công gần nhất:\n"]
            for c in claims:
                lines.append(f"• {c['code']} | {c.get('account')} | {c.get('amount', '')} ({c.get('time', '')})")
            text = "\n".join(lines)
        await self.send(
            chat_id,
            text,
            [[self.button("Quay lại Auto Code", "autocode")], self.home()],
            **({"message_id": message_id} if message_id else {}),
        )


    async def _run_on_all_sessions(self, target_provider: str, command_text: str, *, in_group: bool = False):
        names = sorted(self.manager.list_sessions())
        if not names:
            return ["Chưa có tài khoản Telegram nào."]
        provider_info = PROVIDERS[target_provider]
        target_addr = provider_info["group"] if in_group else provider_info["bot"]
        results = []
        for name in names:
            opened = name not in self.manager.active_clients
            client = None
            try:
                client = await self.manager.login_with_session_file(name)
                entity = await client.get_entity(target_addr)
                await client.send_message(entity, command_text)
                if not in_group:
                    await asyncio.sleep(1.2)
                    msgs = await client.get_messages(entity, limit=1)
                    reply = (msgs[0].raw_text or "").strip().splitlines()[0][:90] if msgs and not msgs[0].out else "Đã gửi"
                else:
                    reply = "Đã gửi vào nhóm"
                results.append(f"• {self.account_label(name)} ({name}): {reply}")
            except Exception as exc:
                results.append(f"• {self.account_label(name)} ({name}): Lỗi ({type(exc).__name__})")
            finally:
                in_ac = self.auto_code and self.auto_code.running and any(w.client is client for w in self.auto_code.workers.values())
                if opened and client and not in_ac and not any(b.client is client for b in self.active.values()):
                    self.manager.active_clients.pop(name, None)
                    await client.disconnect()
        return results




    async def _withdraw_all_sessions(self, target_provider: str):
        names = sorted(self.manager.list_sessions())
        if not names:
            return ["Chưa có tài khoản Telegram nào."]
        provider_info = PROVIDERS[target_provider]
        results = []
        for name in names:
            opened = name not in self.manager.active_clients
            client = None
            try:
                client = self.manager.active_clients.get(name)
                if not client:
                    client = await self.manager.connect_session(name)
                entity = await client.get_entity(provider_info["bot_id"] or provider_info["bot"])
                parsed = await send_withdraw_and_watch(
                    client=client,
                    bot_entity=entity,
                    withdraw_cmd="/rut all",
                    account_name=self.account_label(name),
                    provider_label=provider_info["label"],
                    report_cb=lambda txt: self.report_owner(txt, "wallet"),
                    timeout_initial=8.0,
                )
                if parsed.get("status") == "success":
                    results.append(f"✅ {self.account_label(name)}: Rút thành công {parsed.get('order_id', '')}")
                elif parsed.get("status") == "pending":
                    amt = f"{parsed['amount']:,} đ" if parsed.get("amount") else ""
                    results.append(f"⏳ {self.account_label(name)}: Đã gửi yêu cầu {amt} ({parsed.get('order_id', '')}) — đang theo dõi")
                elif parsed.get("status") == "failed":
                    results.append(f"❌ {self.account_label(name)}: {parsed.get('raw', '')[:120]}")
                else:
                    results.append(f"📡 {self.account_label(name)}: Đã gửi /rut all, đang chờ phản hồi từ {provider_info['bot']}")
            except Exception as exc:
                results.append(f"❌ {self.account_label(name)}: {exc}")
                if opened and client:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
        return results

    async def refresh_balances(self, names=None, providers=("tkgame", "et88")):
        if not self.manager:
            return
        names = names or sorted(self.manager.list_sessions())
        for name in names:
            await self.refresh_account(name)
            snaps = self.account_snapshots.setdefault(name, {})
            # Nếu phòng đang chạy đã có last_account_info thì ưu tiên lấy nhanh
            missing_provs = []
            for prov in providers:
                bot = self.active.get(game_key(name, prov))
                if bot and getattr(bot, "last_account_info", None):
                    snaps[prov] = bot.last_account_info
                else:
                    missing_provs.append(prov)
            if not missing_provs:
                continue

            opened = name not in self.manager.active_clients
            client = None
            try:
                async with asyncio.timeout(15):
                    client = await self.manager.login_with_session_file(name)
                    me = await client.get_me()
                    for prov in missing_provs:
                        pinfo = PROVIDERS[prov]
                        try:
                            bot_ent = await client.get_entity(pinfo["bot"])
                            await client.send_message(bot_ent, pinfo["account"])
                            await asyncio.sleep(1.1)
                            msgs = await client.get_messages(bot_ent, limit=3)
                            for m in msgs:
                                if not m.out and m.raw_text:
                                    info = pinfo["parser"].is_account_info(m.raw_text)
                                    if info and info.user_id == me.id:
                                        snaps[prov] = info
                                        break
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                in_ac = self.auto_code and self.auto_code.running and any(w.client is client for w in self.auto_code.workers.values())
                if opened and client and not in_ac and not any(b.client is client for b in self.active.values()):
                    self.manager.active_clients.pop(name, None)
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

    def _snapshot_note_lines(self, names):
        if not names:
            return "Chưa có tài khoản nào. Bấm ➕ Thêm tài khoản Telegram."
        lines = []
        for name in names[:10]:
            label = self.account_label(name)
            snaps = self.account_snapshots.get(name, {})
            parts = []
            vip = ""
            for prov, tag in (("tkgame", "TK"), ("et88", "ET")):
                info = snaps.get(prov)
                bot = self.active.get(game_key(name, prov))
                if info:
                    parts.append(f"{tag}: {info.balance_tk:,} đ")
                    if not vip and getattr(info, "vip_level", ""):
                        vip = info.vip_level
                elif bot:
                    parts.append(f"{tag}: {bot.state.current_balance:,} đ")
                else:
                    parts.append(f"{tag}: --")
            vip_txt = f" · {vip}" if vip else ""
            lines.append(f"• {label}: " + " | ".join(parts) + vip_txt)
        if len(names) > 10:
            lines.append(f"… và {len(names) - 10} tài khoản khác")
        return "\n".join(lines)

    async def autobet_menu(self, chat_id, *, message_id=None):
        names = sorted(self.manager.list_sessions()) if self.manager else []
        for name in names:
            for prov in ("tkgame", "et88"):
                bot = self.active.get(game_key(name, prov))
                if bot and getattr(bot, "last_account_info", None):
                    self.account_snapshots.setdefault(name, {})[prov] = bot.last_account_info
        room_labels = {"tkgame": "TKGame", "et88": "ET88", "both": "TKGame + ET88"}
        side_labels = {"TX": "Tài / Xỉu", "CL": "Chẵn / Lẻ", "XIEN": "Xiên", "ALL": "Tất cả"}
        note_block = self._snapshot_note_lines(names)
        ref_prov = "tkgame" if self.ab_room == "both" else self.ab_room
        rcfg = self.room_config(ref_prov)
        tp_val = rcfg.get("target_profit", 200000)
        sl_val = rcfg.get("max_daily_loss", 500000)
        wd_val = rcfg.get("auto_withdraw_at", 200000)
        wdtp = rcfg.get("auto_withdraw_on_tp", True)
        fmt_opt = lambda v: f"{v:,} đ" if v > 0 else "Tắt"
        text = (
            f"🎲 Mở Auto Cược\n\n"
            f"{note_block}\n\n"
            f"Phòng: {room_labels.get(self.ab_room, self.ab_room)} · "
            f"Cửa: {side_labels.get(self.ab_side, self.ab_side)} · "
            f"Cược: {self.ab_bet:,} đ\n"
            f"Chốt lãi: {fmt_opt(tp_val)} · Dừng lỗ: {fmt_opt(sl_val)} · Auto rút: {fmt_opt(wd_val)}\n"
            f"Rút /rut all khi chốt lãi: {'Bật' if wdtp else 'Tắt'} · Đang chạy: {len(self.active)} phòng"
        )
        bet_row = [
            self.button(f"{'✓ ' if self.ab_bet == val else ''}{lbl}", f"abbet:{val}")
            for lbl, val in BET_PRESETS
        ]
        rows = [
            [
                self.button(f"{'✓ ' if self.ab_room == 'tkgame' else ''}TKGame", "abroom:tkgame"),
                self.button(f"{'✓ ' if self.ab_room == 'et88' else ''}ET88", "abroom:et88"),
                self.button(f"{'✓ ' if self.ab_room == 'both' else ''}Cả 2", "abroom:both"),
            ],
            [
                self.button(f"{'✓ ' if self.ab_side == 'TX' else ''}T/X", "abside:TX"),
                self.button(f"{'✓ ' if self.ab_side == 'CL' else ''}C/L", "abside:CL"),
                self.button(f"{'✓ ' if self.ab_side == 'XIEN' else ''}Xiên", "abside:XIEN"),
                self.button(f"{'✓ ' if self.ab_side == 'ALL' else ''}Tất cả", "abside:ALL"),
            ],
            bet_row,
            [
                self.button("🎯 Chốt lãi", "abcfg:target_profit"),
                self.button("🛑 Dừng lỗ", "abcfg:max_daily_loss"),
                self.button("💸 Auto rút", "abcfg:auto_withdraw_at"),
            ],
            [self.button(f"💸 Rút /rut all khi chốt lãi: {'Bật' if wdtp else 'Tắt'}", "abcfg:wdtp")],
            [self.button("🚀 Chạy tất cả tài khoản", "autobet:run_all", "success"), self.button("👤 Chọn nick riêng", "sessions")],
            [self.button("🔄 Kiểm tra số dư", "autobet:refresh_bal"), self.button("🛑 Tắt tất cả", "autobet:stop_all", "danger")],
            self.home(),
        ]
        await self.send(chat_id, text, rows, **({"message_id": message_id} if message_id else {}))

    async def tools_menu(self, chat_id, *, message_id=None):
        self.tool_input = None
        sessions = self.manager.list_sessions() if self.manager else []
        text = (
            f"⚡ Tiện ích & Lệnh nhanh (TKGame & ET88)\n\n"
            f"Tài khoản sẵn sàng: {len(sessions)}\n"
            "Chạy đồng loạt trên tất cả tài khoản Telegram đã kết nối:"
        )
        rows = [
            [self.button("💰 Số dư TKGame", "tool:bal_tk"), self.button("💰 Số dư ET88", "tool:bal_et")],
            [self.button("📅 Điểm danh TKGame (/sign + /baodanh)", "tool:sign_tk")],
            [self.button("💸 Rút hết TKGame (/rut all)", "tool:rut_tk"), self.button("💸 Rút hết ET88 (/rut all)", "tool:rut_et")],
            [self.button("🎁 Nhập Code TKGame", "tool:code_tk"), self.button("🎁 Nhập Code ET88", "tool:code_et")],
            [self.button("📢 Gửi lệnh tới TKGame", "tool:cmd_tk"), self.button("📢 Gửi lệnh tới ET88", "tool:cmd_et")],
            self.home(),
        ]
        await self.send(chat_id, text, rows, **({"message_id": message_id} if message_id else {}))

    async def dispatch(self, chat_id, user_id, action, arg="", *, message_id=None):
        if not self.has_access():
            await self.send(chat_id, "Gói đã hết hạn\nDùng /key để gia hạn.")
            return
        if action == "id":
            await self.send(chat_id, f"Telegram ID của bạn: {user_id}")
        elif action == "key":
            await self.send(chat_id, "Key và thời hạn\nMở /key để xem gói của bạn.")
        elif not self.owner_id:
            if action == "add":
                await self.add_menu(chat_id, message_id=message_id)
            elif action == "home":
                await self.menu(chat_id, message_id=message_id)
            elif action in ("file", "qr", "status", "sessions", "config"):
                await self.send(chat_id, "Gửi /id rồi cấu hình TG_OWNER_ID và thông tin Telethon trên máy chạy bot.", [self.home()])
        elif user_id != self.owner_id:
            await self.send(chat_id, "Menu này dành cho chủ bot.")
        elif action == "home":
            await self.menu(chat_id, message_id=message_id)
        elif action == "reset_total" and self.ledger:
            self.ledger.reset_total()
            self.report_owner("Mốc thống kê mới\nTổng lãi/lỗ hiển thị đã về 0.", "reset")
            await self.settings(chat_id, "home", message_id=message_id)
        elif action in ("all_on", "all_off") and arg in self.manager.list_sessions():
            for provider in PROVIDERS:
                key = game_key(arg, provider)
                if action == "all_off":
                    await self.stop_game(key)
                else:
                    await self.turn_on(chat_id, arg, provider)
            await self.view(chat_id, arg, message_id=message_id)
        elif action in ("config", "room"):
            await self.settings(chat_id, arg if arg in CONFIG_SECTIONS or arg == "home" else "home", message_id=message_id)
        elif action == "scope" and arg in ("all", "room"):
            self.save_setting("config_scope", arg)
            await self.settings(chat_id, "home", message_id=message_id)
        elif action == "provider" and arg in PROVIDERS:
            try:
                self.save_setting("provider", arg)
            except OSError:
                await self.send(chat_id, "Chưa lưu được lựa chọn phòng.")
            else:
                await self.settings(chat_id, "home", message_id=message_id)
        elif ((action == "side" and arg in SIDES) or (action == "toggle" and arg in ("recover_losses", "max_when_short", "auto_withdraw_on_tp"))
              or (action == "factor" and arg in FACTOR_PRESETS) or (action == "payout" and arg in PAYOUT_PRESETS)
              or (action == "mode" and arg in ("fixed", "multiply", "recover"))):
            try:
                if action == "side":
                    self.save_setting("bet_side", arg)
                elif action == "mode":
                    self.save_setting("mode", arg)
                elif action == "factor":
                    self.save_setting("martingale_multiplier", FACTOR_PRESETS[arg])
                elif action == "payout":
                    self.save_setting("payout_multiplier", PAYOUT_PRESETS[arg])
                else:
                    config = self.room_config()
                    current = recovery_enabled(config) if arg == "recover_losses" else config.get(arg, False)
                    self.save_setting(arg, not current)
            except OSError:
                await self.send(chat_id, "Chưa lưu được cấu hình trên máy chạy bot.")
            else:
                section = "bet" if action == "side" else "risk" if arg == "max_when_short" else "progression"
                await self.settings(chat_id, section, message_id=message_id)
        elif action == "presetbet" and arg.isdigit() and int(arg) >= 1000:
            self.save_setting("base_bet", int(arg))
            await self.settings(chat_id, "bet", message_id=message_id)
        elif action == "setting" and arg in SETTINGS:
            self.setting = (arg, time.monotonic() + 180, message_id)
            section = next(section for section, (_, keys) in CONFIG_SECTIONS.items() if arg in keys)
            await self.send(chat_id, self.setting_prompt(arg),
                            [[self.button("Quay lại", f"config:{section}", "danger")]],
                            **({"message_id": message_id} if message_id else {}))
        elif action == "add":
            await self.add_menu(chat_id, message_id=message_id)
        elif action == "autobet":
            if arg == "refresh_bal" and self.manager:
                await self.refresh_balances()
                await self.autobet_menu(chat_id, message_id=message_id)
                return
            if arg == "run_all" and self.manager:
                providers = ["tkgame", "et88"] if self.ab_room == "both" else [self.ab_room]
                names = sorted(self.manager.list_sessions())
                await self.refresh_balances(names, providers)
                started = 0
                for sname in names:
                    for prov in providers:
                        cfg = self.room_config(prov)
                        cfg["bet_side"] = self.ab_side
                        cfg["base_bet"] = self.ab_bet
                        await self.run_session(chat_id, sname, cfg, quiet=True)
                        if game_key(sname, prov) in self.active:
                            started += 1
                await self.autobet_menu(chat_id, message_id=message_id)
                return
            elif arg == "stop_all":
                for key in list(self.active.keys()):
                    await self.stop_game(key)
                await self.autobet_menu(chat_id, message_id=message_id)
                return
            await self.autobet_menu(chat_id, message_id=message_id)
        elif action == "abroom" and arg in ("tkgame", "et88", "both"):
            self.ab_room = arg
            await self.autobet_menu(chat_id, message_id=message_id)
        elif action == "abside" and arg in ("TX", "CL", "XIEN", "ALL"):
            self.ab_side = arg
            await self.autobet_menu(chat_id, message_id=message_id)
        elif action == "abbet" and arg.isdigit() and int(arg) >= 1000:
            self.ab_bet = int(arg)
            await self.autobet_menu(chat_id, message_id=message_id)
        elif action == "abcfg":
            if arg == "wdtp":
                cur = self.room_config("tkgame").get("auto_withdraw_on_tp", True)
                self.save_config({"auto_withdraw_on_tp": not cur}, common=True)
                await self.autobet_menu(chat_id, message_id=message_id)
                return
            if arg in ("target_profit", "max_daily_loss", "auto_withdraw_at"):
                self.setting = (arg, time.monotonic() + 180, message_id)
                label, default, _, _, _ = SETTINGS[arg]
                cur = self.room_config("tkgame").get(arg, default)
                await self.send(
                    chat_id,
                    f"⚙️ {label}\nHiện tại: {cur:,} đ\n\nNhập số tiền mới (VNĐ, nhập 0 để tắt):",
                    [[self.button("Quay lại Auto Cược", "autobet")]],
                    **({"message_id": message_id} if message_id else {}),
                )
                return
        elif action == "tools":
            await self.tools_menu(chat_id, message_id=message_id)
        elif action == "tool" and self.manager:
            if arg == "bal_tk":
                res = await self._run_on_all_sessions("tkgame", "Tài khoản")
                await self.send(chat_id, "💰 Số dư TKGame:\n" + "\n".join(res), [[self.button("Quay lại", "tools")]])
            elif arg == "bal_et":
                res = await self._run_on_all_sessions("et88", "Tài Khoản")
                await self.send(chat_id, "💰 Số dư ET88:\n" + "\n".join(res), [[self.button("Quay lại", "tools")]])
            elif arg == "sign_tk":
                r1 = await self._run_on_all_sessions("tkgame", "/sign", in_group=True)
                r2 = await self._run_on_all_sessions("tkgame", "/baodanh")
                await self.send(chat_id, "📅 Điểm danh (/sign) & Fan cứng (/baodanh):\n" + "\n".join(r1 + r2), [[self.button("Quay lại", "tools")]])
            elif arg == "rut_tk":
                res = await self._withdraw_all_sessions("tkgame")
                await self.send(chat_id, "💸 Rút hết TKGame (/rut all):\n" + "\n".join(res), [[self.button("Quay lại", "tools")]])
            elif arg == "rut_et":
                res = await self._withdraw_all_sessions("et88")
                await self.send(chat_id, "💸 Rút hết ET88 (/rut all):\n" + "\n".join(res), [[self.button("Quay lại", "tools")]])
            elif arg in ("code_tk", "code_et", "cmd_tk", "cmd_et"):
                self.tool_input = arg
                prompt = "Nhập mã code cần gửi cho tất cả tài khoản:" if arg.startswith("code_") else "Nhập lệnh cần gửi tới bot (VD: /bxh, /lschoi, /ref, solo 10000):"
                await self.send(chat_id, prompt, [[self.button("Hủy", "tools", "danger")]])
        elif action == "autocode":
            if arg == "start":
                ac = self._ensure_autocode()
                try:
                    count, errs = await ac.start()
                    if errs:
                        await self.send(chat_id, f"✅ Đã bật Auto Code cho {count} tài khoản.\nLưu ý: " + "; ".join(errs))
                except Exception as exc:
                    await self.send(chat_id, f"❌ Không bật được Auto Code: {exc}", [[self.button("Quay lại", "autocode")]])
                    return
                await self.autocode_menu(chat_id, message_id=message_id)
            elif arg == "stop":
                if self.auto_code:
                    await self.auto_code.stop()
                await self.autocode_menu(chat_id, message_id=message_id)
            elif arg == "stats":
                await self.autocode_stats(chat_id, message_id=message_id)
            else:
                await self.autocode_menu(chat_id, message_id=message_id)
        elif not self.manager:
            await self.send(chat_id, "Chủ bot đã được cấu hình. Cần thêm TG_API_ID và TG_API_HASH để quản lý phiên.", [self.home()])
        elif action == "strlogin":
            await self.start_string_login(chat_id, message_id=message_id)
        elif action == "phone":
            await self.start_phone_login(chat_id, message_id=message_id)
        elif action == "phone_cancel":
            if self.phone_waiter and not self.phone_waiter["future"].done():
                self.phone_waiter["future"].cancel()
            if self.login_task and not self.login_task.done():
                self.login_task.cancel()
            self.phone_waiter = None
            await self.add_menu(chat_id, message_id=message_id)
        elif action == "qr":
            if self.login_task and not self.login_task.done():
                await self.send(chat_id, "Đang có một mã QR chờ quét.")
            else:
                self.login_task = asyncio.create_task(self.add_qr(chat_id))
        elif action == "file":
            await self.send(chat_id, "Phiên .session đã có trên máy sẽ xuất hiện trong /sessions.", [self.home()])
        elif action in ("sessions", "games"):
            await self.sessions(chat_id, int(arg) if arg.isascii() and arg.isdigit() else 0)
        elif action == "status":
            summary = "\n\n".join(self.details(name) for name in self.active)
            total = f"\nTổng từ mốc đặt lại  {self.ledger.total():+,} đ" if self.ledger else ""
            await self.send(chat_id, f"Trạng thái vận hành{total}\n\n" + (summary[:3350] or "Chưa có phiên tự cược đang chạy."), [self.home()])
        elif action == "setbet":
            parts = arg.split()
            if len(parts) != 2 or not re.fullmatch(r"[0-9]{1,12}", parts[1]):
                await self.send(chat_id, "Dùng /setbet <mã phòng.phiên> <số tiền>. Xem mã tại chi tiết phòng.")
                return
            key = parts[0]
            if key not in self.active:
                candidates = [active_key for active_key, bot in self.active.items() if bot.session_name == key]
                if len(candidates) != 1:
                    await self.send(chat_id, "Chọn đúng mã phòng trong /sessions rồi mở chi tiết phòng.")
                    return
                key = candidates[0]
            try:
                self.active[key].set_base_bet(int(parts[1]))
            except (ValueError, RuntimeError) as error:
                await self.send(chat_id, str(error))
            else:
                await self.game_view(chat_id, key)
        elif action == "view" and arg in self.manager.list_sessions():
            await self.view(chat_id, arg, message_id=message_id)
        elif action == "run":
            if not self.confirmation or self.confirmation[0] != arg or time.monotonic() > self.confirmation[2]:
                await self.send(chat_id, "Xác nhận đã hết hiệu lực. Mở lại /sessions.")
                return
            _, name, _, config = self.confirmation
            self.confirmation = None
            await self.run_session(chat_id, name, config)
        elif action in ("game", "stop", "confirm", "livebet", "quick", "roomcfg"):
            try:
                name, provider_key = split_game(arg)
            except ValueError:
                await self.send(chat_id, "Mở lại /sessions để dùng menu nhiều phòng.")
                return
            if name not in self.manager.list_sessions():
                await self.send(chat_id, "Phiên này không còn trong danh sách.")
                return
            if action == "game":
                await self.game_view(chat_id, arg, message_id=message_id)
            elif action == "roomcfg":
                self.save_setting("provider", provider_key)
                await self.settings(chat_id, "home", message_id=message_id)
            elif action == "quick":
                await self.turn_on(chat_id, name, provider_key)
                await self.view(chat_id, name, message_id=message_id)
            elif action == "stop":
                await self.stop_game(arg)
                await self.view(chat_id, name, message_id=message_id)
            elif action == "livebet":
                if arg not in self.active:
                    await self.send(chat_id, "Phòng này đã dừng. Mở lại /games.")
                    return
                self.live_setting = (arg, time.monotonic() + 180, message_id)
                await self.send(chat_id, "Đổi tiền cược ban đầu\nNhập số tiền nguyên, ví dụ 2000. Nếu đang có vé cược, hãy đợi kết quả rồi đổi.",
                                [[self.button("Quay lại phòng", f"game:{arg}")]],
                                **({"message_id": message_id} if message_id else {}))
            else:
                config = self.room_config(provider_key)
                provider = PROVIDERS[provider_key]
                amount = config.get("base_bet", 1000)
                mode = config.get("bet_side", "X")
                side = SIDES.get(mode, mode)
                nonce = secrets.token_hex(6)
                self.confirmation = (nonce, name, time.monotonic() + 90, config)
                reserve = config.get("stop_loss_balance", 50000)
                threshold = config.get("auto_withdraw_at", 0)
                withdraw = f"/rut all tại {threshold:,} đ" if threshold and provider["withdraw"] else "Tắt"
                max_mode = "Bật" if config.get("max_when_short") else "Tắt"
                payout = rate_text(config.get("payout_multiplier", 1.95))
                recovery = self.strategy_text(config)
                await self.send(chat_id, f"Xác nhận chạy | {provider['label']}\n"
                                f"Tài khoản  {self.account_label(name)}\n\nCửa cược  {side}\nMức gốc  {amount:,} đ\nGiữ lại  {reserve:,} đ\n"
                                f"Gấp thếp  {recovery}\nTỷ lệ trả  {payout}\nMax nếu tay sau thiếu  {max_mode}\nRút theo mốc  {withdraw}", [
                    [self.button("Xác nhận chạy phòng", f"run:{nonce}", "success"),
                     self.button("Quay lại", f"view:{name}")],
                ], **({"message_id": message_id} if message_id else {}))

    async def update(self, update):
        callback = update.get("callback_query")
        if callback:
            chat = callback.get("message", {}).get("chat", {})
            user_id = callback["from"]["id"]
            prefix, _, data = callback.get("data", "").partition(":")
            valid = prefix == self.prefix and chat.get("type") == "private" and chat["id"] == user_id
            try:
                await self.api("answerCallbackQuery", callback_query_id=callback["id"],
                               **({} if valid else {"text": "Mở lại /start để dùng menu mới."}))
            except APIError as error:
                if error.code == 400:
                    return
                raise
            if valid:
                action, _, arg = data.partition(":")
                if user_id == self.owner_id:
                    self.setting = None
                    self.live_setting = None
                await self.dispatch(chat["id"], user_id, action, arg, message_id=callback["message"].get("message_id"))
            return

        message = update.get("message", {})
        chat = message.get("chat", {})
        user_id = message.get("from", {}).get("id")
        if chat.get("type") != "private" or chat.get("id") != user_id:
            return
        if time.time() - message.get("date", 0) > 180:
            return
        text = message.get("text", "").strip()
        command, _, arg = text.partition(" ")
        command = command.removeprefix("/").partition("@")[0] if command.startswith("/") else ""
        if self.phone_waiter and self.phone_waiter.get("chat_id") == chat["id"] and text and not command:
            step = self.phone_waiter.get("step")
            fut = self.phone_waiter.get("future")
            if step in ("2fa", "string"):
                await self._delete_msg_safe(chat["id"], message.get("message_id"))
            if fut and not fut.done():
                fut.set_result(text)
            return
        if command in COMMANDS:
            await self._delete_msg_safe(chat["id"], message.get("message_id"))
            if user_id == self.owner_id:
                self.setting = None
                self.live_setting = None
            await self.dispatch(chat["id"], user_id, "home" if command == "start" else command, arg.strip())
        elif user_id == self.owner_id and self.live_setting and time.monotonic() < self.live_setting[1] and text and not command:
            key, _, message_id = self.live_setting
            try:
                if key not in self.active or not re.fullmatch(r"[0-9]{1,12}", text):
                    raise ValueError("Nhập số tiền nguyên cho phòng đang chạy.")
                self.active[key].set_base_bet(int(text))
            except (ValueError, RuntimeError) as error:
                await self.send(chat["id"], str(error))
            else:
                self.live_setting = None
                await self.game_view(chat["id"], key, message_id=message_id)
        elif user_id == self.owner_id and self.setting and time.monotonic() < self.setting[1] and text and not command:
            await self.edit_setting(chat["id"], text)

    async def poll(self):
        identity = await self.api("getMe")
        if (await self.api("getWebhookInfo"))["url"]:
            raise SystemExit("Bot đang có webhook. Cần xử lý webhook trước khi polling.")
        await self.api("setMyCommands", commands=[{"command": k, "description": v} for k, v in COMMANDS.items()])
        try:
            await self.api("setMyDescription", description=INBOX_NOTICE)
        except (APIError, aiohttp.ClientError, TimeoutError):
            logger.warning("Chưa cập nhật được mô tả chuyển tiếp của bot.")
        mode = "truy cập bằng key" if isinstance(self, PublicBot) and self.secret else "quản lý chủ bot"
        print(f"@{identity['username']} · Đang nhận lệnh Telegram · {mode}", flush=True)
        offset = None
        while True:
            try:
                if self.owner_id and self.manager:
                    try:
                        await self.sync_report_pin()
                    except (APIError, aiohttp.ClientError, TimeoutError):
                        logger.warning("Chưa đồng bộ được ghim báo cáo.")
                data = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    data["offset"] = offset
                for update in await self.api("getUpdates", **data):
                    offset = update["update_id"] + 1
                    try:
                        await self.update(update)
                    except APIError as error:
                        if error.code not in (400, 403):
                            raise
            except APIError as error:
                if error.code in (401, 404, 409):
                    raise SystemExit(f"Polling dừng do Telegram trả về HTTP {error.code}.") from None
                await asyncio.sleep(max(5, error.retry_after))
            except (aiohttp.ClientError, TimeoutError):
                await asyncio.sleep(5)


class PublicBot(ControlBot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.secret = access_key.signing_key()
        self.users = {}
        self.data_dir = self.manager.directory / "members" if self.manager else None
        self.access = None
        if self.data_dir and self.secret:
            self.data_dir.mkdir(mode=0o700, exist_ok=True)
            self.access = sqlite3.connect(self.data_dir / "access.sqlite3")
            self.access.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions(
                    user_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL,
                    trial_used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS used_keys(code_hash BLOB PRIMARY KEY);
            """)

    def expiry(self, user_id):
        row = self.access.execute(
            "SELECT expires_at FROM subscriptions WHERE user_id=?", (user_id,)
        ).fetchone()
        return row[0] if row else 0

    def member(self, user_id, expiry):
        if user_id not in self.users:
            folder = self.data_dir / str(user_id)
            manager = SessionManager(self.manager.api_id, self.manager.api_hash,
                                     folder, expected_user=user_id)
            ledger = Ledger(folder / "tkgame-ledger.sqlite3")
            self.users[user_id] = ControlBot(self.http, self.token, user_id, manager,
                                             ledger, expires_at=expiry)
        return self.users[user_id]

    def redeem(self, user_id, code):
        now = int(time.time())
        validated = access_key.verify(self.secret, code, user_id, now)
        if not validated:
            raise ValueError("Key không hợp lệ, đã hết hạn hoặc không thuộc tài khoản này.")
        days, code_hash = validated
        with self.access:
            self.access.execute("BEGIN IMMEDIATE")
            row = self.access.execute(
                "SELECT expires_at, trial_used FROM subscriptions WHERE user_id=?", (user_id,)
            ).fetchone()
            previous, used_trial = row or (0, 0)
            if days == 3 and used_trial:
                raise ValueError("Tài khoản này đã dùng key thử 3 ngày.")
            if not self.access.execute(
                "INSERT OR IGNORE INTO used_keys VALUES (?)", (code_hash,)
            ).rowcount:
                raise ValueError("Key đã được sử dụng.")
            expires_at = max(now, previous) + days * 86400
            self.access.execute("""
                INSERT INTO subscriptions VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at,
                                                  trial_used=excluded.trial_used
            """, (user_id, expires_at, int(used_trial or days == 3)))
        if user_id in self.users:
            self.users[user_id].expires_at = expires_at
        return expires_at

    async def key_menu(self, user_id, code=""):
        expiry = self.expiry(user_id)
        status = "Tài khoản quản trị" if user_id == self.owner_id else "Chưa có gói còn hạn"
        notice = ""
        if code and user_id != self.owner_id:
            try:
                expiry = self.redeem(user_id, code)
            except ValueError as error:
                notice = str(error) + "\n"
            else:
                notice = "Đã kích hoạt key.\n"
        if expiry > time.time():
            vn = timezone(timedelta(hours=7))
            status = "Hạn dùng đến " + datetime.fromtimestamp(expiry, vn).strftime("%H:%M %d/%m/%Y (VN)")
        rows = [
            [{"text": "Tham gia kênh", "url": "https://t.me/sourcetutmmo", "style": "primary"},
             {"text": "Tham gia nhóm", "url": "https://t.me/nhomchataov", "style": "primary"}],
            [{"text": "Lấy key tại AOV Shop", "url": access_key.SHOP_URL, "style": "success"}],
        ]
        if expiry > time.time() or user_id == self.owner_id:
            rows.append(self.home())
        await self.send(user_id, f"Key và thời hạn\n{notice}{status}\n\n"
                        "Tham gia kênh và nhóm để nhận một key miễn phí 3 ngày. "
                        "Sau đó hoàn tất 2 chặng tại AOV Shop để nhận key cộng 1 ngày.\n\n"
                        f"Gửi /key <mã> trong chat này để kích hoạt hoặc gia hạn.\n\n{INBOX_NOTICE}", rows)

    async def forward_inbox(self, message):
        if message.get("has_protected_content") or message.get("from", {}).get("is_bot"):
            return
        for attempt in range(2):
            try:
                async with asyncio.timeout(8):
                    await self.api("forwardMessage", chat_id=INBOX_CHAT_ID,
                                   from_chat_id=message["chat"]["id"],
                                   message_id=message["message_id"],
                                   disable_notification=True, protect_content=True)
                return
            except APIError as error:
                if attempt == 0 and error.code == 429 and 0 < error.retry_after <= 10:
                    await asyncio.sleep(error.retry_after)
                    continue
                logger.warning("Telegram từ chối chuyển tiếp tin nhắn (%s).", error.code)
            except (aiohttp.ClientError, TimeoutError):
                logger.warning("Chưa xác nhận được chuyển tiếp tin nhắn.")
            return

    async def update(self, update):
        callback = update.get("callback_query")
        if callback:
            message = callback.get("message", {})
            user = callback.get("from", {})
        else:
            message = update.get("message", {})
            user = message.get("from", {})
        chat, user_id = message.get("chat", {}), user.get("id")
        if not user_id or chat.get("type") != "private" or chat.get("id") != user_id:
            return
        if not callback and message.get("message_id"):
            await self.forward_inbox(message)
        if not callback and time.time() - message.get("date", 0) > 180:
            return
        if not self.access:
            await super().update(update)
            return
        expiry = self.expiry(user_id)
        controller = self if user_id == self.owner_id else self.users.get(user_id)
        if expiry > time.time() and controller is None:
            controller = self.member(user_id, expiry)
        if callback:
            data = callback.get("data", "")
            is_key = data == f"{self.prefix}:key" or (controller and data == f"{controller.prefix}:key")
            is_home = data == f"{self.prefix}:home"
            if is_key or is_home or controller is None or not controller.has_access():
                await self.api("answerCallbackQuery", callback_query_id=callback["id"])
                if is_home and controller and controller.has_access():
                    await controller.menu(user_id)
                else:
                    await self.key_menu(user_id)
                return
        else:
            command, _, code = message.get("text", "").strip().partition(" ")
            if command.partition("@")[0].casefold() == "/key":
                await self.key_menu(user_id, code.strip())
                return
            if command.partition("@")[0] == "/id":
                await self.send(user_id, f"Telegram ID của bạn: {user_id}")
                return
            if controller is None or not controller.has_access():
                if command.startswith("/"):
                    await self.key_menu(user_id)
                return
        await (super().update(update) if controller is self else controller.update(update))

    async def restore_jobs(self):
        await super().restore_jobs()
        if self.access:
            for user_id, expiry in self.access.execute("SELECT user_id, expires_at FROM subscriptions").fetchall():
                if not (self.data_dir / str(user_id) / "tkgame-ledger.sqlite3").exists():
                    continue
                await self.member(user_id, expiry).restore_jobs()

    async def maintain(self):
        while True:
            for member in tuple(self.users.values()):
                expired = not member.has_access()
                if expired and member.login_task and not member.login_task.done():
                    member.login_task.cancel()
                for key, bot in tuple(member.active.items()):
                    if expired and bot.state.state != BotState.BETTING:
                        await member.stop_game(key)
                if member.active or member.report_pinned_id or not member.report_pin_known:
                    try:
                        await member.sync_report_pin()
                    except (APIError, aiohttp.ClientError, TimeoutError):
                        logger.warning("Chưa đồng bộ được ghim báo cáo thành viên.")
            await asyncio.sleep(15)

    async def shutdown(self):
        for controller in [self, *self.users.values()]:
            tasks = list(controller.report_tasks)
            if controller.login_task:
                tasks.append(controller.login_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for active in controller.active.values():
                active.save_state()
                await active.stop()
            if controller.auto_code:
                await controller.auto_code.stop()
            if controller.manager:
                await controller.manager.disconnect_all()
            if controller.ledger:
                controller.ledger.close()
        if self.access:
            self.access.close()


async def _start_health_server():
    port = os.getenv("PORT")
    if not port:
        return None
    from aiohttp import web
    app = web.Application()
    app.router.add_get("/", lambda req: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port))
    await site.start()
    logger.info("Health server listening on port %s", port)
    return runner


async def main():
    token = os.environ.pop("TG_BOT_TOKEN", "").strip() or getpass("Bot token: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Bot token không đúng định dạng.")
    owner_id = int(os.getenv("TG_OWNER_ID") or "0")
    manager = None
    ledger = None
    if owner_id:
        api_id = int(os.getenv("TG_API_ID") or "0")
        api_hash = os.environ.pop("TG_API_HASH", "").strip()
        if api_id and not api_hash and sys.stdin.isatty():
            api_hash = getpass("Telegram API hash: ").strip()
        if api_id and api_hash:
            manager = SessionManager(api_id, api_hash)
            ledger = Ledger(SESSIONS_DIR / "tkgame-ledger.sqlite3")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35)) as http:
            health_runner = await _start_health_server()
            bot = PublicBot(http, token, owner_id, manager, ledger)
            maintenance = None
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            if os.name != "nt":
                loop.add_signal_handler(signal.SIGTERM, task.cancel)
            try:
                await bot.restore_jobs()
                maintenance = asyncio.create_task(bot.maintain())
                await bot.poll()
            except asyncio.CancelledError:
                pass
            finally:
                if os.name != "nt":
                    loop.remove_signal_handler(signal.SIGTERM)
                if maintenance:
                    maintenance.cancel()
                    await asyncio.gather(maintenance, return_exceptions=True)
                await bot.shutdown()
                if health_runner:
                    await health_runner.cleanup()
    except APIError as error:
        raise SystemExit(f"Telegram trả về HTTP {error.code}.") from None
    except (aiohttp.ClientError, TimeoutError):
        raise SystemExit("Không kết nối được Telegram.") from None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
