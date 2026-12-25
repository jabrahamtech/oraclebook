"""Run the reward-quoting paper test. Places no orders and needs no trading credentials.

    pip install -e ".[polymarket]"
    python -m research.reward_maker.run --db reward.sqlite3        # 28 online days, resumable
    python -m research.reward_maker.report --db reward.sqlite3

Set LLM_BASE_URL and LLM_MODEL (see news.py) to include the `llm` arm. The arms are fixed when
the database is created; restarting with the same --db resumes where it stopped.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import time
from dataclasses import asdict, replace

import structlog

from oraclebook.adapters.polymarket.feed import PolymarketFeed
from oraclebook.core.events import BookUpdate
from research.reward_maker import markets
from research.reward_maker.engine import (
    ArmMarket,
    MarketBook,
    MarketSpec,
    PaperFill,
    Policy,
    exit_price,
    yes_trade,
)
from research.reward_maker.news import MAX_BATCH, NewsWatcher

logger = structlog.get_logger()

STALE_AFTER = 120.0
MARKOUTS = {"m5": 300.0, "m60": 3600.0}
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS specs (market TEXT PRIMARY KEY, event TEXT, spec TEXT);
CREATE TABLE IF NOT EXISTS state (
    arm TEXT, market TEXT, state TEXT, trading_pnl REAL, PRIMARY KEY (arm, market));
CREATE TABLE IF NOT EXISTS daily (
    day TEXT, arm TEXT, market TEXT, reward REAL, trading_pnl REAL,
    PRIMARY KEY (day, arm, market));
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY, ts REAL, arm TEXT, market TEXT, side INTEGER, price REAL,
    size REAL, mid REAL, m5 REAL, m60 REAL);
CREATE TABLE IF NOT EXISTS news (
    ts REAL, headlines TEXT, markets TEXT, failed_feeds INTEGER, seconds REAL, error TEXT);
"""


class BookFeed(PolymarketFeed):
    """The repo's Polymarket feed on a fixed set of tokens, plus trade prints."""

    def __init__(self, engine: Experiment) -> None:
        super().__init__(engine, assets=[], intervals=[])
        self._engine = engine
        self.last_message = time.time()

    async def _discover(self) -> None:
        """Tokens come from `track`, not from up/down market discovery."""

    async def track(self, specs: list[MarketSpec]) -> None:
        new = {t: s.market_id for s in specs for t in (s.yes, s.no)}
        self._token_market.update(new)
        if new and self._ws is not None and not self._ws.closed:
            await self._ws.send_json(
                {"operation": "subscribe", "assets_ids": list(new), "level": 2}
            )

    def _ping(self, ws):
        # Called once per new connection, before any of its messages are read. Updates may
        # have been missed, so start clean.
        self._levels.clear()
        self.last_message = time.time()
        self._engine.on_disconnect()
        return super()._ping(ws)

    async def _publish_levels(self, token: str, age_ms: float) -> None:
        if token in self._engine.yes_tokens:  # the NO book is its mirror image
            await super()._publish_levels(token, age_ms)

    async def _on_message(self, raw: str) -> None:
        self.last_message = time.time()
        if '"last_trade_price"' in raw:
            data = json.loads(raw)
            for item in data if isinstance(data, list) else [data]:
                if item.get("event_type") == "last_trade_price":
                    self._engine.on_trade(
                        item["asset_id"], item["side"], float(item["price"]), float(item["size"])
                    )
        await super()._on_message(raw)

    async def reconnect_if_stale(self) -> None:
        if time.time() - self.last_message > STALE_AFTER and self._ws is not None:
            logger.warning("reward_maker.stale_feed")
            self._engine.on_disconnect()
            await self._ws.close()


