import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord.ext import commands, tasks
from dotenv import dotenv_values, find_dotenv, load_dotenv

HOST_TOKEN = os.getenv("DISCORD_TOKEN")  # .env를 읽기 전의 값. 호스팅 설정이 .env보다 먼저다.
load_dotenv()

from safety import (  # noqa: E402  (.env를 먼저 읽어야 함)
    MAX_BACKUP_BYTES,
    ScanGoneView, ScanView,
    JournalButton, JournalDayView, JournalMenuButton, JournalRestoreView, JournalView, SafetyAssistant, SafetyError,
    SafetyGuideView, SafetyReplyView, SearchView, open_journal, requested_find, requested_journal,
    requested_short,
    search_words, send_chunks,
    web_app_answer,
)
from safety_zone import answer_zone, zone_command  # noqa: E402
from startup import find_token, token_choices  # noqa: E402

TG_CHANNEL = os.getenv("TG_CHANNEL", "shuffleboost").strip().lstrip("@")
POLL_INTERVAL_SECONDS = max(10, int(os.getenv("POLL_INTERVAL_SECONDS", "10")))
BACKFILL_MAX_PAGES = max(1, int(os.getenv("BACKFILL_MAX_PAGES", "10")))
POLL_CATCHUP_MAX_PAGES = max(2, int(os.getenv("POLL_CATCHUP_MAX_PAGES", "20")))
LINK_CHECK_SECONDS = 10
LINK_RETRY_SECONDS = 300
LINK_GIVE_UP_AFTER = timedelta(hours=24)
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "shufflebot.sqlite3"))
PANEL_IMAGE_URL = os.getenv("PANEL_IMAGE_URL", "").strip()
STALE_AFTER = timedelta(hours=3)
QUIET_START_HOUR = 23
QUIET_END_HOUR = 8
MIN_BONUS_CHOICES = (("전체", "0"), ("$1 이상", "1"), ("$2 이상", "2"), ("$2.5 이상", "2.5"))
STREAM_STATUS_TEXT = os.getenv("STREAM_STATUS_TEXT", "> yubin12 코드로 방송중 <")
STREAM_STATUS_URL = os.getenv("STREAM_STATUS_URL", "https://www.twitch.tv/yubin12")
ADMIN_IDS = {
    int(user_id.strip())
    for user_id in os.getenv("ADMIN_IDS", "").split(",")
    if user_id.strip().isdigit()
}
SAFETY_USER_IDS = {
    int(user_id.strip())
    for user_id in os.getenv("SAFETY_USER_IDS", "").split(",")
    if user_id.strip().isdigit()
}
TELEGRAM_URL = f"https://t.me/s/{TG_CHANNEL}"
KST = timezone(timedelta(hours=9))

CODE_RE = re.compile(r"(?m)^\s*(?=[A-Z0-9]{8}\s*$)(?=.*[A-Z])(?=.*\d)[A-Z0-9]{8}\s*$")
BONUS_RE = re.compile(
    r"\$([\d,]+(?:\.\d{1,2})?)\s+for\s+the\s+first\s+([\d,]+)\s+users?\b.*?"
    r"\$([\d,]+(?:\.\d{1,2})?)\s+wager\s+requirement\s+past\s+([\d,]+)\s+days?",
    re.IGNORECASE | re.DOTALL,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        # 경고가 쌓여도 호스팅 용량을 다 쓰지 않게 한다.
        RotatingFileHandler("bot.log", maxBytes=2_000_000, backupCount=1, encoding="utf-8"),
    ],
)
log = logging.getLogger("shuffle-bot")


def parse_posts(html: str, channel: str = TG_CHANNEL) -> list[dict]:
    """Parse Telegram public-preview messages without depending on bot state."""
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for message in soup.select("div.tgme_widget_message[data-post]"):
        post_ref = message.get("data-post", "").rsplit("/", 1)
        if len(post_ref) != 2 or not post_ref[1].isdigit():
            continue
        body = message.select_one(".tgme_widget_message_text")
        if body is None:
            continue

        text = body.get_text("\n", strip=True)
        code_matches = CODE_RE.findall(text)
        if len(code_matches) > 1:
            log.warning("post %s has multiple code candidates; automatic drop skipped", post_ref[1])
        bonus_match = BONUS_RE.search(text)
        date_element = message.select_one("a.tgme_widget_message_date time[datetime]")
        posted_at = None
        if date_element:
            try:
                posted_at = datetime.fromisoformat(date_element["datetime"].replace("Z", "+00:00"))
                if posted_at.tzinfo is None:
                    posted_at = posted_at.replace(tzinfo=timezone.utc)
            except ValueError:
                log.warning("invalid Telegram timestamp for post %s", post_ref[1])

        external_links = []
        for anchor in body.select("a[href]"):
            href = anchor.get("href", "").strip()
            hostname = (urlparse(href).hostname or "").lower()
            if urlparse(href).scheme in {"http", "https"} and hostname and hostname != "t.me" and not hostname.endswith(".t.me"):
                external_links.append((hostname, href))
        benefit_url = next(
            (href for hostname, href in external_links if hostname == "shufflecommunity.com" or hostname.endswith(".shufflecommunity.com")),
            external_links[0][1] if external_links else None,
        )

        bonus_data = bonus_match.groups() if bonus_match else (None, None, None, None)
        post_id = int(post_ref[1])
        posts.append(
            {
                "id": post_id,
                "text": text[:300],
                "code": code_matches[0] if len(code_matches) == 1 else None,
                "bonus": bonus_data[0],
                "users": bonus_data[1],
                "wager": bonus_data[2],
                "days": bonus_data[3],
                "posted_at": posted_at,
                "link": benefit_url,
                "url": f"https://t.me/{channel}/{post_id}",
            }
        )
    return sorted(posts, key=lambda post: post["id"])


def is_community_link(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and (hostname == "shufflecommunity.com" or hostname.endswith(".shufflecommunity.com"))
        and parsed.username is None
        and parsed.password is None
    )


