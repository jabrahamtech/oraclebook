"""Reward-quoting paper test: fill model, reward maths, selection, news parsing, resume."""
import json
import sqlite3

import pytest

from research.reward_maker import check, markets, news, report
from research.reward_maker.engine import (
    ASK,
    BID,
    ArmMarket,
    MarketBook,
    MarketSpec,
    Policy,
    Quote,
    reward_share,
    score,
    two_sided,
    yes_trade,
)
from research.reward_maker.run import BookFeed, Experiment


def spec(**kw) -> MarketSpec:
    base = dict(market_id="m", event_id="e", question="Q?", yes="Y", no="N", tick=0.01,
                min_size=100.0, max_spread=0.04, daily_rate=144.0)
    return MarketSpec(**{**base, **kw})


BIDS = ((0.49, 500.0), (0.48, 300.0), (0.47, 300.0))
ASKS = ((0.51, 500.0), (0.52, 300.0), (0.53, 300.0))


def quoted_market(**kw) -> tuple[ArmMarket, MarketBook]:
    """Quotes at 0.48 / 0.52, both live behind 300 shares."""
    book, arm = MarketBook(spec(**kw)), ArmMarket(Policy())
    book.update(0.0, BIDS, ASKS)
    arm.requote(0.0, book)
    arm.advance(1.0, book)
    return arm, book


def test_quotes_sit_half_the_band_from_mid_after_latency():
    book, arm = MarketBook(spec()), ArmMarket(Policy())
    book.update(0.0, BIDS, ASKS)
    arm.requote(0.0, book)
    assert {q.side: q.price for q in arm.quotes} == {BID: 0.48, ASK: 0.52}
    arm.advance(0.4, book)
    assert all(q.queue is None for q in arm.quotes)
    arm.advance(0.5, book)
    assert [q.queue for q in arm.quotes] == [300.0, 300.0]


def test_trades_at_our_price_fill_only_after_the_queue():
    arm, book = quoted_market()
    assert arm.on_trade(2.0, ASK, 0.48, 250.0, book) == []
    (fill,) = arm.on_trade(3.0, ASK, 0.48, 90.0, book)
    assert (fill.side, fill.price, fill.size) == (BID, 0.48, 40.0)
    assert arm.inventory == 40.0
    assert arm.cash == pytest.approx(-19.2)


def test_trade_through_and_crossed_book_fill_in_full():
    arm, book = quoted_market()
    (fill,) = arm.on_trade(2.0, ASK, 0.47, 1000.0, book)
    assert fill.size == 100.0
    book.update(3.0, ((0.53, 200.0),), ((0.54, 200.0),))
    (fill,) = arm.advance(3.0, book)
    assert (fill.side, fill.price) == (ASK, 0.52)
    assert arm.inventory == 0.0
    assert arm.cash == pytest.approx(4.0)


def test_buy_takers_never_hit_our_bid():
    arm, book = quoted_market()
    assert arm.on_trade(2.0, BID, 0.48, 5000.0, book) == []


def test_cancelled_quote_is_still_hittable_until_the_cancel_lands():
    arm, book = quoted_market()
    arm.pulled_until = 100.0
    arm.requote(2.0, book)
    assert len(arm.on_trade(2.4, ASK, 0.47, 500.0, book)) == 1
    arm, book = quoted_market()
    arm.pulled_until = 100.0
    arm.requote(2.0, book)
    assert arm.on_trade(2.6, ASK, 0.47, 500.0, book) == []


def test_post_only_quote_that_would_cross_on_arrival_is_rejected():
    book, arm = MarketBook(spec()), ArmMarket(Policy())
    arm.quotes = [Quote(BID, 0.52, 100.0, live_at=0.5)]
    book.update(1.0, BIDS, ASKS)
    assert arm.advance(1.0, book) == []
    assert arm.quotes == [] and arm.inventory == 0.0


def test_inventory_cap_stops_the_side_that_would_breach_it():
    arm, book = quoted_market()
    arm.inventory = 250.0
    assert set(arm._targets(2.0, book)) == {ASK}


def test_reward_maths():
    assert score(0.04, 0.02, 100.0) == pytest.approx(25.0)
    assert score(0.04, 0.04, 100.0) == 0.0
    assert two_sided(30.0, 0.0, 0.5) == 10.0
    assert two_sided(30.0, 0.0, 0.05) == 0.0
    assert reward_share((25.0, 25.0), (75.0, 75.0), 0.5) == pytest.approx(0.25)


