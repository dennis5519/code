import asyncio
import contextlib
import io
import json
import os
import re
import time
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import anthropic
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import safety
import safety_scan
import safety_sheet
import safety_zone
from bot import Database, ShuffleBot, bot as discord_bot, on_message
from safety import (
    KST, ConfirmView, EntryEditModal, EntryEditSelect, FormFillModal, ImproveSelect, ImproveView, JournalButton,
    JournalDayView, JournalMenuButton, JournalRestoreView, JournalView, SafetyAssistant, SafetyError, SafetyGuideView,
    SafetyReplyView, SearchView, copy_parts, fill_form, missing_fields, names_in, requested_journal, review_output,
    search_words, split_date, split_reply,
)

ENTRY = "■ 1번 (현장 부적합 사항) 대차 보양\n점검내용: 7F 충돌 위험 확인\n재해유형: 충돌\n협력사명: OO이엔지\n조치결과: 지도 및 조언"
FORM = "```\n[부적합 현황공유] 1226-안전 [번호]\n1. 작성자 : JK\n```"
ENTRY_VIEW = (
    "### 1. 대차 보양\n-# 현장 부적합 사항\n* **점검내용**: 7F 충돌 위험 확인\n* **재해유형**: 충돌\n"
    "* **협력사명**: OO이엔지\n* **조치결과**: 지도 및 조언"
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
        bad = ENTRY.replace("재해유형: 충돌", "재해유형: 넘어짐")
        reviewed = review_output(bad)
        self.assertIn("1번 재해유형 '넘어짐'", reviewed)
        reviewed = review_output(ENTRY.replace("지도 및 조언", "정리정돈 지도 및 조언"))
        self.assertIn("일지 작성 불가: 정리정돈", reviewed)
        self.assertIsNone(safety.parse_entries(reviewed)[1])
        self.assertNotIn("자동 검사", review_output("[부적합 현황공유] 1226-안전 12\n3. 위치 : P4L 7F F/56"))


class FixedEndingTests(unittest.TestCase):
    def test_inspection_always_ends_with_confirm(self):
        for text in ("충돌 위험 확인", "충돌 위험 확인.", "충돌 위험 확인함", "충돌 위험 확인 됨", "충돌 위험", "충돌 위험이 있음"):
            self.assertEqual(safety.fix_inspection(text), "충돌 위험 확인", text)
        self.assertEqual(safety.fix_inspection(""), "")

    def test_prompt_examples_show_concrete_actions(self):
        style, reason = safety.SYSTEM_PROMPT.split("# 9.")[1].split("# 10.")[0], safety.SYSTEM_PROMPT.split("# 14.")[1]
        good = re.findall(r"조치결과: (.*)", style) + re.findall(r"좋음: (.*)", reason)
        self.assertEqual(len(good), 6)
        for action in good:
            self.assertEqual(safety.fix_action(action), action)
            self.assertTrue(action.endswith("도록 지도 및 조언"), action)
            self.assertNotIn("방법", action)

    def test_action_always_ends_with_guidance(self):
        base = "관리자에게 스토퍼 체결 방법에 대해"
        for ending in ("지도 및 조언", "지도·조언 실시", "지도 및 조언 실시함.", "지도", "조언 및 지도 완료", "지도/조언을 했음", ""):
            self.assertEqual(safety.fix_action(f"{base} {ending}"), f"{base} 지도 및 조언", ending)
        self.assertEqual(safety.fix_action("관리자에게 보양하도록"), "관리자에게 보양하도록 지도 및 조언")
        self.assertEqual(safety.fix_action("작업자에게 전달"), "작업자에게 전달, 지도 및 조언")
        for tail in (", 개선 상태 확인", " 및 개선 상태 확인함", " 후 개선 확인."):
            fixed = safety.fix_action(f"{base} 지도 및 조언{tail}")
            self.assertEqual(fixed, f"개선 상태 확인 및 {base} 지도 및 조언")
            self.assertEqual(safety.fix_action(fixed), fixed)
        self.assertEqual(safety.fix_action(""), "")

    def test_answer_and_changes_are_shown_clearly(self):
        answer = (
            "■ 1번 (현장 부적합 사항) 대차\n점검내용: 7F 충돌 위험 확인됨\n재해유형: 충돌\n협력사명: CHENC\n"
            "조치결과(초안): 관리자에게 보양하도록 지도·조언 실시\n\n```\n조치결과: 그대로\n```\n\n"
            "🔧 표현 변경:\n- 1번: 보양 터짐 → 보양재 파손 (현장 표준 용어)\n- 1번: 안 채움 -> 미체결\n- 2번: 덮개 없음 → 개구부 덮개 미설치\n\n"
            "💡 전문가 보완:\n- 1번: 다른 모서리도 확인해 보세요.\n📋 현장 부적합 1/3건"
        )
        chunks = split_reply(review_output(answer))
        self.assertIn("* **점검내용**: 7F 충돌 위험 확인\n", chunks[0])
        self.assertTrue(chunks[0].endswith("* **조치결과(초안)**: 관리자에게 보양하도록 지도 및 조언"))
        self.assertIn("조치결과: 그대로", chunks[1])
        self.assertEqual(chunks[2], (
            "🔧 **이렇게 바꿨습니다**\n**1번**\n* 보양 터짐 → **보양재 파손**\n-# 　현장 표준 용어\n"
            "* 안 채움 → **미체결**\n**2번**\n* 덮개 없음 → **개구부 덮개 미설치**"
        ))
        self.assertTrue(chunks[3].startswith("💡"))
        self.assertFalse(safety.is_copyable(chunks[2]))
        self.assertEqual(split_reply("🔧 표현 변경:\n📋 1/3"), ["📋 1/3"])

    def test_saved_entries_are_updated_once(self):
        database = Database(Path(":memory:"))
        self.addCleanup(database.connection.close)
        assistant = SafetyAssistant(database.connection, None)
        assistant.save_entries(1, "2026-12-21", ENTRY)
        database.connection.execute("UPDATE safety_entries SET action = '관리자에게 지도·조언 실시, 개선 상태 확인'")
        again = SafetyAssistant(database.connection, None)
        self.assertEqual(again.day_entries(1, "2026-12-21")[0]["action"], "개선 상태 확인 및 관리자에게 지도 및 조언")


class FakeApi:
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
            "id": "msg_1", "type": "message", "role": "assistant", "model": "test-model",
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}],
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }


class AssistantTests(FakeApi, unittest.IsolatedAsyncioTestCase):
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

    async def test_request_sent_through_the_real_sdk(self):
        await self.serve_api(200, self.api_reply(REPLY))
        chunks = await self.assistant.answer(make_message("P4L 7F 메모"))
        self.assertEqual(chunks[0], ENTRY_VIEW)
        headers, body = self.requests[0]
        self.assertEqual(body["model"], "claude-sonnet-5-6")
        self.assertIn("cache_control", body)
        self.assertEqual(body["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", headers.get("anthropic-beta", ""))
        self.assertIn(f"MMDD는 {safety.today_kst():%m%d}", body["system"][1]["text"])

    async def test_model_choice_and_cost(self):
        reply = self.api_reply(REPLY)
        reply["usage"] = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 0,
                          "cache_read_input_tokens": 1_000_000}
        await self.serve_api(200, reply)
        now = safety.today_kst()
        for key, dollars in (("haiku", 0.61), ("sonnet", 12.1), ("opus", 24.2)):
            self.assistant.set_model(key)
            await self.assistant.answer(make_message("메모"))
            headers, body = self.requests[-1]
            self.assertEqual(body["model"], safety.AI_MODELS[key].id)
            self.assertEqual("fallbacks" in body, key != "haiku")
            self.assertEqual("anthropic-beta" in {name.lower() for name in headers}, key != "haiku")
            cost = {row["model"]: row["dollars"] for row in self.assistant.month_cost(now)}
            self.assertAlmostEqual(cost[key], dollars)
        with self.assertRaises(ValueError):
            self.assistant.set_model("unknown")

        client = SimpleNamespace(safety=self.assistant, is_admin=AsyncMock(return_value=True))
        view = safety.AiModelView(client)
        self.assertTrue(view.to_components())
        interaction = make_interaction(self.assistant)
        with patch.object(discord.ui.Select, "values", ["haiku"]):
            await view.choose(interaction)
            self.assertEqual(self.assistant.model_key(), "haiku")
            client.is_admin.return_value = False
            self.assistant.set_model("opus")
            await view.choose(interaction)
            self.assertEqual(self.assistant.model_key(), "opus")
        interaction.client = client
        await JournalMenuButton("model").callback(interaction)
        self.assertIn("관리자만", interaction.followup.send.await_args.args[0])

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


class ProgressBase(unittest.IsolatedAsyncioTestCase):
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


class ProgressTests(ProgressBase):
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
        with patch("safety.today_kst", return_value=self.at(28)):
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
        self.assertTrue(any(isinstance(i, JournalMenuButton) for i in view.walk_children()))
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
        self.assertTrue(JournalRestoreView(client).is_persistent())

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
                self.assertEqual(safety.forbidden_in(text), [])


FULL_FORM = """[부적합 현황공유] 1226-안전 [번호]
1. 작성자 : JK
2. 협력사명 : CHENC
3. 위치 : P4L 7F
4. 담당자
- 삼성물산 : [확인 필요]
- 위반자 : 
- 확인자 : [확인 필요]
5. 팀리더 : 
6. 유형 : 전도
7. 기인물 : 보관함
8. 현장 불합리사항
- 스토퍼 미체결
9. 위반항목
- [확인 필요]"""


def make_interaction(assistant, **extra):
    return SimpleNamespace(
        client=SimpleNamespace(safety=assistant), user=SimpleNamespace(id=1), guild_id=None,
        response=SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock()
        ),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock(), **extra,
    )


class WorkflowTests(ProgressBase):
    """Editing, back-dated memos, blanks, improvements, search and the Excel file."""

    async def test_memo_for_an_earlier_day(self):
        await self.send(self.at(21), REPLY)
        second = ENTRY.replace("1번", "2번").replace("7F", "9F")
        chunks = await self.send(self.at(22), second, "어제 9F 대차 보양 터짐")
        self.assertIn("12/21(월) 업무일지에 저장", chunks[-1])
        self.assertIn("12/21(월) 2/3건 · 그 주 2/15건", chunks[-1])
        [question], when = self.assistant.ask.await_args.args
        self.assertEqual(when.strftime("%m%d"), "1221")
        self.assertEqual(question["content"][0]["text"], "9F 대차 보양 터짐")
        self.assertIn("새 건은 2번부터", question["content"][1]["text"])
        self.assertIn("점검내용: 7F", question["content"][1]["text"])
        self.assertEqual(self.assistant.day_entries(1, "2026-12-22"), [])
        self.assertEqual(self.assistant.history(1, "2026-12-22"), [])

    def test_date_prefix(self):
        now = self.at(22)
        for text, expected in (
            ("어제 7F 대차", ("2026-12-21", "7F 대차")), ("12/20 7F 대차", ("2026-12-20", "7F 대차")),
            ("12월 20일: 7F 대차", ("2026-12-20", "7F 대차")), ("오늘 7F 대차", (None, "7F 대차")),
            ("7/8열 대차", (None, "7/8열 대차")), ("P4L 7F F/56열 대차", (None, "P4L 7F F/56열 대차")),
            ("22/6 구역 대차", (None, "22/6 구역 대차")),
            ("[캡처 1장]\n어제 것", ("2026-12-21", "[캡처 1장]\n것")), ("[캡처 1장]", (None, "[캡처 1장]")),
        ):
            day, rest = split_date(text, now)
            self.assertEqual((day and day.isoformat(), rest), expected, text)
        for text in ("어제", "12/25 7F 대차 보양 터짐"):  # 25일은 미래이므로 작년으로 읽혀 보관 기간을 넘는다.
            with self.assertRaises(SafetyError):
                split_date(text, now)

    async def test_code_checks_names_and_protective_gear(self):
        gear = ENTRY.replace("7F", "안전모 미착용 7F")
        named = gear.replace("1번", "2번").replace("7F", "8F").replace("지도 및 조언", "홍길동에게 지도 및 조언")
        form = FULL_FORM.replace("- 확인자 : [확인 필요]", "- 확인자 : 홍길동 반장")
        chunks = await self.send(self.at(21), f"{gear}\n\n{named}\n```\n{form}\n```")
        self.assertIn("2번 일지에 사람 이름으로 보이는 '홍길동'", chunks[-1])
        self.assertIn("보호구 지적으로 보이는 건이 2개", chunks[-1])
        self.assertEqual(names_in(FULL_FORM), set())
        self.assertIsNone(safety.PROTECTIVE_GEAR_RE.search("안전대 부착설비 미설치"))

    async def test_fill_blanks_of_a_form(self):
        self.assertEqual(
            missing_fields(FULL_FORM), ["number", "violation", "samsung", "violator", "checker", "leader"]
        )
        filled = fill_form(FULL_FORM, {
            "number": "12", "violation": "전도 방지 미흡\n- 고정 \\1 불량", "samsung": "김OO 010-1234-5678", "violator": "",
        })
        self.assertIn("1226-안전 12\n1. 작성자", filled)
        self.assertTrue(filled.endswith("9. 위반항목\n- 전도 방지 미흡\n- 고정 \\1 불량"))
        self.assertIn("- 삼성물산 : 김OO\n- 위반자 : \n", filled)
        self.assertEqual(missing_fields(filled), ["violator", "checker", "leader"])
        self.assertEqual(missing_fields(FULL_FORM.replace("- [확인 필요]", "- ")), missing_fields(FULL_FORM))

        client = SimpleNamespace(safety=self.assistant)
        content = f"📨 **1번 카톡 양식**\n```\n{FULL_FORM}\n```"
        interaction = make_interaction(self.assistant, message=SimpleNamespace(content=content))
        await SafetyReplyView(client).fill_blanks.callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, FormFillModal)
        self.assertEqual(len(modal.to_dict()["components"]), 5)
        modal.inputs["number"]._value = "7"
        await modal.on_submit(interaction)
        self.assertIn("1226-안전 7", interaction.response.edit_message.await_args.kwargs["content"])
        self.assertIn("팀리더", interaction.followup.send.await_args.args[0])

    async def test_edit_an_entry(self):
        with patch("safety.today_kst", return_value=self.at(21)):
            await self.send(self.at(21), ENTRY.replace("조치결과", "조치결과(초안)"))
            client = SimpleNamespace(safety=self.assistant)
            select = EntryEditSelect(client, self.assistant.day_entries(1, "2026-12-21"))
            select._values = ["2026-12-21:1"]
            interaction = make_interaction(self.assistant)
            with patch.object(EntryEditSelect, "values", ["2026-12-21:1"]):
                await select.callback(interaction)
            modal = interaction.response.send_modal.await_args.args[0]
            self.assertIsInstance(modal, EntryEditModal)
            self.assertEqual(len(modal.to_dict()["components"]), 5)
            for item, value in ((modal.entry_title, "대차"), (modal.inspection, "8F 충돌 위험 확인 010-1234-5678"),
                                (modal.contractor, "CHENC"), (modal.action_text, "관리자에게 지도 및 조언")):
                item._value = value
            await modal.on_submit(interaction)
            row = self.assistant.entry(1, "2026-12-21", 1)
            self.assertEqual((row["title"], row["contractor"], row["draft"]), ("대차", "CHENC", 0))
            self.assertEqual(row["hazard"], "충돌")
            self.assertNotIn("5678", row["inspection"])
            # 오늘 건은 AI도 고친 내용을 알게 된다.
            self.assertIn("8F", self.assistant.history(1, "2026-12-21")[-1]["content"])

            modal.inspection._value = "8F 스프링쿨러 커버 미설치 확인"
            await modal.on_submit(interaction)
            self.assertIn("저장하지 않았습니다. 스프링쿨러", interaction.followup.send.await_args.args[0])
            self.assertEqual(self.assistant.entry(1, "2026-12-21", 1)["inspection"], row["inspection"])

            modal.inspection._value = " "
            await modal.on_submit(interaction)
            self.assertIsNone(self.assistant.entry(1, "2026-12-21", 1))

    async def test_improvement_is_recorded_only_when_chosen(self):
        await self.send(self.at(21), f"{ENTRY}\n\n{ENTRY.replace('1번', '2번').replace('7F', '9F')}")
        client = SimpleNamespace(safety=self.assistant)
        self.assertEqual(len(self.assistant.unimproved(1)), 2)
        select = ImproveSelect(client, self.assistant.unimproved(1))
        interaction = make_interaction(self.assistant)
        with patch.object(ImproveSelect, "values", ["2026-12-21:1"]):
            await select.callback(interaction)
            await select.callback(interaction)
        rows = self.assistant.day_entries(1, "2026-12-21")
        self.assertEqual([row["action"] for row in rows], ["개선 상태 확인 및 지도 및 조언", "지도 및 조언"])
        self.assertEqual([row["number"] for row in self.assistant.unimproved(1)], [2])
        self.assertTrue(ImproveView(client, 1).to_components())
        await JournalMenuButton("improve").callback(interaction)
        self.assertIsInstance(interaction.edit_original_response.await_args.kwargs["view"], ImproveView)

    async def test_search(self):
        await self.send(self.at(21), f"{ENTRY}\n\n{ENTRY.replace('1번', '2번').replace('OO이엔지', 'CHENC').replace('7F', '9F')}")
        self.assertEqual([r["number"] for r in self.assistant.search(1, ["chenc", "충돌"])], [2])
        self.assertEqual(self.assistant.search(2, ["충돌"]), [])
        self.assertEqual(search_words("검색 CHENC 전도"), ["CHENC", "전도"])
        self.assertIsNone(search_words("검색대 앞 통로 전도 위험"))
        client = SimpleNamespace(safety=self.assistant)
        for words in (["충돌"], ["없는말"]):
            self.assertTrue(SearchView(client, 1, words).to_components())

    async def test_excel_file_and_friday_backup(self):

        from openpyxl import load_workbook

        self.assertIsNone(self.assistant.workbook(1, self.at(25)))
        await self.send(self.at(14), REPLY)
        await self.send(self.at(21), ENTRY.replace("OO이엔지", "=1+1"))
        file = self.assistant.workbook(1, self.at(25))
        book = load_workbook(io.BytesIO(file.fp.read()))
        self.assertEqual(book.sheetnames, ["이번 주", "전체"])
        self.assertEqual((book["이번 주"].max_row, book["전체"].max_row), (2, 3))
        cell = book["이번 주"]["H2"]
        self.assertEqual((cell.value, cell.data_type), ("=1+1", "s"))
        self.assertEqual(self.assistant.due_backups(self.at(24, 17)), [])
        self.assertEqual(self.assistant.due_backups(self.at(25, 17)), [1])
        self.assertEqual(self.assistant.due_backups(self.at(25, 18)), [])


