import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import aiohttp
import discord

import bot as bot_module
import startup
from bot import (
    AdminLinkView,
    BACKFILL_MAX_PAGES,
    CodeDMView,
    CodeEntryModal,
    CodePanelView,
    CodeView,
    Database,
    POLL_INTERVAL_SECONDS,
    PreferenceModal,
    RecordPager,
    ShuffleBot,
    bot as discord_bot,
    calculate_backoff_seconds,
    is_community_link,
    is_quiet_time,
    on_ready as bot_on_ready,
    on_app_command_error,
    open_code_entry,
    parse_posts,
    post_from_row,
    post_latest_panel,
)


SAMPLE_HTML = """
<div class="tgme_widget_message" data-post="shuffleboost/12345">
  <div class="tgme_widget_message_text">
    Weekly bonus<br>
    AB12CD34<br>
    $1.00 for the first 2,000 users! - $3,000 wager requirement past 7 days.
    <a href="https://t.me/another_channel">Telegram link</a>
    <a href="https://shuffle.com/bonus">Claim bonus</a>
  </div>
  <a class="tgme_widget_message_date" href="https://t.me/shuffleboost/12345">
    <time datetime="2026-10-29T17:05:00+00:00"></time>
  </a>
</div>
<div class="tgme_widget_message" data-post="shuffleboost/12346">
  <div class="tgme_widget_message_text">A normal post without a code.</div>
  <a class="tgme_widget_message_date"><time datetime="2026-10-29T17:06:00Z"></time></a>
</div>
"""


class ParsePostsTests(unittest.TestCase):
    def test_extracts_code_bonus_wager_timestamp_and_external_link(self):
        posts = parse_posts(SAMPLE_HTML)
        self.assertEqual(len(posts), 2)
        post = posts[0]
        self.assertEqual(post["id"], 12345)
        self.assertEqual(post["code"], "AB12CD34")
        self.assertEqual(post["bonus"], "1.00")
        self.assertEqual(post["users"], "2,000")
        self.assertEqual(post["wager"], "3,000")
        self.assertEqual(post["days"], "7")
        self.assertEqual(post["link"], "https://shuffle.com/bonus")
        self.assertEqual(post["posted_at"], datetime(2026, 10, 29, 17, 5, tzinfo=timezone.utc))
        self.assertIsNone(posts[1]["code"])

    def test_code_requires_eight_uppercase_alphanumeric_with_letter_and_digit(self):
        html = SAMPLE_HTML.replace("AB12CD34", "ABCDEFGH")
        self.assertIsNone(parse_posts(html)[0]["code"])

    def test_ambiguous_multiple_codes_are_not_selected(self):
        html = SAMPLE_HTML.replace("AB12CD34", "AB12CD34<br>CD34EF56")
        self.assertIsNone(parse_posts(html)[0]["code"])

class PresenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_sets_custom_streaming_presence(self):
        with patch("bot.bot.change_presence", new_callable=AsyncMock) as change_presence:
            await bot_on_ready()

        change_presence.assert_awaited_once()
        activity = change_presence.await_args.kwargs["activity"]
        self.assertIsInstance(activity, discord.Streaming)
        self.assertEqual(activity.name, "> yubin12 코드로 방송중 <")
        self.assertEqual(activity.url, "https://www.twitch.tv/yubin12")


class SlashCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_all_commands_are_registered_in_the_application_command_tree(self):
        names = {command.name for command in discord_bot.tree.get_commands()}

        self.assertEqual(
            names,
            {
                "도움말",
                "채널설정",
                "패널",
                "알림역할",
                "기록",
                "기록동기화",
                "상태",
                "코드등록",
                "안전일지",
                "업무일지",
                "그레이존",
                "코드알림",
                "일시정지",
                "재개",
                "테스트",
            },
        )
        self.assertEqual(discord_bot.commands, set())

    def test_role_command_exposes_role_and_create_options(self):
        command = discord_bot.tree.get_command("알림역할")

        self.assertEqual(
            {parameter.name for parameter in command.parameters},
            {"role", "create"},
        )

    async def test_panel_command_defers_before_updating_the_panel(self):
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            guild=SimpleNamespace(get_role=Mock(return_value=None)),
            channel=SimpleNamespace(id=12, mention="#codes", guild=SimpleNamespace()),
        )
        database = SimpleNamespace(
            latest_codes=Mock(
                return_value=[
                    {
                        "post_id": 88,
                        "code": "AB12CD34",
                        "posted_at": None,
                    }
                ]
            ),
            get_setting=Mock(return_value=None),
        )

        with patch("bot.bot.require_admin", new_callable=AsyncMock, return_value=True):
            with patch("bot.bot.database", database):
                with patch("bot.bot.update_panel_message", new_callable=AsyncMock) as update_panel:
                    async def assert_deferred(*args):
                        interaction.response.defer.assert_awaited_once_with(ephemeral=True)

                    update_panel.side_effect = assert_deferred
                    await post_latest_panel.callback(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once()

    async def test_history_buttons_defer_before_database_lookup(self):
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        database = SimpleNamespace(
            latest_codes=Mock(
                side_effect=lambda count: (
                    self.assertEqual(interaction.response.defer.await_count, 1),
                    [],
                )[1]
            )
        )
        client = SimpleNamespace(database=database)
        panel_view = CodePanelView(client, {"id": 1, "code": "AB12CD34"})
        legacy_view = CodeView(client)

        await panel_view.show_history(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()

        interaction.response.defer.reset_mock()
        interaction.followup.send.reset_mock()
        await legacy_view.show_history.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()

    async def test_preferences_button_defers_before_database_lookup(self):
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            user=SimpleNamespace(id=42),
        )
        database = SimpleNamespace(
            preference=Mock(
                side_effect=lambda user_id: (
                    self.assertEqual(interaction.response.defer.await_count, 1),
                    {"dm_enabled": False, "min_bonus": 0, "quiet_night": 0},
                )[1]
            ),
            get_setting=Mock(return_value=None),
        )
        panel_view = CodePanelView(SimpleNamespace(database=database), {"id": 1, "code": "AB12CD34"})

        # discord.py 2.6에는 라디오 버튼이 없어 버튼 화면으로 대신한다.
        radio_group = discord.ui.RadioGroup
        del discord.ui.RadioGroup
        try:
            await panel_view.show_preferences(interaction)
        finally:
            discord.ui.RadioGroup = radio_group

        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()

    async def test_interaction_expiry_during_error_reply_does_not_raise(self):
        interaction = SimpleNamespace(
            response=SimpleNamespace(is_done=Mock(return_value=True)),
            followup=SimpleNamespace(
                send=AsyncMock(
                    side_effect=discord.NotFound(
                        Mock(),
                        {"code": 10062, "message": "Unknown interaction"},
                    )
                )
            ),
        )

        await on_app_command_error(
            interaction,
            discord.app_commands.AppCommandError("command failed"),
        )

        interaction.followup.send.assert_awaited_once()


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_bootstrap_sets_latest_checkpoint_before_background_backfill(self):
        client = ShuffleBot()
        client.database = Database(Path(":memory:"))
        client.fetch_page = AsyncMock(return_value=[{"id": 88}])
        client.backfill = AsyncMock(return_value=0)

        await client.bootstrap()

        self.assertEqual(client.database.get_setting("last_post_id"), "88")
        client.backfill.assert_not_awaited()
        await client.startup_backfill_task
        client.backfill.assert_awaited_once_with(BACKFILL_MAX_PAGES)
        client.database.close()

    async def test_catchup_paginates_until_checkpoint_and_orders_posts(self):
        client = ShuffleBot()
        calls = []

        async def fake_fetch_page(before=None):
            calls.append(before)
            if before is None:
                return [{"id": post_id} for post_id in range(31, 51)]
            if before == 31:
                return [{"id": post_id} for post_id in range(11, 31)]
            return []

        client.fetch_page = fake_fetch_page
        posts, caught_up, next_before, newest_id = await client.fetch_new_posts(25)

        self.assertEqual([post["id"] for post in posts], list(range(26, 51)))
        self.assertEqual(calls, [None, 31])
        self.assertTrue(caught_up)
        self.assertIsNone(next_before)
        self.assertEqual(newest_id, 50)

    async def test_catchup_page_limit_returns_resume_cursor_without_completion(self):
        client = ShuffleBot()
        calls = []

        async def fake_fetch_page(before=None):
            calls.append(before)
            if before is None:
                return [{"id": post_id} for post_id in range(101, 121)]
            return [{"id": post_id} for post_id in range(81, 101)]

        client.fetch_page = fake_fetch_page
        with patch("bot.POLL_CATCHUP_MAX_PAGES", 2):
            posts, caught_up, next_before, newest_id = await client.fetch_new_posts(25)

        self.assertEqual(calls, [None, 101])
        self.assertFalse(caught_up)
        self.assertEqual(next_before, 81)
        self.assertEqual(newest_id, 120)
        self.assertEqual(posts[0]["id"], 81)

    async def test_poll_keeps_checkpoint_when_catchup_is_incomplete(self):
        client = ShuffleBot()
        client.database = Database(Path(":memory:"))
        client.database.set_setting("last_post_id", 25)
        client.fetch_page = AsyncMock(return_value=[])
        client.fetch_new_posts = AsyncMock(return_value=([], False, 81, 120))
        client.store_posts = AsyncMock()

        await client.poll()

        self.assertEqual(client.database.get_setting("last_post_id"), "25")
        self.assertEqual(client.database.get_setting("catchup_before_id"), "81")
        self.assertEqual(client.database.get_setting("catchup_latest_id"), "120")
        client.database.close()

    async def test_failed_ready_delivery_does_not_advance_checkpoint(self):
        client = ShuffleBot()
        client.database = Database(Path(":memory:"))
        client.database.set_setting("last_post_id", 25)
        client.database.set_setting("catchup_ready_until", 27)
        for post_id in (26, 27):
            client.database.save_post(
                {
                    "id": post_id,
                    "code": f"AB12CD{post_id}",
                    "url": f"https://t.me/shuffleboost/{post_id}",
                    "posted_at": None,
                }
            )
        client.send_code = AsyncMock(side_effect=RuntimeError("temporary failure"))

        completed = await client.deliver_ready_catchup(25, 27)

        self.assertFalse(completed)
        self.assertEqual(client.database.get_setting("last_post_id"), "25")
        self.assertEqual(client.database.get_setting("catchup_ready_until"), "27")
        client.send_code.assert_awaited_once()
        client.database.close()

    async def test_dm_worker_consumes_queue_without_blocking_calling_task(self):
        client = ShuffleBot()
        client.send_dm_notifications = AsyncMock()
        worker = __import__("asyncio").create_task(client.dm_worker())
        await client.dm_queue.put({"id": 88, "code": "AB12CD34"})
        await __import__("asyncio").wait_for(client.dm_queue.join(), timeout=1)
        worker.cancel()
        await __import__("asyncio").gather(worker, return_exceptions=True)
        client.send_dm_notifications.assert_awaited_once()

    async def test_outbox_records_message_id_and_sent_state(self):
        database = Database(Path(":memory:"))
        database.save_post(
            {"id": 7, "code": "AB12CD34", "url": "https://t.me/shuffleboost/7", "posted_at": None}
        )
        database.begin_delivery(7, "sb7")
        self.assertEqual(database.get_delivery(7)["state"], "sending")
        database.mark_sent(7, 123456)
        delivery = database.get_delivery(7)
        self.assertEqual(delivery["state"], "sent")
        self.assertEqual(delivery["discord_message_id"], 123456)
        self.assertIsNotNone(database.get_code(7)["sent_at"])
        database.close()

    def test_backoff_respects_retry_after_without_exceeding_cap(self):
        self.assertGreaterEqual(calculate_backoff_seconds(1, "45"), 45)
        self.assertEqual(calculate_backoff_seconds(8, "1800"), 900)
        self.assertEqual(calculate_backoff_seconds(1, "invalid"), POLL_INTERVAL_SECONDS * 2)

    def test_backoff_accepts_http_date_retry_after(self):
        retry_time = datetime.now(timezone.utc) + timedelta(seconds=45)
        retry_after = format_datetime(retry_time, usegmt=True)
        self.assertGreaterEqual(calculate_backoff_seconds(1, retry_after), 44)


class CodeFeatureSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite3"
        self.client = await self.start()

    async def start(self):
        client = ShuffleBot()
        for name in (*bot_module.CODE_COMMANDS, "업무일지"):
            async def callback(interaction: discord.Interaction):
                pass
            client.tree.add_command(discord.app_commands.Command(name=name, description="설명", callback=callback))
        client.tree.sync = AsyncMock(return_value=[])
        client.change_presence = AsyncMock()
        client.wait_until_ready = AsyncMock()
        client.fetch_page = AsyncMock(return_value=[self.post(50)])
        client.send_code = AsyncMock()
        with patch("bot.DATABASE_PATH", self.path):
            await client.setup_hook()
        self.addAsyncCleanup(client.close)
        return client

    @staticmethod
    def post(post_id):
        return {
            "id": post_id, "code": f"AB12C{post_id:03}", "bonus": None, "wager": None, "link": None, "url": "https://t.me/x",
            "posted_at": datetime.now(timezone.utc),
        }

    def names(self, client):
        return {command.name for command in client.tree.get_commands()}

    async def test_off_by_default_and_safety_keeps_running(self):
        await asyncio.sleep(0.05)
        self.assertFalse(self.client.code_enabled)
        self.assertEqual(self.names(self.client), {"업무일지"})
        self.assertFalse(self.client.poll.is_running())
        self.assertFalse(self.client.resolve_links.is_running())
        self.assertTrue(self.client.safety_alerts.is_running())
        self.assertTrue(self.client.refresh_panel.is_running())
        self.client.fetch_page.assert_not_awaited()
        self.assertIn("꺼져", await self.client.register_code(self.post(1), "AB12CD34"))
        self.client.send_code.assert_not_awaited()

        with patch.object(self.client.safety, "purge_old") as purge:
            await self.client.refresh_panel.coro(self.client)
        purge.assert_called_once()

    async def test_admin_can_switch_by_dm_without_using_the_ai(self):
        self.client.safety.answer = AsyncMock()

        async def send(text, user_id):
            message = SimpleNamespace(
                content=text, attachments=[], author=SimpleNamespace(id=user_id),
                channel=SimpleNamespace(send=AsyncMock()),
            )
            await self.client.handle_safety_dm(message)
            return message.channel.send.await_args.args[0]

        with patch("bot.ADMIN_IDS", {1}):
            self.assertIn("관리자만", await send("코드알림 켜기", 2))
            self.assertFalse(self.client.code_enabled)
            self.assertIn("켰습니다", await send("코드알림 켜기", 1))
            self.assertIn("코드알림", self.names(self.client))
            self.assertIn("이미 켜져", await send("코드 알람 켜기", 1))
            self.assertIn("껐습니다", await send("코드알림 끄기", 1))
        self.assertEqual(self.names(self.client), {"업무일지"})
        self.client.safety.answer.assert_not_awaited()

    async def test_turning_on_skips_missed_codes_and_survives_restart(self):
        database = self.client.database
        database.set_setting("last_post_id", 10)
        database.set_setting("catchup_ready_until", 40)
        database.set_setting("drop_channel_id", 7)
        database.save_post(self.post(30))
        database.add_pending_link(self.post(31))
        await self.client.set_code_enabled(True)
        await asyncio.sleep(0.05)

        self.assertTrue(self.client.poll.is_running())
        self.assertIn("상태", self.names(self.client))
        self.assertEqual(database.get_setting("last_post_id"), "50")
        self.assertIsNone(database.get_setting("catchup_ready_until"))
        self.assertEqual(database.get_setting("drop_channel_id"), "7")
        self.assertIsNotNone(database.get_code(30))
        self.assertEqual(database.due_links(), [])
        self.client.send_code.assert_not_awaited()

        restarted = await self.start()
        self.assertTrue(restarted.code_enabled)
        self.assertTrue(restarted.poll.is_running())

        # 껐다가 바로 켜도 루프가 다시 시작된다.
        await self.client.set_code_enabled(False)
        self.assertFalse(self.client.poll.is_running())
        self.assertNotIn("상태", self.names(self.client))
        await self.client.set_code_enabled(True)
        self.assertTrue(self.client.poll.is_running())


class FixedPanelTests(unittest.IsolatedAsyncioTestCase):
    async def test_updates_saved_panel_without_sending_new_message(self):
        client = ShuffleBot()
        client.database = Database(Path(":memory:"))
        client.database.set_setting("panel_message_id", 321)
        message = SimpleNamespace(
            id=321,
            author=SimpleNamespace(id=1),
        )
        message.edit = AsyncMock(return_value=message)
        channel = SimpleNamespace(
            fetch_message=AsyncMock(return_value=message),
            send=AsyncMock(),
        )
        post = {
            "id": 88,
            "code": "AB12CD34",
            "posted_at": datetime(2026, 10, 30, tzinfo=timezone.utc),
            "bonus": "2.00",
            "users": "1000",
            "wager": "7,000",
            "days": "7",
        }

        with patch.object(ShuffleBot, "user", new_callable=PropertyMock, return_value=SimpleNamespace(id=1)):
            await client.update_panel_message(channel, post)

        channel.fetch_message.assert_awaited_once_with(321)
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        self.assertEqual(client.database.get_setting("panel_message_id"), "321")
        client.database.close()

    async def test_adopts_latest_sent_bot_message_when_panel_id_is_missing(self):
        client = ShuffleBot()
        client.database = Database(Path(":memory:"))
        client.database.save_post(
            {"id": 87, "code": "ZX12CV34", "url": "https://t.me/shuffleboost/87", "posted_at": None}
        )
        client.database.begin_delivery(87, "sb87")
        client.database.mark_sent(87, 654)
        message = SimpleNamespace(
            id=654,
            author=SimpleNamespace(id=1),
        )
        message.edit = AsyncMock(return_value=message)
        channel = SimpleNamespace(
            fetch_message=AsyncMock(return_value=message),
            send=AsyncMock(),
        )
        post = {
            "id": 88,
            "code": "AB12CD34",
            "posted_at": datetime(2026, 10, 30, tzinfo=timezone.utc),
        }

        with patch.object(ShuffleBot, "user", new_callable=PropertyMock, return_value=SimpleNamespace(id=1)):
            await client.update_panel_message(channel, post)

        channel.fetch_message.assert_awaited_once_with(654)
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        self.assertEqual(client.database.get_setting("panel_message_id"), "654")
        client.database.close()


POSTED_AT = datetime(2026, 10, 29, 17, 5, tzinfo=timezone.utc)  # KST 기준 10월 30일


class CommunityLinkTests(unittest.TestCase):
    def test_only_https_community_links_are_queued(self):
        self.assertTrue(is_community_link("https://www.shufflecommunity.com/t/1"))
        for url in (
            None,
            "http://shufflecommunity.com/t/1",
            "https://shufflecommunity.com.evil.test/",
            "https://user@shufflecommunity.com/",
        ):
            self.assertFalse(is_community_link(url), url)


class LinkResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = ShuffleBot()
        self.client.database = Database(Path(":memory:"))
        self.client.database.set_setting("drop_channel_id", 5)
        self.channel = SimpleNamespace(guild=None)
        self.client.get_channel = Mock(return_value=self.channel)
        self.client.update_panel_message = AsyncMock(return_value=SimpleNamespace(id=900))
        self.client.ask_admins_for_code = AsyncMock(return_value=1)

    async def asyncTearDown(self):
        self.client.database.close()

    def post(self, path="topic/1", post_id=50):
        return {
            "id": post_id, "code": None, "bonus": None, "users": None, "wager": None, "days": None,
            "posted_at": POSTED_AT, "link": "https://shufflecommunity.com/" + path, "url": f"https://t.me/shuffleboost/{post_id}",
        }

    async def run_links(self):
        self.client.database.connection.execute("UPDATE pending_links SET next_try_at = 0")
        await self.client.resolve_links.coro(self.client)

    async def test_poll_queues_link_posts_and_admins_are_asked_once(self):
        database = self.client.database
        database.set_setting("last_post_id", 49)
        self.client.fetch_page = AsyncMock(return_value=[self.post(post_id=49), self.post(post_id=50)])

        await self.client.poll.coro(self.client)
        self.assertEqual(database.get_setting("last_post_id"), "50")
        await self.client.resolve_links.coro(self.client)
        self.assertEqual(database.due_links(), [])
        await self.run_links()
        self.client.ask_admins_for_code.assert_awaited_once()
        self.assertEqual(self.client.ask_admins_for_code.await_args.args[0]["id"], 50)
        self.client.update_panel_message.assert_not_awaited()

    async def test_admins_are_asked_again_when_no_dm_was_delivered(self):
        self.client.ask_admins_for_code.side_effect = [0, 1]
        self.client.queue_links([self.post()])
        for _ in range(3):
            await self.run_links()
        self.assertEqual(self.client.ask_admins_for_code.await_count, 2)

    async def test_late_code_does_not_replace_a_newer_panel(self):
        self.client.database.begin_delivery(60, "sb60")
        self.client.database.mark_sent(60, 900)
        await self.client.register_code(self.post(), "AB12CD34")
        self.client.update_panel_message.assert_not_awaited()
        self.assertEqual(self.client.dm_queue.qsize(), 1)

    async def test_paused_bot_records_without_sending(self):
        self.client.paused = True
        await self.client.register_code(self.post(), "AB12CD34")
        self.assertIsNotNone(self.client.database.get_code(50))
        self.assertEqual(self.client.database.pending_link_count(), 0)
        self.client.update_panel_message.assert_not_awaited()

    def make_owner(self):
        del self.client.ask_admins_for_code  # 실제 구현을 사용
        owner = SimpleNamespace(id=77, send=AsyncMock())
        self.channel.guild = SimpleNamespace(owner_id=77, get_role=Mock(return_value=None))
        self.client.get_user = Mock(return_value=owner)
        interaction = SimpleNamespace(
            user=owner, client=self.client,
            response=SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock()),
        )
        return owner, interaction

    async def test_admin_card_and_entered_code_is_delivered(self):
        owner, interaction = self.make_owner()
        with patch("bot.ADMIN_IDS", set()):
            self.client.queue_links([self.post()])
            await self.run_links()
            await self.run_links()
            owner.send.assert_awaited_once()
            view = owner.send.await_args.kwargs["view"]
            self.assertIsInstance(view, AdminLinkView)
            labels = [c["label"] for c in walk(view.to_components()) if c["type"] == 2]
            self.assertEqual(labels, ["혜택 페이지", "원문 보기", "코드 입력", "코드 없는 글"])

            await open_code_entry(self.client, interaction, 50)
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, CodeEntryModal)
        self.assertIn("전송했습니다", await self.client.register_code(modal.post, " ab12cd34 ", "$1.50"))
        self.assertEqual(self.client.database.get_code(50)["bonus"], "1.50")
        self.assertEqual(self.client.database.get_delivery(50)["state"], "sent")
        self.assertEqual(self.client.database.pending_link_count(), 0)
        self.assertEqual(self.client.dm_queue.qsize(), 1)
        self.assertIn("이미", await self.client.register_code(modal.post, "CD34EF56"))

    async def test_only_admins_can_enter_codes(self):
        _, interaction = self.make_owner()
        interaction.user = SimpleNamespace(id=78)
        with patch("bot.ADMIN_IDS", set()):
            await open_code_entry(self.client, interaction, 50)
        interaction.response.send_modal.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()

    async def test_invalid_entries_are_rejected(self):
        for code, bonus in (("SHORT", ""), ("AB12-D34", ""), ("AB12CD34", "one")):
            await self.client.register_code(self.post(), code, bonus)
        self.assertEqual(self.client.database.code_count(), 0)

    async def test_entered_code_is_resent_after_a_failure_with_its_amount(self):
        self.client.update_panel_message.side_effect = [RuntimeError("temporary"), SimpleNamespace(id=900)]
        self.assertIn("재시도", await self.client.register_code(self.post(), "AB12CD34", "1.50"))
        await self.run_links()
        self.assertEqual(self.client.database.get_delivery(50)["state"], "sent")
        self.assertEqual((await self.client.dm_queue.get())["bonus"], "1.50")
        self.client.ask_admins_for_code.assert_not_awaited()

    async def test_gives_up_after_a_day(self):
        self.client.queue_links([self.post()])
        self.client.database.connection.execute("UPDATE pending_links SET created_at = 0")
        await self.client.resolve_links.coro(self.client)
        self.assertEqual(self.client.database.pending_link_count(), 0)
        self.client.ask_admins_for_code.assert_not_awaited()