class Experiment:
    """Every arm sees the same books and trades; only the reasons to pull quotes differ."""

    def __init__(self, db: sqlite3.Connection, arms: list[str], policy: Policy) -> None:
        self.db, self.policy = db, policy
        db.executescript(SCHEMA)
        config = json.dumps({"arms": arms, "policy": asdict(policy)}, sort_keys=True)
        stored = self._meta("config")
        if stored is not None and stored != config:
            raise ValueError(f"database was created with another setup: {stored}")
        self._set_meta("config", config)
        self.arms = arms
        self.ticks = int(self._meta("ticks") or 0)
        self.books: dict[str, MarketBook] = {}
        self.state: dict[tuple[str, str], ArmMarket] = {}
        self.yes_tokens: set[str] = set()
        self._tokens: dict[str, tuple[str, bool]] = {}
        for (raw,) in db.execute("SELECT spec FROM specs").fetchall():
            self.add(MarketSpec(**json.loads(raw)))
        for arm, market, raw in db.execute("SELECT arm, market, state FROM state").fetchall():
            self.state[arm, market] = ArmMarket(policy, **json.loads(raw))
        self._markouts = [
            (row, market, ts + delay, name)
            for row, market, ts, *done in db.execute("SELECT id, market, ts, m5, m60 FROM fills")
            for (name, delay), value in zip(MARKOUTS.items(), done, strict=True)
            if value is None
        ]
        db.commit()

    def add(self, spec: MarketSpec) -> None:
        self.books[spec.market_id] = MarketBook(spec)
        self.yes_tokens.add(spec.yes)
        self._tokens |= {spec.yes: (spec.market_id, True), spec.no: (spec.market_id, False)}
        for arm in self.arms:
            self.state[arm, spec.market_id] = ArmMarket(self.policy)
        self.db.execute(
            "INSERT OR IGNORE INTO specs VALUES (?, ?, ?)",
            (spec.market_id, spec.event_id, json.dumps(asdict(spec))),
        )

    def active(self) -> list[MarketSpec]:
        return [b.spec for m, b in self.books.items() if not self.state[self.arms[0], m].settled]

    # --- events --------------------------------------------------------------
    async def publish(self, topic: str, update: BookUpdate) -> None:
        """Stands in for the Bus, so books and trades stay in arrival order."""
        if update.token_id in self.yes_tokens and (update.bids or update.asks):
            self.on_book(update.token_id, update.ts, update.bids, update.asks)

    def on_book(self, token: str, ts: float, bids, asks) -> None:
        market, _ = self._tokens[token]
        book = self.books[market]
        book.update(ts, bids, asks)
        moved = book.moved() >= self.policy.move_trigger * book.spec.max_spread
        for arm in self.arms:
            s = self.state[arm, market]
            self._record(arm, market, s.advance(ts, book))
            if arm == "move" and moved:
                s.pulled_until = ts + self.policy.move_pull
            s.requote(ts, book)

    def on_trade(
        self, token: str, side: str, price: float, size: float, ts: float | None = None
    ) -> None:
        if token not in self._tokens:
            return
        ts = time.time() if ts is None else ts
        market, is_yes = self._tokens[token]
        taker, yes_price = yes_trade(is_yes, side, price)
        for arm in self.arms:
            fills = self.state[arm, market].on_trade(
                ts, taker, yes_price, size, self.books[market]
            )
            self._record(arm, market, fills)

    def on_news(self, market: str, ts: float) -> None:
        s = self.state["llm", market]
        s.pulled_until = max(s.pulled_until, ts + self.policy.news_pull)
        s.requote(ts, self.books[market])

    def on_disconnect(self) -> None:
        for book in self.books.values():
            book.clear()
        for s in self.state.values():
            s.drop_quotes()

    def tick(self, ts: float) -> None:
        """Once a minute while connected."""
        self.ticks += 1
        for (arm, market), s in self.state.items():
            if s.settled:
                continue
            book = self.books[market]
            self._record(arm, market, s.advance(ts, book))
            s.tick(ts, book)
            s.requote(ts, book)
        self._mark_out(ts)
        self.save(ts)

    # --- persistence ---------------------------------------------------------
    def _record(self, arm: str, market: str, fills: list[PaperFill]) -> None:
        for f in fills:
            row = self.db.execute(
                "INSERT INTO fills (ts, arm, market, side, price, size, mid)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f.ts, arm, market, f.side, f.price, f.size, f.mid),
            ).lastrowid
            self._markouts += [(row, market, f.ts + d, name) for name, d in MARKOUTS.items()]

    def _mark_out(self, ts: float) -> None:
        waiting = []
        for item in self._markouts:
            row, market, due, name = item
            if ts < due:
                waiting.append(item)
            elif ts - due < 300 and (mid := self.books[market].mid()) is not None:
                self.db.execute(f"UPDATE fills SET {name} = ? WHERE id = ?", (mid, row))
        self._markouts = waiting

    def save(self, ts: float) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(ts))
        for (arm, market), s in self.state.items():
            book = self.books[market]
            exit_yes = exit_price(s.inventory, book)
            if s.inventory and exit_yes is None:  # offline: keep the last mark
                self.db.execute(
                    "UPDATE state SET state = ? WHERE arm = ? AND market = ?",
                    (json.dumps(s.dump()), arm, market),
                )
                continue
            pnl = s.trading_pnl(exit_yes, book.spec.fee_rate)
            self.db.execute(
                "INSERT OR REPLACE INTO state VALUES (?, ?, ?, ?)",
                (arm, market, json.dumps(s.dump()), pnl),
            )
            if not s.settled:
                self.db.execute(
                    "INSERT OR REPLACE INTO daily VALUES (?, ?, ?, ?, ?)",
                    (day, arm, market, s.reward, pnl),
                )
        self._set_meta("ticks", str(self.ticks))
        self.db.commit()

    def settle(self, market: str, yes_value: float) -> None:
        for arm in self.arms:
            self.state[arm, market].settle(yes_value)

    def set_rate(self, market: str, rate: float) -> None:
        book = self.books[market]
        book.spec = replace(book.spec, daily_rate=rate)

    def _meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