class ContactTests(ProgressBase):
    FORM = f"{ENTRY}\n\n```\n{FULL_FORM}\n```\n📋 현장 부적합 1/3건"

    async def fill(self, content, values):
        client = SimpleNamespace(safety=self.assistant)
        interaction = make_interaction(self.assistant, message=SimpleNamespace(content=content))
        await SafetyReplyView(client).fill_blanks.callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        for key, item in modal.inputs.items():
            item._value = values.get(key, item.default or "")
        with patch("safety.today_kst", return_value=self.at(21)):
            await modal.on_submit(interaction)
        return modal, interaction

    async def test_names_are_remembered_and_filled_next_time(self):
        chunks = await self.send(self.at(21), self.FORM, "CHENC 메모")
        self.assertNotIn("자동으로 넣었습니다", chunks[-1])
        _, interaction = await self.fill(chunks[1], {"samsung": "김하나 010-1234-5678", "violator": "박둘"})
        self.assertIn("기억했습니다(삼성물산 담당자)", interaction.followup.send.await_args.args[0])
        self.assertEqual(self.assistant.contacts(1)["chenc"]["values"], {"samsung": "김하나"})

        other_name = self.FORM.replace("협력사명 : CHENC", "협력사명 : (주) Chenc")
        chunks = await self.send(self.at(22), other_name, "chenc 다른 메모")
        self.assertIn("- 삼성물산 : 김하나", chunks[1])
        self.assertIn("- 위반자 : \n", chunks[1])
        self.assertIn("1번 카톡 양식에", chunks[-1])
        self.assertIn("삼성물산 담당자 김하나", chunks[-1])
        # 저장된 이름은 힌트로 보내지 않는다.
        sent = self.assistant.ask.await_args.args[0][-1]["content"]
        self.assertIn("삼성물산 담당자", sent[-1]["text"])
        self.assertNotIn("김하나", str(sent))

        # 다른 업체와 다른 사용자에게는 넣지 않는다.
        chunks = await self.send(self.at(22), self.FORM.replace("CHENC", "한국D"), "한국D 메모")
        self.assertNotIn("김하나", chunks[1])
        self.assertEqual(self.assistant.contacts(2), {})

    async def test_wrong_name_can_be_corrected(self):
        self.assistant.save_contacts(1, "CHENC", {"samsung": "김하나", "checker": "이셋", "leader": "최넷"})
        chunks = await self.send(self.at(21), self.FORM)
        modal, _ = await self.fill(chunks[1], {"samsung": "정다섯"})
        self.assertEqual(list(modal.inputs), ["number", "violation", "violator", "samsung", "checker"])
        self.assertEqual(modal.inputs["samsung"].default, "김하나")
        self.assertEqual(self.assistant.contacts(1)["chenc"]["values"]["samsung"], "정다섯")
        self.assertEqual(self.assistant.contacts(1)["chenc"]["values"]["leader"], "최넷")

    async def test_only_typed_names_are_learned_from_answers(self):
        answer = self.FORM.replace("- 삼성물산 : [확인 필요]", "- 삼성물산 : 김하나").replace("5. 팀리더 : ", "5. 팀리더 : 최넷")
        await self.send(self.at(21), answer, "CHENC 메모, 삼성물산 김하나")
        self.assertEqual(self.assistant.contacts(1)["chenc"]["values"], {"samsung": "김하나"})
        unknown = answer.replace("협력사명 : CHENC", "협력사명 : [확인 필요]")
        await self.send(self.at(21), unknown, "김하나")
        self.assertEqual(len(self.assistant.contacts(1)), 1)

    async def test_contacts_screen_edits_deletes_and_expires(self):
        with patch("safety.today_kst", return_value=self.at(21)):
            self.assistant.save_contacts(1, "CHENC", {"samsung": "김하나", "leader": "최넷"})
        client = SimpleNamespace(safety=self.assistant)
        self.assertTrue(safety.ContactsView(client, 1).to_components())
        self.assertTrue(safety.ContactsView(client, 2).to_components())
        interaction = make_interaction(self.assistant)
        with patch.object(safety.ContactSelect, "values", ["chenc"]):
            await safety.ContactSelect(client, self.assistant.contacts(1)).callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        for key, value in {"samsung": "정다섯", "checker": "", "leader": ""}.items():
            modal.inputs[key]._value = value
        with patch("safety.today_kst", return_value=self.at(21)):
            await modal.on_submit(interaction)
        self.assertEqual(self.assistant.contacts(1)["chenc"]["values"], {"samsung": "정다섯"})

        await JournalMenuButton("forget").callback(interaction)
        self.assertEqual(len(self.assistant.contacts(1)), 1)
        await interaction.response.send_message.await_args.kwargs["view"].confirm.callback(interaction)
        self.assertEqual(self.assistant.contacts(1), {})

        with patch("safety.today_kst", return_value=self.at(21)):
            self.assistant.save_contacts(1, "CHENC", {"samsung": "김하나"})
        with patch("safety.today_kst", return_value=datetime(2027, 4, 1, tzinfo=KST)):
            self.assistant.purge_old()
        self.assertEqual(self.assistant.contacts(1), {})


class FakeDM:
    """A DM channel that keeps the messages the bot sent."""

    def __init__(self, bot_id=99, pinnable=True):
        self.bot_id, self.pinnable, self.messages, self.fail = bot_id, pinnable, [], None

    async def send(self, content=None, *, file=None, view=None, **_):
        message = SimpleNamespace(
            id=len(self.messages) + 1, content=content, author=SimpleNamespace(id=self.bot_id), pinned=False,
            attachments=[self.stored(file)] if file else [],
        )

        async def pin():
            if not self.pinnable:
                raise discord.HTTPException(SimpleNamespace(status=400, reason=""), "no")
            message.pinned = True

        message.pin = pin
        self.messages.append(message)
        return message

    @staticmethod
    def stored(file):
        return make_attachment(file.filename, data=file.fp.read())

    async def listing(self, messages):
        if self.fail:
            raise self.fail
        for message in messages:
            yield message

    def pins(self, limit):
        return self.listing([m for m in reversed(self.messages) if m.pinned])

    def history(self, limit):
        return self.listing(list(reversed(self.messages)))

    def get_partial_message(self, message_id):
        async def edit(content, attachments):
            message = next((m for m in self.messages if m.id == message_id), None)
            if message is None:
                raise discord.NotFound(SimpleNamespace(status=404, reason=""), "gone")
            message.attachments = [self.stored(item) for item in attachments]
        return SimpleNamespace(edit=edit)

    def backups(self):
        return [m for m in self.messages if m.attachments]


class BackupBase(unittest.IsolatedAsyncioTestCase):
    def start(self, dm, bot_id=99):
        """A bot whose database was just created, as after the host wiped it."""
        client = ShuffleBot()
        database = Database(Path(":memory:"))
        self.addCleanup(database.connection.close)
        client.database, client.safety = database, SafetyAssistant(database.connection, None)
        client._connection.user = SimpleNamespace(id=bot_id)
        client.get_user = lambda user_id: SimpleNamespace(dm_channel=dm)
        return client

    def fill(self, client):
        day = safety.today_kst().strftime("%Y-%m-%d")
        client.safety.save_entries(1, day, ENTRY)
        client.safety.save_turn(1, day, "메모", ENTRY)
        client.safety.save_contacts(1, "CHENC", {"samsung": "김하나"})
        client.safety.set_model("haiku")


class BackupTests(BackupBase):
    async def test_wiped_database_is_restored_and_never_overwrites_the_backup(self):
        for pinnable in (True, False):
            with self.subTest(pinnable=pinnable):
                dm = FakeDM(pinnable=pinnable)
                first = self.start(dm)
                await first.sync_backup(1)
                self.assertEqual(dm.messages, [])  # 기록이 없으면 아무것도 보내지 않는다.
                self.fill(first)
                await first.sync_backup(1)
                await first.sync_backup(1)
                self.assertEqual(len(dm.messages), 1)
                expected = first.safety.export_user(1)

                second = self.start(dm)
                dm.fail = discord.HTTPException(SimpleNamespace(status=500, reason=""), "down")
                before = dm.messages[0].attachments
                await second.sync_backup(1)
                self.assertIs(dm.messages[0].attachments, before)
                dm.fail = None
                await second.sync_backup(1)
                self.assertEqual(second.safety.export_user(1), expected)
                self.assertIn("1일치 1건", dm.messages[-1].content)
                self.assertEqual(len(dm.backups()), 1)

                # 지운 내용도 보관 파일에 반영된다.
                await second.safety.reset(1)
                await second.sync_backup(1)
                third = self.start(dm)
                await third.sync_backup(1)
                self.assertEqual(third.safety.export_user(1)["entries"], [])
                self.assertEqual(len(dm.backups()), 1)

    async def test_deleted_backup_is_sent_again(self):
        dm = FakeDM()
        client = self.start(dm)
        self.fill(client)
        await client.sync_backup(1)
        dm.messages.clear()
        client.safety.save_contacts(1, "CHENC", {"leader": "최넷"})
        await client.sync_backup(1)
        self.assertEqual(len(dm.backups()), 1)

    async def test_unreachable_user_is_logged_once_and_tried_again_later(self):
        dm = FakeDM()
        client = self.start(dm)
        self.fill(client)
        send = dm.send
        error = discord.Forbidden(SimpleNamespace(status=403, reason=""), {"code": 50278, "message": "no mutual guilds"})
        dm.send = AsyncMock(side_effect=error)
        with self.assertLogs("shuffle-bot", "WARNING") as logs:
            for _ in range(5):
                await client.sync_backup(1)
            self.assertEqual(dm.send.await_count, 1)  # 10초마다 다시 보내지 않는다.
            await client.sync_backup(1, dm, save=False)
            await client.sync_backup(1, dm)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("사용자 1): 봇과 같은 서버에 없습니다", logs.output[0])
        # 서버에 들어온 뒤에는 재시작하지 않아도 보관한다.
        dm.send = send
        await client.sync_backup(1)
        self.assertEqual(dm.backups(), [])
        client.backup_unreachable[1] = time.monotonic() - 1
        await client.sync_backup(1)
        self.assertEqual(len(dm.backups()), 1)
        self.assertEqual(client.backup_unreachable, {})

    async def test_file_can_be_moved_to_a_new_bot(self):
        old_dm, new_dm = FakeDM(), FakeDM(bot_id=100)
        old = self.start(old_dm)
        self.fill(old)
        await old.sync_backup(1)
        raw = old_dm.messages[0].attachments[0]

        new = self.start(new_dm, bot_id=100)
        new.safety.answer = AsyncMock()
        message = make_message(attachments=[raw])
        message.channel = new_dm
        await new.handle_safety_dm(message)
        self.assertEqual(new.safety.export_user(1)["entries"], old.safety.export_user(1)["entries"])
        self.assertEqual(new.safety.model_key(), safety.DEFAULT_MODEL)  # 받은 파일로는 모두의 설정을 바꾸지 않는다.
        self.assertEqual(len(new_dm.backups()), 1)
        await new.handle_safety_dm(message)
        self.assertIn("덮어쓰지 않습니다", new_dm.messages[-1].content)
        for data in (b"{", b"[]", b'{"format": "safety-journal-1", "entries": [{"day": 1}]}'):
            message.attachments = [make_attachment("x.json", data=data)]
            await new.handle_safety_dm(message)
            self.assertIn("손상", new_dm.messages[-1].content)
        new.safety.answer.assert_not_awaited()

    async def test_numbers_continue_when_the_first_dm_arrives_after_a_wipe(self):
        dm = FakeDM()
        first = self.start(dm)
        self.fill(first)
        await first.sync_backup(1)
        second = self.start(dm)
        seen = []
        second.safety.answer = AsyncMock(
            side_effect=lambda message: seen.append(len(second.safety.export_user(1)["messages"])) or ["답"]
        )
        message = make_message("다음 메모")
        typing = message.channel.typing
        message.channel, dm.typing = dm, typing
        await second.handle_safety_dm(message)
        self.assertEqual(seen, [2])


class OtherKindTests(ProgressBase):
    async def test_other_findings_are_kept_apart(self):
        other = ENTRY.replace("1번 (현장 부적합 사항) 대차 보양", "1번 (기타점검) 그라인더 커버").replace("7F", "9F")
        main = ENTRY.replace("1번", "2번")
        form = "```\n[부적합 현황공유] {}\n```"
        chunks = await self.send(self.at(21), f"{other}\n\n{form.format('기타')}\n\n{main}\n\n{form.format('본건')}")
        self.assertTrue(chunks[0].startswith("### 2. 대차 보양\n-# 현장 부적합"))
        self.assertNotIn("그라인더", chunks[0])
        self.assertTrue(chunks[1].startswith("### 1. 그라인더 커버\n-# 📦 기타점검"))
        self.assertTrue(all(map(safety.is_copyable, chunks[:4])))
        self.assertTrue(copy_parts(chunks[1])[0].startswith("점검내용: 9F"))
        self.assertIn("본건", chunks[2])
        self.assertIn("기타", chunks[3])
        self.assertIn("1번은 기타점검이라 3건에 안 들어갑니다. 현장 부적합이 2건 더 필요합니다.", chunks[-1])
        self.assertIn("오늘 1/3건", chunks[-1])

        client = SimpleNamespace(safety=self.assistant)
        view = JournalDayView(client, 1, "2026-12-21")
        self.assertTrue(view.to_components())
        texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        self.assertIn("현장 부적합 **1**건", texts[0])
        self.assertTrue(any(t.startswith("### 📦 기타점검 1건") for t in texts))
        for action, included, excluded in (("all", "7F", "9F"), ("each", "7F", "9F"), ("other", "9F", "7F")):
            interaction = make_interaction(self.assistant)
            await JournalButton(action, "2026-12-21").callback(interaction)
            sent = "\n".join(call.args[0] for call in interaction.followup.send.await_args_list)
            self.assertIn(included, sent)
            self.assertNotIn(excluded, sent)

        data = safety.pdf_data(self.assistant.all_entries(1), "전체")
        self.assertEqual([len(day["entries"]) for day in data["days"]], [1, 1])
        self.assertTrue(data["days"][-1]["label"].startswith("기타점검"))
        self.assertTrue((await safety.render_pdf(data)).startswith(b"%PDF"))
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(self.assistant.workbook(1, self.at(21)).fp.read()))
        self.assertEqual([(sheet.title, sheet.max_row) for sheet in book], [("이번 주", 2), ("전체", 2), ("기타점검", 2)])

    async def test_day_with_only_other_findings_and_a_full_day(self):
        other = ENTRY.replace("현장 부적합 사항", "기타점검")
        await self.send(self.at(21), other)
        client = SimpleNamespace(safety=self.assistant)
        view = JournalDayView(client, 1, "2026-12-21")
        self.assertTrue(view.to_components())
        actions = {i.action for i in view.walk_children() if isinstance(i, JournalButton)}
        self.assertEqual(actions, {"pdf", "list", "delete", "other", "short"})
        long = "가" * 400
        many = "\n\n".join(
            ENTRY.replace("1번", f"{n}번").replace("7F", f"{n}F {long}").replace("현장 부적합 사항", kind)
            for n, kind in enumerate(["현장 부적합 사항"] * 10 + ["기타점검"] * 7, 1)
        )
        await self.send(self.at(22), many)
        view = JournalDayView(client, 1, "2026-12-22")
        self.assertLess(sum(len(i.content) for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)), 4000)
        self.assertLessEqual(view.total_children_count, 40)