def test_tick_accrues_reward_and_shrinks_the_queue_to_the_displayed_size():
    arm, book = quoted_market()
    book.update(2.0, ((0.49, 500.0), (0.48, 120.0)), ASKS)
    arm.tick(60.0, book)
    assert arm.quotes[0].queue == 120.0
    bid = 500 * (3 / 4) ** 2 + 120 * (1 / 2) ** 2
    ask = 500 * (3 / 4) ** 2 + 300 * (1 / 2) ** 2 + 300 * (1 / 4) ** 2
    assert arm.reward == pytest.approx(25 / (25 + (bid + ask) / 2) * 0.1)
    assert (arm.minutes, arm.minutes_quoted) == (1, 1)


def test_exit_pays_the_touch_and_the_taker_fee_and_settlement_closes_out():
    arm = ArmMarket(Policy(), inventory=100.0, cash=-48.0)
    assert arm.trading_pnl(0.49, 0.04) == pytest.approx(-48 + 49 - 0.04 * 0.49 * 0.51 * 100)
    arm.settle(0.0)
    assert arm.trading_pnl(None, 0.04) == -48.0


def test_no_token_prints_map_to_the_yes_book():
    assert yes_trade(False, "BUY", 0.87) == (ASK, 0.13)
    assert yes_trade(False, "SELL", 0.87) == (BID, 0.13)
    assert yes_trade(True, "SELL", 0.13) == (ASK, 0.13)


def experiment(db=None) -> Experiment:
    return Experiment(db or sqlite3.connect(":memory:"), ["baseline", "move", "llm"], Policy())


def test_arms_differ_only_in_when_they_pull():
    exp = experiment()
    exp.add(spec())
    exp.on_book("Y", 0.0, BIDS, ASKS)
    exp.on_book("Y", 1.0, BIDS, ASKS)
    exp.on_news("m", 2.0)
    exp.on_book("Y", 3.0, BIDS, ASKS)
    quotes = {arm: len(exp.state[arm, "m"].quotes) for arm in exp.arms}
    assert quotes == {"baseline": 2, "move": 2, "llm": 0}
    exp.on_book("Y", 4.0, ((0.52, 500.0),), ((0.54, 500.0),))
    exp.on_book("Y", 5.0, ((0.52, 500.0),), ((0.54, 500.0),))
    assert exp.state["move", "m"].quotes == []
    assert exp.state["baseline", "m"].quotes


def test_resume_restores_inventory_but_not_quotes_and_rejects_a_changed_setup(tmp_path):
    db = sqlite3.connect(tmp_path / "x.sqlite3")
    exp = experiment(db)
    exp.add(spec())
    exp.on_book("Y", 0.0, BIDS, ASKS)
    exp.on_book("Y", 1.0, BIDS, ASKS)
    exp.on_trade("N", "BUY", 0.53, 500.0, ts=2.0)  # sells YES at 0.47, through our 0.48 bid
    exp.tick(60.0)
    again = experiment(db)
    state = again.state["baseline", "m"]
    assert (state.inventory, state.cash, state.quotes) == (100.0, pytest.approx(-48.0), [])
    assert again.ticks == 1 and len(again._markouts) == 6
    with pytest.raises(ValueError, match="another setup"):
        Experiment(db, ["baseline"], Policy())


def test_markouts_are_written_when_due():
    exp = experiment()
    exp.add(spec())
    exp.on_book("Y", 0.0, BIDS, ASKS)
    exp.on_book("Y", 1.0, BIDS, ASKS)
    exp.on_trade("Y", "SELL", 0.47, 500.0, ts=2.0)
    exp.on_book("Y", 200.0, ((0.44, 500.0),), ((0.46, 500.0),))
    exp.tick(310.0)
    assert exp.db.execute("SELECT m5, m60 FROM fills LIMIT 1").fetchone() == (0.45, None)
    assert report.markout(exp.db, "baseline", "m5") == pytest.approx(-3.0)


