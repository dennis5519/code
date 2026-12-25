import asyncio
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

TG_CHANNEL = os.getenv("TG_CHANNEL", "shuffleboost").strip().lstrip("@")
POLL_INTERVAL_SECONDS = max(10, int(os.getenv("POLL_INTERVAL_SECONDS", "10")))
BACKFILL_MAX_PAGES = max(1, int(os.getenv("BACKFILL_MAX_PAGES", "10")))
POLL_CATCHUP_MAX_PAGES = max(2, int(os.getenv("POLL_CATCHUP_MAX_PAGES", "20")))
LANDING_MAX_BYTES = 1_048_576
LANDING_MAX_REDIRECTS = 3
LANDING_CHECK_SECONDS = 10
LANDING_MAX_RETRY_SECONDS = 300
LANDING_BLOCKED_RETRY_SECONDS = 900
LANDING_GIVE_UP_AFTER = timedelta(hours=24)
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "shufflebot.sqlite3"))
STREAM_STATUS_TEXT = os.getenv("STREAM_STATUS_TEXT", "> yubin12 코드로 방송중 <")
STREAM_STATUS_URL = os.getenv("STREAM_STATUS_URL", "https://www.twitch.tv/yubin12")
ADMIN_IDS = {
    int(user_id.strip())
    for user_id in os.getenv("ADMIN_IDS", "").split(",")
    if user_id.strip().isdigit()
}
TELEGRAM_URL = f"https://t.me/s/{TG_CHANNEL}"
KST = timezone(timedelta(hours=9))

CODE_RE = re.compile(r"(?m)^\s*(?=[A-Z0-9]{8}\s*$)(?=.*[A-Z])(?=.*\d)[A-Z0-9]{8}\s*$")
MONTHS = (
    "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
    "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
)
# 예: 29TH OCTOBER: "AB12CD34"
LANDING_CODE_RE = re.compile(
    rf"\b(\d{{1,2}})(?i:ST|ND|RD|TH)\s+((?i:{'|'.join(MONTHS)}))\s*:\s*[\"“”']?\s*"
    r"(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)([A-Z0-9]{8})\b"
)
BONUS_RE = re.compile(
    r"\$([\d,]+(?:\.\d{1,2})?)\s+for\s+the\s+first\s+([\d,]+)\s+users?\b.*?"
    r"\$([\d,]+(?:\.\d{1,2})?)\s+wager\s+requirement\s+past\s+([\d,]+)\s+days?",
    re.IGNORECASE | re.DOTALL,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("bot.log", encoding="utf-8")],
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


def is_allowed_landing_url(url: str | None) -> bool:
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


def landing_text(body: str) -> str:
    """Return the visible text of an HTML page or of every string in a JSON document."""
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, (dict, list)):
            for item in value.values() if isinstance(value, dict) else value:
                yield from strings(item)

    try:
        body = "\n".join(strings(json.loads(body)))
    except ValueError:
        pass
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(" ")


def extract_landing_code(body: str, posted_at: datetime) -> str | None:
    """Return the code listed for the post's date, or None unless exactly one matches."""
    dates = {posted_at.astimezone(timezone.utc).date(), posted_at.astimezone(KST).date()}
    allowed = {(date.month, date.day) for date in dates}
    codes = {
        code
        for day, month, code in LANDING_CODE_RE.findall(landing_text(body))
        if (MONTHS.index(month.upper()) + 1, int(day)) in allowed
    }
    return codes.pop() if len(codes) == 1 else None