class FindTests(ProgressBase):
    def setUp(self):
        super().setUp()
        self.client = SimpleNamespace(safety=self.assistant, can_use_safety=lambda user_id: True)

    async def submit(self, modal, **values):
        interaction = make_interaction(self.assistant)
        for name, value in values.items():
            item = getattr(modal, name)
            if isinstance(item, discord.ui.Select):
                item._values = [value]
            else:
                item._value = value
        for name in ("location", "contractor", "violation"):
            item = getattr(modal, name, None)
            if item is not None and name not in values:
                item._value = item.default or ""
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch.object(discord.ui.Select, "values", property(lambda item: item._values)):
            await modal.on_submit(interaction)
        return interaction, [call.args[0] for call in interaction.followup.send.await_args_list if call.args]

    def test_every_check_makes_a_valid_entry(self):
        for key, work in safety.WORKS.items():
            self.assertEqual(len(safety.open_checks(key)), 5)
            for check in safety.open_checks(key):
                with self.subTest(check=check.violation):
                    self.assertIn(check.hazard, safety.HAZARD_TYPES)
                    self.assertEqual(bool(safety.PROTECTIVE_GEAR_RE.search(check.violation)), key == "gear")
                    answer = safety.write_entry(1, "2026-12-21", check, "P4L 7F", "CHENC", "manager")
                    self.assertEqual(review_output(answer), answer)  # 고칠 것도 경고할 것도 없다.
                    entry = safety.parse_entries(answer)[1]
                    self.assertEqual(entry["kind"], "현장 부적합")
                    self.assertTrue(entry["inspection"].endswith("위험 확인"))
                    self.assertRegex(entry["action"], r"위험이 있어 .+도록 지도 및 조언$")
                    self.assertNotIn("방법", entry["action"])
                    second = safety.write_entry(2, "2026-12-21", check, "P4L 7F", "CHENC", "manager")
                    self.assertEqual(review_output(second), second)
                    self.assertIn("위험성을 설명하고", safety.parse_entries(second)[2]["action"])
                    self.assertLessEqual(len(entry["action"]), 90)
                    self.assertEqual(
                        set(missing_fields(copy_parts(split_reply(answer)[1])[0])), set(safety.FORM_FIELDS)
                    )
            self.assertTrue(safety.FindView(self.client, 1, [key]).to_components())
        self.assertEqual(safety.with_particle("파손"), "파손으로")
        self.assertEqual(safety.with_particle("미체결"), "미체결로")
        self.assertEqual(safety.with_particle("방치"), "방치로")

    async def test_pick_and_write_without_ai(self):
        self.assistant.ask = AsyncMock(side_effect=AssertionError("AI를 부르면 안 된다"))
        self.assistant.save_contacts(1, "CHENC", {"samsung": "김하나"})
        interaction = make_interaction(self.assistant)
        with patch.object(safety.CheckSelect, "values", ["load:0"]):
            await safety.CheckSelect(self.client, ["load"]).callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertEqual(len(modal.children), 4)
        _, sent = await self.submit(
            modal, location="P4L 7F F/56열", contractor="CHENC", violation="보관함 스토퍼 4EA 미체결", action="manager_ok"
        )
        self.assertIn("**점검내용**: P4L 7F F/56열 보관함 스토퍼 4EA 미체결로 인한 전도 위험 확인", sent[0])
        self.assertIn(
            "**조치결과**: 개선 상태 확인 및 CHENC 관리자에게 보관함 스토퍼 4EA 미체결에 따른 전도 위험이 있어 "
            "스토퍼를 모두 체결한 뒤 보관하도록 지도 및 조언", sent[0],
        )
        self.assertIn("- 삼성물산 : 김하나", sent[1])
        self.assertIn("1221-안전", sent[1])
        self.assertIn("오늘 1/3건", sent[-1])
        row = self.assistant.day_entries(1, "2026-12-21")[0]
        self.assertEqual((row["improved"], row["draft"]), (1, 0))

        # 직접 작성, 초안, 번호 이어짐, 기타점검 분류
        modal = safety.FindingModal(self.client, 1)
        self.assertEqual(len(modal.children), 5)
        self.assertTrue(modal.to_dict())
        _, sent = await self.submit(modal, location="8F", violation="그라인더 덮개 미설치", hazard="베임", action="draft")
        self.assertTrue(sent[0].startswith("### 2. 그라인더"))
        self.assertIn("📦 기타점검", sent[0])
        self.assertIn("조치결과(초안)", sent[0])
        modal = safety.FindingModal(self.client, 1)
        _, sent = await self.submit(modal, location="8F", violation="정리정돈 미흡", hazard="전도", action="worker")
        self.assertIn("일지 작성 불가", sent[0])
        self.assertEqual(len(self.assistant.day_entries(1, "2026-12-21")), 2)

    async def test_fixed_place_lasts_one_day_and_reaches_the_ai(self):
        interaction, _ = await self.submit(safety.PlaceModal(self.client, 1), location="P4L 7F F/56열", contractor="CHENC")
        self.assertIsInstance(interaction.edit_original_response.await_args.kwargs["view"], safety.FindView)
        with patch("safety.today_kst", return_value=self.at(21)):
            self.assertEqual(safety.FindingModal(self.client, 1).location.default, "P4L 7F F/56열")
            data = self.assistant.export_user(1)
            self.assistant.set_place(1, "", "")
            self.assistant.import_user(1, data)
            self.assertEqual(self.assistant.place(1)["contractor"], "CHENC")
        chunks = await self.send(self.at(21), REPLY, "스토퍼 안 채움")
        sent = self.assistant.ask.await_args.args[0][-1]["content"]
        self.assertIn("고정한 위치: P4L 7F F/56열, 업체: CHENC", str(sent))
        self.assertIn("고정한 값(P4L 7F F/56열 · CHENC)", chunks[-1])
        chunks = await self.send(self.at(22), REPLY, "스토퍼 안 채움")
        self.assertNotIn("고정한", str(self.assistant.ask.await_args.args[0][-1]["content"]))
        self.assertNotIn("고정한 값", chunks[-1])

    async def test_find_words_and_todays_work(self):
        self.assertEqual(safety.find_works("PVC 용접하고 자재 반입"), ["pipe", "fire", "load"])
        for text in ("찾기", "오늘 작업: 덕트 설치, 용접", "오늘작업 : 청소"):
            self.assertIsInstance(safety.requested_find(self.client, 1, text), safety.FindView, text)
        for text in ("오늘 작업자가 용접 중 소화기 없음", "7F 스토퍼 미체결", "점검 결과 스토퍼 없음"):
            self.assertIsNone(safety.requested_find(self.client, 1, text), text)
        view = safety.FindView(self.client, 1, list(safety.WORKS)[:4])
        texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        self.assertLess(sum(map(len, texts)), 4000)
        self.assertTrue(view.to_components())
        self.assertIsNone(safety.get_check("없음:0"))
        self.assertIsNone(safety.get_check("load:9"))

        for action, kind in (("today", safety.TodayWorkModal), ("write", safety.FindingModal), ("place", safety.PlaceModal)):
            interaction = make_interaction(self.assistant)
            interaction.client = self.client
            await JournalMenuButton(action).callback(interaction)
            self.assertIsInstance(interaction.response.send_modal.await_args.args[0], kind)
        interaction.client = SimpleNamespace(safety=self.assistant, can_use_safety=lambda user_id: False)
        interaction.response.send_modal.reset_mock()
        await JournalMenuButton("write").callback(interaction)
        interaction.response.send_modal.assert_not_awaited()
        custom_ids = {i.custom_id for i in JournalRestoreView(self.client).walk_children() if isinstance(i, discord.ui.Select)}
        self.assertLessEqual({"safety:v1:work", "safety:v1:check"}, custom_ids)


class PracticeTests(ProgressBase):
    async def test_examples_are_marked_and_never_stored(self):
        client = SimpleNamespace(safety=self.assistant, can_use_safety=lambda user_id: True)
        for key, work in safety.WORKS.items():
            for check in work.checks:
                card = safety.practice_card(1, check)
                for field in ("점검내용", "조치결과"):
                    self.assertIn(f"**{field}**: {safety.PRACTICE_MARK}", card)
                self.assertNotIn("```", card)
            view = safety.PracticeView(key)
            self.assertTrue(view.to_components())
            texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
            self.assertEqual(sum(safety.PRACTICE_MARK in text for text in texts), 3)
            self.assertLess(sum(map(len, texts)), 4000)
        self.assertIsInstance(safety.requested_find(client, 1, "연습"), safety.PracticeView)

        interaction = make_interaction(self.assistant)
        interaction.client = client
        await JournalMenuButton("practice").callback(interaction)
        self.assertIsInstance(interaction.followup.send.await_args.kwargs["view"], safety.PracticeView)
        await JournalMenuButton("again").callback(interaction)
        with patch.object(safety.PracticeSelect, "values", ["fire"]):
            await safety.PracticeSelect(client).callback(interaction)
        self.assertEqual(interaction.edit_original_response.await_count, 2)
        self.assertEqual(self.assistant.all_entries(1), [])

        with self.assertRaisesRegex(SafetyError, "연습용"):
            await self.send(self.at(21), REPLY, card)
        self.assertEqual(self.assistant.all_entries(1), [])


SCAN_FORM = (
    "[부적합 현황공유] 1218-안전 12\n1. 작성자 : JK 홍길동\n2. 협력사명 : CHENC\n3. 위치 : P4L 7F\n"
    "- 확인자 : 김OO 010-1234-5678\n8. 현장 불합리사항\n- 보관함 스토퍼 미체결\n9. 위반항목\n- 스토퍼 미체결"
)