async def refresh_markets(exp: Experiment, feed: BookFeed, count: int) -> None:
    """Hourly: update reward rates, settle resolved markets, and replace them."""
    for spec in exp.active():
        try:
            rate, settled = await asyncio.to_thread(markets.status, spec.market_id)
        except Exception as exc:
            logger.warning("reward_maker.status_failed", market=spec.market_id, error=str(exc))
            continue
        exp.set_rate(spec.market_id, rate)
        if settled is not None:
            exp.settle(spec.market_id, settled)
            logger.info("reward_maker.settled", question=spec.question, yes=settled)
    missing = count - len(exp.active())
    if missing > 0:
        used = {b.spec.event_id for b in exp.books.values()}
        new = await asyncio.to_thread(markets.select, missing, used)
        for spec in new:
            exp.add(spec)
        await feed.track(new)
        logger.info("reward_maker.markets", added=len(new), active=len(exp.active()))


async def watch_news(exp: Experiment, watcher: NewsWatcher, interval: float) -> None:
    while True:
        start = time.time()
        headlines, failed = await asyncio.to_thread(watcher.new_headlines, start)
        for i in range(0, len(headlines), MAX_BATCH):
            batch, specs, hit, error = headlines[i : i + MAX_BATCH], exp.active(), [], None
            asked = time.time()
            try:
                indices = await asyncio.to_thread(
                    watcher.affected, batch, [s.question for s in specs]
                )
                hit = [specs[j].market_id for j in indices]
                for market in hit:
                    exp.on_news(market, time.time())
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning("reward_maker.llm_failed", error=error)
            _log_news(exp, batch, hit, failed, time.time() - asked, error)
        if not headlines:
            down = failed == len(watcher.feeds)
            _log_news(exp, [], [], failed, 0.0, "all feeds failed" if down else None)
        await asyncio.sleep(max(1.0, interval - (time.time() - start)))


def _log_news(exp: Experiment, headlines, hit, failed, seconds, error) -> None:
    exp.db.execute(
        "INSERT INTO news VALUES (?, ?, ?, ?, ?, ?)",
        (time.time(), json.dumps(headlines), json.dumps(hit), failed, seconds, error),
    )


async def run(args: argparse.Namespace) -> None:
    watcher = NewsWatcher()
    arms = ["baseline", "move"] + (["llm"] if watcher.enabled else [])
    db = sqlite3.connect(args.db)
    exp = Experiment(db, arms, Policy())
    feed = BookFeed(exp)
    await feed.track(exp.active())
    await refresh_markets(exp, feed, args.markets)
    if not exp.active():
        raise SystemExit("no eligible markets found")
    await feed.start()
    news = None
    if watcher.enabled:
        news = asyncio.create_task(watch_news(exp, watcher, args.news_interval))
    logger.info("reward_maker.started", arms=arms, markets=len(exp.active()), ticks=exp.ticks)
    stop_at = time.time() + args.minutes * 60 if args.minutes else float("inf")
    refreshed = time.time()
    try:
        while exp.ticks < args.days * 1440 and time.time() < stop_at:
            await asyncio.sleep(60 - time.time() % 60)
            await feed.reconnect_if_stale()
            if any(book.bids for book in exp.books.values()):
                exp.tick(time.time())
            if news is not None and news.done():
                news.result()
            if time.time() - refreshed >= 3600:
                refreshed = time.time()
                await refresh_markets(exp, feed, args.markets)
    finally:
        if news is not None:
            news.cancel()
        await feed.stop()
        exp.save(time.time())
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--markets", type=int, default=50)
    parser.add_argument("--days", type=float, default=28, help="online days to collect")
    parser.add_argument("--minutes", type=float, help="stop this session early (smoke tests)")
    parser.add_argument("--news-interval", type=float, default=60.0)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        logger.info("reward_maker.interrupted", hint="run the same command to resume")


if __name__ == "__main__":
    main()