class LandingBlocked(Exception):
    """The site refused automated access; do not retry aggressively."""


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

    def due_links(self) -> list:
        return self.connection.execute(
            "SELECT * FROM pending_links WHERE next_try_at <= ? ORDER BY post_id ASC",
            (datetime.now(timezone.utc).timestamp(),),
        ).fetchall()

    def retry_link_later(self, post_id: int, delay_seconds: float) -> None:
        self.connection.execute(
            "UPDATE pending_links SET attempts = attempts + 1, next_try_at = ? WHERE post_id = ?",
            (datetime.now(timezone.utc).timestamp() + delay_seconds, post_id),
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
        return dict(row) if row else {"user_id": user_id, "dm_enabled": 0, "min_bonus": 0.0}

    def save_preference(self, user_id: int, dm_enabled: int, min_bonus: float) -> None:
        self.connection.execute(
            """INSERT INTO user_preferences(user_id, dm_enabled, min_bonus) VALUES(?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET dm_enabled=excluded.dm_enabled,
               min_bonus=excluded.min_bonus""",
            (user_id, dm_enabled, min_bonus),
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


def build_embed(post: dict) -> discord.Embed:
    embed = discord.Embed(title="LIVE CODE / @SHUFFLEBOOST", description="🔥", color=0x2ECC71)
    embed.add_field(name="코드", value=f"`{post['code']}`", inline=False)
    users = f" · 선착순 {post['users']}명" if post.get("users") else ""
    wager_days = f" · 최근 {post['days']}일" if post.get("days") else ""
    embed.add_field(name="보너스", value=f"{display_amount(post.get('bonus'))}{users}", inline=True)
    wager = display_amount(post.get("wager"))
    embed.add_field(name="베팅 요건", value=f"{wager}{wager_days}", inline=True)
    posted_at = post.get("posted_at")
    if isinstance(posted_at, str):
        try:
            posted_at = datetime.fromisoformat(posted_at)
        except ValueError:
            posted_at = None
    if posted_at is None:
        posted_at = datetime.now(timezone.utc)
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    kst_time = posted_at.astimezone(KST)
    embed.add_field(name="게시 시각", value=kst_time.strftime("%Y-%m-%d %H:%M KST"), inline=True)
    link = post.get("link")
    embed.add_field(name="혜택 페이지", value=f"[바로 열기]({link})" if link else "정보 없음", inline=False)
    embed.set_footer(text=f"TELEGRAM / @{TG_CHANNEL} / POST #{post['id']}")
    embed.timestamp = posted_at.astimezone(timezone.utc)
    return embed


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
        await interaction.followup.send(f"```\n{code}\n```", ephemeral=True)

    @discord.ui.button(label="지난 코드", style=discord.ButtonStyle.secondary, custom_id="shuffle:history")
    async def show_history(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = self.bot.database.latest_codes(10)
        embed = discord.Embed(title="최근 보너스 코드", color=0x95A5A6)
        embed.description = "\n\n".join(format_code_row(row) for row in rows) or "저장된 코드가 없습니다."
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="내 알림 설정", style=discord.ButtonStyle.primary, custom_id="shuffle:preferences")
    async def show_preferences(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = PreferenceView(self.bot)
        await interaction.followup.send(view.status_text(interaction.user), view=view, ephemeral=True)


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
        await interaction.response.send_message(f"```\n{self.code}\n```", ephemeral=True)


class CodePanelView(discord.ui.LayoutView):
    def __init__(self, bot, post: dict, alert_role: discord.Role | None = None):
        super().__init__(timeout=None)
        self.bot = bot
        post_id = int(post.get("id", post.get("post_id", 0)))
        code = str(post["code"])
        posted_at = post.get("posted_at")
        if isinstance(posted_at, str):
            try:
                posted_at = datetime.fromisoformat(posted_at)
            except ValueError:
                posted_at = None
        if posted_at is None:
            posted_at = datetime.now(timezone.utc)
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        timestamp = int(posted_at.timestamp())

        users = f" · 선착순 **{post['users']}명**" if post.get("users") else ""
        days = f" · 최근 **{post['days']}일**" if post.get("days") else ""
        link = post.get("link")
        link_line = f"[혜택 페이지 열기 ↗]({link})" if link else "혜택 페이지 정보가 없습니다."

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

        children = [discord.ui.TextDisplay("## 🟢 SHUFFLEBOOST  /  LIVE DROP\n`BONUS CODE · TELEGRAM`")]
        if alert_role:
            children.append(discord.ui.TextDisplay(alert_role.mention))
        children.extend(
            [
                discord.ui.Separator(spacing=discord.SeparatorSpacing.large),
                discord.ui.Section(
                    discord.ui.TextDisplay(f"### 🎟️ 보너스 코드\n## `{code}`\n`POST #{post_id}`"),
                    accessory=CopyCodeButton(post_id, code),
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    f"### 💎 보너스\n**{display_amount(post.get('bonus'))}**{users}\n\n"
                    f"### 🎲 베팅 요건\n**{display_amount(post.get('wager'))}**{days}"
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    f"### 🕒 게시 시각\n<t:{timestamp}:F>  ·  <t:{timestamp}:R>\n\n{link_line}"
                ),
                discord.ui.Separator(visible=False),
                discord.ui.ActionRow(history_button, preferences_button),
            ]
        )
        self.add_item(
            discord.ui.Container(*children, accent_color=discord.Color.from_rgb(46, 204, 113))
        )

    async def show_history(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = self.bot.database.latest_codes(10)
        embed = discord.Embed(title="최근 보너스 코드", color=0x95A5A6)
        embed.description = "\n\n".join(format_code_row(row) for row in rows) or "저장된 코드가 없습니다."
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def show_preferences(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = PreferenceView(self.bot)
        await interaction.followup.send(view.status_text(interaction.user), view=view, ephemeral=True)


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
        return f"역할 알림: **{role_text}** · DM 알림: **{dm_text}** · 최소 보너스: **{threshold_text}**"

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
        options=[
            discord.SelectOption(label="전체", value="0"),
            discord.SelectOption(label="$1 이상", value="1"),
            discord.SelectOption(label="$2 이상", value="2"),
            discord.SelectOption(label="$2.5 이상", value="2.5"),
        ],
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
    def __init__(self, bot, rows: list, page: int, page_size: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.rows = rows
        self.page = page
        self.page_size = page_size
        self.previous.disabled = page <= 0
        self.next.disabled = (page + 1) * page_size >= len(rows)

    def make_embed(self) -> discord.Embed:
        start = self.page * self.page_size
        entries = self.rows[start:start + self.page_size]
        embed = discord.Embed(title="보너스 코드 기록", color=0x2ECC71)
        embed.description = "\n\n".join(format_code_row(row) for row in entries) or "저장된 코드가 없습니다."
        total_pages = max(1, (len(self.rows) + self.page_size - 1) // self.page_size)
        embed.set_footer(text=f"페이지 {self.page + 1}/{total_pages} · 전체 {len(self.rows)}개")
        return embed

    async def change_page(self, interaction: discord.Interaction, delta: int):
        self.page += delta
        self.previous.disabled = self.page <= 0
        self.next.disabled = (self.page + 1) * self.page_size >= len(self.rows)
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, -1)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, 1)


class ShuffleBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.database: Database | None = None
        self.session: aiohttp.ClientSession | None = None
        self.consecutive_failures = 0
        self.current_poll_interval = POLL_INTERVAL_SECONDS
        self.last_checked: datetime | None = None
        self.paused = False
        self.startup_backfill_task: asyncio.Task | None = None
        self.dm_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.dm_workers: list[asyncio.Task] = []
        self.delivery_lock = asyncio.Lock()
        self.last_link_result = "아직 없음"

    async def setup_hook(self):
        self.database = Database(DATABASE_PATH)
        timeout = aiohttp.ClientTimeout(total=20)
        self.session = aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ShuffleBoostMonitor/1.0"},
        )
        self.paused = self.database.get_setting("paused") == "1"
        self.dm_workers = [
            asyncio.create_task(self.dm_worker(), name=f"dm-worker-{worker_id}")
            for worker_id in range(3)
        ]
        self.add_view(CodeView(self))
        self.add_dynamic_items(CopyCodeButton)
        self.add_view(
            CodePanelView(
                self,
                {"id": 0, "code": "TEST2026", "posted_at": datetime.now(timezone.utc)},
            )
        )
        synced_commands = await self.tree.sync()
        log.info("슬래시 명령어 %s개를 Discord에 등록했습니다.", len(synced_commands))
        self.poll.change_interval(seconds=POLL_INTERVAL_SECONDS)
        self.poll.start()
        self.resolve_links.start()

    async def close(self):
        self.poll.cancel()
        self.resolve_links.cancel()
        if self.startup_backfill_task and not self.startup_backfill_task.done():
            self.startup_backfill_task.cancel()
            await asyncio.gather(self.startup_backfill_task, return_exceptions=True)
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
            if not post.get("code") and post.get("posted_at") and is_allowed_landing_url(post.get("link")):
                self.database.add_pending_link(post)

    async def fetch_landing_body(self, url: str) -> str | None:
        for _ in range(LANDING_MAX_REDIRECTS + 1):
            if not is_allowed_landing_url(url):
                log.warning("허용되지 않은 주소라 링크 확인을 중단합니다: %s", url)
                return None
            async with self.session.get(url, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                if response.headers.get("cf-mitigated") == "challenge" or response.status in {401, 403, 429}:
                    raise LandingBlocked(f"HTTP {response.status}")
                if response.status == 404:
                    return None
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body += chunk
                    if len(body) > LANDING_MAX_BYTES:
                        log.warning("링크 페이지가 크기 제한을 초과했습니다: %s", url)
                        return None
                return body.decode("utf-8", errors="replace")
        return None

    async def fetch_landing_code(self, url: str, posted_at: datetime) -> str | None:
        base = url.split("#")[0].split("?")[0].rstrip("/")
        for target in (url, f"{base}.json"):
            body = await self.fetch_landing_body(target)
            code = extract_landing_code(body, posted_at) if body else None
            if code:
                return code
        return None

    @tasks.loop(seconds=LANDING_CHECK_SECONDS)
    async def resolve_links(self):
        for row in self.database.due_links():
            try:
                await self.resolve_link(row)
            except Exception:
                log.exception("링크 코드 처리 실패: post=%s", row["post_id"])
                self.database.retry_link_later(row["post_id"], LANDING_MAX_RETRY_SECONDS)

    @resolve_links.before_loop
    async def before_resolve_links(self):
        await self.wait_until_ready()

    async def resolve_link(self, row) -> None:
        post_id = row["post_id"]
        post = json.loads(row["payload"])
        post["posted_at"] = datetime.fromisoformat(post["posted_at"])
        delay = min(LANDING_CHECK_SECONDS * 2 ** min(row["attempts"], 5), LANDING_MAX_RETRY_SECONDS)
        stored = self.database.get_code(post_id)
        code = stored["code"] if stored else None
        if code is None:
            age = datetime.now(timezone.utc).timestamp() - row["created_at"]
            if age > LANDING_GIVE_UP_AFTER.total_seconds():
                log.warning("링크에서 코드를 찾지 못해 포기합니다: post=%s", post_id)
                self.database.remove_pending_link(post_id)
                return
            try:
                code = await self.fetch_landing_code(post["link"], post["posted_at"])
                result = "코드 발견" if code else "페이지에 날짜가 맞는 코드 없음"
            except LandingBlocked as error:
                result = f"사이트가 접속을 막음 ({error})"
                delay = LANDING_BLOCKED_RETRY_SECONDS
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                result = f"접속 실패 ({type(error).__name__})"
            self.last_link_result = f"글 #{post_id}: {result}"
            log.info("링크 확인 결과: %s", self.last_link_result)
            if code is None:
                self.database.retry_link_later(post_id, delay)
                return

        post["code"] = code
        self.database.save_post(post)
        if not self.paused:
            try:
                await self.send_code(post)
            except (discord.HTTPException, RuntimeError, aiohttp.ClientError) as error:
                log.warning("링크 코드 전송 실패, 재시도합니다: post=%s %s", post_id, error)
                self.database.retry_link_later(post_id, delay)
                return
        self.database.remove_pending_link(post_id)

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
            post = dict(row)
            post.update(
                id=post["post_id"],
                link=post["benefit_url"],
                url=post["post_url"],
            )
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
        role: discord.Role | None,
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

        allowed_mentions = discord.AllowedMentions(roles=[role] if role else [], users=False, everyone=False)
        view = CodePanelView(self, post, alert_role=role)
        if message is not None:
            message = await message.edit(
                content=None,
                embeds=[],
                attachments=[],
                view=view,
                allowed_mentions=allowed_mentions,
            )
        else:
            message = await channel.send(
                view=view,
                allowed_mentions=allowed_mentions,
                nonce=nonce,
            )
        self.database.set_setting("panel_message_id", message.id)
        return message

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
            message_id = (await self.update_panel_message(channel, post, role, nonce)).id
        self.database.mark_sent(post_id, message_id)
        await self.dm_queue.put(dict(post))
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
        amount = parse_amount(post.get("bonus"))
        rows = self.database.connection.execute(
            "SELECT user_id, min_bonus FROM user_preferences WHERE dm_enabled = 1"
        ).fetchall()
        for row in rows:
            if amount < float(row["min_bonus"]):
                continue
            user = self.get_user(int(row["user_id"]))
            if user is None:
                try:
                    user = await self.fetch_user(int(row["user_id"]))
                except discord.HTTPException as error:
                    log.info("DM 수신자 조회 실패 user=%s: %s", row["user_id"], error)
                    continue
            try:
                await user.send(f"새 보너스 코드: `{post['code']}`\n{post['url']}")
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
                return

            last_id = int(last_id_text)
            latest_page = await self.fetch_page()
            ready_text = self.database.get_setting("catchup_ready_until")
            if ready_text is not None:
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
            self.last_checked = datetime.now(timezone.utc)
            self.consecutive_failures = 0
            self.current_poll_interval = POLL_INTERVAL_SECONDS
            self.poll.change_interval(seconds=self.current_poll_interval)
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

    @poll.before_loop
    async def before_poll(self):
        await self.wait_until_ready()
        await self.bootstrap()

    async def is_admin(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in ADMIN_IDS:
            return True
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
    await bot.change_presence(
        activity=discord.Streaming(
            name=STREAM_STATUS_TEXT,
            url=STREAM_STATUS_URL,
        )
    )
    log.info("Discord 연결 완료: %s (%s)", bot.user, bot.user.id if bot.user else "unknown")


@bot.tree.command(name="도움말", description="봇 명령어와 사용 방법을 확인합니다.")
async def help_command(interaction: discord.Interaction):
    if not await bot.require_admin(interaction):
        return
    await interaction.response.send_message(
        "**ShuffleBoost 코드 봇 명령어**\n"
        "`/도움말` 명령어 안내\n"
        "`/채널설정` 현재 채널을 코드 드랍 채널로 지정\n"
        "`/알림역할 역할:@역할` 또는 `/알림역할 생성:true`\n"
        "`/패널` 고정 코드 패널을 최신 저장 코드로 갱신\n"
        "`/기록 개수:10` 최근 코드 조회 (최대 50개)\n"
        "`/기록동기화 페이지수:10` Telegram 과거 기록 백필\n"
        "`/상태` 봇 상태 확인\n"
        "`/일시정지` / `/재개` 코드 드랍 제어\n"
        "`/테스트` 테스트 임베드 전송",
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
    post = dict(rows[0])
    post["id"] = post["post_id"]
    channel_id = bot.database.get_setting("drop_channel_id")
    channel = interaction.channel
    if channel_id and interaction.channel.id != int(channel_id):
        channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
    role_id = bot.database.get_setting("alert_role_id")
    role = channel.guild.get_role(int(role_id)) if role_id and getattr(channel, "guild", None) else None
    await bot.update_panel_message(channel, post, role)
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
            "기존 역할을 지정하거나 `생성:true`를 선택해 주세요.",
            ephemeral=True,
        )
        return
    bot.database.set_setting("alert_role_id", role.id)
    await interaction.response.send_message(
        f"알림 역할을 {role.mention}으로 설정했습니다.",
        ephemeral=True,
    )


@bot.tree.command(name="기록", description="저장된 보너스 코드 기록을 확인합니다.")
@discord.app_commands.describe(count="한 페이지에 표시할 코드 개수 (1~50)")
async def show_records(interaction: discord.Interaction, count: int = 10):
    if not await bot.require_admin(interaction):
        return
    page_size = min(max(count, 1), 50)
    rows = bot.database.latest_codes(50)
    view = RecordPager(bot, rows, 0, page_size)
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
    await interaction.response.send_message(
        f"마지막 조회: {last_checked}\n마지막 글 번호: {last_post}\n저장된 코드: {bot.database.code_count()}개\n"
        f"연속 실패: {bot.consecutive_failures}회\n일시정지: {'예' if bot.paused else '아니오'}\n"
        f"폴링 간격: {bot.current_poll_interval}초\n드랍 채널 ID: {channel_id}\n"
        f"링크 확인 대기: {bot.database.pending_link_count()}개\n최근 링크 확인: {bot.last_link_result}",
        ephemeral=True,
    )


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


@bot.tree.command(name="테스트", description="코드 패널 미리보기를 현재 채널에 전송합니다.")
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
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "여기에_봇_토큰":
        raise SystemExit("DISCORD_TOKEN이 설정되지 않았습니다. .env 파일에 봇 토큰을 입력하세요.")
    try:
        bot.run(token, log_handler=None)
    finally:
        if bot.database and not bot.is_closed():
            bot.database.close()


if __name__ == "__main__":
    main()