class ScanTests(FakeApi, ProgressBase):
    TODAY = date(2026, 12, 21)

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"})
        env.start()
        self.addCleanup(env.stop)

    def scan(self, text, site=""):
        return safety.scan_text(text, self.TODAY, safety.PRACTICE_MARK, site)

    def view(self, scan):
        self.client = SimpleNamespace(safety=self.assistant, can_use_safety=lambda user_id: True)
        with patch("safety.today_kst", return_value=self.at(21)):
            view = safety.ScanView(self.client, 1, scan)
            self.assertTrue(view.to_components())
        view.message = SimpleNamespace(edit=AsyncMock())
        return view

    def test_forms_are_found_in_chats(self):
        chat = (
            "--------------- 2026년 12월 18일 금요일 ---------------\n"
            f"[JK 홍길동] [오전 9:12] {SCAN_FORM}\n[김반장] [오전 9:13] 네 확인했습니다 01012345678\n"
            f"[JK 홍길동] [오전 9:20] {SCAN_FORM}\n"
            "2026년 12월 19일 오후 1:02, 김반장 : 7F 개구부 덮개 없음\n"
            f"{SCAN_FORM.replace('1218', '1231').replace('홍길동', '이영희')}\n\n그냥 메모"
        )
        scan = self.scan(chat)
        self.assertEqual(len(scan.items), 2)  # 같은 양식은 한 번만
        first = next(item for item in scan.items if "홍길동" in item.author)
        self.assertEqual((first.day, first.title, first.contractor), (date(2026, 12, 18), "보관함 스토퍼 미체결", "CHENC"))
        self.assertTrue(first.text.endswith("- 스토퍼 미체결"))
        self.assertNotIn("5678", first.text)
        self.assertEqual(scan.items[1].day, date(2025, 12, 31))  # 아직 오지 않은 날은 작년
        rest = safety.part_prompt(scan.parts[0])
        for private in ("김반장", "홍길동", "5678", "스토퍼"):
            self.assertNotIn(private, rest)
        self.assertIn("|7F 개구부 덮개 없음", rest)
        self.assertEqual([row.day for row in scan.parts[0]][1], date(2026, 12, 19))
        self.assertEqual(self.scan(f"{safety.PRACTICE_MARK} 예시\n{SCAN_FORM}\n{safety.PRACTICE_MARK}").parts, [])

    def test_encodings(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "cp949"):
            self.assertEqual(safety.decode("덮개 없음".encode(encoding)), "덮개 없음", encoding)
        self.assertIsNone(safety.decode(b"\xff\xff\x81"))

    def test_hundred_thousand_lines(self):
        line = "[김반장] [오전 9:13] 오늘 작업 전달사항입니다 확인 부탁드립니다\n"
        text = (line * 499 + SCAN_FORM.replace("P4L", "P%dL") + "\n") * 190
        text = text % tuple(range(190)) + "가" * 90_000
        started = time.monotonic()
        scan = self.scan(text)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(len(scan.items), 190)
        self.assertTrue(all(len(safety.part_prompt(part)) < 60_000 for part in scan.parts))
        self.assertEqual(sum("전달사항" in row.text for part in scan.parts for row in part), 499 * 190)
        self.assertEqual(sum(row.text.count("가") for part in scan.parts for row in part), 90_000)
        self.assertLess(scan.dollars(safety.AI_MODELS["haiku"].prices), 1)

    async def test_only_long_files_are_scanned(self):
        def message(data, size=None, extra=()):
            return make_message("", [make_attachment("m.txt", size=size or len(data), data=data), *extra])

        self.assertIsNone(await self.assistant.open_scan(message(b"memo")))
        self.assertIsNone(await self.assistant.open_scan(make_message("메모")))
        self.assertIsNone(await self.assistant.open_scan(message(SCAN_FORM.encode())))
        several = "\n\n".join(SCAN_FORM.replace("7F", f"{floor}F") for floor in range(3))
        self.assertEqual(len((await self.assistant.open_scan(message(several.encode()))).items), 3)
        long = (SCAN_FORM + "\n" + "P4L 글자\n" * 3000).encode("cp949")
        self.assertEqual(len((await self.assistant.open_scan(message(long))).items), 1)
        self.assertTrue(await self.assistant.open_scan(message(b"memo\n" * 99_999)))
        for bad in (message(b"memo\n" * 100_001), message(long, 10_000_001), message(long, extra=[make_attachment("a.png")])):
            with self.assertRaises(SafetyError):
                await self.assistant.open_scan(bad)

    async def test_haiku_reads_the_rest_and_only_returns_lines(self):
        scan = self.scan("2026-12-18\n7F 개구부 덮개 없음\n점심 뭐 먹지\n8F 소화기 없음\n바로 비치함")
        numbers = {row.text: row.number for row in scan.parts[0]}
        a, b = numbers["7F 개구부 덮개 없음"], numbers["8F 소화기 없음"]
        reply = self.api_reply(f"{a}|개구부 덮개 없음\n{b}-{b + 1}|소화기 없음\n999|지어낸 것\n설명")
        await self.serve_api(200, reply)
        progress = AsyncMock()
        self.assertEqual(await self.assistant.scan_rest(1, scan, progress), "")
        body = self.requests[0][1]
        self.assertEqual((body["model"], body["output_config"]), ("claude-haiku-5-5", {"effort": "low"}))
        self.assertNotIn("fallbacks", body)
        self.assertEqual({item.text for item in scan.items}, {"7F 개구부 덮개 없음", "8F 소화기 없음\n바로 비치함"})
        self.assertEqual({item.day for item in scan.items}, {date(2026, 12, 18)})
        self.assertEqual(scan.parts, [])
        progress.assert_awaited_once_with(1, 1)

    async def test_failed_parts_can_be_read_again(self):
        scan = self.scan("오늘 전달사항 있습니다\n" * 12_000)
        total = len(scan.parts)
        self.assertGreater(total, 4)
        self.assistant.call = AsyncMock(side_effect=["없음", SafetyError("몰렸습니다")] + ["없음"] * total)
        self.assertEqual(await self.assistant.scan_rest(1, scan, AsyncMock()), "몰렸습니다")
        self.assertEqual(len(scan.parts), 1)
        self.assertEqual(await self.assistant.scan_rest(1, scan, AsyncMock()), "")
        self.assertEqual(scan.parts, [])

        scan = self.scan("오늘 전달사항 있습니다\n" * 12_000)
        self.assistant.call = AsyncMock(side_effect=SafetyError("크레딧"))
        view = self.view(scan)
        await view.read_rest(make_interaction(self.assistant))
        self.assertLessEqual(self.assistant.call.await_count, 5)
        self.assertIn("크레딧", view.notice)
        self.assertEqual((view.busy, len(scan.parts)), ("", total))

    async def test_picked_items_go_to_their_own_day_with_haiku(self):
        other = SCAN_FORM.replace("홍길동", "이영희").replace("7F", "8F")
        old = SCAN_FORM.replace("1218", "0301")
        view = self.view(self.scan(f"{SCAN_FORM}\n\n{other}\n\n{old}\n\n" + "\n".join(
            SCAN_FORM.replace("7F", f"{n}F") for n in range(20, 40))))
        self.assertIn("이영희", view.scan.items[1].author)
        view.words = "이영희 12/18"
        self.assertEqual([index for index, _ in view.matches()], [1])
        view.words = ""

        self.assistant.ask = AsyncMock(return_value=REPLY)
        interaction = make_interaction(self.assistant)
        interaction.channel = SimpleNamespace(send=AsyncMock())
        interaction.data = {"values": ["1"]}
        with patch("safety.today_kst", return_value=self.at(21)):
            await view.pick(interaction)
            self.assertIn("건수 **+1**", view.notice)
        self.assertEqual(self.assistant.ask.await_args.args[2], "haiku")
        self.assertIn("8F", str(self.assistant.ask.await_args.args[0]))
        self.assertTrue(self.assistant.day_entries(1, "2026-12-18"))
        self.assertEqual(self.assistant.day_entries(1, "2026-12-21"), [])
        self.assertTrue(view.scan.items[1].done)
        self.assertGreater(interaction.channel.send.await_count, 1)

        view.busy = "처리 중"
        blocked = make_interaction(self.assistant)
        await view.read_rest(blocked)
        blocked.response.send_message.assert_awaited_once()
        view.busy = ""
        view.scan.items[0].rejected = "뜻이 모호함"
        await view.send_file(interaction)  # 실제로 PDF를 그린다.
        self.assertIn("23건", interaction.followup.send.await_args.args[0])
        pdf, plain = interaction.followup.send.await_args.kwargs["files"]
        self.assertTrue(pdf.fp.read().startswith(b"%PDF"))
        self.assertEqual((pdf.filename[-4:], plain.filename[-4:]), (".pdf", ".txt"))
        with patch("safety.render_pdf", AsyncMock(side_effect=SafetyError("PDF 오류"))):
            await view.send_file(interaction)
        self.assertEqual(len(interaction.followup.send.await_args.kwargs["files"]), 1)
        await view.on_timeout()
        self.assertTrue(view.to_components())

    async def test_own_site_comes_first(self):
        for text in ("P4L 7F", "p4l", "P4-L 3열", "P4L7F", "(P4L)"):
            self.assertTrue(safety_scan.site_pattern("P4L").search(text), text)
        for text in ("P4 7F", "P5L", "SP4L", "P4LX"):
            self.assertIsNone(safety_scan.site_pattern("P4L").search(text), text)
        scan = self.scan(f"{SCAN_FORM.replace('P4L', 'P3')}\n\n{SCAN_FORM.replace('1218', '1101')}\n\nP3 7F 덮개 없음", "P4L")
        self.assertEqual([item.here for item in scan.items], [True, False])  # 날짜가 옛날이라도 내 현장이 먼저다.
        found = safety.read_answer(scan.parts[0], f"{scan.parts[0][0].number}|덮개 없음", "P4L")
        self.assertEqual([item.here for item in found], [False])

        for caption, first in (("", "P3"), ("이거 정리해줘", "P3"), ("p4l", "P4L")):
            text = "\n\n".join([SCAN_FORM.replace("P4L", "P3").replace("1218", "1220"), SCAN_FORM, SCAN_FORM.replace("7F", "8F")])
            message = make_message(caption, [make_attachment("m.txt", size=9, data=text.encode())])
            with patch("safety.today_kst", return_value=self.at(21)):
                scan = await self.assistant.open_scan(message)
            self.assertEqual(len(scan.items), 3)
            self.assertIn(first, scan.items[0].text)

    async def test_sending_a_file_does_everything(self):
        memos = "\n\n".join(f"P4L {floor}F {thing} 없음" for floor in range(1, 6) for thing in ("소화기", "개구부덮개", "안전난간대"))
        old = "\n\n".join(SCAN_FORM.replace("1218", f"0{month}01").replace("보관함", f"보관함{'가나다라마'[month - 1]}")
                           for month in range(1, 6))
        scan = self.scan(f"{memos}\n{old}\n{SCAN_FORM}", "P4L")
        self.assertEqual(len(scan.items), 6)

        async def call(key, system, messages, effort):
            lines = messages[0]["content"].splitlines()
            if system == safety.JUDGE_PROMPT:
                return "\n".join(f"{line.split('|')[0]}|O" for line in lines)
            return "\n".join(f"{line.split('|')[0]}|{line.split()[1]}" for line in lines)

        async def ask(messages, now, key):
            text = messages[0]["content"][0]["text"]
            return ENTRY.replace("7F 충돌", re.sub(r"\W+", " ", text)[-60:] + " 충돌")

        self.assistant.call, self.assistant.ask = call, ask
        view, channel = self.view(scan), SimpleNamespace(send=AsyncMock())
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch("safety.render_pdf", AsyncMock(return_value=b"%PDF")) as render:
            await view.run(channel)
        sent = "".join(call.args[0] for call in channel.send.await_args_list)
        self.assertEqual(sent.count("**점검내용**"), 15)
        for expected in ("날짜 없음", "2026-01-01", "2026-12-18"):  # 옛날 것과 날짜 없는 것도 뽑는다.
            self.assertIn(expected, sent)
            self.assertIn(expected, str(render.await_args.args[0]))
        self.assertIn("**15건**", view.notice)
        self.assertIn("14건은 90일이 지났거나 날짜가 없어", view.notice)
        # 날짜를 오늘로 바꿔 넣지 않는다.
        self.assertEqual([row["day"] for row in self.assistant.all_entries(1)], ["2026-12-18"])
        self.assertEqual((scan.parts, view.busy), ([], ""))

    async def test_run_without_a_key_keeps_the_buttons(self):
        view, channel = self.view(self.scan(f"{SCAN_FORM}\n\nP4L 메모 있음")), SimpleNamespace(send=AsyncMock())
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            await view.run(channel)
        self.assertIn("AI 키", view.notice)
        self.assertEqual((view.busy, len(view.scan.parts)), ("", 1))
        channel.send.assert_not_awaited()

    def test_real_chat_shapes(self):
        form = (
            "2026. 12. 17. 오후 7:56, JK 박가나 조장 1111 2222 : {head} 1217 - 안전30\n1. 작성자 : JK 박가나\n"
            "2. 협력사명 : 한국(D)\n3. 위치 : {place}\n5. 팀리더 : 김OO\n6. 유형 : 추락\n"
            "8. 현장 불합리사항\n{problem}\n\n9.위반항목 \n2-16. 조도 미확보\n2-19. 대책 미준수\n"
        )
        heads = ("[ 부적합 현황공유 ]", "[부적합 현황공유]", "부적합 현황공유]", "[부적합 현황공유")
        chat = "2026년 12월 17일 목요일\n2026. 12. 17. 오후 2:42: JK 이다라 대원 3333 4444님이 들어왔습니다.\n메시지가 삭제되었습니다.\n" + "".join(
            form.format(head=head, place=f"P3L {floor}F", problem=f"-덮개 {floor}EA 미설치") for floor, head in enumerate(heads)
        )
        scan = self.scan(chat, "P4L")
        self.assertEqual((len(scan.items), scan.parts), (4, []))
        for item in scan.items:
            self.assertEqual((item.day, item.author), (date(2026, 12, 17), "JK 박가나"))
            self.assertTrue(item.title.startswith("덮개"))
            self.assertTrue(item.text.endswith("2-19. 대책 미준수"))

    async def test_other_sites_fill_what_is_missing(self):
        near = [SCAN_FORM.replace("7F", f"{floor}F") for floor in range(3)]
        far = [SCAN_FORM.replace("P4L", "P3").replace("7F", f"{floor}F") for floor in range(30)]
        view = self.view(self.scan("\n\n".join(far + near), "P4L"))
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 41)))

        async def ask(messages, now, key):
            return ENTRY.replace("7F", safety_scan.form_field(messages[0]["content"][0]["text"], "위치"))

        self.assistant.ask, channel = ask, SimpleNamespace(send=AsyncMock())
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch("safety.render_pdf", AsyncMock(return_value=b"%PDF")):
            await view.run(channel)
        self.assertIn("P4L 3건 + 모자라서 다른 현장 12건", view.notice)
        rows = self.assistant.all_entries(1)
        self.assertEqual((len(rows), sum("P4L" in row["inspection"] for row in rows)), (15, 3))

    async def test_collected_findings_are_remembered(self):
        def forms(floors, day=18, number=12):
            return "\n\n".join(
                SCAN_FORM.replace("7F", f"{floor}F").replace("1218-안전 12", f"12{day}-안전 {number}") for floor in floors
            )

        async def ask(messages, now, key):
            return ENTRY.replace("7F", safety_scan.form_field(messages[0]["content"][0]["text"], "위치"))

        self.assistant.ask = ask
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 41)))

        async def send(text, assistant=self.assistant):
            data = text.encode()
            channel = SimpleNamespace(send=AsyncMock())
            with patch("safety.today_kst", return_value=self.at(21)), \
                    patch("safety.render_pdf", AsyncMock(return_value=b"%PDF")):
                scan = await assistant.open_scan(make_message("", [make_attachment("m.txt", size=9, data=data)]))
                view = self.view(scan)
                await view.run(channel)
            text = "".join(call.args[0] for call in channel.send.await_args_list)
            return view, {int(floor) for floor in re.findall(r"점검내용.*?P4L (\d+)F", text)}

        _, first = await send(forms(range(20)))
        self.assertEqual(len(first), 15)
        # 날짜와 번호가 달라도 같은 내용이면 빼고, 안 했던 것만 뽑는다.
        view, second = await send(forms(range(30), day=19, number=99))
        self.assertEqual(second, set(range(30)) - first)
        self.assertIn("이미 취합한 **15건**은 제외", view.notice)
        self.assertEqual(len(self.assistant.all_entries(1)), 30)
        view, third = await send(forms(range(30)))
        self.assertEqual(third, set())
        self.assertIn("새로 취합할 것이 없습니다", view.notice)
        self.assertTrue(view.to_components())

        # DB가 지워져도 보관 파일로 기억을 되살리고, 옛 보관 파일도 읽는다.
        with patch("safety.today_kst", return_value=self.at(21)):
            data = self.assistant.export_user(1)
            self.assertEqual(len(data["collected"]), 30)
            self.assertNotIn("보관함 스토퍼 미체결", str(data["collected"]))
            self.assistant.import_user(7, data)
            self.assertEqual(self.assistant.collected(7), data["collected"])
            del data["collected"]
            self.assistant.import_user(8, data)
            with self.assertRaises(ValueError):
                self.assistant.import_user(9, {**data, "collected": ["x"]})

        # 기억이 없어도 업무일지에 같은 문구가 있으면 다시 넣지 않는다.
        for user in (1, 7, 8):
            self.assistant.forget_collected(user)
        _, again = await send(forms(range(30)))
        self.assertEqual((again, len(self.assistant.all_entries(1))), (set(), 30))
        self.assertEqual(len(self.assistant.collected(1)), 30)

        interaction = make_interaction(self.assistant)
        await view.ask_forget(interaction)
        await interaction.response.send_message.await_args.kwargs["view"].action(interaction)
        self.assertEqual(self.assistant.collected(1), [])
        self.assertFalse(any(item.known or item.done for item in view.scan.items))
        with patch("safety.MAX_COLLECTED", 3):
            self.assistant.remember_collected(1, list("abcde"))
        self.assertEqual(self.assistant.collected(1), list("cde"))

    async def test_oldest_findings_are_picked_first(self):
        def form(floor, month, day):
            return SCAN_FORM.replace("7F", f"{floor}F").replace("1218-안전 12", f"{month:02}{day:02}-안전 {floor}")

        forms = [form(n, 12, n) for n in range(1, 21)]  # 1일부터 20일까지
        forms += [form(50 + n, 8, n) for n in range(1, 4)]  # 90일이 지난 것
        forms.append(form(3, 12, 19))  # 3일 것과 같은 내용

        async def ask(messages, now, key):
            return ENTRY.replace("7F", safety_scan.form_field(messages[0]["content"][0]["text"], "위치"))

        self.assistant.ask = ask
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 41)))
        scan = self.scan("\n\n".join(forms))
        picked = []
        with patch("safety.today_kst", return_value=self.at(21)):
            for _ in range(2):
                items = [item for item in scan.items if safety.is_countable(item)]
                rows, _, _ = await self.assistant.collect(1, items, set(), AsyncMock())
                self.assistant.remember_collected(1, [row["key"] for row in rows])
                self.assistant.mark_known(scan)
                picked.append([row["day"] for row in rows])
        self.assertEqual(picked[0], [f"2026-12-{n:02}" for n in range(1, 16)])
        self.assertEqual(picked[1], [f"2026-08-{n:02}" for n in range(1, 4)] + [f"2026-12-{n:02}" for n in range(16, 21)])

    async def test_members_never_get_the_same_finding(self):
        text = "\n\n".join(SCAN_FORM.replace("7F", f"{floor}F") for floor in range(40))
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 41)))
        self.client = SimpleNamespace(safety=self.assistant, can_use_safety=lambda user_id: True)

        async def ask(messages, now, key):
            await asyncio.sleep(0)
            return ENTRY.replace("7F", safety_scan.form_field(messages[0]["content"][0]["text"], "위치"))

        async def send(user_id):
            scan = await self.assistant.open_scan(
                make_message("", [make_attachment("m.txt", size=9, data=text.encode())], user_id=user_id)
            )
            view = safety.ScanView(self.client, user_id, scan)
            await view.run(SimpleNamespace(send=AsyncMock()))
            return view

        self.assistant.ask = ask
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch("safety.render_pdf", AsyncMock(return_value=b"%PDF")):
            await asyncio.gather(send(1), send(2))  # 두 사람이 동시에
            view = await send(3)  # 나중에 또 한 사람이
            made = {user: {row["inspection"] for row in self.assistant.all_entries(user)} for user in (1, 2, 3)}
            self.assertEqual([len(made[user]) for user in (1, 2, 3)], [15, 15, 10])
            self.assertEqual(len(made[1] | made[2] | made[3]), 40)
            self.assertIn("**30건**은 제외", view.notice)
            self.assertEqual(self.assistant.claims, set())

            # 내 기억을 지워도 다른 대원 것은 계속 빠지고, 다른 대원의 일지와 같은 것도 빠진다.
            view = await send(3)
            interaction = make_interaction(self.assistant)
            await view.ask_forget(interaction)
            await interaction.response.send_message.await_args.kwargs["view"].action(interaction)
            self.assertEqual(sum(item.known for item in view.scan.items), 30)
            for user in (1, 2, 3):
                self.assistant.forget_collected(user)
            await send(4)
            self.assertEqual(self.assistant.all_entries(4), [])

    async def test_a_failed_finding_can_be_taken_by_someone_else(self):
        view = self.view(self.scan(SCAN_FORM))
        self.assistant.ask = AsyncMock(side_effect=SafetyError("몰렸습니다"))
        self.assistant.call = AsyncMock(return_value="1|O")
        with patch("safety.today_kst", return_value=self.at(21)):
            await view.run(SimpleNamespace(send=AsyncMock()))
            self.assertEqual((self.assistant.claims, self.assistant.everyone_collected()), (set(), set()))

    async def test_unsent_results_are_not_remembered(self):
        view = self.view(self.scan(SCAN_FORM))
        self.assistant.ask = AsyncMock(return_value=ENTRY)
        self.assistant.call = AsyncMock(return_value="1|O")
        with patch("safety.today_kst", return_value=self.at(21)), self.assertLogs("safety", "ERROR"):
            await view.run(SimpleNamespace(send=AsyncMock(side_effect=RuntimeError)))
        self.assertEqual(self.assistant.collected(1), [])

    async def test_topping_up_when_some_cannot_be_written(self):
        text = "\n\n".join(SCAN_FORM.replace("7F", f"{floor}F") for floor in range(1, 31))
        scan, count = self.scan(text), 0

        async def ask(messages, now, key):
            nonlocal count
            count += 1
            place = safety_scan.form_field(messages[0]["content"][0]["text"], "위치")
            return "■ 1번 일지 작성 불가\n이유: 정리정돈" if count <= 4 else ENTRY.replace("7F", place)

        self.assistant.ask = ask
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 31)))
        with patch("safety.today_kst", return_value=self.at(21)):
            rows, saved, error = await self.assistant.collect(1, scan.items, set(), AsyncMock())
        self.assertEqual((len(rows), saved, error, count), (15, 15, "", 19))

    async def test_ai_picks_and_collects_from_everyone(self):
        mine = [SCAN_FORM.replace("1218", f"12{day}").replace("7F", f"{day * 2 + floor - 28}F")
                for day in range(14, 19) for floor in (1, 2)]
        others = [form.replace("홍길동", "이영희").replace("보관함", "대차") for form in mine]
        excluded = [SCAN_FORM.replace("보관함 스토퍼", "그라인더 덮개"), SCAN_FORM.replace("보관함 스토퍼", "이상한 것")]
        scan = self.scan("\n\n".join(mine + others + excluded), "P4L")
        self.assistant.save_member(1, "홍길동")
        judged = []

        async def call(key, system, messages, effort):
            self.assertEqual((key, system), ("haiku", safety.JUDGE_PROMPT))
            judged.append(messages[0]["content"])
            lines = messages[0]["content"].splitlines()
            return "\n".join(f"{line.split('|')[0]}|" + ("X|뜻이 모호함" if "이상한" in line else "O") for line in lines)

        async def ask(messages, now, key):
            text = messages[0]["content"][0]["text"]
            place = safety_scan.form_field(text, "위치")
            thing = "대차" if "대차" in text else "보관함"
            return ENTRY.replace("7F 충돌", f"{place} {thing} 충돌").replace("대차 보양", thing)

        self.assistant.call, self.assistant.ask = call, ask
        view = self.view(scan)
        self.assertEqual(len(view.matches()), 22)  # 다른 사람 것도 처음부터 보인다.
        interaction = make_interaction(self.assistant)
        interaction.channel = SimpleNamespace(send=AsyncMock())
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch("safety.render_pdf", AsyncMock(return_value=b"%PDF")) as render:
            await view.make_batch(interaction)
        self.assertNotIn("홍길동", judged[0])
        self.assertNotIn("그라인더", judged[0])
        self.assertIn("위치: P4L 1F", judged[0])
        self.assertIn("**15건**을 업무일지", view.notice)
        sent = [call.args[0] for call in interaction.channel.send.await_args_list]
        self.assertTrue(all(len(text) <= 2000 for text in sent))
        self.assertEqual("".join(sent).count("**점검내용**"), 15)
        self.assertNotIn("이영희", "".join(sent))
        self.assertEqual(len(interaction.channel.send.await_args.kwargs["files"]), 2)
        self.assertNotIn("이영희", str(render.await_args.args[0]))

        # 모두 원래 날짜의 업무일지와 건수에 들어가고, 작성자는 저장만 하고 보여 주지 않는다.
        rows = self.assistant.all_entries(1)
        self.assertEqual(len(rows), 15)
        self.assertIn("건수 **+15**", view.notice)
        self.assertTrue(all("2026-12-14" <= row["day"] <= "2026-12-18" for row in rows))
        self.assertTrue(all((row["finder"] == "이영희") == ("대차" in row["inspection"]) for row in rows))
        self.assertEqual({row["finder"] for row in rows}, {"", "이영희"})
        self.assertEqual(self.assistant.counts(1, self.at(18))[1], 15)
        row = next(row for row in rows if row["finder"])
        day_rows = self.assistant.day_entries(1, row["day"])
        self.assertNotIn("이영희", safety.journal_text(row["day"], day_rows))
        self.assertNotIn("이영희", str(safety.pdf_data(day_rows, "일지")))
        shown = safety.JournalDayView(self.client, 1, row["day"])
        self.assertNotIn("이영희", str(shown.to_components()))
        # 보관 파일에도 남고, 작성자 칸이 없던 옛 파일도 읽는다.
        with patch("safety.today_kst", return_value=self.at(21)):
            data = self.assistant.export_user(1)
            self.assistant.import_user(5, data)
            self.assertEqual({row["finder"] for row in self.assistant.all_entries(5)}, {"", "이영희"})
            for entry in data["entries"]:
                del entry["finder"]
            self.assistant.import_user(6, data)
            self.assertEqual({row["finder"] for row in self.assistant.all_entries(6)}, {""})
        self.assistant.store_entries(1, row["day"], {row["number"]: {**dict(row), "finder": "", "action": "수정"}})
        self.assertEqual(self.assistant.entry(1, row["day"], row["number"])["finder"], "이영희")
        self.assertTrue(any(item.rejected == "뜻이 모호함" for item in scan.items))

    async def test_collecting_without_a_name_or_with_errors(self):
        text = f"{SCAN_FORM}\n\n{SCAN_FORM.replace('홍길동', '이영희').replace('7F', '9F')}"
        self.assistant.call = AsyncMock(return_value="1|O\n2|O\n9|O\n잡담")
        self.assistant.ask = AsyncMock(side_effect=[ENTRY, SafetyError("몰렸습니다")])
        view = self.view(self.scan(text))
        interaction = make_interaction(self.assistant)
        interaction.channel = SimpleNamespace(send=AsyncMock())
        with patch("safety.today_kst", return_value=self.at(21)), \
                patch("safety.render_pdf", AsyncMock(side_effect=SafetyError("PDF"))):
            await view.make_batch(interaction)
        self.assertEqual([row["finder"] for row in self.assistant.all_entries(1)], ["홍길동"])
        for expected in ("**1건**을 업무일지", "몰렸습니다"):
            self.assertIn(expected, view.notice)
        self.assertEqual(len(interaction.channel.send.await_args.kwargs["files"]), 1)
        self.assertEqual(sum(item.done for item in view.scan.items), 1)
        self.assertEqual(view.busy, "")

    async def test_everyone_is_shown_and_lost_scans_answer(self):
        self.assistant.save_member(1, "홍길동")
        view = self.view(self.scan(f"{SCAN_FORM}\n\n{SCAN_FORM.replace('홍길동', '이영희')}"))
        self.assertEqual((view.words, len(view.matches())), ("", 2))
        gone = safety.ScanGoneView()
        self.assertTrue(gone.is_persistent())
        lost = {item.custom_id for item in gone.children}
        used = {item.custom_id for item in view.walk_children() if hasattr(item, "custom_id")}
        self.assertLessEqual(used, lost)
        interaction = make_interaction(self.assistant)
        await gone.children[0].callback(interaction)
        interaction.response.send_message.assert_awaited_once()


