"""봇을 켜기 전에 토큰과 디스코드 연결을 점검한다. 콘솔에 한국어로 원인을 남기고, 토큰 값은 절대 적지 않는다."""
import asyncio
import logging
import re

import aiohttp
import discord
from discord.http import Route

log = logging.getLogger("shuffle-bot")
MAX_WAIT = 3600


def clean_token(value: str | None) -> str:
    """Drop what often gets pasted along with a token: quotes, spaces, "Bot " and "DISCORD_TOKEN="."""
    value = re.sub(r"[\s\u200b-\u200d\ufeff\"'`“”‘’]", "", value or "")
    value = re.sub(r"^(?:DISCORD_TOKEN=)?(?:Bot(?=[\w-]+\.))?", "", value)
    return "" if value.startswith("여기에_") else value


def token_choices(host: str | None, file: str | None) -> list[tuple[str, str]]:
    """(where, token), the hosting's own setting first. A different token in .env is kept as a second choice."""
    choices = []
    for where, value in (("호스팅 설정", host), (".env 파일", file)):
        token = clean_token(value)
        if token and token not in [known for _, known in choices]:
            choices.append((where, token))
    return choices


async def ask(session: aiohttp.ClientSession, path: str, token: str) -> tuple[int, dict, float]:
    """(status, answer, seconds to wait)."""
    async with session.get(f"{Route.BASE}{path}", headers={"Authorization": f"Bot {token}"}) as response:
        try:
            data = await response.json(content_type=None)
        except ValueError:
            data = None
        try:
            wait = float(response.headers.get("Retry-After") or 0)
        except ValueError:
            wait = 0
        return response.status, data if isinstance(data, dict) else {}, wait


async def find_token(choices: list[tuple[str, str]]) -> str | None:
    """Wait until Discord answers and return the token that works, or None when Discord refuses all of them."""
    delay = 5
    timeout = aiohttp.ClientTimeout(total=20)
    agent = {"User-Agent": f"DiscordBot (https://github.com/Rapptz/discord.py {discord.__version__})"}
    if len(choices) > 1:
        log.warning("토큰이 호스팅 설정과 .env 파일에 서로 다르게 들어 있습니다. 되는 것을 찾아 씁니다.")
    while True:
        wait, problem, refused = 0.0, "", 0
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=agent, trust_env=False) as session:
                for where, token in choices:
                    status, data, wait = await ask(session, "/users/@me", token)
                    if status == 401:
                        refused += 1
                        log.error("❌ %s의 토큰을 디스코드가 거절했습니다(401). 예전 토큰이거나 일부가 빠졌습니다.", where)
                        continue
                    if status != 200:
                        problem = f"디스코드가 이 호스팅의 요청을 막았습니다(응답 {status})"
                        break
                    log.info("✅ 토큰 정상(%s): %s", where, data.get("username"))
                    status, data, _ = await ask(session, "/gateway/bot", token)
                    limit = data.get("session_start_limit") or {}
                    if status == 200 and "remaining" in limit:
                        log.info("오늘 남은 접속 횟수: %s / %s", limit["remaining"], limit.get("total"))
                        if limit["remaining"] <= 0:
                            wait = limit.get("reset_after", 0) / 1000 + 5
                            problem = "재시작이 너무 많아 오늘 접속 횟수를 다 썼습니다"
                            break
                    return token
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
            problem = f"호스팅에서 디스코드에 연결하지 못했습니다({type(error).__name__})"
        if not problem and refused == len(choices):
            return None
        wait = min(max(wait, delay), MAX_WAIT)
        log.warning("⏳ %s. %d초 뒤 다시 확인합니다. 재시작을 누르지 말고 기다려 주세요.", problem, wait)
        await asyncio.sleep(wait)
        delay = min(delay * 2, 300)
