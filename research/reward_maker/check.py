"""Pre-flight check: can this machine run the paper test? Exits non-zero if not.

    python -m research.reward_maker.check
"""
from __future__ import annotations

import asyncio
import sys
import time

from oraclebook.adapters.polymarket.feed import WS_URL
from research.reward_maker import markets
from research.reward_maker.engine import MarketSpec
from research.reward_maker.news import MAX_BATCH, NewsWatcher, _fetch, parse_feed

SLOW_MODEL = 60.0


async def _first_book(token: str) -> str:
    import aiohttp

    async with aiohttp.ClientSession(trust_env=True) as session, session.ws_connect(WS_URL) as ws:
        await ws.send_json({"assets_ids": [token], "type": "market", "level": 2})
        while True:
            message = await ws.receive()
            if message.type != aiohttp.WSMsgType.TEXT:
                raise ConnectionError(f"socket closed: {message.type.name}")
            if '"bids"' in message.data:
                return "order book received"


def check_markets(found: list[MarketSpec]) -> str:
    found += markets.select(50)
    if not found:
        raise RuntimeError("no eligible markets")
    return f"{len(found)} eligible markets"


def check_books(found: list[MarketSpec]) -> str:
    return asyncio.run(asyncio.wait_for(_first_book(found[0].yes), 20))


def check_news(watcher: NewsWatcher, headlines: list[str]) -> str:
    for url in watcher.feeds:
        headlines += [title for title, _ in parse_feed(_fetch(url))]
    if not headlines:
        raise RuntimeError("feeds returned no headlines")
    return f"{len(headlines)} headlines from {len(watcher.feeds)} feeds"


def check_model(
    watcher: NewsWatcher, found: list[MarketSpec], headlines: list[str]
) -> str:
    if not watcher.enabled:
        raise RuntimeError("LLM_BASE_URL and LLM_MODEL are not set")
    start = time.time()
    batch = headlines[:MAX_BATCH]
    hit = watcher.affected(batch, [s.question for s in found])
    seconds = time.time() - start
    if seconds > SLOW_MODEL:
        raise RuntimeError(f"{seconds:.0f}s per batch; use a smaller model (max {SLOW_MODEL:.0f}s)")
    return f"{watcher.model}: {len(batch)} headlines in {seconds:.0f}s, {len(hit)} markets flagged"


def main() -> None:
    watcher, found, headlines = NewsWatcher(), [], []
    checks = (
        ("Polymarket markets", lambda: check_markets(found)),
        ("Polymarket books", lambda: check_books(found)),
        ("News feeds", lambda: check_news(watcher, headlines)),
        ("Model", lambda: check_model(watcher, found, headlines)),
    )
    failed = False
    for name, check in checks:
        try:
            line = f"ok    {name}: {check()}"
        except Exception as exc:
            failed = True
            line = f"FAIL  {name}: {type(exc).__name__}: {exc}"
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