class MemberTests(BackupBase):
    def member_client(self, dm=None):
        client = self.start(dm or FakeDM())
        client.is_admin = AsyncMock(return_value=True)
        user = SimpleNamespace(bot=False, send=AsyncMock())
        client.fetch_user = AsyncMock(return_value=user)
        return client, user

    async def submit(self, client, user_id, name, rename=None):
        modal = safety.MemberModal(client, rename)
        modal.id_input._value, modal.name_input._value = user_id, name
        interaction = make_interaction(client.safety)
        await modal.on_submit(interaction)
        return interaction.followup.send.await_args.args[0]

    def test_author_line(self):
        form = "```\n1. 작성자 : JK \n2. 협력사명 : CHENC\n```"
        self.assertIn("1. 작성자 : JK 홍길동\n2.", safety.fill_author(form, "홍길동"))
        self.assertIn("작성자 : JK 홍길동\n", safety.fill_author(form.replace("JK ", "[확인 필요]"), "홍길동"))
        self.assertEqual(safety.fill_author(form, ""), form)
        written = form.replace("JK ", "JK 김하나")
        self.assertEqual(safety.fill_author(written, "홍길동"), written)
        for value in ("홍길동", " JK 홍길동", "jk홍길동", "홍길동 010-1234-5678"):
            self.assertEqual(safety.member_name(value), "홍길동")

    async def test_admin_adds_renames_and_removes_a_member(self):
        client, user = self.member_client()
        member = 123456789012345678
        self.assertFalse(client.can_use_safety(member))
        for bad in ("홍길동", "123", ""):
            self.assertIn("숫자", await self.submit(client, bad, "홍길동"))
        self.assertIn("본명", await self.submit(client, str(member), " JK "))
        self.assertEqual(client.safety.members(), {})

        self.assertIn("추가", await self.submit(client, f"<@{member}>", "JK 홍길동"))
        user.send.assert_awaited_once()
        self.assertTrue(client.can_use_safety(member))
        self.assertFalse(client.is_admin_id(member))
        self.assertIn("이름만", await self.submit(client, str(member), "홍길순"))
        user.send.assert_awaited_once()
        await self.submit(client, "", "홍길동", rename=member)
        self.assertEqual(client.safety.members(), {member: "홍길동"})

        view = safety.MembersView(client, member)
        self.assertTrue(view.to_components())
        interaction = make_interaction(client.safety)
        await view.remove(interaction)
        self.assertTrue(client.can_use_safety(member))
        await interaction.response.send_message.await_args.kwargs["view"].confirm.callback(interaction)
        self.assertFalse(client.can_use_safety(member))
        self.assertTrue(safety.MembersView(client).to_components())

        response = SimpleNamespace(status=403, reason="")
        user.send.side_effect = discord.Forbidden(response, "no")
        self.assertIn("DM을 보낼 수 없습니다", await self.submit(client, str(member), "홍길동"))
        client.fetch_user.side_effect = discord.NotFound(response, "no")
        self.assertIn("없습니다", await self.submit(client, "999999999999999999", "김하나"))
        client.is_admin.return_value = False
        self.assertFalse(await view.interaction_check(interaction))

    async def test_name_reaches_the_form_but_not_the_ai(self):
        client, _ = self.member_client()
        client.safety.save_member(1, "홍길동")
        client.safety.ask = AsyncMock(return_value=REPLY)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}):
            for user_id in (1, 2):
                chunks = await client.safety.answer(make_message("메모", user_id=user_id))
                self.assertEqual("작성자 : JK 홍길동" in "\n".join(chunks), user_id == 1)
            await client.safety.answer(make_message("다음 메모"))
        self.assertNotIn("홍길동", str(client.safety.ask.await_args_list))

    async def test_members_return_after_a_wipe_only_from_admins(self):
        dm = FakeDM()
        with patch("bot.ADMIN_IDS", {1}):
            first, _ = self.member_client(dm)
            first.safety.save_member(5, "홍길동")
            await first.sync_backup(1)
            self.assertEqual(len(dm.backups()), 1)

            second = self.start(dm)
            self.assertFalse(second.can_use_safety(5))
            await second.restore_members()
            self.assertTrue(second.can_use_safety(5))

        data = first.safety.export_user(1, admin=True)
        self.assertNotIn("members", first.safety.export_user(1))
        third = self.start(FakeDM())
        third.safety.import_user(7, data)
        self.assertEqual(third.safety.members(), {})

    async def test_restart_right_after_changes_keeps_everything(self):
        dms = {1: FakeDM(), 5: FakeDM()}

        def boot():
            client = self.start(None)
            client.get_user = lambda user_id: SimpleNamespace(dm_channel=dms[user_id])
            return client

        with patch("bot.ADMIN_IDS", {1}):
            first = boot()
            first.safety.save_member(5, "홍길동")
            first.safety.save_entries(5, safety.today_kst().strftime("%Y-%m-%d"), ENTRY)
            await first.keep_backups.coro(first)
            with patch.object(FakeDM, "get_partial_message", side_effect=AssertionError("바뀐 것이 없다")):
                await first.keep_backups.coro(first)

            second = boot()
            await second.keep_backups.coro(second)
            self.assertEqual(second.safety.members(), {5: "홍길동"})
            self.assertEqual(len(second.safety.export_user(5)["entries"]), 1)
            self.assertEqual(second.safety.export_user(1)["entries"], [])
        self.assertNotIn("홍길동", str(dms[5].backups()[0].attachments[0].read.return_value.decode()))

    async def test_guide_shows_admin_buttons_only_to_admins(self):
        client, _ = self.member_client()
        for admin in (True, False):
            view = SafetyGuideView(client, 1, admin)
            self.assertTrue(view.to_components())
            actions = {item.action for item in view.walk_children() if isinstance(item, JournalMenuButton)}
            self.assertEqual({"members", "model"} <= actions, admin)
            total = sum(len(i.content) for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))
            self.assertLess(total, 4000)


class PdfTests(ProgressBase):
    async def test_pdf_files(self):
        self.assertIsNone(await self.assistant.pdf(1, self.at(25), "week"))
        await self.send(self.at(14), REPLY)
        with patch("safety.today_kst", return_value=self.at(21)):
            self.assertIsNone(await self.assistant.pdf(1, self.at(21), "week"))
        await self.send(self.at(21), ENTRY.replace("7F", "7F 🦺 " + "가" * 300))
        files = await self.assistant.backup_files(1, self.at(25))
        self.assertEqual([f.filename for f in files], ["safety_week_2026-12-21.pdf", "safety_all_2026-12-25.pdf"])
        self.assertTrue(all(f.fp.read(4) == b"%PDF" for f in files))
        interaction = make_interaction(self.assistant)
        await JournalButton("pdf", "2026-12-21").callback(interaction)
        self.assertEqual(interaction.followup.send.await_args.kwargs["file"].filename, "safety_2026-12-21.pdf")

    async def test_pdf_leaves_out_duplicates_and_orders_days(self):
        await self.send(self.at(14), REPLY)
        await self.send(self.at(21), f"{ENTRY}\n\n{ENTRY.replace('1번', '2번')}")
        data = safety.pdf_data(self.assistant.all_entries(1), "전체", newest_first=True)
        self.assertEqual([len(day["entries"]) for day in data["days"]], [1, 1])
        self.assertTrue(data["days"][0]["label"].startswith("2026-12-21"))
        self.assertEqual(data["summary"], "현장 부적합 2건")

    async def test_pdf_failure_is_readable_and_keeps_content_out_of_logs(self):
        await self.send(self.at(21), REPLY)
        interaction = make_interaction(self.assistant)
        with patch("safety.pdf_data", return_value={"title": "비밀"}), self.assertLogs("safety", "ERROR") as logs:
            await JournalMenuButton("whole").callback(interaction)
        self.assertIn("만들지 못했습니다", interaction.followup.send.await_args.args[0])
        self.assertNotIn("비밀", "".join(logs.output))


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

    async def test_every_member_is_restored_before_a_scan(self):
        client = ShuffleBot()
        client.safety = SimpleNamespace(members=lambda: {5: "가", 6: "나"})
        client.backup_unreachable[6] = time.monotonic() + 60

        async def sync(user_id, channel=None, save=True):
            self.assertFalse(save)
            if user_id == 5 and client.ready_now:
                client.backup_checked.add(5)

        client.sync_backup = AsyncMock(side_effect=sync)
        with patch("bot.ADMIN_IDS", set()), patch("bot.SAFETY_USER_IDS", set()):
            client.ready_now = False
            self.assertFalse(await client.restore_everyone())
            client.ready_now = True
            self.assertTrue(await client.restore_everyone())
        self.assertEqual({call.args[0] for call in client.sync_backup.await_args_list}, {5})

    async def test_long_file_opens_the_scan_screen(self):
        client = ShuffleBot()
        scan = safety.scan_text(SCAN_FORM, date(2026, 12, 21), safety.PRACTICE_MARK)
        client.safety = SimpleNamespace(answer=AsyncMock(), open_scan=AsyncMock(return_value=scan), members=dict)
        message = make_message("", [make_attachment("chat.txt")])
        with patch.object(safety.ScanView, "run", AsyncMock()) as run:
            await client.handle_safety_dm(message)
        run.assert_awaited_once_with(message.channel)
        view = message.channel.send.await_args.kwargs["view"]
        self.assertIsInstance(view, safety.ScanView)
        self.assertIs(view.message, message.channel.send.return_value)
        client.safety.answer.assert_not_awaited()

    async def test_reply_buttons_and_errors(self):
        client = ShuffleBot()
        client.safety = SimpleNamespace(
            answer=AsyncMock(return_value=split_reply(REPLY)), open_scan=AsyncMock(return_value=None), members=dict
        )
        message = make_message("메모")
        await client.handle_safety_dm(message)
        views = [call.kwargs["view"] for call in message.channel.send.await_args_list]
        self.assertEqual([i.label for i in views[0].children], ["복사용으로 받기"])
        self.assertEqual([i.label for i in views[1].children], ["복사용으로 받기", "빈칸 채우기"])
        self.assertEqual([i.label for i in views[2].children], ["부적합 찾기", "업무일지 보기", "오늘 기록 초기화"])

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
        client.safety = SimpleNamespace(backup_users=lambda: set(), due_alerts=lambda now: [(1, "아침"), (2, "아침")], due_backups=lambda now: [1, 2],
                                        backup_files=AsyncMock(return_value=["파일"]))
        user = SimpleNamespace(send=AsyncMock())
        client.get_user = lambda user_id: user
        client.can_use_safety = lambda user_id: user_id == 1
        await client.safety_alerts.coro(client)
        self.assertEqual(user.send.await_count, 2)
        self.assertEqual(user.send.await_args.kwargs["files"], ["파일"])
        self.assertEqual([i.label for i in user.send.await_args_list[0].kwargs["view"].children], ["부적합 찾기", "업무일지 보기", "알림 켜기/끄기"])

    def test_bot_receives_dms(self):
        client = ShuffleBot()
        self.assertTrue(client.intents.dm_messages)
        self.assertFalse(client.intents.guild_messages)


ROSTER = """■P4L - 사내
가나다 194(그레이존,천장속)
라마바 199(그레이존)
오전 작업완료 (정상작업진행)
한사람 222(그레이존,천장속"""


