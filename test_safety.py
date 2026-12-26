import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import anthropic
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import safety
from bot import Database, ShuffleBot, bot as discord_bot, on_message
from safety import (
    KST, ConfirmView, JournalButton, JournalDayView, JournalView, SafetyAssistant, SafetyError, SafetyGuideView,
    SafetyReplyView, copy_parts, requested_journal, review_output, split_reply,
)

ENTRY = "■ 1번 (현장 부적합 사항) 대차 보양\n점검내용: 7F 충돌 위험 확인\n재해유형: 충돌\n협력사명: OO이엔지\n조치결과: 지도·조언 실시"
FORM = "```\n[부적합 현황공유] 1226-안전 [번호]\n1. 작성자 : JK\n```"
ENTRY_VIEW = (
    "### 1. 대차 보양\n-# 현장 부적합 사항\n* **점검내용**: 7F 충돌 위험 확인\n* **재해유형**: 충돌\n"
    "* **협력사명**: OO이엔지\n* **조치결과**: 지도·조언 실시"
)
REPLY = f"{ENTRY}\n\n{FORM}\n\n⚠ 확인사항: 1번 담당자\n📋 현장 부적합 1/3건"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def make_message(text="", attachments=(), user_id=1):
    @asynccontextmanager
    async def typing():
        yield

    return SimpleNamespace(
        content=text, attachments=list(attachments), guild=None, reply=AsyncMock(),
        author=SimpleNamespace(id=user_id, bot=False),
        channel=SimpleNamespace(send=AsyncMock(), typing=typing),
    )


def make_attachment(name, url="", size=40, width=100, height=200, content_type="image/png", data=b""):
    return SimpleNamespace(
        filename=name, url=url, proxy_url=url, size=size, width=width, height=height,
        content_type=content_type, read=AsyncMock(return_value=data),
    )


class FormattingTests(unittest.TestCase):
    def test_entries_come_first_then_forms_then_questions(self):
        second = ENTRY.replace("1번", "2번").replace("대차 보양", "보관함").replace("조치결과", "조치결과(초안)")
        chunks = split_reply(f"{ENTRY}\n\n{FORM}\n\n{second}\n\n{FORM}\n\n⚠ 확인사항:\n- 2번: 담당자\n📋 현장 부적합 2/3건")
        self.assertEqual(len(chunks), 4)
        self.assertTrue(chunks[0].startswith(ENTRY_VIEW + "\n\n### 2. 보관함\n"))
        self.assertIn("* **조치결과(초안)**: ", chunks[0])
        self.assertEqual(chunks[1], f"📨 **1번 카톡 양식**\n{FORM}")
        self.assertTrue(chunks[2].startswith("📨 **2번"))
        self.assertEqual(chunks[3], "⚠ **확인사항**:\n- 2번: 담당자\n📋 현장 부적합 2/3건")

        self.assertEqual(copy_parts(chunks[0])[0], ENTRY.split("\n", 1)[1])
        self.assertEqual(len(copy_parts(chunks[0])), 2)
        self.assertEqual(copy_parts(chunks[1]), [FORM.strip("`\n")])

    def test_other_replies_are_kept_whole(self):
        for text in ("안전난간 상태\n개구부 덮개", "■ 1번 일지 작성 불가\n이유: 정리정돈"):
            joined = "\n".join(split_reply(text))
            for line in text.replace("■ 1번 ", "").splitlines():
                self.assertIn(line, joined)

    def test_long_replies_stay_inside_the_limit(self):
        body = "\n".join(f"{index}. 항목" for index in range(900))
        chunks = split_reply(f"```\n{body}\n```")
        self.assertGreater(len(chunks), 1)
        self.assertEqual("\n".join(copy_parts(c)[0] for c in chunks), body)
        self.assertEqual("".join(split_reply("가" * 5000)), "가" * 5000)
        many = split_reply("\n\n".join(ENTRY.replace("7F", "7F " + "가" * 300) for _ in range(12)))
        self.assertEqual(sum(len(copy_parts(c)) for c in many), 12)
        self.assertTrue(all(len(c) <= 2000 for c in chunks + many))

    def test_review_removes_phone_numbers_and_flags_rule_breaks(self):
        self.assertEqual(review_output(REPLY), REPLY)
        for number in ("010-1234-5678", "01012345678", "+82 10 1234 5678"):
            self.assertNotIn("5678", review_output(f"확인자 : 김OO {number}"))
        self.assertIn("1612345678", review_output("장비번호 1612345678"))
        bad = ENTRY.replace("재해유형: 충돌", "재해유형: 넘어짐").replace("지도·조언", "정리정돈 지도·조언")
        reviewed = review_output(bad)
        self.assertIn("1번 재해유형 '넘어짐'", reviewed)
        self.assertIn("정리정돈", reviewed.split("자동 검사")[1])
        self.assertNotIn("자동 검사", review_output("[부적합 현황공유] 1226-안전 12\n3. 위치 : P4L 7F F/56"))


class AssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Path(":memory:"))
        self.session = aiohttp.ClientSession()
        self.assistant = SafetyAssistant(self.database.connection, self.session)
        env = patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"})
        env.start()
        self.addCleanup(env.stop)

    async def asyncTearDown(self):
        await self.assistant.close()
        await self.session.close()
        self.database.close()

    async def test_day_history_continues_and_resets(self):
        self.assistant.ask = AsyncMock(return_value=REPLY)
        await self.assistant.answer(make_message("메모 1"))
        await self.assistant.answer(make_message("다른 사람", user_id=2))
        await self.assistant.answer(make_message("1번 위치 8F"))
        sent = self.assistant.ask.await_args.args[0]
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "user"])
        self.assertEqual(sent[0]["content"], "메모 1")

        await self.assistant.reset(1)
        await self.assistant.answer(make_message("새 메모"))
        self.assertEqual(len(self.assistant.ask.await_args.args[0]), 1)

        with patch("safety.today_kst", return_value=datetime(2099, 1, 1, tzinfo=KST)):
            await self.assistant.answer(make_message("다음 날"))
        self.assertEqual(len(self.assistant.ask.await_args.args[0]), 1)
        rows = self.database.connection.execute("SELECT COUNT(*) FROM safety_messages").fetchone()[0]
        self.assertEqual(rows, 2)

    async def test_failed_request_is_not_remembered(self):
        self.assistant.ask = AsyncMock(side_effect=SafetyError("오류"))
        with self.assertRaises(SafetyError):
            await self.assistant.answer(make_message("메모"))
        self.assertEqual(self.assistant.history(1, safety.today_kst().strftime("%Y-%m-%d")), [])

    async def test_daily_limit_missing_key_and_empty_message(self):
        self.assistant.ask = AsyncMock(return_value=REPLY)
        with patch("safety.DAILY_LIMIT", 1):
            await self.assistant.answer(make_message("메모"))
            await self.assistant.reset(1)
            with self.assertRaisesRegex(SafetyError, "한도"):
                await self.assistant.answer(make_message("메모"))
        with self.assertRaisesRegex(SafetyError, "보내 주세요"):
            await self.assistant.answer(make_message())
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), self.assertRaisesRegex(SafetyError, "키"):
            await self.assistant.answer(make_message("메모"))

    async def test_images_and_pasted_text_files(self):
        requested = []

        async def handle(request):
            requested.append(request.query_string)
            body = {"/a.png": PNG, "/b.heic": b"\xff\xd8\xff" + b"0" * 20, "/bad.png": b"hello"}[request.path]
            return web.Response(body=body)

        app = web.Application()
        app.router.add_get("/{name}", handle)
        async with TestServer(app) as server:
            def picture(name, **options):
                return make_attachment(name, str(server.make_url("/" + name)), **options)

            self.assistant.ask = AsyncMock(return_value=REPLY)
            await self.assistant.answer(
                make_message("", [picture("a.png"), picture("b.heic", width=5152, height=2576)])
            )
            content = self.assistant.ask.await_args.args[0][-1]["content"]
            self.assertEqual([b["type"] for b in content], ["image", "image", "text"])
            self.assertEqual(content[1]["source"]["media_type"], "image/jpeg")
            self.assertEqual(requested, ["", "format=jpeg&width=2576&height=1288"])

            # 다음 요청에는 사진 대신 자리표시만 남는다.
            note = make_attachment("message.txt", content_type="text/plain", data="긴 메모".encode())
            await self.assistant.answer(make_message("", [note]))
            sent = self.assistant.ask.await_args.args[0]
            self.assertEqual(sent[0]["content"], "[캡처 2장]")
            self.assertEqual(sent[-1]["content"][0]["text"], "긴 메모")

            for attachments in ([picture("bad.png")], [make_attachment("a.pdf", content_type="application/pdf")],
                                [picture("a.png")] * 6):
                with self.assertRaises(SafetyError):
                    await self.assistant.answer(make_message("", attachments))

    async def serve_api(self, status, body):
        self.requests = []

        async def handle(request):
            self.requests.append((dict(request.headers), await request.json()))
            return web.json_response(body, status=status)

        app = web.Application(client_max_size=20_000_000)
        app.router.add_post("/v1/messages", handle)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.assistant.client = anthropic.AsyncAnthropic(
            api_key="test", base_url=str(server.make_url("")).rstrip("/"), max_retries=0
        )

    def api_reply(self, text, stop_reason="end_turn"):
        return {
            "id": "msg_1", "type": "message", "role": "assistant", "model": safety.MODEL,
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}],
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    async def test_request_sent_through_the_real_sdk(self):
        await self.serve_api(200, self.api_reply(REPLY))
        chunks = await self.assistant.answer(make_message("P4L 7F 메모"))
        self.assertEqual(chunks[0], ENTRY_VIEW)
        headers, body = self.requests[0]
        self.assertEqual(body["model"], safety.MODEL)
        self.assertEqual(body["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", headers.get("anthropic-beta", ""))
        self.assertIn(f"MMDD는 {safety.today_kst():%m%d}", body["system"][1]["text"])

    async def test_api_failures_become_readable_messages(self):
        def error(kind, message="x"):
            return {"type": "error", "error": {"type": kind, "message": message}}

        cases = (
            (401, error("authentication_error"), "올바르지"),
            (429, error("rate_limit_error"), "몰렸"),
            (400, error("invalid_request_error", "Your credit balance is too low"), "충전"),
            (529, error("overloaded_error"), "서버에 문제"),
            (200, self.api_reply("", "refusal"), "거절"),
            (200, self.api_reply("일부", "max_tokens"), "나눠서"),
        )
        for status, body, expected in cases:
            with self.subTest(expected=expected):
                await self.serve_api(status, body)
                with self.assertRaisesRegex(SafetyError, expected):
                    await self.assistant.answer(make_message("메모"))
                await self.assistant.close()


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = Database(Path(":memory:"))
        self.addCleanup(self.database.close)
        self.assistant = SafetyAssistant(self.database.connection, None)

    def at(self, day, hour=10):
        return datetime(2026, 12, day, hour, tzinfo=KST)  # 2026-12-21은 월요일

    async def send(self, now, reply, text="메모"):
        self.assistant.ask = AsyncMock(return_value=reply)
        with patch("safety.today_kst", return_value=now), patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}):
            return await self.assistant.answer(make_message(text))

    async def test_daily_and_weekly_counts(self):
        chunks = await self.send(self.at(21), REPLY.replace("1/3건", "9/3건"))
        self.assertIn("오늘 1/3건 · 이번 주 1/15건", chunks[-1])
        self.assertNotIn("9/3건", chunks[-1])
        # 수정은 더 세지 않고, 기타점검과 작성 불가는 세지 않는다.
        await self.send(self.at(21), REPLY)
        other = ENTRY.replace("1번 (현장 부적합 사항)", "2번 (기타점검)")
        chunks = await self.send(self.at(21), f"{other}\n\n■ 3번 (현장 부적합 사항)\n일지 작성 불가: 정리정돈")
        self.assertIn("오늘 1/3건", chunks[-1])
        chunks = await self.send(self.at(22), REPLY)
        self.assertIn("오늘 1/3건 · 이번 주 2/15건", chunks[-1])
        chunks = await self.send(self.at(22), "■ 1번 삭제")
        self.assertIn("오늘 0/3건 · 이번 주 1/15건", chunks[-1])
        self.assertIn("오늘 0/3건 · 이번 주 0/15건", self.assistant.status_text(1, self.at(28)))
        with patch("safety.today_kst", return_value=self.at(28)):
            self.assistant.purge_old()
        self.assertEqual(len(self.assistant.journal_days(1)), 1)
        with patch("safety.today_kst", return_value=datetime(2027, 6, 1, tzinfo=KST)):
            self.assistant.purge_old()
        self.assertEqual(self.assistant.journal_days(1), [])

    async def test_reset_clears_only_today(self):
        await self.send(self.at(21), REPLY)
        await self.send(self.at(22), REPLY)
        with patch("safety.today_kst", return_value=self.at(22)):
            await self.assistant.reset(1)
        self.assertEqual(self.assistant.counts(1, self.at(22)), (0, 1))

    async def test_recommendation_gets_week_hazards(self):
        await self.send(self.at(21), REPLY)
        await self.send(self.at(21), "안전난간 상태", "추천 7F")
        self.assertIn("충돌 1건", self.assistant.ask.await_args.args[0][-1]["content"][-1]["text"])
        await self.send(self.at(21), REPLY, "메모")
        self.assertNotIn("참고", str(self.assistant.ask.await_args.args[0]))

    async def test_alerts_are_sent_once_on_weekdays_and_can_be_turned_off(self):
        self.assertEqual(self.assistant.due_alerts(self.at(21, 7)), [])
        await self.send(self.at(21), REPLY)
        self.assertEqual(self.assistant.due_alerts(self.at(26, 7)), [])
        self.assertEqual(self.assistant.due_alerts(self.at(22, 10)), [])
        [(user_id, text)] = self.assistant.due_alerts(self.at(22, 7))
        self.assertEqual(user_id, 1)
        self.assertIn("전도·충돌", text)
        self.assertEqual(self.assistant.due_alerts(self.at(22, 8)), [])
        self.assertIn("3건 남았", self.assistant.due_alerts(self.at(22, 15))[0][1])

        three = "\n\n".join(ENTRY.replace("1번", f"{n}번").replace("7F", f"{n}F") for n in (1, 2, 3))
        await self.send(self.at(23), three)
        self.assertEqual(self.assistant.due_alerts(self.at(23, 15)), [])
        self.assertFalse(self.assistant.toggle_alerts(1))
        self.assertEqual(self.assistant.due_alerts(self.at(24, 7)), [])
        self.assertTrue(self.assistant.toggle_alerts(1))
        self.assertEqual(len(self.assistant.due_alerts(self.at(24, 7))), 1)

    async def test_morning_puts_overused_hazards_last(self):
        three = "\n\n".join(ENTRY.replace("1번", f"{n}번").replace("7F", f"{n}F") for n in (1, 2, 3))
        await self.send(self.at(21), three)
        items = self.assistant.morning_text(1, self.at(22, 7)).splitlines()[1:6]
        self.assertTrue(all("(전도)" in item for item in items[:3]), items)
        self.assertTrue(all("(충돌)" in item for item in items[3:]), items)

    def test_expert_advice_is_separate_from_the_entry(self):
        advice = "💡 전문가 보완:\n- 1번: 다른 모서리도 보양됐는지 확인해 보세요."
        chunks = split_reply(REPLY.replace("⚠", advice + "\n\n⚠"))
        self.assertEqual(chunks[0], ENTRY_VIEW)
        self.assertTrue(chunks[2].startswith("💡 **전문가 보완**"))
        self.assertTrue(chunks[3].startswith("⚠"))
        self.assertFalse(any("다른 모서리" in part for part in copy_parts(chunks[0])))

    async def test_guide_card_shows_progress_and_working_buttons(self):
        client = SimpleNamespace(safety=self.assistant)
        await self.send(self.at(21), REPLY)
        with patch("safety.today_kst", return_value=self.at(21)):
            view = SafetyGuideView(client, 1)
        texts = [item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)]
        self.assertLess(sum(map(len, texts)), 4000)
        self.assertIn("🟩⬜⬜　**1** / 3건", texts[1])
        self.assertTrue(any("평일 알림 · 켜짐" in text for text in texts))
        self.assertTrue(view.is_persistent())
        self.assertTrue(view.to_components())
        buttons = {i.custom_id: i for i in view.walk_children() if isinstance(i, discord.ui.Button)}
        self.assertEqual(set(buttons), {"safety:v1:alerts", "safety:v1:reset", "safety:v1:journal"})
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock(),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await buttons["safety:v1:alerts"].callback(interaction)
        self.assertFalse(self.assistant.alerts_enabled(1))
        with patch("safety.today_kst", return_value=self.at(21)):
            await buttons["safety:v1:reset"].callback(interaction)
            self.assertEqual(self.assistant.counts(1, self.at(21)), (1, 1))  # 확인 전에는 지우지 않는다.
            await interaction.response.send_message.await_args.kwargs["view"].confirm.callback(interaction)
        self.assertEqual(self.assistant.counts(1, self.at(21)), (0, 0))
        self.assertEqual(safety.progress_bar(20, 15, 5), "🟩" * 5)

    async def test_same_day_duplicates_are_left_out(self):
        again = ENTRY.replace("1번", "2번").replace("위험 확인", "위험  확인.")
        other_floor = ENTRY.replace("1번", "3번").replace("7F", "8F")
        await self.send(self.at(21), ENTRY)
        chunks = await self.send(self.at(21), f"{again}\n\n{other_floor}\n📋 현장 부적합 3/3건")
        self.assertIn("2번은 1번과 같은 내용", chunks[-1])
        self.assertIn("오늘 2/3건", chunks[-1])
        rows = self.assistant.day_entries(1, "2026-12-21")
        self.assertEqual([row["duplicate_of"] for row in rows], [None, 1, None])
        text = safety.journal_text("2026-12-21", rows)
        self.assertEqual(text.count("점검내용:"), 2)
        self.assertTrue(text.startswith("2026-12-21 (월) 안전점검일지"))
        # 원본을 지우면 남은 건이 다시 인정된다.
        chunks = await self.send(self.at(21), "■ 1번 삭제")
        self.assertIn("오늘 2/3건", chunks[-1])
        # 다른 날의 같은 내용은 빼지 않고 알려만 준다.
        chunks = await self.send(self.at(22), ENTRY)
        self.assertIn("12/21(월) 2번과 내용이 같습니다", chunks[-1])
        self.assertIn("오늘 1/3건", chunks[-1])

    async def test_edit_keeps_title_and_replaces_text(self):
        await self.send(self.at(21), REPLY)
        await self.send(self.at(21), ENTRY.replace(" 대차 보양", "").replace("7F", "8F").replace("조치결과", "조치결과(초안)"))
        [row] = self.assistant.day_entries(1, "2026-12-21")
        self.assertEqual((row["title"], row["draft"]), ("대차 보양", 1))
        self.assertIn("8F", row["inspection"])
        self.assertNotIn("[부적합", safety.entry_text(row))

    async def test_journal_cards(self):
        client = SimpleNamespace(safety=self.assistant)
        empty = JournalView(client, 1)
        self.assertFalse(any(isinstance(i, discord.ui.Select) for i in empty.walk_children()))
        await self.send(self.at(14), REPLY)
        await self.send(self.at(21), f"{ENTRY}\n\n{ENTRY.replace('1번 (현장 부적합 사항)', '2번 (기타점검)').replace('7F', '9F')}")
        with patch("safety.today_kst", return_value=self.at(22)):
            view = JournalView(client, 1)
        text = "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))
        self.assertIn("**12/21(월)**　🟩⬜⬜　1건 · 충돌 · 기타점검 1", text)
        self.assertIn("**12/22(화)**　⬜⬜⬜　0건 · 기록 없음 👈 오늘", text)
        self.assertIn("### 지난 기록\n**12/14(월)**", text)
        [select] = [i for i in view.walk_children() if isinstance(i, discord.ui.Select)]
        self.assertEqual([o.value for o in select.options], ["2026-12-21", "2026-12-14"])
        self.assertTrue(JournalView(client).is_persistent())

        day = JournalDayView(client, 1, "2026-12-21")
        text = "\n".join(i.content for i in day.walk_children() if isinstance(i, discord.ui.TextDisplay))
        self.assertIn("### 1. 대차 보양\n* **점검내용**: 7F", text)
        self.assertTrue(day.to_components())
        # 다른 사람에게는 보이지 않는다.
        self.assertEqual(self.assistant.journal_days(2), [])

        many = "\n\n".join(ENTRY.replace("1번", f"{n}번").replace("7F", f"{n}F " + "가" * 150) for n in range(1, 30))
        await self.send(self.at(23), many)
        day = JournalDayView(client, 1, "2026-12-23")
        texts = [i.content for i in day.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        self.assertLess(sum(map(len, texts)), 4000)
        self.assertLessEqual(len(list(day.walk_children())), 40)
        self.assertIn("복사 버튼", "".join(texts))

    async def test_journal_buttons(self):
        await self.send(self.at(21), f"{ENTRY}\n\n{ENTRY.replace('1번', '2번').replace('7F', '9F')}")
        interaction = SimpleNamespace(
            client=SimpleNamespace(safety=self.assistant), user=SimpleNamespace(id=1), guild_id=None,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock(),
        )
        await JournalButton("all", "2026-12-21").callback(interaction)
        self.assertEqual(interaction.followup.send.await_args.args[0].count("점검내용:"), 2)
        interaction.followup.send.reset_mock()
        await JournalButton("each", "2026-12-21").callback(interaction)
        self.assertEqual(interaction.followup.send.await_count, 2)
        await JournalButton("list", "2026-12-21").callback(interaction)
        self.assertIsInstance(interaction.edit_original_response.await_args.kwargs["view"], JournalView)
        await JournalButton("delete", "2026-12-21").callback(interaction)
        self.assertEqual(len(self.assistant.journal_days(1)), 1)
        await interaction.response.send_message.await_args.kwargs["view"].confirm.callback(interaction)
        self.assertEqual(self.assistant.journal_days(1), [])

    def test_journal_words_do_not_catch_memos(self):
        now = self.at(22)
        for text, expected in (
            ("업무일지", ""), ("일지 목록", ""), ("오늘 일지", "2026-12-22"), ("어제 업무일지", "2026-12-21"),
            ("12/21 일지", "2026-12-21"), ("12월 21일 업무일지", "2026-12-21"), ("13/45 일지", ""),
            ("7F 업무일지 미비치", None), ("P4L 7F 대차 스토퍼 미체결", None),
        ):
            self.assertEqual(requested_journal(text, now), expected, text)
        self.assertEqual(requested_journal("12/30 일지", datetime(2027, 1, 3, tzinfo=KST)), "2026-12-30")

    async def test_old_database_is_upgraded(self):
        old = Database(Path(":memory:"))
        self.addCleanup(old.close)
        old.connection.executescript(
            "CREATE TABLE safety_entries (user_id INTEGER NOT NULL, day TEXT NOT NULL, number INTEGER NOT NULL, "
            "hazard TEXT NOT NULL, PRIMARY KEY (user_id, day, number));"
            "CREATE TABLE safety_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
            "day TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL);"
            "INSERT INTO safety_entries VALUES(1, '2026-12-21', 1, '충돌'), (1, '2026-12-22', 1, '충돌');"
        )
        old.connection.execute(
            "INSERT INTO safety_messages(user_id, day, role, content) VALUES(1, '2026-12-22', 'assistant', ?)", (REPLY,)
        )
        assistant = SafetyAssistant(old.connection, None)
        self.assertEqual(assistant.counts(1, self.at(22)), (1, 2))
        self.assertIn("7F", assistant.day_entries(1, "2026-12-22")[0]["inspection"])
        self.assertIn("저장하기 전", safety.entry_text(assistant.day_entries(1, "2026-12-21")[0]))

    def test_themes_use_valid_hazards(self):
        self.assertEqual(len(safety.DAILY_THEMES), 5)
        for _, items in safety.DAILY_THEMES:
            self.assertGreaterEqual(len(items), 5)
            for hazard, text in items:
                self.assertIn(hazard, safety.HAZARD_TYPES)
                self.assertFalse(any(word in text for word in safety.FORBIDDEN_WORDS))


class DiscordTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_allowed_users_dms_are_handled(self):
        with (
            patch.object(discord_bot, "handle_safety_dm", new_callable=AsyncMock) as handle,
            patch.object(discord_bot, "drop_guild", return_value=SimpleNamespace(owner_id=3)),
            patch("bot.ADMIN_IDS", {1}), patch("bot.SAFETY_USER_IDS", {2}),
        ):
            for user_id in (1, 2, 3, 4):
                await on_message(make_message("메모", user_id=user_id))
            in_server = make_message("메모")
            in_server.guild = object()
            await on_message(in_server)
            from_bot = make_message("메모")
            from_bot.author.bot = True
            await on_message(from_bot)
        self.assertEqual([call.args[0].author.id for call in handle.await_args_list], [1, 2, 3])

    async def test_reply_buttons_and_errors(self):
        client = ShuffleBot()
        client.safety = SimpleNamespace(answer=AsyncMock(return_value=split_reply(REPLY)))
        message = make_message("메모")
        await client.handle_safety_dm(message)
        views = [call.kwargs["view"] for call in message.channel.send.await_args_list]
        for view in views[:2]:
            self.assertEqual([i.label for i in view.children], ["복사용으로 받기"])
        self.assertEqual([i.label for i in views[2].children], ["업무일지 보기", "오늘 기록 초기화"])

        for error, text in ((SafetyError("키 없음"), "키 없음"), (ValueError("secret"), "오류가 났습니다")):
            client.safety.answer.side_effect = error
            await client.handle_safety_dm(message)
            self.assertIn(text, message.reply.await_args.args[0])
            self.assertNotIn("secret", message.reply.await_args.args[0])

    async def test_journal_request_does_not_call_the_ai(self):
        client = ShuffleBot()
        database = Database(Path(":memory:"))
        self.addCleanup(database.close)
        client.safety = SafetyAssistant(database.connection, None)
        client.safety.answer = AsyncMock()
        for text, kind in (("업무일지", JournalView), ("12/21 일지", JournalDayView)):
            message = make_message(text)
            await client.handle_safety_dm(message)
            self.assertIsInstance(message.channel.send.await_args.kwargs["view"], kind)
        client.safety.answer.assert_not_awaited()

    async def test_buttons_copy_plain_text_and_reset(self):
        client = SimpleNamespace(safety=SimpleNamespace(reset=AsyncMock()))
        view = SafetyReplyView(client)
        self.assertTrue(view.is_persistent())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=1), message=SimpleNamespace(content=FORM),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await view.copy_plain.callback(interaction)
        self.assertNotIn("```", interaction.response.send_message.await_args.args[0])
        interaction.message.content = f"{ENTRY_VIEW}\n\n{ENTRY_VIEW}"
        await view.copy_plain.callback(interaction)
        interaction.followup.send.assert_awaited_once()
        await view.reset_day.callback(interaction)
        client.safety.reset.assert_not_awaited()
        confirm = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(confirm, ConfirmView)
        interaction.edit_original_response = AsyncMock()
        await confirm.confirm.callback(interaction)
        client.safety.reset.assert_awaited_once_with(1)

    async def test_alert_loop_sends_only_to_allowed_users(self):
        client = ShuffleBot()
        client.safety = SimpleNamespace(due_alerts=lambda now: [(1, "아침"), (2, "아침")])
        user = SimpleNamespace(send=AsyncMock())
        client.get_user = lambda user_id: user
        client.can_use_safety = lambda user_id: user_id == 1
        await client.safety_alerts.coro(client)
        user.send.assert_awaited_once()
        self.assertEqual([i.label for i in user.send.await_args.kwargs["view"].children], ["업무일지 보기", "알림 켜기/끄기"])

    def test_bot_receives_dms(self):
        client = ShuffleBot()
        self.assertTrue(client.intents.dm_messages)
        self.assertFalse(client.intents.guild_messages)


if __name__ == "__main__":
    unittest.main()
