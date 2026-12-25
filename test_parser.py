import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import (
    BACKFILL_MAX_PAGES,
    CodePanelView,
    CodeView,
    Database,
    POLL_INTERVAL_SECONDS,
    ShuffleBot,
    bot as discord_bot,
    calculate_backoff_seconds,
    extract_landing_code,
    is_allowed_landing_url,
    on_ready as bot_on_ready,
    on_app_command_error,
    parse_posts,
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
                    {"dm_enabled": False, "min_bonus": 0},
                )[1]
            ),
            get_setting=Mock(return_value=None),
        )
        panel_view = CodePanelView(SimpleNamespace(database=database), {"id": 1, "code": "AB12CD34"})

        await panel_view.show_preferences(interaction)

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
            await client.update_panel_message(channel, post, role=None)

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
            await client.update_panel_message(channel, post, role=None)

        channel.fetch_message.assert_awaited_once_with(654)
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        self.assertEqual(client.database.get_setting("panel_message_id"), "654")
        client.database.close()


POSTED_AT = datetime(2026, 10, 29, 17, 5, tzinfo=timezone.utc)  # KST 기준 10월 30일


class LandingCodeTests(unittest.TestCase):
    def test_picks_only_the_code_for_the_post_date(self):
        page = (
            "<script>29TH OCTOBER: ZZ99ZZ99</script>"
            "<h2>28TH OCTOBER: OLD1CODE</h2><h2>29th October: \"<b>AB12CD34</b>\"</h2>"
        )
        self.assertEqual(extract_landing_code(page, POSTED_AT), "AB12CD34")

    def test_reads_json_and_accepts_the_kst_date(self):
        page = '{"posts": [{"cooked": "<p>30TH OCTOBER: AB12CD34</p>"}]}'
        self.assertEqual(extract_landing_code(page, POSTED_AT), "AB12CD34")

    def test_does_not_guess(self):
        for page in (
            "<p>AB12CD34</p>",
            "<p>1ST OCTOBER: AB12CD34</p>",
            "<p>29TH OCTOBER: TOMORROW</p>",
            "<p>29TH OCTOBER: AB12CD34</p><p>29TH OCTOBER: CD34EF56</p>",
        ):
            self.assertIsNone(extract_landing_code(page, POSTED_AT), page)

    def test_only_https_community_links_are_allowed(self):
        self.assertTrue(is_allowed_landing_url("https://www.shufflecommunity.com/t/1"))
        for url in (
            None,
            "http://shufflecommunity.com/t/1",
            "https://shufflecommunity.com.evil.test/",
            "https://user@shufflecommunity.com/",
        ):
            self.assertFalse(is_allowed_landing_url(url), url)


