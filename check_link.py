"""링크 페이지의 코드를 브라우저 없이 읽을 수 있는지 점검한다. 봇을 돌리는 호스팅에서 실행한다.

python check_link.py          최근 Telegram 글의 링크를 자동으로 점검
python check_link.py <주소>   지정한 링크만 점검
"""
import asyncio
import json
import re
import sys

import aiohttp
from bs4 import BeautifulSoup

from bot import TELEGRAM_URL, parse_posts

TOKEN_RE = re.compile(r"\b(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{8}\b")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ShuffleBoostMonitor/1.0)"}


def json_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)


def find_code_lines(body: str) -> list[str]:
    try:
        body = "\n".join(json_strings(json.loads(body)))
    except ValueError:
        pass
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return list(dict.fromkeys(line[:150] for line in lines if TOKEN_RE.search(line)))


async def check(session: aiohttp.ClientSession, url: str) -> bool:
    try:
        async with session.get(url) as response:
            body = await response.text(errors="replace")
            status = response.status
            challenged = response.headers.get("cf-mitigated") == "challenge"
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        print(f"[접속 실패] {url}\n    {type(error).__name__}: {error}")
        return False
    if challenged:
        print(f"[보안 확인에 막힘] {url} (HTTP {status})")
        return False
    if status != 200:
        print(f"[HTTP {status}] {url}")
        return False
    lines = find_code_lines(body)
    print(f"[{'코드 후보 발견' if lines else '열리지만 코드 없음'}] {url} ({len(body):,}자)")
    for line in lines[:10]:
        print(f"    {line}")
    return bool(lines)


async def main() -> None:
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
        urls = sys.argv[1:]
        if not urls:
            async with session.get(TELEGRAM_URL) as response:
                response.raise_for_status()
                posts = parse_posts(await response.text())
            links = [post["link"] for post in reversed(posts) if post["link"] and not post["code"]]
            urls = list(dict.fromkeys(links))[:3]
        if not urls:
            print("점검할 링크가 없습니다. 주소를 직접 지정해 주세요.")
            return
        found = False
        for url in urls:
            base = url.split("#")[0].split("?")[0].rstrip("/")
            for target in (url, f"{base}.json", f"{base}.rss"):
                found |= await check(session, target)
                await asyncio.sleep(1)
        print("\n결과:", "브라우저 없이 읽을 가능성이 있습니다." if found else "이 방식으로는 코드를 찾지 못했습니다.")


if __name__ == "__main__":
    asyncio.run(main())