class Database:
    def __init__(self, path: Path):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS processed_posts (
                post_id INTEGER PRIMARY KEY,
                processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS codes (
                post_id INTEGER PRIMARY KEY,
                code TEXT NOT NULL,
                bonus TEXT,
                users TEXT,
                wager TEXT,
                days TEXT,
                posted_at TEXT,
                benefit_url TEXT,
                post_url TEXT NOT NULL,
                sent_at TEXT
            );
            CREATE TABLE IF NOT EXISTS delivery_outbox (
                post_id INTEGER PRIMARY KEY,
                nonce TEXT NOT NULL,
                state TEXT NOT NULL,
                discord_message_id INTEGER,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS pending_links (
                post_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                next_try_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id INTEGER PRIMARY KEY,
                dm_enabled INTEGER NOT NULL DEFAULT 0,
                min_bonus REAL NOT NULL DEFAULT 0
            );
            """
        )
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(user_preferences)")}
        if "quiet_night" not in columns:
            self.connection.execute(
                "ALTER TABLE user_preferences ADD COLUMN quiet_night INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.commit()

    def get_setting(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str | int) -> None:
        self.connection.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self.connection.commit()

    def clear_pending_links(self) -> None:
        self.connection.execute("DELETE FROM pending_links")
        self.connection.commit()

    def delete_setting(self, key: str) -> None:
        self.connection.execute("DELETE FROM settings WHERE key = ?", (key,))
        self.connection.commit()

    def save_post(self, post: dict) -> None:
        self.connection.execute("INSERT OR IGNORE INTO processed_posts(post_id) VALUES(?)", (post["id"],))
        if post.get("code"):
            self.connection.execute(
                """INSERT OR IGNORE INTO codes
                   (post_id, code, bonus, users, wager, days, posted_at, benefit_url, post_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    post["id"], post["code"], post.get("bonus"), post.get("users"),
                    post.get("wager"), post.get("days"),
                    post["posted_at"].isoformat() if post.get("posted_at") else None,
                    post.get("link"), post["url"],
                ),
            )
        self.connection.commit()

    def add_pending_link(self, post: dict) -> None:
        if self.get_code(post["id"]):
            return
        now = datetime.now(timezone.utc).timestamp()
        payload = json.dumps(dict(post, posted_at=post["posted_at"].isoformat()))
        self.connection.execute(
            """INSERT OR IGNORE INTO pending_links(post_id, payload, created_at, next_try_at)
               VALUES(?, ?, ?, ?)""",
            (post["id"], payload, now, now),
        )
        self.connection.commit()

    def pending_link_post(self, post_id: int | None = None) -> dict | None:
        """Return the given pending post, or the newest one."""
        row = self.connection.execute(
            "SELECT payload FROM pending_links WHERE ? IS NULL OR post_id = ? ORDER BY post_id DESC LIMIT 1",
            (post_id, post_id),
        ).fetchone()
        if row is None:
            return None
        post = json.loads(row["payload"])
        post["posted_at"] = datetime.fromisoformat(post["posted_at"])
        return post

    def due_links(self) -> list:
        return self.connection.execute(
            "SELECT * FROM pending_links WHERE next_try_at <= ? ORDER BY post_id ASC",
            (datetime.now(timezone.utc).timestamp(),),
        ).fetchall()

    def retry_link_later(self, post_id: int, delay_seconds: float, count: bool = True) -> None:
        self.connection.execute(
            "UPDATE pending_links SET attempts = attempts + ?, next_try_at = ? WHERE post_id = ?",
            (int(count), datetime.now(timezone.utc).timestamp() + delay_seconds, post_id),
        )
        self.connection.commit()

    def remove_pending_link(self, post_id: int) -> None:
        self.connection.execute("DELETE FROM pending_links WHERE post_id = ?", (post_id,))
        self.connection.commit()

    def pending_link_count(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM pending_links").fetchone()[0]

    def get_delivery(self, post_id: int):
        return self.connection.execute(
            "SELECT * FROM delivery_outbox WHERE post_id = ?", (post_id,)
        ).fetchone()

    def latest_sent_delivery(self):
        return self.connection.execute(
            """SELECT * FROM delivery_outbox
               WHERE state = 'sent' AND discord_message_id IS NOT NULL
               ORDER BY post_id DESC LIMIT 1"""
        ).fetchone()

    def begin_delivery(self, post_id: int, nonce: str) -> None:
        self.connection.execute(
            """INSERT INTO delivery_outbox(post_id, nonce, state) VALUES(?, ?, 'sending')
               ON CONFLICT(post_id) DO UPDATE SET state='sending', updated_at=CURRENT_TIMESTAMP
               WHERE delivery_outbox.state != 'sent'""",
            (post_id, nonce),
        )
        self.connection.commit()

    def mark_sent(self, post_id: int, message_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.connection:
            self.connection.execute(
                "UPDATE codes SET sent_at = ? WHERE post_id = ?", (now, post_id)
            )
            self.connection.execute(
                """UPDATE delivery_outbox SET state='sent', discord_message_id=?, updated_at=?
                   WHERE post_id=?""",
                (message_id, now, post_id),
            )

    def latest_codes(self, limit: int = 10, offset: int = 0) -> list:
        return self.connection.execute(
            "SELECT * FROM codes ORDER BY post_id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def get_code(self, post_id: int) -> dict | None:
        row = self.connection.execute("SELECT * FROM codes WHERE post_id = ?", (post_id,)).fetchone()
        return dict(row) if row else None

    def pending_codes_after(self, post_id: int, through_post_id: int) -> list:
        return self.connection.execute(
            """SELECT * FROM codes WHERE post_id > ? AND post_id <= ? AND sent_at IS NULL
               ORDER BY post_id ASC""",
            (post_id, through_post_id),
        ).fetchall()

    def code_count(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM codes").fetchone()[0]

    def preference(self, user_id: int) -> dict:
        row = self.connection.execute(
            "SELECT * FROM user_preferences WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else {"user_id": user_id, "dm_enabled": 0, "min_bonus": 0.0, "quiet_night": 0}

    def save_preference(
        self, user_id: int, dm_enabled: int, min_bonus: float, quiet_night: int | None = None
    ) -> None:
        if quiet_night is None:
            quiet_night = self.preference(user_id)["quiet_night"]
        self.connection.execute(
            """INSERT INTO user_preferences(user_id, dm_enabled, min_bonus, quiet_night)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET dm_enabled=excluded.dm_enabled,
               min_bonus=excluded.min_bonus, quiet_night=excluded.quiet_night""",
            (user_id, dm_enabled, min_bonus, quiet_night),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


def parse_amount(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return 0.0


def display_amount(value: str | None) -> str:
    return f"${value}" if value else "정보 없음"


def calculate_backoff_seconds(failures: int, retry_after: str | None = None) -> int:
    delay = min(POLL_INTERVAL_SECONDS * (2 ** min(max(failures, 1), 5)), 900)
    retry_delay = None
    if retry_after is not None:
        try:
            retry_delay = max(0, int(float(retry_after) + 0.999))
        except (ValueError, OverflowError):
            try:
                retry_time = parsedate_to_datetime(retry_after)
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=timezone.utc)
                retry_delay = max(
                    0,
                    int((retry_time - datetime.now(timezone.utc)).total_seconds() + 0.999),
                )
            except (TypeError, ValueError, OverflowError):
                pass
    if retry_delay is not None:
        delay = max(delay, retry_delay)
    return min(delay, 900)


def post_from_row(row) -> dict:
    """Convert a codes-table row to the post shape used by the panel, alerts and DMs."""
    post = dict(row)
    post.update(id=post["post_id"], link=post.get("benefit_url"), url=post.get("post_url"))
    post["posted_at"] = post_time(post)
    return post


def post_time(post: dict) -> datetime | None:
    posted_at = post.get("posted_at")
    if isinstance(posted_at, str):
        try:
            posted_at = datetime.fromisoformat(posted_at)
        except ValueError:
            return None
    if posted_at is not None and posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return posted_at


def is_stale(post: dict) -> bool:
    posted_at = post_time(post)
    return posted_at is not None and datetime.now(timezone.utc) - posted_at >= STALE_AFTER


def is_quiet_time(now: datetime | None = None) -> bool:
    hour = (now or datetime.now(timezone.utc)).astimezone(KST).hour
    return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR


def bonus_text(post: dict) -> str:
    return f"${post['bonus']}" if post.get("bonus") else "금액 미확인"


def details_text(post: dict) -> str:
    users = f" · 선착순 {post['users']}명" if post.get("users") else ""
    if post.get("wager"):
        days = f"최근 {post['days']}일 " if post.get("days") else ""
        wager = f"{days}**${post['wager']}** 베팅"
    else:
        wager = "베팅 요건 미확인"
    posted_at = post_time(post)
    time_text = f"<t:{int(posted_at.timestamp())}:R>" if posted_at else "게시 시각 미확인"
    return f"💎 **{bonus_text(post)}**{users}\n🎲 {wager}\n🕒 {time_text}"


def link_buttons(post: dict) -> list[discord.ui.Button]:
    buttons = []
    for label, emoji, url in (("혜택 페이지", "🎁", post.get("link")), ("원문 보기", "📨", post.get("url"))):
        if url and len(url) <= 512 and urlparse(url).scheme in {"http", "https"}:
            buttons.append(discord.ui.Button(label=label, emoji=emoji, url=url))
    return buttons


def role_ping_warning(role: discord.Role) -> str:
    if role.mentionable or role.guild.me.guild_permissions.mention_everyone:
        return ""
    return (
        "⚠️ 이 역할은 봇이 멘션해도 알림이 울리지 않습니다. 서버 설정 > 역할에서 "
        "**모두가 이 역할을 @mention할 수 있도록 허용**을 켜 주세요."
    )


def format_code_row(row) -> str:
    posted_at = row["posted_at"]
    if posted_at:
        try:
            parsed = datetime.fromisoformat(posted_at)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            time_text = parsed.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
        except ValueError:
            time_text = "시각 정보 없음"
    else:
        time_text = "시각 정보 없음"
    bonus = display_amount(row["bonus"])
    wager = display_amount(row["wager"])
    return f"`{row['code']}` · 보너스 {bonus} · 베팅 {wager} · {time_text}\n[원문]({row['post_url']})"


class CodeView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="코드 복사", style=discord.ButtonStyle.success, custom_id="shuffle:copy")
    async def copy_code(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        post_id = getattr(interaction.message, "_shuffle_post_id", None)
        if post_id is None and interaction.message and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer.text or ""
            match = re.search(r"POST #(\d+)", footer)
            post_id = int(match.group(1)) if match else None
        post = self.bot.database.get_code(post_id) if post_id else None
        code = post["code"] if post else None
        if code is None and interaction.message and interaction.message.embeds:
            for field in interaction.message.embeds[0].fields:
                if field.name == "코드":
                    match = re.fullmatch(r"`([A-Z0-9]{8})`", field.value)
                    code = match.group(1) if match else None
                    break
        if not code:
            await interaction.followup.send("이 버튼의 코드 기록을 찾을 수 없습니다.", ephemeral=True)
            return
        await interaction.followup.send(code, ephemeral=True)

    @discord.ui.button(label="지난 코드", style=discord.ButtonStyle.secondary, custom_id="shuffle:history")
    async def show_history(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = self.bot.database.latest_codes(10)
        embed = discord.Embed(title="최근 보너스 코드", color=0x95A5A6)
        embed.description = "\n\n".join(format_code_row(row) for row in rows) or "저장된 코드가 없습니다."
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="내 알림 설정", style=discord.ButtonStyle.primary, custom_id="shuffle:preferences")
    async def show_preferences(self, interaction: discord.Interaction, button: discord.ui.Button):
        await open_preferences(self.bot, interaction)


class CopyCodeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shuffle:v2:copy:(?P<post_id>\d+):(?P<code>[A-Z0-9]{8})"):
    def __init__(self, post_id: int, code: str):
        self.post_id = post_id
        self.code = code
        super().__init__(
            discord.ui.Button(
                label="코드 복사",
                emoji="📋",
                style=discord.ButtonStyle.success,
                custom_id=f"shuffle:v2:copy:{post_id}:{code}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["post_id"]), match["code"])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(self.code, ephemeral=True)


class CodePanelView(discord.ui.LayoutView):
    def __init__(self, bot, post: dict):
        super().__init__(timeout=None)
        self.bot = bot
        post_id = int(post.get("id", 0))
        code = str(post["code"])
        stale = is_stale(post)

        history_button = discord.ui.Button(
            label="지난 코드", emoji="🗂️", style=discord.ButtonStyle.secondary,
            custom_id="shuffle:v2:history",
        )
        history_button.callback = self.show_history
        preferences_button = discord.ui.Button(
            label="내 알림 설정", emoji="🔔", style=discord.ButtonStyle.primary,
            custom_id="shuffle:v2:preferences",
        )
        preferences_button.callback = self.show_preferences

        children = []
        if PANEL_IMAGE_URL:
            children.append(discord.ui.MediaGallery(discord.MediaGalleryItem(PANEL_IMAGE_URL)))
        title = "⚪ 지난 코드" if stale else "🟢 LIVE CODE"
        children.extend(
            [
                discord.ui.Section(
                    discord.ui.TextDisplay(f"### {title}\n# `{code}`\n-# SHUFFLEBOOST · POST #{post_id}"),
                    accessory=CopyCodeButton(post_id, code),
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(details_text(post)),
            ]
        )
        links = link_buttons(post)
        if links:
            children.append(discord.ui.ActionRow(*links))
        children.append(discord.ui.ActionRow(history_button, preferences_button))
        color = discord.Color.from_rgb(149, 165, 166) if stale else discord.Color.from_rgb(46, 204, 113)
        self.add_item(discord.ui.Container(*children, accent_color=color))

    async def show_history(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = self.bot.database.latest_codes(10)
        embed = discord.Embed(title="최근 보너스 코드", color=0x95A5A6)
        embed.description = "\n\n".join(format_code_row(row) for row in rows) or "저장된 코드가 없습니다."
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def show_preferences(self, interaction: discord.Interaction):
        await open_preferences(self.bot, interaction)


class EnterCodeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shuffle:v2:enter:(?P<post_id>\d+)"):
    def __init__(self, post_id: int):
        self.post_id = post_id
        super().__init__(
            discord.ui.Button(
                label="코드 입력", emoji="⌨️", style=discord.ButtonStyle.success,
                custom_id=f"shuffle:v2:enter:{post_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["post_id"]))

    async def callback(self, interaction: discord.Interaction):
        await open_code_entry(interaction.client, interaction, self.post_id)


class DismissLinkButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shuffle:v2:dismiss:(?P<post_id>\d+)"):
    def __init__(self, post_id: int):
        self.post_id = post_id
        super().__init__(
            discord.ui.Button(
                label="코드 없는 글", style=discord.ButtonStyle.secondary,
                custom_id=f"shuffle:v2:dismiss:{post_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["post_id"]))

    async def callback(self, interaction: discord.Interaction):
        if not await interaction.client.require_admin(interaction):
            return
        interaction.client.database.remove_pending_link(self.post_id)
        await interaction.response.send_message(f"글 #{self.post_id}은 더 확인하지 않습니다.", ephemeral=True)


class AdminLinkView(discord.ui.LayoutView):
    """Asks an admin to read the code from a link; the site blocks bots."""

    def __init__(self, post: dict):
        super().__init__(timeout=None)
        preview = discord.utils.escape_markdown((post.get("text") or "").strip())[:500]
        links = link_buttons(post)
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    f"### 🔗 링크로 올라온 새 글\n{preview}\n-# POST #{post['id']}"
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay("링크를 열어 코드를 확인한 뒤 **코드 입력**을 눌러 주세요."),
                discord.ui.ActionRow(*links, EnterCodeButton(post["id"]), DismissLinkButton(post["id"])),
                accent_color=discord.Color.from_rgb(241, 196, 15),
            )
        )


async def open_code_entry(bot, interaction: discord.Interaction, post_id: int | None) -> None:
    if not await bot.require_admin(interaction):
        return
    post = bot.database.pending_link_post(post_id)
    if post is None:
        post_id = post_id or int(bot.database.get_setting("last_post_id") or 0)
        if not post_id:
            await interaction.response.send_message("코드를 등록할 Telegram 글이 아직 없습니다.", ephemeral=True)
            return
        post = {
            "id": post_id, "posted_at": datetime.now(timezone.utc),
            "url": f"https://t.me/{TG_CHANNEL}/{post_id}",
        }
    existing = bot.database.get_code(post["id"])
    if existing:
        await interaction.response.send_message(
            f"글 #{post['id']}에는 이미 `{existing['code']}` 코드가 등록되어 있습니다.", ephemeral=True
        )
        return
    await interaction.response.send_modal(CodeEntryModal(bot, post))


class CodeEntryModal(discord.ui.Modal):
    def __init__(self, bot, post: dict):
        super().__init__(title=f"코드 입력 · 글 #{post['id']}", timeout=600)
        self.bot = bot
        self.post = post
        self.code = discord.ui.TextInput(custom_id="code", placeholder="AB12CD34", min_length=8, max_length=20)
        self.bonus = discord.ui.TextInput(
            custom_id="bonus", placeholder="1.00", required=False, max_length=12, default=post.get("bonus")
        )
        self.wager = discord.ui.TextInput(
            custom_id="wager", placeholder="3,000", required=False, max_length=12, default=post.get("wager")
        )
        self.add_item(discord.ui.Label(text="보너스 코드 8자리", component=self.code))
        self.add_item(discord.ui.Label(text="보너스 금액 $ (선택)", component=self.bonus))
        self.add_item(discord.ui.Label(text="베팅 요건 $ (선택)", component=self.wager))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.bot.register_code(
            self.post, self.code.value, self.bonus.value, self.wager.value
        )
        await interaction.followup.send(result, ephemeral=True)


class CodeDMView(discord.ui.LayoutView):
    """DM card. One instance is shared by every recipient of a post."""

    def __init__(self, bot, post: dict):
        super().__init__(timeout=None)
        self.bot = bot
        post_id = int(post["id"])
        code = str(post["code"])
        off_button = discord.ui.Button(
            label="DM 끄기", emoji="🔕", style=discord.ButtonStyle.secondary,
            custom_id="shuffle:v2:dm_off",
        )
        off_button.callback = self.turn_off
        self.add_item(
            discord.ui.Container(
                discord.ui.Section(
                    discord.ui.TextDisplay(f"### 🎟️ 새 보너스 코드\n# `{code}`"),
                    accessory=CopyCodeButton(post_id, code),
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(details_text(post)),
                discord.ui.ActionRow(*link_buttons(post), off_button),
                accent_color=discord.Color.from_rgb(46, 204, 113),
            )
        )

    async def turn_off(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        preference = self.bot.database.preference(interaction.user.id)
        self.bot.database.save_preference(interaction.user.id, 0, preference["min_bonus"])
        await interaction.followup.send(
            "DM 알림을 껐습니다. 서버 패널의 **내 알림 설정**에서 다시 켤 수 있습니다.", ephemeral=True
        )


async def open_preferences(bot, interaction: discord.Interaction) -> None:
    # 체크박스/라디오 팝업은 discord.py 2.7부터 지원한다. 구버전이 설치된 호스팅에서는 버튼 화면을 쓴다.
    if hasattr(discord.ui, "RadioGroup"):
        # 팝업은 첫 응답으로만 열 수 있어 defer하지 않는다.
        await interaction.response.send_modal(PreferenceModal(bot, interaction.user))
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    view = PreferenceView(bot)
    await interaction.followup.send(view.status_text(interaction.user), view=view, ephemeral=True)


class PreferenceModal(discord.ui.Modal):
    def __init__(self, bot, user: discord.User | discord.Member):
        super().__init__(title="내 알림 설정", timeout=600)
        self.bot = bot
        preference = bot.database.preference(user.id)
        role_id = bot.database.get_setting("alert_role_id")
        self.has_role = bool(role_id) and isinstance(user, discord.Member)
        options = []
        if self.has_role:
            options.append(
                discord.CheckboxGroupOption(
                    label="역할 알림", value="role", description="서버 채널에서 멘션으로 알려드립니다.",
                    default=any(role.id == int(role_id) for role in user.roles),
                )
            )
        options.append(
            discord.CheckboxGroupOption(
                label="DM 알림", value="dm", description="새 코드를 DM으로 보내드립니다.",
                default=bool(preference["dm_enabled"]),
            )
        )
        options.append(
            discord.CheckboxGroupOption(
                label="밤에는 DM 소리 끄기", value="quiet",
                description=f"{QUIET_START_HOUR}시~{QUIET_END_HOUR}시(한국 시간)에는 소리 없이 보냅니다.",
                default=bool(preference["quiet_night"]),
            )
        )
        self.alerts = discord.ui.CheckboxGroup(
            custom_id="alerts", required=False, min_values=0, max_values=len(options), options=options
        )
        self.minimum = discord.ui.RadioGroup(
            custom_id="minimum",
            options=[
                discord.RadioGroupOption(
                    label=label, value=value, default=float(value) == float(preference["min_bonus"])
                )
                for label, value in MIN_BONUS_CHOICES
            ],
        )
        self.add_item(discord.ui.Label(text="받을 알림", component=self.alerts))
        self.add_item(
            discord.ui.Label(
                text="DM 최소 보너스", description="금액을 알 수 없는 코드는 항상 보냅니다.",
                component=self.minimum,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.apply(interaction, set(self.alerts.values), float(self.minimum.value or 0))

    async def apply(self, interaction: discord.Interaction, selected: set[str], minimum: float) -> None:
        user = interaction.user
        problems = []
        dm_enabled = "dm" in selected
        if dm_enabled and not self.bot.database.preference(user.id)["dm_enabled"]:
            try:
                await user.send("DM 코드 알림을 켰습니다. 새 코드가 등록되면 이곳으로 알려드릴게요.")
            except discord.HTTPException:
                dm_enabled = False
                problems.append("DM을 보낼 수 없어 DM 알림은 켜지 못했습니다. 서버 멤버의 DM을 허용했는지 확인해 주세요.")
        self.bot.database.save_preference(user.id, int(dm_enabled), minimum, int("quiet" in selected))

        role_enabled = None
        if self.has_role:
            role_id = self.bot.database.get_setting("alert_role_id")
            role = interaction.guild.get_role(int(role_id)) if interaction.guild and role_id else None
            wanted = "role" in selected
            if role is None:
                problems.append("알림 역할을 찾을 수 없습니다. 관리자에게 확인해 주세요.")
            else:
                role_enabled = role in user.roles
                try:
                    if wanted and not role_enabled:
                        await user.add_roles(role, reason="사용자 알림 설정")
                    elif role_enabled and not wanted:
                        await user.remove_roles(role, reason="사용자 알림 설정")
                    role_enabled = wanted
                except discord.HTTPException:
                    problems.append("역할을 변경하지 못했습니다. 봇 역할 위치와 권한을 관리자에게 확인해 주세요.")
        status = PreferenceView(self.bot).status_text(user, role_enabled)
        await interaction.followup.send("\n".join(["✅ 설정을 저장했습니다.", status, *problems]), ephemeral=True)


class PreferenceView(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot

    def status_text(self, user: discord.User, role_enabled: bool | None = None) -> str:
        preference = self.bot.database.preference(user.id)
        role_id = self.bot.database.get_setting("alert_role_id")
        if not role_id:
            role_text = "설정되지 않음"
        elif role_enabled is not None:
            role_text = "ON" if role_enabled else "OFF"
        elif isinstance(user, discord.Member):
            role_text = "ON" if any(role.id == int(role_id) for role in user.roles) else "OFF"
        else:
            role_text = "서버에서 확인 필요"
        dm_text = "ON" if preference["dm_enabled"] else "OFF"
        threshold = float(preference["min_bonus"])
        threshold_text = "전체" if threshold == 0 else f"${threshold:g} 이상"
        quiet_text = "ON" if preference["quiet_night"] else "OFF"
        return (
            f"역할 알림: **{role_text}** · DM 알림: **{dm_text}** · "
            f"최소 보너스: **{threshold_text}** · 밤 무음: **{quiet_text}**"
        )

    @discord.ui.button(label="역할 알림 ON/OFF", style=discord.ButtonStyle.secondary, custom_id="shuffle:prefs:role")
    async def toggle_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        role_id = self.bot.database.get_setting("alert_role_id")
        if not interaction.guild or not role_id:
            await interaction.edit_original_response(content="서버 또는 알림 역할이 설정되지 않았습니다.", view=self)
            return
        role = interaction.guild.get_role(int(role_id))
        if role is None:
            await interaction.edit_original_response(content="알림 역할을 찾을 수 없습니다. 관리자에게 확인해 주세요.", view=self)
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            member = await interaction.guild.fetch_member(interaction.user.id)
        role_enabled = role in member.roles
        try:
            if role_enabled:
                await member.remove_roles(role, reason="사용자 알림 설정")
                role_enabled = False
                result = "역할 알림을 껐습니다."
            else:
                await member.add_roles(role, reason="사용자 알림 설정")
                role_enabled = True
                result = "역할 알림을 켰습니다."
        except discord.Forbidden:
            result = "역할을 변경할 권한이 없습니다. 봇 역할 위치와 권한을 확인해 주세요."
        await interaction.edit_original_response(
            content=f"{result}\n{self.status_text(interaction.user, role_enabled)}",
            view=self,
        )

    @discord.ui.button(label="DM 알림 ON/OFF", style=discord.ButtonStyle.secondary, custom_id="shuffle:prefs:dm")
    async def toggle_dm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        preference = self.bot.database.preference(interaction.user.id)
        enabled = 0 if preference["dm_enabled"] else 1
        if enabled:
            try:
                await interaction.user.send("DM 코드 알림을 켰습니다. 새 코드가 등록되면 이곳으로 알려드릴게요.")
            except discord.Forbidden:
                await interaction.edit_original_response(
                    content="DM이 차단되어 알림을 켤 수 없습니다. 개인정보 설정에서 서버 멤버의 DM을 허용한 뒤 다시 시도해 주세요.\n"
                    + self.status_text(interaction.user),
                    view=self,
                )
                return
            except discord.HTTPException:
                await interaction.edit_original_response(
                    content="DM을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.\n" + self.status_text(interaction.user),
                    view=self,
                )
                return
        self.bot.database.save_preference(interaction.user.id, enabled, preference["min_bonus"])
        await interaction.edit_original_response(content=self.status_text(interaction.user), view=self)

    @discord.ui.select(
        placeholder="DM 최소 보너스 금액",
        options=[discord.SelectOption(label=label, value=value) for label, value in MIN_BONUS_CHOICES],
        custom_id="shuffle:prefs:minimum",
    )
    async def select_minimum(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        preference = self.bot.database.preference(interaction.user.id)
        self.bot.database.save_preference(
            interaction.user.id, preference["dm_enabled"], float(select.values[0])
        )
        await interaction.edit_original_response(content=self.status_text(interaction.user), view=self)


class RecordPager(discord.ui.View):
    MAX_DESCRIPTION = 4000  # Discord 제한은 4096자

    def __init__(self, rows: list, page_size: int):
        super().__init__(timeout=300)
        self.total = len(rows)
        self.page = 0
        self.pages: list[str] = []
        entries: list[str] = []
        for row in rows:
            entry = format_code_row(row)
            if entries and (
                len(entries) >= page_size
                or len("\n\n".join([*entries, entry])) > self.MAX_DESCRIPTION
            ):
                self.pages.append("\n\n".join(entries))
                entries = []
            entries.append(entry)
        self.pages.append("\n\n".join(entries) or "저장된 코드가 없습니다.")
        self.update_buttons()

    def update_buttons(self) -> None:
        self.previous.disabled = self.page <= 0
        self.next.disabled = self.page + 1 >= len(self.pages)

    def make_embed(self) -> discord.Embed:
        embed = discord.Embed(title="보너스 코드 기록", description=self.pages[self.page], color=0x2ECC71)
        embed.set_footer(text=f"페이지 {self.page + 1}/{len(self.pages)} · 전체 {self.total}개")
        return embed

    async def change_page(self, interaction: discord.Interaction, delta: int):
        self.page = min(max(self.page + delta, 0), len(self.pages) - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, -1)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, 1)


# 코드 알림을 끄면 목록에서 숨기는 명령어
CODE_COMMANDS = ("채널설정", "패널", "알림역할", "기록", "기록동기화", "상태", "코드등록", "일시정지", "재개", "테스트", "코드알림")


BACKUP_RETRY_SECONDS = 30 * 60


class ShuffleBot(commands.Bot):
    def __init__(self):
        # 서버 정보와 봇에게 온 DM만 받고, 메시지 캐시는 두지 않아 메모리를 아낀다.
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents(guilds=True, dm_messages=True),
            max_messages=None,
            help_command=None,
        )
        self.database: Database | None = None
        self.session: aiohttp.ClientSession | None = None
        self.consecutive_failures = 0
        self.current_poll_interval = POLL_INTERVAL_SECONDS
        self.last_checked: datetime | None = None
        self.paused = False
        self.code_enabled = True  # 실제 값은 setup_hook에서 읽는다. 저장된 값이 없으면 꺼짐이다.
        self.hidden_commands: list = []
        self.startup_backfill_task: asyncio.Task | None = None
        self.sync_task: asyncio.Task | None = None
        self.dm_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.dm_workers: list[asyncio.Task] = []
        self.delivery_lock = asyncio.Lock()
        self.safety: SafetyAssistant | None = None
        self.backup_locks: dict[int, asyncio.Lock] = {}
        self.backup_checked: set[int] = set()  # 되살릴 기록이 있는지 이미 확인한 사용자
        self.backup_unreachable: dict[int, float] = {}  # DM을 보낼 수 없는 사용자와 다시 시도할 시각
        self.backup_warned: set[int] = set()

    async def setup_hook(self):
        self.database = Database(DATABASE_PATH)
        timeout = aiohttp.ClientTimeout(total=20)
        self.session = aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ShuffleBoostMonitor/1.0"},
        )
        self.safety = SafetyAssistant(self.database.connection, self.session)
        self.safety.purge_old()
        self.paused = self.database.get_setting("paused") == "1"
        self.code_enabled = self.database.get_setting("code_enabled") == "1"
        self.show_code_commands(self.code_enabled)
        self.dm_workers = [
            asyncio.create_task(self.dm_worker(), name=f"dm-worker-{worker_id}")
            for worker_id in range(3)
        ]
        self.add_view(CodeView(self))
        self.add_dynamic_items(CopyCodeButton, EnterCodeButton, DismissLinkButton, JournalButton, JournalMenuButton)
        self.add_view(
            CodePanelView(
                self,
                {"id": 0, "code": "TEST2026", "posted_at": datetime.now(timezone.utc)},
            )
        )
        self.add_view(CodeDMView(self, {"id": 0, "code": "TEST2026"}))
        self.add_view(SafetyReplyView(self))
        self.add_view(JournalRestoreView(self))
        self.add_view(ScanGoneView())
        # 등록이 늦어지거나 거절되어도 봇은 바로 온라인이 되어야 한다.
        self.sync_task = asyncio.create_task(self.sync_commands(), name="sync-commands")
        self.poll.change_interval(seconds=POLL_INTERVAL_SECONDS)
        if self.code_enabled:
            self.poll.start()
            self.resolve_links.start()
        else:
            log.info("코드 알림 기능이 꺼져 있습니다. 관리자가 DM으로 `코드알림 켜기`를 보내면 켜집니다.")
        self.refresh_panel.start()
        self.safety_alerts.start()
        self.keep_backups.start()

    async def sync_commands(self) -> None:
        """Register the slash commands. After many restarts Discord may make this wait for a long time."""
        try:
            log.info("슬래시 명령어 %s개를 Discord에 등록했습니다.", len(await self.tree.sync()))
        except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
            log.warning("슬래시 명령어 등록 실패, DM 기능은 그대로 됩니다: %s", error)

    def show_code_commands(self, visible: bool) -> None:
        if visible:
            for command in self.hidden_commands:
                self.tree.add_command(command)
            self.hidden_commands = []
        else:
            removed = [self.tree.remove_command(name) for name in CODE_COMMANDS]
            self.hidden_commands += [command for command in removed if command]

    async def update_presence(self) -> None:
        if self.code_enabled:
            activity = discord.Streaming(name=STREAM_STATUS_TEXT, url=STREAM_STATUS_URL)
        else:
            activity = discord.CustomActivity(name="업무일지 도우미")
        await self.change_presence(activity=activity)

    async def set_code_enabled(self, enabled: bool) -> None:
        """Turn the whole code-alert feature on or off. Nothing stored is deleted."""
        if enabled == self.code_enabled:
            return
        self.code_enabled = enabled
        self.database.set_setting("code_enabled", int(enabled))
        self.show_code_commands(enabled)
        if enabled:
            # 꺼져 있던 동안의 글은 보내지 않는다. 기준점을 지우면 poll이 최신 글부터 다시 시작한다.
            for key in ("last_post_id", "catchup_before_id", "catchup_latest_id", "catchup_ready_until"):
                self.database.delete_setting(key)
            self.database.clear_pending_links()
            self.consecutive_failures = 0
            self.current_poll_interval = POLL_INTERVAL_SECONDS
            self.poll.change_interval(seconds=POLL_INTERVAL_SECONDS)
            self.poll.start()
            self.resolve_links.start()
        else:
            running = [self.poll.get_task(), self.resolve_links.get_task(), self.startup_backfill_task]
            running = [task for task in running if task and not task.done()]
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        try:
            await self.update_presence()
            await self.tree.sync()
        except discord.HTTPException as error:
            log.warning("명령어 목록 갱신 실패, 재시작하면 다시 맞춰집니다: %s", error)

    async def connect(self, *, reconnect: bool = True) -> None:
        """Keep trying when the very first connection fails.

        discord.py 2.7 then reads `self.ws.sequence` while `self.ws` is still None, and the whole bot stops.
        """
        delay = 5
        while True:
            try:
                return await super().connect(reconnect=reconnect)
            except AttributeError as error:
                if self.ws is not None or not reconnect or self.is_closed():
                    raise
                reason = error.__context__
                cause = f"{type(reason).__name__} {getattr(reason, 'status', '') or ''}".strip() if reason else "알 수 없음"
                log.warning("디스코드 첫 연결 실패(%s). %d초 뒤 다시 연결합니다.", cause, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    async def close(self):
        self.poll.cancel()
        self.resolve_links.cancel()
        self.refresh_panel.cancel()
        self.safety_alerts.cancel()
        self.keep_backups.cancel()
        if self.sync_task:
            self.sync_task.cancel()
        if self.startup_backfill_task and not self.startup_backfill_task.done():
            self.startup_backfill_task.cancel()
            await asyncio.gather(self.startup_backfill_task, return_exceptions=True)
        if self.safety:
            await self.safety.close()
        if self.dm_workers:
            try:
                await asyncio.wait_for(self.dm_queue.join(), timeout=3)
            except asyncio.TimeoutError:
                log.warning("DM 큐가 종료 제한 시간 내에 비워지지 않았습니다.")
            for worker in self.dm_workers:
                worker.cancel()
            await asyncio.gather(*self.dm_workers, return_exceptions=True)
            if self.session and not self.session.closed:
                await self.session.close()
            if self.database:
                self.database.close()
        await super().close()

    async def fetch_page(self, before: int | None = None) -> list[dict]:
        url = TELEGRAM_URL if before is None else f"{TELEGRAM_URL}?before={before}"
        async with self.session.get(url) as response:
            response.raise_for_status()
            html = await response.text()
        posts = parse_posts(html)
        if not posts:
            log.warning("Telegram 게시물을 파싱하지 못했습니다. HTML 구조 변경 가능성 확인 필요")
        return posts

    async def store_posts(self, posts: list[dict]) -> None:
        for post in posts:
            self.database.save_post(post)

    def queue_links(self, posts: list[dict]) -> None:
        for post in posts:
            if not post.get("code") and post.get("posted_at") and is_community_link(post.get("link")):
                self.database.add_pending_link(post)

    @tasks.loop(seconds=LINK_CHECK_SECONDS)
    async def resolve_links(self):
        for row in self.database.due_links():
            try:
                await self.resolve_link(row)
            except Exception:
                log.exception("링크 코드 처리 실패: post=%s", row["post_id"])
                self.database.retry_link_later(row["post_id"], LINK_RETRY_SECONDS, count=False)

    @resolve_links.before_loop
    async def before_resolve_links(self):
        await self.wait_until_ready()

    async def resolve_link(self, row) -> None:
        post_id = row["post_id"]
        stored = self.database.get_code(post_id)
        if stored is None:
            age = datetime.now(timezone.utc).timestamp() - row["created_at"]
            if age > LINK_GIVE_UP_AFTER.total_seconds():
                log.info("코드가 입력되지 않아 대기를 끝냅니다: post=%s", post_id)
                self.database.remove_pending_link(post_id)
            elif row["attempts"] == 0 and not await self.ask_admins_for_code(
                self.database.pending_link_post(post_id)
            ):
                self.database.retry_link_later(post_id, LINK_RETRY_SECONDS, count=False)
            else:
                self.database.retry_link_later(post_id, LINK_GIVE_UP_AFTER.total_seconds())
            return

        # 관리자가 입력했지만 전송에 실패한 코드
        if not self.paused:
            try:
                await self.send_code(post_from_row(stored))
            except (discord.HTTPException, RuntimeError, aiohttp.ClientError) as error:
                log.warning("입력된 코드 전송 실패, 재시도합니다: post=%s %s", post_id, error)
                self.database.retry_link_later(post_id, LINK_RETRY_SECONDS)
                return
        self.database.remove_pending_link(post_id)

    def drop_guild(self) -> discord.Guild | None:
        channel_id = self.database.get_setting("drop_channel_id")
        channel = self.get_channel(int(channel_id)) if channel_id else None
        return getattr(channel, "guild", None)

    async def ask_admins_for_code(self, post: dict) -> int:
        guild = self.drop_guild()
        recipients = ADMIN_IDS or ({guild.owner_id} if guild else set())
        sent = 0
        for user_id in recipients:
            try:
                user = self.get_user(user_id) or await self.fetch_user(user_id)
                await user.send(
                    view=AdminLinkView(post), allowed_mentions=discord.AllowedMentions.none()
                )
                sent += 1
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as error:
                log.warning("관리자 코드 입력 요청 DM 실패 user=%s: %s", user_id, error)
        log.info("관리자 코드 입력 요청: post=%s 수신 %s명", post["id"], sent)
        return sent

    async def register_code(self, post: dict, code: str, bonus: str = "", wager: str = "") -> str:
        """Save and deliver a code typed by an admin. Returns the message to show them."""
        if not self.code_enabled:
            return "코드 알림 기능이 꺼져 있습니다. 봇에게 DM으로 `코드알림 켜기`를 보내 먼저 켜 주세요."
        code = code.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{8}", code):
            return "코드는 영문과 숫자 8자리여야 합니다. 다시 입력해 주세요."
        amounts = [value.strip().lstrip("$") for value in (bonus, wager)]
        if any(value and not re.fullmatch(r"\d[\d,]*(?:\.\d{1,2})?", value) for value in amounts):
            return "금액은 `1.00`이나 `3,000`처럼 숫자로 입력해 주세요."
        existing = self.database.get_code(post["id"])
        if existing:
            return f"이 글에는 이미 `{existing['code']}` 코드가 등록되어 있습니다."
        post = dict(post, code=code, bonus=amounts[0] or None, wager=amounts[1] or None)
        # 전송이 실패해도 resolve_links가 이어서 재시도하도록 대기 목록에 먼저 남긴다.
        self.database.add_pending_link(post)
        self.database.save_post(post)
        if self.paused:
            self.database.remove_pending_link(post["id"])
            return f"`{code}` 코드를 기록했습니다. 일시정지 중이라 전송하지 않았습니다."
        try:
            await self.send_code(post)
        except (discord.HTTPException, RuntimeError, aiohttp.ClientError) as error:
            log.warning("입력된 코드 전송 실패, 재시도합니다: post=%s %s", post["id"], error)
            self.database.retry_link_later(post["id"], LINK_CHECK_SECONDS)
            return f"`{code}` 코드를 저장했지만 전송하지 못해 자동으로 재시도합니다.\n원인: {error}"
        self.database.remove_pending_link(post["id"])
        note = "\n게시된 지 3시간이 지난 글이라 역할 멘션은 생략했습니다." if is_stale(post) else ""
        return f"✅ `{code}` 코드를 전송했습니다.{note}"

    async def fetch_new_posts(
        self,
        last_post_id: int,
        before: int | None = None,
        first_page: list[dict] | None = None,
    ) -> tuple[list[dict], bool, int | None, int | None]:
        collected = {}
        posts = first_page if before is None and first_page is not None else await self.fetch_page(before)
        newest_id = posts[-1]["id"] if posts and before is None else None
        for page_number in range(POLL_CATCHUP_MAX_PAGES):
            if not posts:
                return [], True, None, newest_id
            for post in posts:
                if post["id"] > last_post_id:
                    collected[post["id"]] = post
            oldest_id = posts[0]["id"]
            if oldest_id <= last_post_id:
                return [collected[key] for key in sorted(collected)], True, None, newest_id
            if page_number + 1 >= POLL_CATCHUP_MAX_PAGES:
                return [collected[key] for key in sorted(collected)], False, oldest_id, newest_id
            older_posts = await self.fetch_page(before=oldest_id)
            if not older_posts:
                return [collected[key] for key in sorted(collected)], True, None, newest_id
            if older_posts[0]["id"] >= oldest_id:
                log.warning("catch-up pagination did not move backwards; stopping at post %s", oldest_id)
                return [collected[key] for key in sorted(collected)], False, oldest_id, newest_id
            posts = older_posts
        return [collected[key] for key in sorted(collected)], False, None, newest_id

    async def deliver_ready_catchup(self, last_post_id: int, through_post_id: int) -> bool:
        for row in self.database.pending_codes_after(last_post_id, through_post_id):
            if self.paused:
                continue
            post = post_from_row(row)
            try:
                await self.send_code(post)
            except (discord.HTTPException, RuntimeError, aiohttp.ClientError) as error:
                log.error("post %s 전송 실패. 완료 대기 상태를 유지하고 재시도합니다: %s", post["id"], error)
                return False

        self.database.set_setting("last_post_id", through_post_id)
        for key in ("catchup_before_id", "catchup_latest_id", "catchup_ready_until"):
            self.database.delete_setting(key)
        return True

    async def backfill(self, max_pages: int) -> int:
        before = None
        saved = 0
        for page_number in range(max_pages):
            if page_number:
                await asyncio.sleep(1)
            try:
                posts = await self.fetch_page(before)
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                log.warning("기록 백필 %s페이지 요청 실패: %s", page_number + 1, error)
                break
            if not posts:
                break
            await self.store_posts(posts)
            saved += sum(1 for post in posts if post.get("code"))
            oldest_id = posts[0]["id"]
            if before is not None and oldest_id >= before:
                log.warning("Telegram 페이지가 이전으로 이동하지 않아 백필을 중단합니다.")
                break
            before = oldest_id
        log.info("기록 백필 완료: %s페이지 확인, 코드 %s개 저장", page_number + 1 if max_pages else 0, saved)
        return saved

    async def update_panel_message(
        self,
        channel,
        post: dict,
        nonce: str | None = None,
    ):
        message = None
        panel_id = self.database.get_setting("panel_message_id")
        if panel_id:
            try:
                message = await channel.fetch_message(int(panel_id))
            except discord.NotFound:
                self.database.delete_setting("panel_message_id")
        if message is not None and self.user and message.author.id != self.user.id:
            self.database.delete_setting("panel_message_id")
            message = None

        if message is None:
            previous_delivery = self.database.latest_sent_delivery()
            if previous_delivery:
                try:
                    candidate = await channel.fetch_message(int(previous_delivery["discord_message_id"]))
                    if self.user and candidate.author.id == self.user.id:
                        message = candidate
                        self.database.set_setting("panel_message_id", candidate.id)
                except discord.NotFound:
                    pass

        if message is None and nonce:
            try:
                async for candidate in channel.history(limit=100):
                    if (
                        self.user
                        and candidate.author.id == self.user.id
                        and str(candidate.nonce) == nonce
                    ):
                        message = candidate
                        break
            except discord.Forbidden as error:
                raise RuntimeError("고정 패널 복구에 메시지 기록 보기 권한이 필요합니다.") from error

        view = CodePanelView(self, post)
        if message is not None:
            message = await message.edit(
                content=None,
                embeds=[],
                attachments=[],
                view=view,
            )
        else:
            message = await channel.send(
                view=view,
                nonce=nonce,
            )
        self.database.set_setting("panel_message_id", message.id)
        self.database.set_setting("panel_post_id", post["id"])
        self.database.set_setting("panel_stale", int(is_stale(post)))
        return message

    @tasks.loop(minutes=5)
    async def refresh_panel(self):
        """Grey out the panel once its code is no longer fresh."""
        if self.safety:
            self.safety.purge_old()
        if not self.code_enabled:
            return
        try:
            async with self.delivery_lock:
                await self._grey_out_stale_panel()
        except discord.NotFound:
            self.database.set_setting("panel_stale", 1)
        except Exception as error:
            log.warning("지난 코드 표시 변경 실패, 나중에 재시도합니다: %s", error)

    @refresh_panel.before_loop
    async def before_refresh_panel(self):
        await self.wait_until_ready()

    async def _grey_out_stale_panel(self) -> None:
        settings = [
            self.database.get_setting(key)
            for key in ("panel_post_id", "panel_message_id", "drop_channel_id")
        ]
        if self.database.get_setting("panel_stale") != "0" or None in settings:
            return
        post_id, message_id, channel_id = map(int, settings)
        row = self.database.get_code(post_id)
        if row is None or not is_stale(row):
            return
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        message = channel.get_partial_message(message_id)
        await message.edit(view=CodePanelView(self, post_from_row(row)))
        self.database.set_setting("panel_stale", 1)

    async def send_drop_alert(self, channel, post: dict, role: discord.Role | None) -> None:
        """Send a new message, because editing the panel never notifies anyone."""
        is_news = getattr(channel, "type", None) == discord.ChannelType.news
        if (role is None and not is_news) or is_stale(post):
            return
        mention = f"{role.mention} " if role else ""
        try:
            message = await channel.send(
                f"{mention}🎟️ 새 보너스 코드 `{post['code']}` · {bonus_text(post)}",
                allowed_mentions=discord.AllowedMentions(
                    roles=[role] if role else [], users=False, everyone=False
                ),
            )
            if is_news:
                # 발행한 글을 지우면 팔로우한 서버에서도 사라지므로 공지 채널에서는 남겨 둔다.
                await asyncio.wait_for(message.publish(), timeout=10)
                return
            previous_id = self.database.get_setting("alert_message_id")
            self.database.set_setting("alert_message_id", message.id)
            if previous_id:
                await channel.get_partial_message(int(previous_id)).delete()
        except discord.NotFound:
            pass
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as error:
            log.warning("새 코드 알림 메시지 처리 실패: post=%s %s", post["id"], error)

    async def send_code(self, post: dict) -> None:
        async with self.delivery_lock:
            await self._send_code(post)

    async def _send_code(self, post: dict) -> None:
        channel_id = self.database.get_setting("drop_channel_id")
        if not channel_id:
            raise RuntimeError("드랍 채널이 설정되지 않았습니다. 관리자: /채널설정")
        channel = self.get_channel(int(channel_id))
        if channel is None:
            channel = await self.fetch_channel(int(channel_id))
        role_id = self.database.get_setting("alert_role_id")
        role = channel.guild.get_role(int(role_id)) if role_id and getattr(channel, "guild", None) else None
        post_id = int(post["id"])
        nonce = f"sb{post_id}"
        delivery = self.database.get_delivery(post_id)
        if delivery and delivery["state"] == "sent":
            self.database.mark_sent(post_id, int(delivery["discord_message_id"]))
            return

        self.database.begin_delivery(post_id, nonce)
        newest = self.database.latest_sent_delivery()
        if newest and newest["post_id"] > post_id:
            # 링크 확인이 늦어진 코드가 더 최신 코드의 패널을 덮어쓰지 않게 한다.
            message_id = newest["discord_message_id"]
        else:
            message_id = (await self.update_panel_message(channel, post, nonce)).id
        self.database.mark_sent(post_id, message_id)
        await self.dm_queue.put(dict(post))
        await self.send_drop_alert(channel, post, role)
        log.info("고정 패널 갱신 완료: post=%s discord_message=%s", post_id, message_id)

    async def dm_worker(self) -> None:
        while True:
            post = await self.dm_queue.get()
            try:
                await self.send_dm_notifications(post)
            except Exception:
                log.exception("DM 알림 작업 실패: post=%s", post.get("id"))
            finally:
                self.dm_queue.task_done()

    async def send_dm_notifications(self, post: dict) -> None:
        amount = parse_amount(post["bonus"]) if post.get("bonus") else None
        quiet_time = is_quiet_time()
        view = CodeDMView(self, post)
        rows = self.database.connection.execute(
            "SELECT user_id, min_bonus, quiet_night FROM user_preferences WHERE dm_enabled = 1"
        ).fetchall()
        for row in rows:
            if amount is not None and amount < float(row["min_bonus"]):
                continue
            user = self.get_user(int(row["user_id"]))
            if user is None:
                try:
                    user = await self.fetch_user(int(row["user_id"]))
                except discord.HTTPException as error:
                    log.info("DM 수신자 조회 실패 user=%s: %s", row["user_id"], error)
                    continue
            try:
                await user.send(view=view, silent=bool(quiet_time and row["quiet_night"]))
            except discord.Forbidden:
                log.info("DM이 차단됨 user=%s", row["user_id"])
            except discord.HTTPException as error:
                log.info("DM 전송 실패 user=%s: %s", row["user_id"], error)

    async def bootstrap(self):
        try:
            posts = await self.fetch_page()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            log.warning("초기 기준점 조회 실패: %s", error)
            return
        if posts and self.database.get_setting("last_post_id") is None:
            await self.store_posts(posts)
            newest = posts[-1]["id"]
            self.database.set_setting("last_post_id", newest)
            log.info("최초 실행 기준점 설정: post=%s (기존 글은 드랍하지 않음)", newest)
        self.startup_backfill_task = asyncio.create_task(
            self.backfill(BACKFILL_MAX_PAGES), name="telegram-startup-backfill"
        )

    def mark_poll_success(self) -> None:
        self.last_checked = datetime.now(timezone.utc)
        self.consecutive_failures = 0
        if self.current_poll_interval != POLL_INTERVAL_SECONDS:
            self.current_poll_interval = POLL_INTERVAL_SECONDS
            self.poll.change_interval(seconds=self.current_poll_interval)

    @tasks.loop(seconds=60)
    async def poll(self):
        last_id_text = self.database.get_setting("last_post_id")
        try:
            if last_id_text is None:
                posts = await self.fetch_page()
                if posts:
                    await self.store_posts(posts)
                    self.database.set_setting("last_post_id", posts[-1]["id"])
                    log.info("첫 조회 기준점 설정: post=%s", posts[-1]["id"])
                self.mark_poll_success()
                return

            last_id = int(last_id_text)
            latest_page = await self.fetch_page()
            ready_text = self.database.get_setting("catchup_ready_until")
            if ready_text is not None:
                self.mark_poll_success()
                await self.deliver_ready_catchup(last_id, int(ready_text))
                return

            before_text = self.database.get_setting("catchup_before_id")
            target_text = self.database.get_setting("catchup_latest_id")
            posts, caught_up, next_before, observed_latest = await self.fetch_new_posts(
                last_id,
                int(before_text) if before_text else None,
                first_page=latest_page,
            )
            await self.store_posts(posts)
            self.queue_links(posts)
            if target_text is None and observed_latest is not None:
                target_text = str(observed_latest)
                self.database.set_setting("catchup_latest_id", observed_latest)
            self.mark_poll_success()
            if not caught_up:
                if next_before is not None:
                    self.database.set_setting("catchup_before_id", next_before)
                log.info("catch-up 진행 중: checkpoint=%s next_before=%s", last_id, next_before)
                return

            through_post_id = int(target_text) if target_text is not None else max(
                [last_id, *(post["id"] for post in posts)]
            )
            self.database.set_setting("catchup_ready_until", through_post_id)
            await self.deliver_ready_catchup(last_id, through_post_id)
        except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as error:
            self.consecutive_failures += 1
            retry_after = None
            if isinstance(error, aiohttp.ClientResponseError) and error.status == 429:
                retry_after = (error.headers or {}).get("Retry-After")
            backoff = calculate_backoff_seconds(self.consecutive_failures, retry_after)
            self.current_poll_interval = backoff
            self.poll.change_interval(seconds=self.current_poll_interval)
            log.warning("Telegram 조회 실패 (%s회 연속), %s초 후 재시도: %s", self.consecutive_failures, backoff, error)
            return
        except Exception:
            # 예외가 루프 밖으로 나가면 조회가 영구히 멈추므로 기록만 하고 다음 주기에 재시도한다.
            self.consecutive_failures += 1
            log.exception("조회 처리 중 예상하지 못한 오류")

    @poll.before_loop
    async def before_poll(self):
        await self.wait_until_ready()
        await self.bootstrap()

    def can_use_safety(self, user_id: int) -> bool:
        return (
            user_id in SAFETY_USER_IDS or self.is_admin_id(user_id)
            or bool(self.safety and user_id in self.safety.members())
        )

    def is_admin_id(self, user_id: int) -> bool:
        guild = self.drop_guild()
        return user_id in ADMIN_IDS or bool(guild and guild.owner_id == user_id)

    async def restore_members(self) -> None:
        """After a wipe the member list is only in the admins' DMs, so read it before turning anyone away."""
        for user_id in ADMIN_IDS - self.backup_checked:
            await self.sync_backup(user_id, save=False)

    async def restore_everyone(self) -> bool:
        """Members share what was collected, so read every member's file before a scan. False if one could not be read."""
        await self.restore_members()
        users = ADMIN_IDS | SAFETY_USER_IDS | set(self.safety.members())
        for user_id in users - self.backup_checked - self.backup_unreachable.keys():
            await self.sync_backup(user_id, save=False)
        return not users - self.backup_checked - self.backup_unreachable.keys()

    async def sync_backup(self, user_id: int, channel=None, save: bool = True) -> None:
        """Restore a lost journal from the user's DM once, then keep the file there up to date.

        Nothing is uploaded until the restore check has succeeded, so an empty database after a restart
        can't overwrite a good backup.
        """
        if self.user is None or (channel is None and time.monotonic() < self.backup_unreachable.get(user_id, 0)):
            return
        async with self.backup_locks.setdefault(user_id, asyncio.Lock()):
            try:
                if channel is None:
                    user = self.get_user(user_id) or await self.fetch_user(user_id)
                    channel = user.dm_channel or await user.create_dm()
                if user_id not in self.backup_checked:
                    restored = await self.safety.restore_backup(
                        channel, self.user.id, user_id, self.is_admin_id(user_id)
                    )
                    self.backup_checked.add(user_id)
                    if restored and restored[1]:
                        log.info("업무일지를 보관 파일에서 되살렸습니다: %s일 %s건", *restored)
                        await channel.send(
                            f"♻️ 봇이 재시작되면서 사라진 업무일지 **{restored[0]}일치 {restored[1]}건**을 되살렸습니다.",
                            silent=True,
                        )
                if save:
                    await self.safety.save_backup(channel, user_id, self.is_admin_id(user_id))
                    self.backup_unreachable.pop(user_id, None)
            except (discord.NotFound, discord.Forbidden) as error:
                self.backup_unreachable[user_id] = time.monotonic() + BACKUP_RETRY_SECONDS
                if user_id not in self.backup_warned:
                    self.backup_warned.add(user_id)
                    reason = "봇과 같은 서버에 없습니다. 봇을 서버에 초대해 주세요" if error.code == 50278 else str(error)
                    log.warning("업무일지 보관 파일을 보낼 수 없습니다(사용자 %s): %s", user_id, reason)
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as error:
                log.warning("업무일지 보관 실패, 나중에 재시도합니다: %s", error)
            except Exception:
                # 보관에 문제가 있어도 답변과 알림은 계속되어야 한다.
                log.exception("업무일지 보관 중 예상하지 못한 오류")

    async def import_backup(self, message: discord.Message, attachment: discord.Attachment) -> None:
        """Load a backup file the user saved from another bot's DM."""
        text = "⚠️ 업무일지 보관 파일이 아니거나 파일이 손상되었습니다."
        if attachment.size <= MAX_BACKUP_BYTES:
            try:
                data = json.loads(await attachment.read())
                days, count = self.safety.import_user(message.author.id, data, admin=self.is_admin_id(message.author.id))
                skipped = len(data["entries"]) - count
                text = (
                    f"♻️ 업무일지 **{days}일치 {count}건**을 불러왔습니다. `업무일지`를 보내 확인해 주세요."
                    + (f"\n-# {skipped}건은 이미 일지가 있는 날짜라 넣지 않았습니다." if skipped > 0 else "") if count
                    else "새로 불러올 일지가 없습니다. 이미 일지가 있는 날짜는 덮어쓰지 않습니다."
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            except discord.HTTPException:
                text = "⚠️ 파일을 받지 못했습니다. 다시 보내 주세요."
        await message.channel.send(text)

    async def sync_all_backups(self) -> None:
        await self.restore_members()
        for user_id in ADMIN_IDS | SAFETY_USER_IDS | self.safety.backup_users():
            await self.sync_backup(user_id)

    @tasks.loop(seconds=10)
    async def keep_backups(self):
        """Save changes made with buttons soon after. Users without changes cost no request."""
        try:
            await self.sync_all_backups()
        except Exception:
            log.exception("업무일지 자동 보관 실패")

    @keep_backups.before_loop
    async def before_keep_backups(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def safety_alerts(self):
        """Send the weekday theme, the afternoon reminder and the Friday backup."""
        try:
            await self.sync_all_backups()
            for user_id, text in self.safety.due_alerts(datetime.now(KST)):
                if not self.can_use_safety(user_id):
                    continue
                try:
                    user = self.get_user(user_id) or await self.fetch_user(user_id)
                    await user.send(text, view=SafetyReplyView(self, copy=False, reset=False, fill=False))
                except discord.HTTPException as error:
                    log.warning("안전 도우미 알림 전송 실패: %s", error)
            now = datetime.now(KST)
            for user_id in self.safety.due_backups(now):
                if not self.can_use_safety(user_id):
                    continue
                try:
                    files = await self.safety.backup_files(user_id, now)
                    if not files:
                        continue
                    user = self.get_user(user_id) or await self.fetch_user(user_id)
                    await user.send("📄 **이번 주 업무일지 백업**입니다. 휴대폰에 저장해 두세요.", files=files)
                except (discord.HTTPException, SafetyError) as error:
                    log.warning("업무일지 백업 전송 실패: %s", error)
        except Exception:
            log.exception("안전 도우미 알림 처리 실패")

    @safety_alerts.before_loop
    async def before_safety_alerts(self):
        await self.wait_until_ready()

    async def switch_code_alerts(self, enabled: bool) -> str:
        """Turn the code alerts on or off and return the message to show."""
        if enabled == self.code_enabled:
            return f"코드 알림은 이미 {'켜져' if enabled else '꺼져'} 있습니다."
        await self.set_code_enabled(enabled)
        if enabled:
            return "✅ 코드 알림을 켰습니다. 지금부터 올라오는 새 코드만 보냅니다. 꺼져 있던 동안의 코드는 보내지 않습니다."
        return (
            "⏹️ 코드 알림을 껐습니다. 설정과 코드 기록은 그대로 보관합니다. "
            "다시 켜려면 봇에게 DM으로 `코드알림 켜기`를 보내세요."
        )

    async def handle_safety_dm(self, message: discord.Message) -> None:
        # 재시작 직후라면 답하기 전에 기록부터 되살려야 번호가 이어진다.
        await self.sync_backup(message.author.id, message.channel, save=False)
        await self.answer_safety_dm(message)
        await self.sync_backup(message.author.id, message.channel)

    async def answer_safety_dm(self, message: discord.Message) -> None:
        backup = next((item for item in message.attachments if item.filename.lower().endswith(".json")), None)
        if backup:
            await self.import_backup(message, backup)
            return
        # 꺼져 있을 때는 /코드알림도 숨기므로, 다시 켜는 방법은 이 DM 문구뿐이다.
        switch = re.fullmatch(r"/?코드\s*알[림람]\s*(켜기|끄기)", message.content.strip())
        if switch and not message.attachments:
            if self.is_admin_id(message.author.id):
                text = await self.switch_code_alerts(switch.group(1) == "켜기")
            else:
                text = "코드 알림은 관리자만 켜고 끌 수 있습니다."
            await message.channel.send(text)
            return
        web = None if message.attachments else web_app_answer(
            self.safety, message.content, lambda: self.is_admin_id(message.author.id)
        )
        if web:
            await message.channel.send(web)
            return
        day = None if message.attachments else requested_journal(message.content, datetime.now(KST))
        if day is not None:
            user_id = message.author.id
            view = JournalDayView(self, user_id, day) if day else JournalView(self, user_id)
            await message.channel.send(view=view)
            return
        find = None if message.attachments else requested_find(self, message.author.id, message.content)
        if find:
            await message.channel.send(view=find)
            return
        words = None if message.attachments else search_words(message.content)
        if words:
            await message.channel.send(view=SearchView(self, message.author.id, words))
            return
        try:
            if await answer_zone(self, message):
                return
            short = None if message.attachments else requested_short(message.content, datetime.now(KST))
            if short:
                async with message.channel.typing():
                    parts = await self.safety.shorten(message.author.id, short)
                for part in parts:
                    await message.channel.send(part, allowed_mentions=discord.AllowedMentions.none())
                return
            async with message.channel.typing():
                files = any(item.filename.lower().endswith(".txt") for item in message.attachments)
                complete = await self.restore_everyone() if files else True
                scan = await self.safety.open_scan(message)
                chunks = [] if scan else await self.safety.answer(message)
            if scan:
                view = ScanView(self, message.author.id, scan)
                view.message = await message.channel.send(view=view)
                await view.run(message.channel)
                if not complete:
                    await message.channel.send(
                        "⚠️ 다른 대원의 취합 기억을 다 불러오지 못했습니다. 다른 대원 것과 겹치는지 확인해 주세요."
                    )
                return
        except SafetyError as error:
            await message.reply(f"⚠️ {error}", mention_author=False)
            return
        except Exception:
            log.exception("안전 도우미 처리 실패")
            await message.reply("⚠️ 처리 중 오류가 났습니다. 다시 보내 주세요.", mention_author=False)
            return
        await send_chunks(self, message.channel.send, chunks)

    async def is_admin(self, interaction: discord.Interaction) -> bool:
        if self.is_admin_id(interaction.user.id):
            return True  # DM의 버튼에서는 서버 권한을 확인할 수 없다.
        return (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )

    async def require_admin(self, interaction: discord.Interaction) -> bool:
        if await self.is_admin(interaction):
            return True
        await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
        return False


bot = ShuffleBot()


@bot.event
async def on_ready():
    await bot.update_presence()
    log.info("Discord 연결 완료: %s (%s)", bot.user, bot.user.id if bot.user else "unknown")


@bot.event
async def on_message(message: discord.Message):
    # 권한이 없는 사람의 DM에는 답하지 않는다. AI 사용료가 드는 기능이다.
    if message.guild is not None or message.author.bot:
        return
    if not bot.can_use_safety(message.author.id):
        await bot.restore_members()
    if bot.can_use_safety(message.author.id):
        await bot.handle_safety_dm(message)


@bot.tree.command(name="안전일지", description="안전감시단 도우미 사용법을 확인합니다.")
async def safety_guide(interaction: discord.Interaction):
    if not bot.can_use_safety(interaction.user.id):
        await interaction.response.send_message("사용 권한이 없습니다. 관리자에게 문의해 주세요.", ephemeral=True)
        return
    admin = await bot.is_admin(interaction)
    await interaction.response.send_message(view=SafetyGuideView(bot, interaction.user.id, admin), ephemeral=True)


@bot.tree.command(name="업무일지", description="날짜별로 저장된 안전 업무일지를 봅니다.")
async def journal_command(interaction: discord.Interaction):
    if not bot.can_use_safety(interaction.user.id):
        await interaction.response.send_message("사용 권한이 없습니다. 관리자에게 문의해 주세요.", ephemeral=True)
        return
    await open_journal(bot, interaction)


@bot.tree.command(name="그레이존", description="그 번호가 정상 작업인지 시트에서 찾습니다.")
@discord.app_commands.describe(numbers="예: 72 199 222 또는 72~80 (50개까지)", day="예: 12/28 (비우면 오늘)")
@discord.app_commands.rename(numbers="번호", day="날짜")
async def zone_lookup(
    interaction: discord.Interaction,
    numbers: discord.app_commands.Range[str, 1, 400],
    day: discord.app_commands.Range[str, 1, 20] = "",
):
    await zone_command(bot, interaction, numbers, day)


@bot.tree.command(name="코드알림", description="셔플 코드 알림 기능 전체를 켜거나 끕니다. 저장된 기록은 유지됩니다.")
@discord.app_commands.describe(enabled="True는 켜기, False는 끄기")
@discord.app_commands.rename(enabled="켜기")
async def toggle_code_alerts(interaction: discord.Interaction, enabled: bool):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not await bot.is_admin(interaction):
        await interaction.followup.send("관리자만 사용할 수 있습니다.", ephemeral=True)
        return
    await interaction.followup.send(await bot.switch_code_alerts(enabled), ephemeral=True)


@bot.tree.command(name="도움말", description="봇 명령어와 사용 방법을 확인합니다.")
async def help_command(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    if not bot.code_enabled:
        await interaction.response.send_message(
            "**업무일지 도우미 명령어**\n"
            "`/안전일지` 안전감시단 도우미 사용법 (봇에게 DM으로 메모 전송)\n"
            "`/업무일지` 날짜별 업무일지 보기와 복사\n"
            "`/그레이존 번호:72` 그 번호가 정상 작업인지 확인",
            ephemeral=True,
        )
        return
    await interaction.response.send_message(
        "**ShuffleBoost 코드 봇 명령어**\n"
        "`/도움말` 명령어 안내\n"
        "`/채널설정` 현재 채널을 코드 드랍 채널로 지정\n"
        "`/알림역할 role:@역할` 또는 `/알림역할 create:true`\n"
        "`/패널` 고정 코드 패널을 최신 저장 코드로 갱신\n"
        "`/기록 count:10` 최근 코드 조회 (최대 50개)\n"
        "`/기록동기화 pages:10` Telegram 과거 기록 백필\n"
        "`/상태` 봇 상태 확인\n"
        "`/코드등록` 링크로 올라온 글의 코드를 직접 입력해 전송\n"
        "`/안전일지` 안전감시단 도우미 사용법 (봇에게 DM으로 메모 전송)\n"
        "`/업무일지` 날짜별 업무일지 보기와 복사\n"
        "`/그레이존 번호:72` 그 번호가 정상 작업인지 확인\n"
        "`/일시정지` / `/재개` 코드 드랍 제어\n"
        "`/코드알림` 코드 알림 기능 전체 켜기/끄기\n"
        "`/테스트` 코드 패널 미리보기 (나에게만 표시)",
        ephemeral=True,
    )


@bot.tree.command(name="채널설정", description="현재 서버 채널을 코드 드랍 채널로 지정합니다.")
async def set_channel(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    if interaction.guild is None or interaction.channel is None:
        await interaction.response.send_message("서버 채널에서만 사용할 수 있습니다.", ephemeral=True)
        return
    bot.database.set_setting("drop_channel_id", interaction.channel.id)
    await interaction.response.send_message(
        f"이 채널을 코드 드랍 채널로 설정했습니다. ({interaction.channel.mention})",
        ephemeral=True,
    )


@bot.tree.command(name="패널", description="저장된 최신 코드로 고정 패널을 갱신합니다.")
async def post_latest_panel(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    rows = bot.database.latest_codes(1)
    if not rows:
        await interaction.followup.send(
            "저장된 코드가 없습니다. `/기록동기화`로 과거 기록을 먼저 가져와 주세요.",
            ephemeral=True,
        )
        return
    if interaction.guild is None or interaction.channel is None:
        await interaction.followup.send("서버 채널에서만 사용할 수 있습니다.", ephemeral=True)
        return
    post = post_from_row(rows[0])
    channel_id = bot.database.get_setting("drop_channel_id")
    channel = interaction.channel
    if channel_id and interaction.channel.id != int(channel_id):
        channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
    async with bot.delivery_lock:
        await bot.update_panel_message(channel, post)
    await interaction.followup.send(
        f"고정 코드 패널을 최신 코드로 갱신했습니다. ({channel.mention})",
        ephemeral=True,
    )


@bot.tree.command(name="알림역할", description="코드 알림 역할을 설정하거나 생성합니다.")
@discord.app_commands.describe(
    role="사용할 기존 알림 역할",
    create="코드알림 역할을 새로 생성합니다.",
)
async def set_alert_role(
    interaction: discord.Interaction,
    role: discord.Role | None = None,
    create: bool = False,
):
    if not await bot.require_admin(interaction):
        return
    if interaction.guild is None:
        await interaction.response.send_message("서버에서만 사용할 수 있습니다.", ephemeral=True)
        return
    if create:
        role = discord.utils.get(interaction.guild.roles, name="코드알림")
        if role is None:
            try:
                role = await interaction.guild.create_role(
                    name="코드알림",
                    reason="코드 알림 역할 생성",
                )
            except discord.Forbidden:
                await interaction.response.send_message(
                    "역할을 만들 권한이 없습니다.",
                    ephemeral=True,
                )
                return
    elif role is None:
        await interaction.response.send_message(
            "기존 역할을 지정하거나 `create:true`를 선택해 주세요.",
            ephemeral=True,
        )
        return
    bot.database.set_setting("alert_role_id", role.id)
    await interaction.response.send_message(
        f"알림 역할을 {role.mention}으로 설정했습니다.\n{role_ping_warning(role)}".strip(),
        ephemeral=True,
    )


@bot.tree.command(name="기록", description="저장된 보너스 코드 기록을 확인합니다.")
@discord.app_commands.describe(count="한 페이지에 표시할 코드 개수 (1~50)")
async def show_records(interaction: discord.Interaction, count: int = 10):
    if not await bot.require_admin(interaction):
        return
    page_size = min(max(count, 1), 50)
    rows = bot.database.latest_codes(50)
    view = RecordPager(rows, page_size)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)


@bot.tree.command(name="기록동기화", description="Telegram의 과거 게시물을 드랍 없이 기록에 가져옵니다.")
@discord.app_commands.describe(pages="확인할 과거 페이지 수 (1~100)")
async def sync_records(interaction: discord.Interaction, pages: int = BACKFILL_MAX_PAGES):
    if not await bot.require_admin(interaction):
        return
    pages = min(max(pages, 1), 100)
    await interaction.response.send_message(
        f"최대 {pages}페이지의 과거 글을 확인합니다.",
        ephemeral=True,
    )
    saved = await bot.backfill(pages)
    await interaction.followup.send(
        f"기록 동기화 완료: 코드 {saved}개를 저장했습니다. 새 코드는 드랍하지 않았습니다.",
        ephemeral=True,
    )


@bot.tree.command(name="상태", description="봇의 조회 및 드랍 상태를 확인합니다.")
async def show_status(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    last_checked = bot.last_checked.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST") if bot.last_checked else "아직 조회 전"
    last_post = bot.database.get_setting("last_post_id") or "없음"
    channel_id = bot.database.get_setting("drop_channel_id") or "미설정"
    role_id = bot.database.get_setting("alert_role_id")
    role = interaction.guild.get_role(int(role_id)) if role_id and interaction.guild else None
    warning = f"\n{role_ping_warning(role)}".rstrip() if role else ""
    await interaction.response.send_message(
        f"마지막 조회: {last_checked}\n마지막 글 번호: {last_post}\n저장된 코드: {bot.database.code_count()}개\n"
        f"연속 실패: {bot.consecutive_failures}회\n일시정지: {'예' if bot.paused else '아니오'}\n"
        f"폴링 간격: {bot.current_poll_interval}초\n드랍 채널 ID: {channel_id}\n"
        f"코드 입력 대기: {bot.database.pending_link_count()}개{warning}",
        ephemeral=True,
    )


@bot.tree.command(name="코드등록", description="링크로 올라온 글의 코드를 직접 입력해 전송합니다.")
@discord.app_commands.describe(post="Telegram 글 번호 (비우면 대기 중인 최신 링크 글)")
async def enter_code(interaction: discord.Interaction, post: discord.app_commands.Range[int, 1] | None = None):
    await open_code_entry(bot, interaction, post)


@bot.tree.command(name="일시정지", description="코드 드랍을 일시정지합니다. 기록 조회는 계속됩니다.")
async def pause_drops(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    bot.paused = True
    bot.database.set_setting("paused", 1)
    await interaction.response.send_message(
        "코드 드랍을 일시정지했습니다. 기록 조회는 계속됩니다.",
        ephemeral=True,
    )


@bot.tree.command(name="재개", description="일시정지된 코드 드랍을 다시 시작합니다.")
async def resume_drops(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    bot.paused = False
    bot.database.set_setting("paused", 0)
    await interaction.response.send_message("코드 드랍을 재개했습니다.", ephemeral=True)


@bot.tree.command(name="테스트", description="코드 패널 미리보기를 나에게만 표시합니다.")
async def test_drop(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    post = {
        "id": 0,
        "code": "TEST2026",
        "bonus": "1.00",
        "users": "2000",
        "wager": "3,000",
        "days": "7",
        "posted_at": datetime.now(timezone.utc),
        "link": "https://example.com/benefits",
        "url": "https://t.me/shuffleboost/0",
    }
    await interaction.response.send_message(
        view=CodePanelView(bot, post),
        ephemeral=True,
    )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: discord.app_commands.AppCommandError,
):
    if isinstance(error, discord.app_commands.CommandNotFound):
        message = "지금은 꺼져 있는 기능입니다. Discord를 다시 열면 명령어 목록이 갱신됩니다."
    else:
        log.error("슬래시 명령어 처리 오류", exc_info=error)
        message = "명령어 처리 중 오류가 발생했습니다."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.exception("슬래시 명령어 오류 응답을 Discord에 전달하지 못했습니다.")


def main() -> None:
    choices = token_choices(HOST_TOKEN, dotenv_values(find_dotenv()).get("DISCORD_TOKEN"))
    if not choices:
        raise SystemExit("DISCORD_TOKEN이 설정되지 않았습니다. .env 파일에 봇 토큰을 입력하세요.")
    token = asyncio.run(find_token(choices))
    if token is None:
        time.sleep(30)  # 호스팅이 바로 재시작을 반복하면 디스코드가 더 오래 막는다.
        raise SystemExit("❌ 쓸 수 있는 봇 토큰이 없습니다. 디스코드 개발자 페이지의 Bot 메뉴에서 토큰을 새로 받아 넣어 주세요.")
    try:
        bot.run(token, log_handler=None)
    except discord.ConnectionClosed as error:
        log.error("❌ 디스코드가 접속을 끊었습니다(코드 %s). 4004는 토큰 문제, 4013과 4014는 인텐트 설정 문제입니다.", error.code)
        raise
    finally:
        if bot.database and not bot.is_closed():
            bot.database.close()


if __name__ == "__main__":
    main()