async def test_feed_routes_books_and_trades_and_resets_on_reconnect():
    exp = experiment()
    exp.add(spec())
    feed = BookFeed(exp)
    await feed.track(exp.active())
    levels = {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.51", "size": "500"}]}
    await feed._on_message(json.dumps([{"event_type": "book", "asset_id": "Y", **levels}]))
    await feed._on_message(json.dumps([{"event_type": "book", "asset_id": "N", **levels}]))
    assert exp.books["m"].mid() == 0.5
    exp.state["baseline", "m"].quotes = [Quote(BID, 0.48, 100.0, live_at=0.0)]
    trade = {"event_type": "last_trade_price", "asset_id": "Y", "price": "0.47", "size": "50",
             "side": "SELL"}
    await feed._on_message(json.dumps(trade))
    assert exp.state["baseline", "m"].inventory == 50.0
    feed._ping(None).close()
    assert exp.books["m"].mid() is None and exp.state["baseline", "m"].quotes == []


def raw_market(**kw) -> dict:
    base = {
        "id": "1", "question": "Q?", "clobTokenIds": '["Y","N"]', "outcomes": '["Yes","No"]',
        "events": [{"id": "e1"}], "orderPriceMinTickSize": 0.01, "rewardsMinSize": 50,
        "rewardsMaxSpread": 3.5, "acceptingOrders": True, "endDate": "2030-01-01T00:00:00Z",
        "bestBid": 0.4, "bestAsk": 0.41, "liquidityClob": 1000.0,
        "clobRewards": [{"rewardsDailyRate": 10, "startDate": "2020-01-01", "endDate": "2500-12-31"}],
    }
    return {**base, **kw}


def test_selection_ranks_by_reward_per_liquidity_one_per_event():
    raws = [
        raw_market(),
        raw_market(id="2", liquidityClob=500.0),
        raw_market(id="3", events=[{"id": "e2"}]),
        raw_market(id="4", events=[{"id": "e3"}], bestBid=0.02, bestAsk=0.03),
        raw_market(id="5", events=[{"id": "e4"}], clobRewards=None),
        raw_market(id="6", events=[{"id": "e5"}], outcomes='["A","B"]'),
    ]
    now = 1.8e9
    assert [s.market_id for s in markets.rank(raws, now, 10, set())] == ["2", "3"]
    assert [s.market_id for s in markets.rank(raws, now, 10, {"e1"})] == ["3"]


def test_parse_reply_reads_only_known_market_numbers():
    assert news.parse_reply('<think>{x}</think>```{"markets": [3, 1, 99, true, "2"]}```', 3) == [0, 2]
    assert news.parse_reply('{"markets": []}', 3) == []
    for bad in ("none", '{"markets": "all"}'):
        with pytest.raises(ValueError):
            news.parse_reply(bad, 3)


def test_first_poll_only_primes_and_old_or_repeated_headlines_are_skipped(monkeypatch):
    def feed(*titles):
        items = "".join(
            f"<item><title>{t}</title><pubDate>{d}</pubDate></item>" for t, d in titles
        )
        return f"<rss><channel>{items}</channel></rss>".encode()

    fresh, old = "Thu, 01 Jan 2026 12:00:00 GMT", "Wed, 31 Dec 2025 12:00:00 GMT"
    now = 1767268800.0  # 2026-01-01 12:00 UTC
    watcher = news.NewsWatcher()
    watcher.feeds = ("one",)
    monkeypatch.setattr(news, "_fetch", lambda url: feed(("A", fresh)))
    assert watcher.new_headlines(now) == ([], 0)
    monkeypatch.setattr(news, "_fetch", lambda url: feed(("A", fresh), ("B", fresh), ("C", old)))
    assert watcher.new_headlines(now) == (["B"], 0)


def test_verdict_needs_the_full_sample():
    assert report.verdict(27.9, 50, 100.0, 10.0) == "NOT FINISHED"
    assert report.verdict(28.0, 50, -1.0, -10.0) == "KILL"
    assert report.verdict(28.0, 50, 5.0, -10.0) == "INCONCLUSIVE"
    assert report.verdict(28.0, 50, 5.0, 1.0) == "PASS"


def test_report_renders():
    exp = experiment()
    exp.add(spec())
    exp.on_book("Y", 0.0, BIDS, ASKS)
    exp.on_book("Y", 1.0, BIDS, ASKS)
    exp.tick(60.0)
    text = report.render(exp.db)
    assert "NOT FINISHED" in text and "llm minus move" in text


def test_preflight_reports_every_failure_and_exits_non_zero(monkeypatch, capsys):
    def unreachable(*args):
        raise OSError("name does not resolve")

    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setattr(check.markets, "select", unreachable)
    monkeypatch.setattr(check, "_fetch", unreachable)
    with pytest.raises(SystemExit) as stopped:
        check.main()
    lines = capsys.readouterr().out.splitlines()
    assert stopped.value.code == 1
    assert len(lines) == 4 and all(line.startswith("FAIL") for line in lines)