class LinkResolutionTests(unittest.IsolatedAsyncioTestCase):
    """Runs the real aiohttp path against a local HTTP server."""

    async def asyncSetUp(self):
        self.hits = []

        async def handle(request):
            self.hits.append(request.path)
            if request.path == "/page":
                return web.Response(text="<h2>29TH OCTOBER: AB12CD34</h2>", content_type="text/html")
            if request.path == "/spa.json":
                return web.json_response({"cooked": "<p>29TH OCTOBER: AB12CD34</p>"})
            if request.path == "/moved":
                raise web.HTTPFound("/page")
            if request.path == "/escape":
                raise web.HTTPFound("http://outside.test/page")
            if request.path == "/blocked":
                return web.Response(status=403, headers={"cf-mitigated": "challenge"})
            if request.path == "/big":
                return web.Response(text="29TH OCTOBER: AB12CD34" + "x" * 1_100_000)
            if request.path == "/spa":
                return web.Response(text="loading", content_type="text/html")
            raise web.HTTPNotFound()

        app = web.Application()
        app.router.add_get("/{path:.*}", handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.root = str(self.server.make_url("/"))
        allowed = patch("bot.is_allowed_landing_url", side_effect=lambda url: bool(url) and url.startswith(self.root))
        allowed.start()
        self.addCleanup(allowed.stop)

        self.client = ShuffleBot()
        self.client.database = Database(Path(":memory:"))
        self.client.session = aiohttp.ClientSession()
        self.client.database.set_setting("drop_channel_id", 5)
        self.channel = SimpleNamespace(guild=None)
        self.client.get_channel = Mock(return_value=self.channel)
        self.client.update_panel_message = AsyncMock(return_value=SimpleNamespace(id=900))

    async def asyncTearDown(self):
        await self.client.session.close()
        await self.server.close()
        self.client.database.close()

    def post(self, path, post_id=50):
        return {
            "id": post_id, "code": None, "bonus": None, "users": None, "wager": None, "days": None,
            "posted_at": POSTED_AT, "link": self.root + path, "url": f"https://t.me/shuffleboost/{post_id}",
        }

    async def resolve(self, path, post_id=50):
        self.client.queue_links([self.post(path, post_id)])
        await self.client.resolve_links.coro(self.client)

    async def test_code_is_read_and_delivered_for_page_json_and_redirect(self):
        for post_id, path in enumerate(("page", "spa", "moved"), start=50):
            with self.subTest(path=path):
                await self.resolve(path, post_id)
                self.assertEqual(self.client.database.get_code(post_id)["code"], "AB12CD34")
                self.assertEqual(self.client.database.get_delivery(post_id)["state"], "sent")
                self.assertEqual(self.client.database.pending_link_count(), 0)
        self.assertEqual(self.client.update_panel_message.await_count, 3)
        self.assertEqual(self.client.dm_queue.qsize(), 3)

    async def test_poll_queues_link_posts_and_the_code_is_sent_once(self):
        database = self.client.database
        database.set_setting("last_post_id", 49)
        self.client.fetch_page = AsyncMock(return_value=[dict(self.post("old", 49)), self.post("page", 50)])

        await self.client.poll.coro(self.client)
        self.assertEqual(database.get_setting("last_post_id"), "50")
        self.assertEqual(database.pending_link_count(), 1)

        await self.client.resolve_links.coro(self.client)
        await self.client.poll.coro(self.client)
        await self.client.resolve_links.coro(self.client)
        self.client.update_panel_message.assert_awaited_once()
        self.assertEqual(self.client.dm_queue.qsize(), 1)

    async def test_unusable_pages_stay_pending_and_send_nothing(self):
        for post_id, path in enumerate(("missing", "blocked", "escape", "big"), start=50):
            with self.subTest(path=path):
                await self.resolve(path, post_id)
                self.assertIsNone(self.client.database.get_code(post_id))
        self.assertEqual(self.client.database.pending_link_count(), 4)
        self.assertEqual(self.client.database.due_links(), [])
        self.assertNotIn("/blocked.json", self.hits)
        self.client.update_panel_message.assert_not_awaited()

    async def test_send_failure_is_retried_without_fetching_again(self):
        self.client.update_panel_message.side_effect = [RuntimeError("temporary"), SimpleNamespace(id=900)]
        await self.resolve("page")
        self.assertEqual(self.client.database.pending_link_count(), 1)

        self.client.database.connection.execute("UPDATE pending_links SET next_try_at = 0")
        await self.client.resolve_links.coro(self.client)
        self.assertEqual(self.client.database.get_delivery(50)["state"], "sent")
        self.assertEqual(self.hits, ["/page"])

    async def test_late_code_does_not_replace_a_newer_panel(self):
        self.client.database.begin_delivery(60, "sb60")
        self.client.database.mark_sent(60, 900)
        await self.resolve("page")
        self.client.update_panel_message.assert_not_awaited()
        self.assertEqual(self.client.dm_queue.qsize(), 1)

    async def test_paused_bot_records_without_sending(self):
        self.client.paused = True
        await self.resolve("page")
        self.assertIsNotNone(self.client.database.get_code(50))
        self.assertEqual(self.client.database.pending_link_count(), 0)
        self.client.update_panel_message.assert_not_awaited()

    async def test_gives_up_after_a_day(self):
        self.client.queue_links([self.post("missing")])
        self.client.database.connection.execute("UPDATE pending_links SET created_at = 0")
        await self.client.resolve_links.coro(self.client)
        self.assertEqual(self.client.database.pending_link_count(), 0)
        self.assertEqual(self.hits, [])


if __name__ == "__main__":
    unittest.main()