def walk(components):
    for component in components:
        yield component
        yield from walk(component.get("components", []))
        if "accessory" in component:
            yield component["accessory"]


def not_found():
    return discord.NotFound(Mock(status=404, reason="Not Found"), "missing")


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = ShuffleBot()
        self.db = self.client.database = Database(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.post = {
            "id": 70, "code": "AB12CD34", "bonus": "1.00", "users": "2,000", "wager": "3,000", "days": "7",
            "posted_at": datetime.now(timezone.utc), "link": "https://shuffle.com/bonus",
            "url": "https://t.me/shuffleboost/70",
        }
        self.role = SimpleNamespace(id=9, mention="<@&9>")
        self.old_alert = SimpleNamespace(delete=AsyncMock(), edit=AsyncMock())
        self.sent = SimpleNamespace(id=501, publish=AsyncMock())
        self.channel = SimpleNamespace(
            type=discord.ChannelType.text,
            send=AsyncMock(return_value=self.sent),
            get_partial_message=Mock(return_value=self.old_alert),
        )

    async def test_alert_is_a_new_message_and_replaces_the_previous_one(self):
        self.db.set_setting("alert_message_id", 400)
        await self.client.send_drop_alert(self.channel, self.post, self.role)
        self.assertIn("<@&9>", self.channel.send.await_args.args[0])
        self.assertEqual(self.channel.send.await_args.kwargs["allowed_mentions"].roles, [self.role])
        self.channel.get_partial_message.assert_called_once_with(400)
        self.old_alert.delete.assert_awaited_once()
        self.sent.publish.assert_not_awaited()
        self.assertEqual(self.db.get_setting("alert_message_id"), "501")

    async def test_alert_survives_a_deleted_previous_message(self):
        self.db.set_setting("alert_message_id", 400)
        self.old_alert.delete.side_effect = not_found()
        await self.client.send_drop_alert(self.channel, self.post, self.role)
        self.assertEqual(self.db.get_setting("alert_message_id"), "501")

    async def test_no_alert_without_role_or_for_old_codes(self):
        await self.client.send_drop_alert(self.channel, self.post, None)
        self.post["posted_at"] -= timedelta(hours=5)
        await self.client.send_drop_alert(self.channel, self.post, self.role)
        self.channel.send.assert_not_awaited()

    async def test_announcement_channel_is_published_and_kept(self):
        self.channel.type = discord.ChannelType.news
        self.db.set_setting("alert_message_id", 400)
        await self.client.send_drop_alert(self.channel, self.post, None)
        self.sent.publish.assert_awaited_once()
        self.old_alert.delete.assert_not_awaited()

    async def test_dm_filters_and_silent_flag(self):
        self.db.save_preference(1, 1, 0, 1)
        self.db.save_preference(2, 1, 2, 0)
        self.db.save_preference(3, 0, 0, 0)
        users = {key: SimpleNamespace(send=AsyncMock()) for key in (1, 2, 3)}
        self.client.get_user = users.get
        with patch("bot.is_quiet_time", return_value=True):
            await self.client.send_dm_notifications(self.post)
            self.assertTrue(users[1].send.await_args.kwargs["silent"])
            users[2].send.assert_not_awaited()
            await self.client.send_dm_notifications(dict(self.post, bonus=None))
        self.assertFalse(users[2].send.await_args.kwargs["silent"])
        users[3].send.assert_not_awaited()

    def test_quiet_time_is_kst(self):
        for utc_hour, quiet in ((13, False), (14, True), (22, True), (23, False)):
            self.assertEqual(is_quiet_time(datetime(2026, 10, 29, utc_hour, tzinfo=timezone.utc)), quiet)

    async def test_dm_card_buttons_and_turning_off(self):
        view = CodeDMView(self.client, self.post)
        buttons = [c for c in walk(view.to_components()) if c["type"] == 2]
        self.assertEqual([b["label"] for b in buttons], ["코드 복사", "혜택 페이지", "원문 보기", "DM 끄기"])
        self.db.save_preference(1, 1, 2.5, 1)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await view.turn_off(interaction)
        self.assertEqual(
            self.db.preference(1), {"user_id": 1, "dm_enabled": 0, "min_bonus": 2.5, "quiet_night": 1}
        )

    def test_panel_from_saved_row_keeps_links_and_shows_age(self):
        self.db.save_post(self.post)
        fresh = CodePanelView(self.client, post_from_row(self.db.get_code(70))).to_components()
        urls = [c["url"] for c in walk(fresh) if c.get("url")]
        self.assertEqual(urls, ["https://shuffle.com/bonus", "https://t.me/shuffleboost/70"])
        self.assertIn("LIVE CODE", str(fresh))
        self.post["posted_at"] -= timedelta(hours=5)
        old = CodePanelView(self.client, self.post).to_components()
        self.assertIn("지난 코드", str(old))
        self.assertNotEqual(fresh[0]["accent_color"], old[0]["accent_color"])

    async def test_stale_panel_is_greyed_out_once(self):
        self.post["posted_at"] -= timedelta(hours=5)
        self.db.save_post(self.post)
        for key, value in (("panel_post_id", 70), ("panel_message_id", 400), ("drop_channel_id", 5), ("panel_stale", 0)):
            self.db.set_setting(key, value)
        self.client.get_channel = Mock(return_value=self.channel)
        await self.client.refresh_panel.coro(self.client)
        await self.client.refresh_panel.coro(self.client)
        self.old_alert.edit.assert_awaited_once()

    def test_fifty_records_fit_discord_limits(self):
        for post_id in range(12000, 12050):
            self.db.save_post(dict(self.post, id=post_id, url=f"https://t.me/shuffleboost/{post_id}"))
        pager = RecordPager(self.db.latest_codes(50), 50)
        self.assertGreater(len(pager.pages), 1)
        self.assertTrue(all(len(page) <= 4096 for page in pager.pages))
        self.assertEqual(sum(page.count("[원문]") for page in pager.pages), 50)
        self.assertEqual(len(RecordPager([], 10).pages), 1)

    async def test_preference_modal_opens_and_saves(self):
        self.db.set_setting("alert_role_id", 9)
        user = Mock(spec=discord.Member)
        user.id = 1
        user.roles = []
        user.send, user.add_roles, user.remove_roles = AsyncMock(), AsyncMock(), AsyncMock()
        interaction = SimpleNamespace(
            user=user, guild=SimpleNamespace(get_role=Mock(return_value=self.role)),
            response=SimpleNamespace(send_modal=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        )
        await CodePanelView(self.client, self.post).show_preferences(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, PreferenceModal)
        self.assertEqual(len(modal.to_dict()["components"]), 2)

        await modal.apply(interaction, {"role", "dm", "quiet"}, 2.5)
        user.add_roles.assert_awaited_once()
        self.assertEqual(
            self.db.preference(1), {"user_id": 1, "dm_enabled": 1, "min_bonus": 2.5, "quiet_night": 1}
        )

        self.db.save_preference(1, 0, 0, 0)
        user.send.side_effect = discord.Forbidden(Mock(status=403, reason="Forbidden"), "blocked")
        await modal.apply(interaction, {"dm"}, 0)
        self.assertEqual(self.db.preference(1)["dm_enabled"], 0)

    def test_existing_database_gets_the_new_preference_column(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            old = sqlite3.connect(path)
            old.execute(
                "CREATE TABLE user_preferences (user_id INTEGER PRIMARY KEY, "
                "dm_enabled INTEGER NOT NULL DEFAULT 0, min_bonus REAL NOT NULL DEFAULT 0)"
            )
            old.execute("INSERT INTO user_preferences VALUES (1, 1, 2)")
            old.commit()
            old.close()
            for _ in range(2):
                database = Database(path)
                self.assertEqual(
                    database.preference(1), {"user_id": 1, "dm_enabled": 1, "min_bonus": 2.0, "quiet_night": 0}
                )
                database.close()

    async def test_poll_survives_unexpected_errors(self):
        self.db.set_setting("last_post_id", 1)
        self.client.fetch_page = AsyncMock(side_effect=ValueError("broken"))
        await self.client.poll.coro(self.client)
        self.assertEqual(self.client.consecutive_failures, 1)


class StartupCheckTests(unittest.IsolatedAsyncioTestCase):
    def test_token_is_cleaned_and_both_places_are_kept(self):
        for value in ("aa.bb.cc", ' "aa.bb.cc" ', "Bot aa.bb.cc", "DISCORD_TOKEN=aa.bb.cc\n", "'aa.bb.cc'\u200b"):
            self.assertEqual(startup.clean_token(value), "aa.bb.cc", value)
        self.assertEqual(startup.clean_token("Botaa.bb.cc"), "aa.bb.cc")
        self.assertEqual(startup.clean_token("여기에_디스코드_봇_토큰"), "")
        self.assertEqual(startup.token_choices("a.b.c", '"a.b.c"'), [("호스팅 설정", "a.b.c")])
        self.assertEqual(startup.token_choices("a.b.c", "d.e.f"), [("호스팅 설정", "a.b.c"), (".env 파일", "d.e.f")])
        self.assertEqual(startup.token_choices(None, None), [])

    async def find(self, answers, choices):
        with patch("startup.ask", AsyncMock(side_effect=answers)), patch("asyncio.sleep", AsyncMock()) as sleep, \
                self.assertLogs("shuffle-bot", "INFO") as logs:
            token = await startup.find_token(choices)
        text = "\n".join(logs.output)
        self.assertNotIn("secret", text)  # 토큰은 콘솔에 나오면 안 된다.
        return token, text, [call.args[0] for call in sleep.await_args_list]

    async def test_reason_is_told_and_waited_for(self):
        one, two = [("호스팅 설정", "secret.1")], [("호스팅 설정", "secret.1"), (".env 파일", "secret.2")]
        me = (200, {"username": "봇"}, 0)
        gateway = (200, {"session_start_limit": {"total": 1000, "remaining": 9}}, 0)
        used_up = (200, {"session_start_limit": {"total": 1000, "remaining": 0, "reset_after": 60000}}, 0)
        self.assertEqual((await self.find([me, gateway], one))[0], "secret.1")
        self.assertEqual((await self.find([(401, {}, 0), me, gateway], two))[0], "secret.2")
        token, text, _ = await self.find([(401, {}, 0)], one)
        self.assertIsNone(token)
        self.assertIn("거절했습니다(401)", text)
        for answers, problem, wait in (
            ([(429, {}, 90), me, gateway], "응답 429", 90), ([me, used_up, me, gateway], "접속 횟수를 다 썼습니다", 65),
            ([aiohttp.ClientConnectionError(), me, gateway], "연결하지 못했습니다(ClientConnectionError)", 5),
        ):
            token, text, waits = await self.find(answers, one)
            self.assertEqual((token, waits), ("secret.1", [wait]))
            self.assertIn(problem, text)


class FirstConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_first_connection_does_not_stop_the_bot(self):
        client = ShuffleBot()
        tries = []

        async def from_client(target, **options):
            tries.append(options)
            if len(tries) <= 2:
                raise OSError("연결 끊김")
            await client.http.close()
            client._closed = True
            client._closing_task = asyncio.create_task(asyncio.sleep(0))
            raise asyncio.TimeoutError

        with patch("discord.client.DiscordWebSocket.from_client", from_client), \
                patch("asyncio.sleep", AsyncMock()) as sleep, self.assertLogs(level="WARNING") as logs:
            await client.connect()
        self.assertEqual(len(tries), 3)
        self.assertTrue(all(options["initial"] and "resume" not in options for options in tries))
        self.assertIn(5, [call.args[0] for call in sleep.await_args_list])
        self.assertIn(10, [call.args[0] for call in sleep.await_args_list])
        self.assertTrue(any("첫 연결 실패(OSError)" in line for line in logs.output))

    async def test_slow_or_refused_command_sync_does_not_keep_the_bot_offline(self):
        async def never():
            await asyncio.Event().wait()

        refused = discord.Forbidden(SimpleNamespace(status=403, reason=""), "거절")
        for sync in (never, AsyncMock(side_effect=refused)):
            client = ShuffleBot()
            client.tree.sync = sync
            loops = ("refresh_panel", "safety_alerts", "keep_backups", "poll", "resolve_links")
            with patch("bot.DATABASE_PATH", Path(":memory:")), patch.multiple(
                client, **{name: SimpleNamespace(start=lambda: None, cancel=lambda: None, change_interval=lambda **_: None)
                           for name in loops}
            ):
                await asyncio.wait_for(client.setup_hook(), 5)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertIsNone(client.sync_task.exception() if client.sync_task.done() else None)
                await client.close()

    async def test_other_errors_still_come_out(self):
        client = ShuffleBot()
        client.ws = object()
        with patch("discord.Client.connect", AsyncMock(side_effect=AttributeError("다른 오류"))):
            with self.assertRaises(AttributeError):
                await client.connect()


if __name__ == "__main__":
    unittest.main()