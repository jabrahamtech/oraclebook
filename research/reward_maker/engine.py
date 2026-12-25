"""Paper simulation of reward-seeking quotes on Polymarket. No order ever leaves the process.

A binary market's YES and NO books mirror each other (YES bid p = NO ask 1-p), so each market
is simulated on its YES book: a resting ask at `a` stands for a NO bid at `1 - a`, and a negative
inventory for NO shares held.

Fill model, for a quote that is not in the real book:
- Orders and cancels take effect `latency` seconds after the decision; until then the old quote
  can still be hit.
- A new quote joins behind the size displayed at its price. Trades at that price use up the
  queue first, then fill us. The queue also shrinks to the displayed size once a minute.
- A trade beyond our price, or an opposite quote at or through it, fills us at our price.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, field

BID, ASK = 1, -1
SIDES = (BID, ASK)
_EPS = 1e-9


@dataclass(frozen=True)
class Policy:
    """Frozen quoting parameters; see PROTOCOL.md before changing any of them."""

    latency: float = 0.5
    distance: float = 0.5  # quote distance from mid, as a fraction of the reward band
    skew: float = 0.25  # shift at full inventory, as a fraction of the reward band
    reprice: float = 0.2  # move a quote once it is this fraction of the band off target
    max_inventory: float = 3.0  # in multiples of the quote size
    min_price: float = 0.03
    move_trigger: float = 0.5  # "move" arm: mid change within 60s, fraction of the band
    move_pull: float = 600.0
    news_pull: float = 3600.0


@dataclass
class MarketSpec:
    market_id: str
    event_id: str
    question: str
    yes: str
    no: str
    tick: float
    min_size: float
    max_spread: float  # reward band, in price units
    daily_rate: float  # USD per day shared by all makers
    fee_rate: float = 0.0


@dataclass
class Quote:
    side: int
    price: float
    size: float
    live_at: float
    queue: float | None = None  # None until the order reaches the book
    cancel_at: float = math.inf


@dataclass(frozen=True)
class PaperFill:
    ts: float
    side: int
    price: float
    size: float
    mid: float


class MarketBook:
    """The displayed YES book of one market."""

    def __init__(self, spec: MarketSpec) -> None:
        self.spec = spec
        self.bids: tuple[tuple[float, float], ...] = ()
        self.asks: tuple[tuple[float, float], ...] = ()
        self._mids: deque[tuple[float, float]] = deque()

    def update(self, ts: float, bids, asks) -> None:
        self.bids, self.asks = tuple(bids), tuple(asks)
        mid = self.mid()
        if mid is None:
            return
        self._mids.append((ts, mid))
        while self._mids[0][0] < ts - 60.0 and len(self._mids) > 1:
            self._mids.popleft()

    def clear(self) -> None:
        self.bids = self.asks = ()
        self._mids.clear()

    def size_at(self, side: int, price: float) -> float:
        levels = self.bids if side == BID else self.asks
        return sum(s for p, s in levels if abs(p - price) < _EPS)

    def mid(self) -> float | None:
        """Midpoint ignoring dust: the touch is where min_size has accumulated."""
        bid, ask = self._touch(self.bids), self._touch(self.asks)
        return None if bid is None or ask is None or bid >= ask else (bid + ask) / 2

    def _touch(self, levels) -> float | None:
        total = 0.0
        for price, size in levels:
            total += size
            if total >= self.spec.min_size:
                return price
        return None

    def moved(self) -> float:
        """Largest distance of the current mid from any mid in the last minute."""
        if not self._mids:
            return 0.0
        last = self._mids[-1][1]
        return max(abs(last - m) for _, m in self._mids)

    def scores(self, mid: float) -> tuple[float, float]:
        """(bid score, ask score) of everything displayed inside the reward band."""
        v = self.spec.max_spread
        return (
            sum(score(v, mid - p, s) for p, s in self.bids),
            sum(score(v, p - mid, s) for p, s in self.asks),
        )


def score(band: float, distance: float, size: float) -> float:
    """Polymarket's quadratic liquidity-reward weight."""
    if distance < 0 or distance >= band:
        return 0.0
    return ((band - distance) / band) ** 2 * size