class ForbiddenTests(ProgressBase):
    def test_every_forbidden_topic(self):
        for text, names in (
            ("스프링 쿨러 헤드 커버 미설치", ["스프링쿨러"]), ("스프링클러 커버", ["스프링쿨러"]), ("운반대차 2대 손잡이 없음", ["대차 손잡이"]),
            ("손잡이 없는 대차 사용", ["대차 손잡이"]), ("GHS 라벨 미부착", ["GHS"]), ("tbm 참석 중", ["TBM"]), ("자재 실명제 미부착", ["실명제"]),
            ("그라인더 보조손잡이 미사용", []), ("대차 스토퍼 미체결", []), ("대차 보양 파손. 문 손잡이 파손", []),
        ):
            self.assertEqual(safety.forbidden_in(text), names, text)
        text = ENTRY.replace("7F 충돌", "7F 대차 손잡이 탈락으로 인한 충돌")
        self.assertIn("일지 작성 불가: 대차 손잡이 내용", review_output(text))
        for text in ("공정 관리 미흡", "작업지시 불이행", "공사 진행사항 확인", "화학물질 용기 경고표지 미부착"):
            self.assertTrue(safety.forbidden_in(text), text)
        for key in safety.WORKS:
            for check in safety.open_checks(key):
                self.assertEqual(safety.forbidden_in(f"{check.violation}\n{check.method}"), [], check.violation)

    async def test_forbidden_entries_are_not_saved_or_counted(self):
        bad = ENTRY.replace("1번", "2번").replace("대차 보양", "커버").replace("7F 충돌", "8F 스프링쿨러 커버 미설치로 인한 충돌")
        chunks = await self.send(self.at(28), f"{ENTRY}\n\n{FORM}\n\n{bad}\n\n{FORM}\n\n📋 현장 부적합 2/3건")
        text = "\n".join(chunks)
        self.assertIn("일지 작성 불가: 스프링쿨러", text)
        self.assertNotIn("8F 스프링쿨러", text)
        self.assertIn("오늘 1/3건", text)
        self.assertEqual(text.count("[부적합 현황공유]"), 2)  # 카톡 양식은 남는다.
        self.assertEqual([row["number"] for row in self.assistant.day_entries(1, "2026-12-28")], [1])
        self.assertIsNone(safety.get_check("chem:0"))  # GHS 항목. 옛 메뉴의 다른 번호는 그대로다.
        self.assertEqual(safety.get_check("chem:1").violation, "화학물질 용기 뚜껑 개방 방치")

    async def test_reworded_topics_are_allowed_as_a_danger(self):
        ok = "P4L 7F 대차 운반 시 대차 손잡이 높이 차이로 인한 손 끼임 위험 확인"
        for title, inspection, blocked in (
            ("대차 손잡이", ok, []), ("커버", "7F 고소작업 시 스프링쿨러 헤드 노출로 인한 충돌 위험 확인", []),
            ("대차 손잡이", "7F 대차 손잡이 높이 다름 확인", ["대차 손잡이"]), ("커버", "7F 스프링쿨러 커버 미설치로 인한 충돌 위험 확인", ["스프링쿨러"]),
            ("대차", "7F 즉시 교체 필요한 대차 손잡이로 인한 끼임 위험 확인", ["대차 손잡이"]),
            ("실명제", "7F 자재 운반 시 실명제 미부착으로 인한 전도 위험 확인", ["실명제"]), ("TBM", "7F 작업 시 TBM 미실시로 인한 추락 위험 확인", ["TBM"]),
            ("통로", "7F 통로 이동 시 정리정돈 불량으로 인한 전도 위험 확인", ["정리정돈"]),
        ):
            self.assertEqual(safety.blocked_in(title, inspection), blocked, inspection)
        # 프롬프트의 예시도 코드 검사를 통과해야 한다.
        examples = re.findall(r"→ 점검내용: (.*?) / 재해유형: (\S.*)", safety.SYSTEM_PROMPT.split("# 13.")[1])
        self.assertEqual(len(examples), 4)
        for inspection, hazard in examples:
            self.assertEqual((safety.blocked_in("", inspection), safety.fix_inspection(inspection)), ([], inspection))
            self.assertIn(hazard, safety.HAZARD_TYPES)
        entry = ENTRY.replace("대차 보양", "대차 손잡이").replace("7F 충돌 위험 확인", ok).replace("재해유형: 충돌", "재해유형: 끼임")
        self.assertEqual(review_output(entry), entry)
        chunks = await self.send(self.at(28), entry)
        self.assertIn("오늘 1/3건", chunks[-1])
        shown = str(JournalDayView(SimpleNamespace(safety=self.assistant), 1, "2026-12-28").to_components())
        self.assertIn("돌려 쓴 건: 1번", shown)
        self.assertNotIn("적으면 안 되는 내용", shown)
        row = self.assistant.entry(1, "2026-12-28", 1)
        self.assertIsNone(safety.check_short(row, "P4L 7F 대차 손잡이 높이 차이 확인", "높이 조정 지도 및 조언"))
        self.assertIsNotNone(safety.check_short(row, "P4L 7F 대차 운반 시 손잡이 높이 차이로 끼임 위험", "지도 및 조언"))

    async def test_journal_warns_about_saved_ones(self):
        gear = "안전모 턱끈 미체결로 인한 낙하 위험 확인"
        # 금지 목록이 생기기 전에 저장한 일지
        with patch("safety.drop_forbidden", lambda text: text):
            await self.send(self.at(28), "\n\n".join((
                ENTRY.replace("7F 충돌", "7F 스프링쿨러 커버 미설치로 인한 충돌"),
                ENTRY.replace("1번", "2번").replace("7F 충돌 위험 확인", f"8F {gear}"),
                ENTRY.replace("1번", "3번").replace("7F 충돌 위험 확인", f"9F {gear}"),
            )))
        client = SimpleNamespace(safety=self.assistant)
        shown = str(JournalDayView(client, 1, "2026-12-28").to_components())
        self.assertIn("적으면 안 되는 내용** · 1번(스프링쿨러)", shown)
        self.assertIn("보호구가 2건입니다(2번, 3번)", shown)
        with patch("safety.today_kst", return_value=self.at(28)):
            self.assertIn("오늘 보호구 1건을 이미 썼습니다", str(safety.FindView(client, 1, ["gear"]).to_components()))
        with patch("safety.today_kst", return_value=self.at(29)):
            self.assertNotIn("이미 썼습니다", str(safety.FindView(client, 1, ["gear"]).to_components()))

    async def test_scan_takes_one_protective_gear_a_day(self):
        def form(floor, problem, day=18):
            return SCAN_FORM.replace("7F", f"{floor}F").replace("1218-안전 12", f"12{day}-안전 {floor}").replace(
                "보관함 스토퍼 미체결", problem)

        text = "\n\n".join((
            form(1, "안전모 턱끈 미체결"), form(2, "안전고리 미체결"), form(3, "안전고리 미체결", 17), form(4, "스프링쿨러 커버 미설치"),
            form(5, "운반대차 손잡이 없음"), form(6, "덮개 미고정"),
        ))
        self.assertIn("덮개 미고정", text)
        items = safety_scan.scan_text(text, date(2026, 12, 21), "~~~").items
        self.assertEqual([safety.is_countable(item) for item in items].count(True), 6)  # 돌려 쓸 수 있는 항목도 후보다.

        async def ask(messages, now, key):
            source = messages[0]["content"][0]["text"]
            place = safety_scan.form_field(source, "위치")
            if "스프링쿨러" in source:  # AI가 돌려 쓰지 못하면 버린다.
                return ENTRY.replace("7F 충돌", f"{place} 스프링쿨러 커버 미설치로 인한 충돌")
            if "손잡이" in source:
                return ENTRY.replace("7F 충돌", f"{place} 대차 운반 시 손잡이 없음으로 인한 충돌")
            problem = next(word for word in ("안전모 턱끈", "안전고리", "덮개") if word in source)
            return ENTRY.replace("7F 충돌", f"{safety_scan.form_field(source, '위치')} {problem} 불량으로 인한 충돌")

        self.assistant.ask = ask
        self.assistant.call = AsyncMock(return_value="\n".join(f"{n}|O" for n in range(1, 9)))
        with patch("safety.today_kst", return_value=self.at(21)), patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}):
            rows, _, _ = await self.assistant.collect(1, [i for i in items if safety.is_countable(i)], set(), AsyncMock())
        self.assertEqual(sorted(row["day"] for row in rows if safety.is_gear(row)), ["2026-12-17", "2026-12-18"])
        self.assertEqual(len(rows), 4)
        self.assertEqual([item.rejected for item in items].count(safety.GEAR_LIMIT), 1)


class ShortTextTests(ProgressBase):
    LONG = ENTRY.replace("7F 충돌 위험 확인", "P4L 7F F56열 대차 모서리 보양 탈락으로 인한 충돌 위험 확인").replace(
        "지도 및 조언", "관리자에게 모서리 보양을 다시 설치하도록 지도 및 조언")

    async def test_short_text_keeps_the_facts(self):
        second = self.LONG.replace("1번", "2번").replace("F56열", "F60열")
        third = self.LONG.replace("1번", "3번").replace("F56열", "F70열 2개소")
        await self.send(self.at(28), f"{self.LONG}\n\n{second}\n\n{third}")
        before = [tuple(row) for row in self.assistant.day_entries(1, "2026-12-28")]
        self.assistant.call = AsyncMock(return_value=(
            "1|P4L 7F F56열 대차 보양 탈락|보양 재설치 지도 및 조언\n2|P4L 8F 대차 보양 탈락 확인|재설치 지도 및 조언\n"
            "3|P4L 7F F70열 대차 보양 탈락 확인|보양 재설치"
        ))
        with patch("safety.today_kst", return_value=self.at(28)), patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}):
            text = "\n".join(await self.assistant.shorten(1, "2026-12-28"))
            self.assertIn("> 점검내용: P4L 7F F56열 대차 보양 탈락 확인\n> 재해유형: 충돌\n> 협력사명: OO이엔지\n> 조치결과: 보양 재설치 지도 및 조언", text)
            # 없던 층이 생긴 2번은 버리고 원래 문구를 쓴다.
            self.assertNotIn("8F", text)
            self.assertIn("줄이지 못해 원래 문구입니다\n> 점검내용: P4L 7F F60열 대차 모서리", text)
            self.assertIn("뺀 숫자: 2", text)
            sent = self.assistant.call.await_args.args[2][0]["content"]
            self.assertNotIn("OO이엔지", sent)
            await self.assistant.shorten(1, "2026-12-28")
            self.assertEqual(self.assistant.call.await_args.args[2][0]["content"].splitlines()[0][:2], "2|")
            with self.assertRaisesRegex(SafetyError, "저장된 업무일지가 없습니다"):
                await self.assistant.shorten(1, "2026-12-01")
        self.assertEqual([tuple(row) for row in self.assistant.day_entries(1, "2026-12-28")], before)

        view = JournalDayView(SimpleNamespace(safety=self.assistant), 1, "2026-12-28")
        self.assertIn("safety:v1:journal:short:2026-12-28", str(view.to_components()))
        interaction = make_interaction(self.assistant)
        self.assistant.shorten = AsyncMock(side_effect=SafetyError("몰렸습니다"))
        await JournalButton("short", "2026-12-28").callback(interaction)
        self.assertIn("몰렸습니다", interaction.followup.send.await_args.args[0])

    def test_changed_meaning_is_refused(self):
        row = {"inspection": "7F 대차 스토퍼 미체결로 인한 충돌 위험 확인", "action": "스토퍼 체결하도록 지도 및 조언"}
        self.assertEqual(safety.check_short(row, "7F 대차 스토퍼 미체결", "체결"), ("7F 대차 스토퍼 미체결 확인", "체결, 지도 및 조언"))
        for inspection, action in (("9F 스토퍼 미체결", "체결"), ("7F 대차 스토퍼 체결", "체결"), ("7F 스토퍼", "개선 상태 확인 및 지도 및 조언"), ("", "체결"),
                                   ("7F 샵장 미체결", "체결"), ("7F [확인 필요]", "체결")):
            self.assertIsNone(safety.check_short(row, inspection, action), inspection)

    def test_words_that_ask_for_it(self):
        now = self.at(28)
        for text, day in (("짧게", "2026-12-28"), ("12/27 짧게", "2026-12-27"), ("오늘 일지 짧게", "2026-12-28"), ("수기", "2026-12-28"),
                          ("12/27 업무일지 요약해줘", "2026-12-27"), ("어제 수기용", "2026-12-27")):
            self.assertEqual(safety.requested_short(text, now), day, text)
        for text in ("1번 짧게", "1번 짧게 해줘", "7F 대차 보양 터짐", "12/27 일지", "문구 짧게", "13/45 짧게"):
            self.assertIsNone(safety.requested_short(text, now), text)


class WebAppTests(ProgressBase):
    def test_address_is_set_by_the_admin_and_kept(self):
        answer = lambda assistant, text, admin: safety.web_app_answer(assistant, text, lambda: admin)
        self.assertIsNone(answer(self.assistant, "웹앱 화면 앞 대차 스토퍼 미체결", True))
        self.assertIsNone(answer(self.assistant, "12/28 222", True))
        self.assertIn("아직 등록된", answer(self.assistant, "웹앱", False))
        url = "https://my-journal.vercel.app"
        self.assertIn("관리자만", answer(self.assistant, f"웹앱 {url}", False))
        for bad in ("http://a.com", "https://a.com@b.com", "https://a", "javascript:x", "https://a.com/?q=1)"):
            self.assertIn("⚠️", answer(self.assistant, f"웹앱 {bad}", True), bad)
        self.assertEqual(self.assistant.web_app(), "")
        self.assertIn("✅", answer(self.assistant, f"웹앱 {url}", True))
        self.assertIn(url, answer(self.assistant, "웹앱", False))
        data = json.loads(json.dumps(self.assistant.export_user(1, admin=True)))
        self.assertNotIn("web", self.assistant.export_user(1))
        client = SimpleNamespace(safety=self.assistant)
        urls = lambda: [item.url for item in SafetyGuideView(client, 1).walk_children() if isinstance(item, discord.ui.Button) and item.url]
        self.assertEqual(urls(), [url])
        answer(self.assistant, "웹앱 지우기", True)
        self.assertEqual(urls(), [])
        self.assistant.import_user(1, data, own_file=True, admin=True)
        self.assertEqual(self.assistant.web_app(), "")  # 지운 것은 되살리지 않는다.
        with self.assistant.connection:
            self.assistant.connection.execute("DELETE FROM settings WHERE key = 'web_app'")
        self.assistant.import_user(1, data, admin=True)  # 사람이 올린 파일로는 바뀌지 않는다.
        self.assertEqual(self.assistant.web_app(), "")
        self.assistant.import_user(1, data, own_file=True, admin=True)
        self.assertEqual(self.assistant.web_app(), url)

    async def test_web_file_tells_what_was_left_out(self):
        entry = {"number": 1, "hazard": "전도", "contractor": "OO이엔지", "kind": "현장 부적합", "title": "스토퍼", "inspection": "7F 스토퍼 미체결 확인",
                 "action": "지도 및 조언", "draft": 0, "improved": 0, "duplicate_of": None, "finder": ""}
        day = safety.today_kst().strftime("%Y-%m-%d")
        before = (safety.today_kst() - timedelta(days=1)).strftime("%Y-%m-%d")
        data = {"format": "safety-journal-1", "entries": [{"day": day, **entry}], "contacts": [], "messages": [], "alerts": [], "collected": []}
        client = SimpleNamespace(safety=self.assistant, is_admin_id=lambda user_id: False)

        async def send():
            message = make_message("")
            raw = json.dumps(data).encode()
            await ShuffleBot.import_backup(client, message, SimpleNamespace(size=len(raw), read=AsyncMock(return_value=raw)))
            return message.channel.send.await_args.args[0]

        self.assertNotIn("넣지 않았습니다", await send())
        data["entries"].append({"day": before, **entry})
        text = await send()
        self.assertIn("**1일치 1건**", text)
        self.assertIn("1건은 이미 일지가 있는 날짜라 넣지 않았습니다", text)


