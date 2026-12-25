"""Pick slow-news Polymarket markets that pay liquidity rewards (public Gamma API)."""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import UTC, datetime

from research.reward_maker.engine import MarketSpec

GAMMA = "https://gamma-api.polymarket.com"
TAG_SLUGS = ("politics", "geopolitics", "economy")
PAGES = 8
MIN_RATE = 5.0
MAX_MIN_SIZE = 200.0
MIN_DAYS_LEFT = 7.0


def _get(path: str):
    request = urllib.request.Request(GAMMA + path, headers={"User-Agent": "oraclebook"})
    with urllib.request.urlopen(request, timeout=20) as r:
        return json.load(r)


def daily_rate(raw: dict, now: float) -> float:
    """USD per day of the reward programmes running today."""
    today = datetime.fromtimestamp(now, UTC).date().isoformat()
    return sum(
        float(r.get("rewardsDailyRate") or 0)
        for r in raw.get("clobRewards") or []
        if (r.get("startDate") or "")[:10] <= today <= (r.get("endDate") or "9999")[:10]
    )


def to_spec(raw: dict, now: float) -> MarketSpec | None:
    tokens = json.loads(raw.get("clobTokenIds") or "[]")
    outcomes = json.loads(raw.get("outcomes") or "[]")
    if len(tokens) != 2 or outcomes != ["Yes", "No"]:
        return None
    fee = raw.get("feeSchedule") or {}
    events = raw.get("events") or [{}]
    return MarketSpec(
        market_id=str(raw["id"]),
        event_id=str(events[0].get("id") or raw["id"]),
        question=raw.get("question", ""),
        yes=tokens[0],
        no=tokens[1],
        tick=float(raw.get("orderPriceMinTickSize") or 0.01),
        min_size=float(raw.get("rewardsMinSize") or 0),
        max_spread=float(raw.get("rewardsMaxSpread") or 0) / 100.0,
        daily_rate=daily_rate(raw, now),
        fee_rate=float(fee.get("rate") or 0) if raw.get("feesEnabled") else 0.0,
    )


def eligible(raw: dict, spec: MarketSpec, now: float) -> bool:
    try:
        end = datetime.fromisoformat(raw["endDate"].replace("Z", "+00:00")).timestamp()
        bid, ask = float(raw["bestBid"]), float(raw["bestAsk"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return (
        bool(raw.get("acceptingOrders"))
        and (raw.get("version") or "v1") == "v1"
        and spec.daily_rate >= MIN_RATE
        and 0 < spec.min_size <= MAX_MIN_SIZE
        and spec.max_spread > 0
        and end - now >= MIN_DAYS_LEFT * 86400
        and 0.10 <= (bid + ask) / 2 <= 0.90
        and 0 < ask - bid <= spec.max_spread
    )


def rank(raws: list[dict], now: float, count: int, skip_events: set[str]) -> list[MarketSpec]:
    """Best reward per dollar of displayed liquidity, one market per event."""
    scored = []
    for raw in raws:
        spec = to_spec(raw, now)
        if spec is not None and eligible(raw, spec, now):
            scored.append((spec.daily_rate / max(float(raw.get("liquidityClob") or 0), 1.0), spec))
    scored.sort(key=lambda x: (-x[0], x[1].market_id))
    chosen, events = [], set(skip_events)
    for _, spec in scored:
        if len(chosen) < count and spec.event_id not in events:
            events.add(spec.event_id)
            chosen.append(spec)
    return chosen


def select(count: int, skip_events: set[str] | None = None) -> list[MarketSpec]:
    raws: dict[str, dict] = {}
    for slug in TAG_SLUGS:
        tag = _get(f"/tags/slug/{slug}")["id"]
        for page in range(PAGES):
            batch = _get(
                f"/markets?closed=false&active=true&tag_id={tag}&limit=100"
                f"&offset={page * 100}&order=volume24hr&ascending=false"
            )
            raws.update({str(m["id"]): m for m in batch})
            if len(batch) < 100:
                break
    return rank(list(raws.values()), time.time(), count, skip_events or set())


def status(market_id: str) -> tuple[float, float | None]:
    """(current daily reward rate, settled YES value or None while unresolved)."""
    raw = _get(f"/markets/{market_id}")
    if not raw.get("closed"):
        return (daily_rate(raw, time.time()) if raw.get("acceptingOrders") else 0.0), None
    prices = [float(p) for p in json.loads(raw.get("outcomePrices") or "[]")]
    resolved = raw.get("umaResolutionStatus") == "resolved" and len(prices) == 2
    return 0.0, (prices[0] if resolved and abs(sum(prices) - 1) < 1e-6 else None)