def two_sided(bid: float, ask: float, mid: float) -> float:
    """One maker's score: the weaker side, or a third of the stronger one at mid 0.10-0.90."""
    weak, strong = min(bid, ask), max(bid, ask)
    return max(weak, strong / 3.0) if 0.10 <= mid <= 0.90 else weak


def reward_share(own: tuple[float, float], book: tuple[float, float], mid: float) -> float:
    """Our fraction of the pool. The book does not show who owns what, so rivals get the most
    any split could give them, (bid + ask) / 2, which understates our share."""
    mine = two_sided(*own, mid)
    return mine / (mine + sum(book) / 2) if mine > 0 else 0.0


@dataclass
class ArmMarket:
    """One arm's quotes, inventory and accounting in one market."""

    policy: Policy
    inventory: float = 0.0
    cash: float = 0.0
    reward: float = 0.0
    filled: float = 0.0
    minutes: int = 0
    minutes_quoted: int = 0
    capital_minutes: float = 0.0
    pulled_until: float = 0.0
    settled: bool = False
    quotes: list[Quote] = field(default_factory=list)

    # --- market data ---------------------------------------------------------
    def advance(self, ts: float, book: MarketBook) -> list[PaperFill]:
        """Apply orders and cancels due by `ts`, then fill quotes the book has crossed."""
        self.quotes = [q for q in self.quotes if q.cancel_at > ts]
        fills = []
        mid = book.mid()
        for q in self.quotes:
            if q.live_at > ts:
                continue
            opposite = book.asks if q.side == BID else book.bids
            crossed = bool(opposite) and q.side * (q.price - opposite[0][0]) >= -_EPS
            if q.queue is None:
                if crossed:  # post-only: the venue rejects it
                    q.size = 0.0
                else:
                    q.queue = book.size_at(q.side, q.price)
            elif crossed:
                fills.append(self._fill(q, q.size, ts, mid))
        self._sweep()
        return fills

    def on_trade(self, ts: float, taker: int, price: float, size: float, book: MarketBook):
        """`taker` is BID if the taker bought YES (hitting asks), ASK if it sold YES."""
        fills = []
        for q in self.quotes:
            if q.side == taker or q.live_at > ts or q.cancel_at <= ts:
                continue
            if q.queue is None:
                q.queue = book.size_at(q.side, q.price)
            beyond = q.side * (q.price - price)
            if beyond < -_EPS:
                continue
            if beyond > _EPS:
                q.queue = 0.0
            used = min(q.queue, size)
            q.queue -= used
            if size - used > _EPS:
                fills.append(self._fill(q, min(q.size, size - used), ts, book.mid()))
        self._sweep()
        return fills

    def _fill(self, q: Quote, size: float, ts: float, mid: float | None) -> PaperFill:
        q.size -= size
        self.inventory += q.side * size
        self.cash -= q.side * size * q.price
        self.filled += size
        return PaperFill(ts, q.side, q.price, size, q.price if mid is None else mid)

    def _sweep(self) -> None:
        self.quotes = [q for q in self.quotes if q.size > _EPS]

    # --- quoting -------------------------------------------------------------
    def requote(self, ts: float, book: MarketBook) -> None:
        targets = self._targets(ts, book)
        band = book.spec.max_spread
        for side in SIDES:
            target = targets.get(side)
            working = [q for q in self.quotes if q.side == side and q.cancel_at == math.inf]
            for q in working:
                keep = (
                    target is not None
                    and q.size >= book.spec.min_size - _EPS
                    and abs(q.price - target)
                    <= max(book.spec.tick, self.policy.reprice * band) + _EPS
                )
                if not keep:
                    q.cancel_at = ts + self.policy.latency
            if target is not None and not any(q.side == side for q in self.quotes):
                self.quotes.append(
                    Quote(side, target, book.spec.min_size, ts + self.policy.latency)
                )

    def _targets(self, ts: float, book: MarketBook) -> dict[int, float]:
        spec, p = book.spec, self.policy
        mid = book.mid()
        if mid is None or self.settled or ts < self.pulled_until or spec.daily_rate <= 0:
            return {}
        if not p.min_price <= mid <= 1 - p.min_price:
            return {}
        if book.asks[0][0] - book.bids[0][0] > 2 * spec.max_spread:
            return {}
        cap = p.max_inventory * spec.min_size
        centre = mid - p.skew * spec.max_spread * self.inventory / cap
        out = {}
        for side in SIDES:
            if side * self.inventory + spec.min_size > cap + _EPS:
                continue
            raw = centre - side * p.distance * spec.max_spread
            # Round away from the mid, and never cross the displayed touch.
            steps = raw / spec.tick
            price = (math.floor(steps + 1e-6) if side == BID else math.ceil(steps - 1e-6))
            price = round(price * spec.tick, 6)
            touch = book.asks[0][0] if side == BID else book.bids[0][0]
            if side * (touch - price) < spec.tick - _EPS:
                price = round(touch - side * spec.tick, 6)
            if spec.tick <= price <= 1 - spec.tick:
                out[side] = price
        return out

    def drop_quotes(self) -> None:
        """The connection was lost, so nothing about the resting quotes is known."""
        self.quotes.clear()

    # --- accounting ----------------------------------------------------------
    def tick(self, ts: float, book: MarketBook) -> None:
        """Once a minute: sample rewards and capital, and refresh queue positions."""
        if self.settled:
            return
        self.minutes += 1
        spec, mid = book.spec, book.mid()
        live = [q for q in self.quotes if q.queue is not None and q.cancel_at > ts]
        for q in live:
            q.queue = min(q.queue, book.size_at(q.side, q.price))
        self.capital_minutes += self.capital(mid)
        if mid is None or not live:
            return
        own = [
            sum(
                score(spec.max_spread, side * (mid - q.price), q.size)
                for q in live
                if q.side == side and q.size >= spec.min_size - _EPS
            )
            for side in SIDES
        ]
        share = reward_share((own[0], own[1]), book.scores(mid), mid)
        if share > 0:
            self.minutes_quoted += 1
            self.reward += share * spec.daily_rate / 1440.0

    def capital(self, mid: float | None) -> float:
        """Cash tied up: working quotes plus inventory at its current value."""
        working = sum(q.size * (q.price if q.side == BID else 1 - q.price) for q in self.quotes)
        if mid is None:
            mid = 0.5
        return working + abs(self.inventory) * (mid if self.inventory > 0 else 1 - mid)

    def trading_pnl(self, exit_yes: float | None, fee_rate: float) -> float:
        """Cash plus inventory sold at `exit_yes`, paying the taker fee to get out."""
        if abs(self.inventory) < _EPS or exit_yes is None:
            return self.cash
        fee = fee_rate * exit_yes * (1 - exit_yes) * abs(self.inventory)
        return self.cash + self.inventory * exit_yes - fee

    def settle(self, yes_value: float) -> None:
        self.cash += self.inventory * yes_value
        self.inventory = 0.0
        self.settled = True
        self.quotes.clear()

    def dump(self) -> dict:
        state = asdict(self)
        del state["policy"], state["quotes"]
        return state


def exit_price(inventory: float, book: MarketBook) -> float | None:
    """What it costs to leave now: longs hit the bid, shorts lift the ask."""
    levels = book.bids if inventory > 0 else book.asks
    return levels[0][0] if levels else None


def yes_trade(is_yes: bool, side: str, price: float) -> tuple[int, float]:
    """Translate a print on either token into (taker side, price) on the YES book."""
    bought = side.upper() == "BUY"
    if is_yes:
        return (BID if bought else ASK), price
    return (ASK if bought else BID), round(1.0 - price, 6)