class GrayZoneTests(ProgressBase):
    DAY = date(2026, 12, 28)

    def book(self, tabs, colors=()):
        from openpyxl import Workbook
        from openpyxl.styles import PatternFill

        book = Workbook()
        book.remove(book.active)
        for name, rows in tabs.items():
            sheet = book.create_sheet(name)
            for row in rows:
                sheet.append(row)
            for place, color in colors:
                sheet[place].fill = PatternFill("solid", fgColor=color)
        data = io.BytesIO()
        book.save(data)
        return data.getvalue()

    def answers(self, *rows):
        """A form sheet from (day, number, normal) rows."""
        return self.book({"설문지 응답 시트1": [["타임스탬프", "이름", "2) TBM 넘버", "2-2) 작업 진행/취소여부", "3) 소속"], *(
            [datetime(2026, 12, day, 8), "가", number, "정상 작업 진행" if normal else "전일 작업 취소", "가나"]
            for day, number, normal in rows
        )]})

    def find(self, tabs, colors=(), numbers=(222,)):
        return safety_sheet.read_book(self.book(tabs, colors), self.DAY, list(numbers))["found"].get("222")

    def test_every_common_layout(self):
        day = datetime(2026, 12, 28)
        before = datetime(2026, 12, 27)
        layouts = {
            "날짜가 가로": [["번호", "위치", before, day], [199, "가", "중지", "중지"], [222, "나", "중지", "정상"]],
            "날짜 칸이 합쳐짐": [["번호", "12/27", None, "12/28", None, "12/29"], [None, "오전", "오후", "오전", "오후", "오전"],
                          ["222번", "중지", "중지", "정상", "정상", "중지"]],
            "날짜가 세로": [["날짜", 199, 222], [before, "중지", "중지"], [day, "중지", "정상"], ["12/29", "중지", "중지"]],
            "목록": [["날짜", "번호", "상태"], ["12월 27일", 222, "중지"], ["12월 28일(월)", 222, "정상"], ["2025-12-28", 222, "중지"]],
            "제목 아래": [["12/27 현황"], [222, "중지"], ["12/28 현황"], [199, "중지"], [222, "정상"], ["12/29 현황"], [222, "중지"]],
        }
        for name, rows in layouts.items():
            lines = self.find({"현황": rows})
            self.assertTrue(lines and all("정상" in line and "중지" not in line for line in lines), (name, lines))
        rows = [[222, "정상"], [199, "중지"]]
        self.assertEqual(self.find({"12.27": [[222, "중지"]], "1228": rows}), ["222 · 정상"])
        days = [["번호", *range(1, 32)], [222, *["중지"] * 27, "정상", *["중지"] * 3]]
        self.assertEqual(self.find({"11월": [[222, "중지"]], "12월": days}), ["정상"])
        self.assertEqual(self.find({"현황": [["12/28", "12/29"], [2220, 1222]]}), None)

    def test_form_answers_with_many_rows(self):
        header = ["타임스탬프", "1) 이름", "2) TBM 넘버", "2-2) 작업 진행/취소여부", "3) 소속"]
        ok, off = "정상 작업 진행", "전일 작업 취소 (오전/오후 종일)"
        old = [[datetime(2026, 12, 27, 8), "가", 222, off, "가나"]] * 21000
        rows = [
            [datetime(2026, 12, 28, 8, 5), "가", 222, off, "가나"], [datetime(2026, 12, 28, 9, 10), "가", 222, ok, "가나"],
            [datetime(2026, 12, 28, 8), "나", 72, off, "가나"], [datetime(2026, 12, 28, 8), "나", 72, off, "다라"],
            [datetime(2026, 12, 28, 8), "나", 213, ok, "작업중지팀"], [datetime(2026, 12, 28, 8), "나", 214, ok, "가나"],
            [datetime(2026, 12, 28, 9), "나", 214, off, "다라"], [datetime(2026, 12, 26, 9), "나", 199, ok, "다라"],
        ]
        numbers = [222, 72, 213, 214, 199, 500]
        result = safety_sheet.read_book(self.book({"설문지 응답 시트1": [header, *old, *rows]}), self.DAY, numbers)
        result = json.loads(json.dumps(result))
        self.assertEqual(result["found"]["222"], [f"{off} · 가나 · 08:05", "정상 작업 진행 · 가나 · 09:10"])
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, numbers), result)
        self.assertIn("> 전일 작업 취소 (오전/오후 종일) · 가나 · 08:00\n> 전일 작업 취소", text)
        for part in ("**222번**　⚠️ **답이 서로 다름", "**72번**　⛔", "**213번**　✅", "**214번**　⚠️ **답이 서로 다름",
                     "**199번**　이 날짜에 올라온 답이 없습니다. (최근 12/26)", "**500번**　시트에 없습니다"):
            self.assertIn(part, text)
        self.assertNotIn("일부만", text)
        # 작업 날짜 칸이 따로 있으면 올린 날보다 먼저 본다.
        rows = [["타임스탬프", "1) 작업 날짜", *header[2:]], [datetime(2026, 12, 27, 18), datetime(2026, 12, 28), "213, 222", ok, "가나"]]
        found = safety_sheet.read_book(self.book({"응답": rows}), self.DAY, [222])["found"]
        self.assertEqual(found, {"222": ["정상 작업 진행 · 가나 · 12/27 18:00"]})

    def test_colors_and_marks_are_shown_but_not_judged(self):
        lines = self.find({"현황": [["번호", "12/27", "12/28"], [222, "", None]]}, [("C2", "FF00FF00")])
        self.assertEqual(lines, ["(초록색 칸)"])

    def test_only_the_exact_answer_counts_as_normal(self):
        for answers, expected in (
            (["정상 작업 진행 · 가나 · 08:00"], True), (["정상 작업 진행", "정상작업 진행 · 다라"], True), (["전일 작업 취소 · 가나"], False),
            (["오전 정상 작업 진행 / 오후 취소"], False), (["정상 작업 진행 (오전만)"], None), (["정상"], None), (["(빈칸)"], None),
            (["정상 작업 진행"] * 9 + ["전일 작업 취소"], None), ([], None), (["비정상 작업 진행"], None),
        ):
            result = {"form": True, "found": {"222": answers}}
            self.assertIs(safety_zone.is_normal(result, 222), expected, answers)
            self.assertIsNone(safety_zone.is_normal({**result, "form": False}, 222))
        self.assertIsNone(safety_zone.is_normal({"form": True, "found": {}}, 222))

    def test_a_cancellation_is_never_hidden(self):
        header = ["타임스탬프", "이름", "TBM 넘버", "작업 진행/취소여부", "소속"]
        ok, off = "정상 작업 진행", "전일 작업 취소 (오전/오후 종일)"
        rows = [[datetime(2026, 12, 28, 8, n), "가", 222, ok, f"업체{n}"] for n in range(20)]
        rows += [[datetime(2026, 12, 28, 9), "가", 222, off, "업체99"]]
        rows += [[datetime(2026, 12, 28, 7), "가", 72, off, "가나"], [datetime(2026, 12, 28, 10), "가", 72, ok, "가나"]]
        result = json.loads(json.dumps(safety_sheet.read_book(self.book({"응답": [header, *rows]}), self.DAY, [222, 72])))
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [222, 72]), result)
        self.assertNotIn("✅", text)
        self.assertIn(f"**222번**　⚠️ **답이 서로 다름 · 직접 확인**\n> {off} · 업체99 · 09:00 · 22번째 줄", text)
        self.assertIn("… 외 13개", text)
        self.assertIn(f"> {off} · 가나 · 07:00 · 23번째 줄\n> {ok} · 가나 · 10:00 · 24번째 줄", text)  # 같은 소속이 답을 바꾼 경우

    def test_different_answers_show_where_they_are(self):
        header = ["타임스탬프", "이름", "TBM 넘버", "작업 진행/취소여부", "소속"]
        ok, off = "정상 작업 진행", "오전 작업 취소"
        first = [header, [datetime(2026, 12, 28, 10), "가", 211, ok, "가나"], [], [datetime(2026, 12, 28, 9), "가", 211, off, "다라"],
                 [datetime(2026, 12, 28, 9), "가", 72, ok, "다라"]]
        query = safety_zone.ZoneQuery(self.DAY, [211, 72])
        result = json.loads(json.dumps(safety_sheet.read_book(self.book({"응답": first}), self.DAY, [211, 72])))
        text, = safety_zone.zone_text(query, result)
        self.assertIn(f"> {off} · 다라 · 09:00 · 4번째 줄\n> {ok} · 가나 · 10:00 · 2번째 줄", text)
        self.assertIn(f"> {ok} · 다라 · 09:00", text)
        self.assertEqual(text.count("번째 줄"), 2)  # 정상인 번호에는 붙이지 않는다.
        tabs = {"P4 응답": first[:2], "P3 응답": [header, first[3]]}
        result = json.loads(json.dumps(safety_sheet.read_book(self.book(tabs), self.DAY, [211])))
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [211]), result)
        self.assertIn("답이 서로 다름", text)
        self.assertIn("P3 응답 탭 2번째 줄", text)
        self.assertIn("P4 응답 탭 2번째 줄", text)

    async def test_every_number_links_to_its_row(self):
        page = (
            r'items.push({name: "P4 \x27응답\x27", pageUrl: "https:\/\/docs.google.com\/x?gid\x3d11", gid: "11",initialSheet: true});'
            r'items.push({name: "P3", pageUrl: "https:\/\/docs.google.com\/y", gid: "22",initialSheet: false});'
        )
        self.assertEqual(safety_zone.tab_ids(page), {"P4 '응답'": "11", "P3": "22"})
        self.assertEqual(safety_zone.tab_ids('<li id="sheet-button-7"><a href="#">가 &amp; 나</a></li>'), {"가 & 나": "7"})
        self.assertEqual(safety_zone.tab_ids("<html>로그인</html>"), {})
        self.addCleanup(safety_zone.tab_cache.clear)

        header = ["타임스탬프", "이름", "TBM 넘버", "작업 진행/취소여부", "소속"]

        def row(number, status="정상 작업 진행", hour=10, team="가나"):
            return [datetime(2026, 12, 28, hour), "가", number, status, team]

        off = row(211, "오전 작업 취소", 9, "다라")
        tabs, body, calls = {"P4 '응답'": [header, row(211), row(72, hour=8), row(72, hour=9, team="다라")], "P3": [header, off]}, page, []

        async def handler(request):
            calls.append(1)
            if body is None:
                raise web.HTTPForbidden
            return web.Response(text=body)

        client = await self.client(handler)
        self.assistant.set_zone_sheet("a" * 30)
        base = "https://docs.google.com/spreadsheets/d/" + "a" * 30 + "/edit#"

        async def ask(numbers="211 72"):
            with patch("safety_zone.download", AsyncMock(return_value=self.book(tabs))):
                query = safety_zone.zone_query(f"12/28 {numbers}", self.DAY)
                return safety_zone.zone_text(query, await safety_zone.look_up(client, query))

        text, = await ask()
        self.assertIn(f"[P3 탭 2번째 줄](<{base}gid=22&range=A2>)", text)
        self.assertIn(f"[P4 '응답' 탭 2번째 줄](<{base}gid=11&range=A2>)", text)
        self.assertIn(f"✅ **정상작업진행**　[↗ 시트](<{base}gid=11&range=A4>)", text)  # 마지막 답의 줄
        await ask()
        self.assertEqual(len(calls), 1)  # 탭 번호는 한 번만 읽는다.
        # 어떤 문제가 생겨도 답은 그대로 나오고 링크만 빠진다.
        for body in ("모르는 화면", None):
            safety_zone.tab_cache.clear()
            text, = await ask()
            self.assertNotIn("](<", text)
            self.assertIn("P3 탭 2번째 줄", text)
            self.assertIn("**72번**　✅ **정상작업진행**\n", text)
        with patch.object(self.assistant, "session", None):
            self.assertIn("✅", (await ask())[0])

        async def slow(request):
            await asyncio.sleep(5)

        client = await self.client(slow)
        with patch("safety_zone.LINK_SECONDS", 0.05):
            self.assertIn("✅", (await ask())[0])
        client = await self.client(handler)
        tabs = {"응답": [header, row(211), off]}
        text, = await ask("211")
        self.assertIn(f"[3번째 줄](<{base}range=A3>)", text)

        for tabs in (
            {"가" * 30: [header, *(row(n) for n in range(100, 150))]},
            {"가" * 30: [header, *(row(n, status, hour, f"업체{hour}" * 8) for n in range(100, 150) for hour in range(1, 10)
                                 for status in ("정상 작업 진행", "오전 작업 취소"))], "나": [header]},
        ):
            safety_zone.tab_cache.clear()
            body = 'name: "' + "가" * 30 + '", gid: "1234567890"'
            texts = await ask("100~149")
            self.assertLessEqual(max(map(len, texts)), 2000)
            for number in range(100, 150):
                block = "\n".join(texts).split(f"**{number}번**")[1].split("번**")[0]
                self.assertIn("](<", block)  # 번호마다 링크가 있다.

    def entries(self, *rows, day=28):
        header = ["타임스탬프", "1) 이름", "2) TBM 넘버", "2-2) 작업 진행/취소여부", "3) 소속"]
        body = [[datetime(2026, 12, *when), name, number, status, team] for when, name, number, status, team in rows]
        data = self.book({"설문지 응답 시트1": [header, *body]})
        return json.loads(json.dumps(safety_sheet.read_team(data, date(2026, 12, day), safety_zone.TEAM)))

    def test_missing_entries(self):
        ok, us, them = "정상 작업 진행", "제이케이이앤에스", "가나건설"
        result = self.entries(
            ((28, 9, 5), "김가", 192, ok, us), ((28, 16, 5), "김가", 192, ok, us),  # 같은 답이 두 번이어도 둘 다 본다.
            ((28, 11, 59), "이나", 197, ok, us), ((28, 13), "박다", "210, 211", ok, "JK 이앤에스"),
            ((28, 8), "최라", 215, "전일 작업 취소 (오전/오후 종일)", us), ((28, 8), "정마", "모름", ok, us),
            ((28, 8), "남의이름", 92, ok, them), ((28, 8), "남의이름", 300, ok, them),
            ((27, 9), "한바", 92, ok, us), ((26, 9), "옛날", 92, ok, us), ((27, 9), "한바", 77, ok, us), ((1, 9), "한바", 300, ok, us),
        )
        self.assertNotIn("남의이름", json.dumps(result, ensure_ascii=False))
        night = datetime(2026, 12, 28, 19, 50)
        (text,), paste, verdict = safety_zone.missing_text(safety_zone.missing_query("누락", self.DAY), result, night)
        for part in (
            "한쪽 빠짐 **3개** · ❌ 입력 없음 **1개** · ✅ 완료 **2개**",
            "> **197번** 이나 · 오전 ✅ 11:59 · 오후 ❌", "> **210번** 박다 · 오전 ❌ · 오후 ✅ 13:00", "> **92번** · 최근 입력 한바 12/27",
            "> 최라 · 전일 취소로 등록 · 215", "> 김가 · 192", "> 정마 · 모름", "담당이 아닐 수 있음): 300", "아무도 없음: 77",
        ):
            self.assertIn(part, text)
        self.assertEqual(text.count("**") % 2, 0)
        self.assertEqual(paste, "12/28 그레이존 입력 누락\n92번 오전·오후\n197번 오후 (이나)\n210번 오전 (박다)\n211번 오전 (박다)")
        self.assertEqual(verdict, "## ❌ 아직 전체 등록 안 됨\n6개 중 **2개 완료** · **4개 남음**")
        # 오전에는 오후 것을 누락이라고 하지 않는다.
        (text,), paste, verdict = safety_zone.missing_text(safety_zone.ZoneQuery(self.DAY, [197]), result, datetime(2026, 12, 28, 11, 59))
        self.assertIn("✅ 완료 **1개**", text)
        self.assertEqual(paste, "")
        self.assertIn("## ✅ 물어본 번호 모두 오전 등록 완료\n**1개** 모두 오전 등록됨\n-# 오후", verdict)
        # 명단이 있으면 담당자 이름으로, 대신 입력한 사람도 알 수 있게
        roster = "누락 12/28\nP4L\n\n김가 192 (그레이존, 천장 속)\n오전 오후 완료\n강사 197 (그레이존, DS)\n윤아 93 (그레이존)"
        (text,), paste, verdict = safety_zone.missing_text(safety_zone.missing_query(roster, self.DAY), result, night)
        self.assertIn("> **197번** 강사 담당 · 이나 입력 · 오전 ✅ 11:59 · 오후 ❌", text)
        self.assertIn("> 윤아 · **93번**", text)
        self.assertIn("명단에 없는 번호로 들어온 입력", text)
        self.assertIn("윤아 93번 오전·오후\n197번 오후 (강사)", paste)
        many = self.entries(*(((28, 9), "가" * 20 + str(n), n, ok, us) for n in range(100, 400)))
        texts, *_ = safety_zone.missing_text(safety_zone.missing_query("누락", self.DAY), many, night)
        self.assertLessEqual(max(map(len, texts)), 1901)
        for number in range(100, 400):
            self.assertIn(f"**{number}번**", "\n".join(texts))

    def test_fast_and_slow_reading_agree(self):
        header = ["타임스탬프", "1) 이름", "2) TBM 넘버", "2-2) 작업 진행/취소여부", "3) 소속"]
        random = Random(7)
        rows = [[
            random.choice([datetime(2026, 12, random.randint(20, 29), random.choice([0, 11, 12, 23]), random.choice([0, 59]), random.choice([0, 29, 59]))] * 9
                          + [None, "2026-12-28 09:00", "미정"]),
            random.choice(["김가", None, " 이나 "]), random.choice([random.randint(1, 60), "12, 13", "14번", "모름", None, 15.0, "016", True]),
            random.choice(["정상 작업 진행", "정상  작업 진행", "오전 작업 취소", None, "전일 작업\n취소 (오전/오후 종일)"]),
            random.choice(["제이케이이앤에스", "가나", None]),
        ] for _ in range(3000)]
        rows[100:100] = [[]] * 3
        data = self.book({"가 응답": [header, *rows[:2000]], "메모": [[], ["아무 글"]], "나 응답": [header, *rows[2000:]]})
        numbers = list(range(1, 61))
        for read in (lambda: safety_sheet.read_book(data, self.DAY, numbers), lambda: safety_sheet.read_team(data, self.DAY, safety_zone.TEAM)):
            fast = read()
            self.assertTrue(fast.pop("fast"))
            with patch("safety_sheet.fast_sheets", side_effect=ImportError):  # 호스팅에 설치되지 않은 경우
                slow = read()
            self.assertNotIn("fast", slow)
            self.assertEqual(json.dumps(fast, default=str), json.dumps(slow, default=str))
        # 시각이 숫자로만 읽히면 빠른 방식을 쓰지 않는다.
        data = self.book({"응답": [header, [46384.4, "김가", 222, "정상 작업 진행", "가나"]]})
        self.assertNotIn("fast", safety_sheet.read_book(data, self.DAY, [222]))

    async def test_reader_is_not_left_running(self):
        started, make = [], asyncio.create_subprocess_exec

        async def start(*args, **options):
            started.append(await make(*args, **options))
            return started[-1]

        with patch("asyncio.create_subprocess_exec", start), patch("safety_zone.download", AsyncMock(side_effect=SafetyError("막힘"))):
            with self.assertRaisesRegex(SafetyError, "막힘"):
                await safety_zone.read_sheet(None, "a" * 30, self.DAY, [222])
        self.assertIsNotNone(started[0].returncode)
        # 줄이 짧거나 비어 있어도 읽는다.
        header = ("타임스탬프", "이름", "번호", "진행여부", "소속")
        sheet = SimpleNamespace(title="응답", iter_rows=lambda values_only: iter([header, (), (datetime(2026, 12, 28, 9), "김가", 7, "정상")]))
        self.assertEqual(safety_sheet.team_entries([sheet], self.DAY, "JK")["others"], [7])
        self.assertIn("정상", safety_sheet.form_answers([sheet], self.DAY, [7])["found"]["7"][0])

    def test_verdict_at_the_bottom(self):
        ok, us, night = "정상 작업 진행", "제이케이이앤에스", datetime(2026, 12, 28, 20)
        full = self.entries(*(((28, hour), "다른이", number, ok, us) for hour in (9, 15) for number in (38, 43)))

        def verdict(text, result=full):
            return safety_zone.missing_text(safety_zone.missing_query(text, self.DAY), result, night)

        roster = "12/28 그레이존\n김가 38\n이나 43"
        (text,), paste, last = verdict(roster)
        self.assertEqual((paste, last), ("", "## ✅ 담당 그레이존 전체 등록 완료\n**2개** 모두 오전·오후 등록됨"))  # 대신 입력해도 완료
        self.assertIn("> 김가 담당 · 다른이 입력 · 38", text)
        self.assertIn("❌ 아직 전체 등록 안 됨\n3개 중 **2개 완료** · **1개 남음**", verdict(roster + "\n박다 51")[2])
        self.assertIn("⚠️ 직접 확인 필요", verdict(roster + "\n박다 5B1")[2])
        self.assertIn("찾은 누락 없음", verdict("누락")[2])
        odd = self.entries(((28, 9), "가", 38, ok, us))
        odd["entries"][0][2] = ""
        self.assertIn("⚠️ 직접 확인 필요\n1개 중 **0개 완료**", verdict("누락 38", odd)[2])

    def test_missing_question_is_not_a_memo(self):
        day = lambda text: getattr(safety_zone.missing_query(text, self.DAY), "day", None)
        numbers = lambda text: getattr(safety_zone.missing_query(text, self.DAY), "numbers", None)
        for text in ("누락", "/누락", "그레이존 누락", "입력 누락 확인", "누락 오늘", "누락 확인해줘", "누락?"):
            self.assertEqual((day(text), numbers(text)), (self.DAY, []), text)
        self.assertEqual((day("누락 12/27"), numbers("누락 12/27")), (date(2026, 12, 27), []))
        self.assertEqual(numbers("누락 12/27 92 93 197~199"), [92, 93, 197, 198, 199])
        for text in ("누락 볼트 3개", "안전고리 체결 누락", "누락된 안전난간", "P4L 7F 누락", "12/28 222", "누락방지망 미설치"):
            self.assertIsNone(safety_zone.missing_query(text, self.DAY), text)

    PLAIN = (
        "♧ 2026.12.28 그레이존\n\n■평택 FAB Retrofit 2차\n\n■P3L - 사외\n\n김가나 38\n이다라 43\n김가나 61, 62\n\n\nP4L\n\n"
        "이다라 192\n박마 197\nP2L\n박마 10\n\n확인\n"
    )

    def test_plain_roster_with_names_and_numbers(self):
        later = date(2026, 12, 30)
        for text in (self.PLAIN, "누락\n" + self.PLAIN):
            query = safety_zone.missing_query(text, later)
            self.assertEqual((query.day, query.numbers, query.unread), (self.DAY, [38, 43, 61, 62, 192, 197, 10], []))
        self.assertIsNone(safety_zone.missing_query(self.PLAIN, date(2026, 12, 27)))  # 앞날의 명단
        self.assertIsNone(safety_zone.missing_query("P4L\n김가 192 (그레이존, DS)\n이나 197 (그레이존)", later))
        ok, us = "정상 작업 진행", "제이케이이앤에스"
        result = self.entries(
            *(((28, hour), name, number, ok, us) for hour in (9, 15) for name, number in (("이다라", 43), ("이다라", 192), ("박마", 10))),
            ((28, 9), "박마", 197, ok, us), ((28, 9), "김가나", 39, ok, us),
        )
        (text,), paste, verdict = safety_zone.missing_text(query, result, datetime(2026, 12, 28, 20))
        for part in ("한쪽 빠짐 **1개** · ❌ 입력 없음 **3개** · ✅ 완료 **3개**", "> 김가나 · **38, 61, 62번**",
                     "> **197번** 박마 · 오전 ✅ 09:00 · 오후 ❌", "> 이다라 · 43, 192", "> 김가나 · 39번"):
            self.assertIn(part, text)
        self.assertEqual(paste, "12/28 그레이존 입력 누락\n김가나 38, 61, 62번 오전·오후\n197번 오후 (박마)")
        # 평소처럼 보내면 정상인 줄 밑에 완료를 쓴다.
        normal = {"form": True, "found": {str(number): [ok] for number in (43, 62, 192, 197)}}
        filled, count = safety_zone.fill_roster(safety_zone.zone_query(self.PLAIN, later), normal, safety_zone.MORNING)
        self.assertEqual(count, 3)
        self.assertIn(f"박마 197\n{safety_zone.MORNING}\nP2L\n박마 10\n\n확인", filled)
        self.assertEqual(safety_zone.zone_query("그레이존 근처 정리\n대차 2\n안전고리 체결 3", later), None)
        self.assertIsNone(safety_zone.zone_query("P4L 7F\n대차 2\n사다리 3", later))
        self.assertEqual(safety_zone.zone_query("그레이존\n김가 12\n박다 13\n이나 3B8", later).unread, ["이나 3B8"])
        self.assertEqual(safety_zone.pick_day("2026.12.28 222", later)[0], self.DAY)
        self.assertEqual(safety_zone.zone_query("그레이존 2026.13.40 222", later), None)

    async def test_missing_through_the_bot(self):
        header = ["타임스탬프", "이름", "TBM 넘버", "작업 진행/취소여부", "소속"]
        data = self.book({"응답": [header, [datetime(2026, 12, 28, 9), "김가", 192, "정상 작업 진행", "제이케이이앤에스"]]})

        async def handler(request):
            return web.Response(body=data)

        client = await self.client(handler)
        self.assistant.set_zone_sheet("a" * 30)
        with patch("safety_zone.today_kst", return_value=datetime(2026, 12, 28, 20)):
            message = make_message("누락")
            self.assertTrue(await safety_zone.answer_zone(client, message))
            texts = [call.args[0] for call in message.channel.send.await_args_list]
            self.assertIn("**192번** 김가 · 오전 ✅ 09:00 · 오후 ❌", texts[0])
            self.assertTrue(texts[-1].startswith("## ❌ 아직"))
            self.assertEqual(texts[1], "```\n12/28 그레이존 입력 누락\n192번 오후 (김가)\n```")
            message = make_message("♧ 2026.12.28 그레이존\n\n■P3L\n\n김가 192\n이나 38")
            self.assertTrue(await safety_zone.answer_zone(client, message))
            self.assertIn("> 이나 · **38번**", message.channel.send.await_args_list[0].args[0])
            with self.assertRaisesRegex(SafetyError, "아직 오지 않은"):
                await safety_zone.answer_zone(client, make_message("누락 12/29"))
            self.assertFalse(await safety_zone.answer_zone(client, make_message("누락 볼트 3개")))
            client.can_use_safety = lambda user_id: True
            interaction = SimpleNamespace(user=SimpleNamespace(id=1), response=AsyncMock(), followup=AsyncMock())
            await safety_zone.zone_command(client, interaction, "누락", "12/28")
            self.assertIn("**192번**", interaction.followup.send.await_args_list[0].args[0])

    def test_roster_edge_cases(self):
        good = {"tabs": [], "form": True, "found": {str(n): ["정상 작업 진행"] for n in (194, 222)}}
        good["found"]["199"] = ["전일 작업 취소"]
        # 한 줄에 번호가 둘이면 둘 다 정상일 때만 채운다.
        for line, count in (("가나다 194, 222(그레이존)", 1), ("가나다 194, 199(그레이존)", 0), ("가나다 194 500(그레이존)", 0)):
            self.assertEqual(safety_zone.fill_roster(safety_zone.zone_query(line, self.DAY), good, "완료")[1], count, line)
        query = safety_zone.zone_query("12/27 명단\n가나다 194(그레이존)\nP4L 라마 222(그레이존)", self.DAY)
        self.assertEqual((query.day, query.numbers, query.unread), (date(2026, 12, 27), [194], ["P4L 라마 222(그레이존)"]))
        self.assertIn("번호를 읽지 못한 줄\n> P4L 라마 222", safety_zone.zone_text(query, good)[0])
        self.assertEqual(safety_zone.fill_roster(query, good, "완료")[1], 1)
        started = time.monotonic()
        for line in ("가나다 " + "1" * 3000, "가" * 3000, "가나다 " + "1 , " * 900, " " * 3000, "그레이존 " + "9" * 3000):
            safety_zone.zone_query(line, self.DAY)
            safety_zone.zone_query(line + "그레이존", self.DAY)
        self.assertLess(time.monotonic() - started, 1)
        with self.assertRaisesRegex(SafetyError, "50개까지"):
            safety_zone.zone_query("그레이존 " + " ".join(map(str, range(100, 151))), self.DAY)

    def test_the_day_is_never_guessed_wrong(self):
        query = safety_zone.zone_query("그레이존 2026-12-27 72", self.DAY)
        self.assertEqual((query.day, query.numbers), (date(2026, 12, 27), [72]))
        for text in ("그레이존 12.27 72", "그레이존 12-27 72", "그레이존 1227 72", "12/27 72", "12월27일 72번", "어제 72"):
            query = safety_zone.zone_query(text, self.DAY)
            self.assertEqual((query.day, query.numbers), (date(2026, 12, 27), [72]), text)
        for text in ("그레이존 13/45 72", "그레이존 12/27 12/28 72", "그레이존 12/2772", "그레이존 9999 72", ):
            self.assertIsNone(safety_zone.zone_query(text, self.DAY), text)

    def test_questions_and_memos_are_told_apart(self):
        for text, numbers in (
            ("12/28 222", [222]), ("12월 28일 222번 정상작업인지 확인해줘".replace("확인해줘", "알려줘"), [222]), ("오늘 222번", [222]),
            ("그레이존 222, 199", [222, 199]), ("12/28 72", [72]), ("/그레이존 12/28 72", [72]), ("12/28  72번 43번", [72, 43]), ("오늘 7번", [7]), ("그레이존 12/28일 94번", [94]),
        ):
            query = safety_zone.zone_query(text, self.DAY)
            self.assertEqual((query.day, query.numbers), (self.DAY, numbers), text)
        for text in ("222", "12/28 일지", "12/28", "오늘", "1번 삭제해줘", "오늘 10번 완료", "12/28 7F 222 대차 스토퍼 미체결",
                     "어제 7F 대차 보양 터짐", "그레이존 222 앞 자재 방치"):
            self.assertIsNone(safety_zone.zone_query(text, self.DAY), text)
        self.assertEqual(safety_zone.zone_query("12/31 222", date(2027, 1, 2)).day, date(2026, 12, 31))

    def test_many_numbers_at_once(self):
        for text, numbers in (
            ("12/28\n72\n199번\n222\n213\n214", [72, 199, 222, 213, 214]), ("12/28 72~75", [72, 73, 74, 75]),
            ("12/28 72번 ~ 74번, 222", [72, 73, 74, 222]), ("그레이존 1228 72~73", [72, 73]), ("12/28 72 72 71~73", [72, 71, 73]),
            ("12/28\n1. 72\n2. 222\n3. 199", [72, 222, 199]), ("오늘\n1) 72\n2) 22", [72, 22]),
            ("12/28 " + " ".join(map(str, range(100, 150))), list(range(100, 150))),
        ):
            query = safety_zone.zone_query(text, self.DAY)
            self.assertEqual((query.day, query.numbers), (self.DAY, numbers), text)
        for text in ("12/28 1~3층 자재 방치", "12/28\n7F 대차\n8F 덮개\n9F 전선\n72", "오늘 1~3번 완료", "12/28 72~", "12/28 1~20000"):
            if text == "12/28 72~":
                self.assertEqual(safety_zone.zone_query(text, self.DAY).numbers, [72])
            else:
                self.assertIsNone(safety_zone.zone_query(text, self.DAY), text)
        for text, problem in (("12/28 100~400", "50개까지"), ("12/28 80~72", "거꾸로")):
            with self.assertRaisesRegex(SafetyError, problem):
                safety_zone.zone_query(text, self.DAY)

    def test_many_numbers_start_with_a_summary(self):
        ok, off = "정상 작업 진행", "전일 작업 취소"
        found = {"72": [ok], "199": [off], "213": [ok, off], "214": [], "222": [ok]}
        result = {"tabs": [], "form": True, "found": found, "last": {}}
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [72, 199, 213, 214, 222, 500]), result)
        self.assertIn("**모두 6개**\n✅ 정상작업진행 **2개** · 72, 222\n⛔ 정상 작업 아님 **1개** · 199\n"
                      "⚠️ 직접 확인 **1개** · 213\n🔎 답 없음 **2개** · 214, 500\n", text)
        self.assertLess(text.index("**199번**"), text.index("**72번**"))  # 확인할 것이 먼저 나온다.
        for number in (72, 199, 213, 214, 222, 500):
            self.assertIn(f"**{number}번**", text)
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [72]), result)
        self.assertNotIn("모두", text)
        # 설문지 모양이 아니면 요약에도 정상이라고 쓰지 않는다.
        text = "".join(safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [72, 222]), {**result, "form": False}))
        self.assertNotIn("✅", text)
        many = {**result, "found": {str(n): [ok + " · 가나다라 · 08:00"] for n in range(100, 150)}}
        texts = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, list(range(100, 150))), many)
        self.assertLessEqual(len(texts), 4)
        self.assertLessEqual(max(map(len, texts)), 2000)
        self.assertEqual("".join(texts).count("번**　✅"), 50)

    def test_roster_is_filled_only_where_the_sheet_says_so(self):
        query = safety_zone.zone_query(ROSTER, self.DAY)
        self.assertEqual(query.numbers, [194, 199, 222])
        ok = ["정상 작업 진행 · 가나"]
        found = {"tabs": ["현황"], "form": True, "found": {"194": ["보류"], "199": ok, "222": ok}}
        self.assertEqual(safety_zone.fill_roster(query, found, "정상작업진행"), (ROSTER + "\n정상작업진행", 1))
        found["found"]["194"] = ok
        self.assertEqual(safety_zone.fill_roster(query, found, "정상작업진행")[1], 2)
        done = safety_zone.zone_query(ROSTER.replace("222(그레이존,천장속", "222(그레이존) 완료"), self.DAY)
        self.assertEqual(safety_zone.fill_roster(done, found, "정상작업진행")[1], 1)
        text, = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, [194, 222, 500]), found)
        self.assertIn("**194번**　✅", text)
        self.assertIn("**500번**　시트에 없습니다", text)
        many = {"tabs": ["가" * 90] * 50, "form": True, "found": {str(n): ["*" * 300] * 6 for n in range(100, 130)}}
        for numbers in ([100], range(100, 130)):
            texts = safety_zone.zone_text(safety_zone.ZoneQuery(self.DAY, list(numbers)), many)
            self.assertLessEqual(max(map(len, texts)), 2000)

    async def client(self, handler, admin=True):
        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.assistant.session = SimpleNamespace(get=lambda url, **options: session.get(server.make_url("/sheet"), **options))
        return SimpleNamespace(safety=self.assistant, is_admin_id=lambda user_id: admin, restore_members=AsyncMock())

    async def test_link_then_question_then_roster(self):
        data = self.answers((28, 194, False), (28, 222, True), (27, 222, False))

        async def handler(request):
            return web.Response(body=data)

        client = await self.client(handler)
        link = "https://docs.google.com/spreadsheets/d/" + "a" * 30 + "/edit?usp=sharing"
        with patch("safety_zone.today_kst", return_value=self.at(28)):
            with self.assertRaisesRegex(SafetyError, "등록된 그레이존 시트가 없습니다"):
                await safety_zone.answer_zone(client, make_message("12/28 222"))
            client.restore_members.assert_awaited_once()
            message = make_message(link)
            self.assertTrue(await safety_zone.answer_zone(client, message))
            self.assertIn("등록했습니다", message.channel.send.await_args.args[0])
            message = make_message("12/28 222")
            await safety_zone.answer_zone(client, message)
            self.assertIn("**222번**　✅ **정상작업진행**", message.channel.send.await_args.args[0])
            message = make_message(ROSTER)
            await safety_zone.answer_zone(client, message)
            view = message.channel.send.await_args.kwargs["view"]
            self.assertEqual(message.channel.send.await_args.args[0], f"```\n{ROSTER}\n오전 작업완료(정상작업진행)\n```")
            interaction = make_interaction(self.assistant)
            await view.afternoon.callback(interaction)
            self.assertIn("오후 작업완료(정상작업진행)\n```", interaction.response.edit_message.await_args.kwargs["content"])
            # 날마다 다른 양식: 정상인 줄마다 바로 밑에 쓰고 나머지는 그대로 둔다.
            form = "P4L\n\n가나다 194 (그레이존, 천장 속)\n라마바 222 (그레이존, DS)\n사아자 500 (그레이존)\n차카타 222 (그레이존)"
            message = make_message(form)
            await safety_zone.answer_zone(client, message)
            self.assertEqual(message.channel.send.await_args.args[0], (
                "```\nP4L\n\n가나다 194 (그레이존, 천장 속)\n라마바 222 (그레이존, DS)\n오전 작업완료(정상작업진행)\n"
                "사아자 500 (그레이존)\n차카타 222 (그레이존)\n오전 작업완료(정상작업진행)\n```"
            ))
            message = make_message("P4L\n가나다 194 (그레이존)")
            await safety_zone.answer_zone(client, message)
            self.assertIn("채우지 않았습니다", message.channel.send.await_args.args[0])
            self.assertFalse(await safety_zone.answer_zone(client, make_message("7F 대차 보양 터짐")))
        with patch("safety_zone.today_kst", return_value=self.at(27)):
            message = make_message("12/28\n가나다 222 (그레이존)")
            await safety_zone.answer_zone(client, message)
            self.assertTrue(message.channel.send.await_args.args[0].endswith("(그레이존)\n정상작업진행\n```"))
        with patch("safety_zone.today_kst", return_value=self.at(28)):
            client.is_admin_id = lambda user_id: False
            with self.assertRaisesRegex(SafetyError, "관리자만"):
                await safety_zone.answer_zone(client, make_message(link))

        # 주소는 관리자의 보관 파일에만 들어가고, 거기서만 되살아난다.
        self.assertNotIn("sheet", self.assistant.export_user(1))
        backup = self.assistant.export_user(1, admin=True)
        with self.assistant.connection:
            self.assistant.connection.execute("DELETE FROM settings")
        self.assistant.import_user(1, backup, own_file=True)
        self.assertEqual(self.assistant.zone_sheet(), "")
        self.assistant.import_user(1, backup, own_file=True, admin=True)
        self.assertEqual(self.assistant.zone_sheet(), "a" * 30)

    async def test_slash_command(self):
        data = self.answers((27, 72, True), (28, 72, False), (28, 222, True))

        async def handler(request):
            return web.Response(body=data)

        client = await self.client(handler)
        client.can_use_safety = lambda user_id: True

        async def ask(numbers, day=""):
            interaction = make_interaction(self.assistant)
            with patch("safety_zone.today_kst", return_value=self.at(28)):
                await safety_zone.zone_command(client, interaction, numbers, day)
            interaction.response.defer.assert_awaited_once()
            self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
            return interaction.followup.send.await_args.args[0]

        self.assertIn("등록된 그레이존 시트가 없습니다", await ask("72"))
        self.assistant.set_zone_sheet("a" * 30)
        self.assertIn("**72번**　⛔", await ask("72"))
        self.assertIn("**72번**　✅", await ask("72번", "12/27"))
        self.assertIn("12/27", await ask("12/27 72"))  # 번호 칸에 날짜까지 적어도 된다.
        both = await ask("72, 222", "오늘")
        self.assertIn("**222번**　✅", both)
        for numbers, day in (("대차 보양", ""), ("72", "모레"), ("72", "28일"), ("72", "13/45")):
            self.assertIn("번호를 읽지 못했습니다", await ask(numbers, day), (numbers, day))
        self.assertIn("12/27", await ask("72", "1227"))
        client.can_use_safety = lambda user_id: False
        self.assertIn("사용 권한이 없습니다", await ask("72"))
        self.assertIsNotNone(discord_bot.tree.get_command("그레이존"))

    async def test_sheet_errors_are_explained(self):
        replies = [web.Response(status=403), web.Response(status=500), web.Response(text="<html>"), web.Response(body=b"PK broken")]

        async def handler(request):
            return replies.pop(0)

        client = await self.client(handler)
        self.assistant.set_zone_sheet("a" * 30)
        for expected in ("링크가 있는 모든 사용자", "응답 500", "로그인 화면", "읽지 못했습니다"):
            context = self.assertLogs("safety", "ERROR") if expected == "읽지 못했습니다" else contextlib.nullcontext()
            with context, patch("safety_zone.sheet_tabs", AsyncMock(return_value={})), \
                     self.assertRaisesRegex(SafetyError, expected):
                await safety_zone.answer_zone(client, make_message("그레이존 222"))


if __name__ == "__main__":
    unittest.main()
