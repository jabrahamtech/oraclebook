"""Summarise a reward-quoting paper test and apply PROTOCOL.md's decision rule.

    python -m research.reward_maker.report --db reward.sqlite3
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
from dataclasses import dataclass

MIN_DAYS = 28.0
MIN_MARKETS = 50
ALPHA = 0.05 / 3  # three arms
RESAMPLES = 5000


@dataclass(frozen=True)
class ArmResult:
    arm: str
    reward: float
    trading: float
    net: float
    low: float
    high: float
    fills: int
    capital: float
    quoted: float  # share of online minutes earning rewards


def total_ci(values: list[float], alpha: float = ALPHA, seed: int = 0) -> tuple[float, float]:
    """Bootstrap interval for the sum of `values`, resampling markets (one per event)."""
    rng = random.Random(seed)
    sums = sorted(sum(rng.choices(values, k=len(values))) for _ in range(RESAMPLES))
    cut = int(alpha / 2 * RESAMPLES)
    return sums[cut], sums[-1 - cut]


def load(db: sqlite3.Connection) -> dict[str, dict[str, tuple[dict, float]]]:
    arms: dict[str, dict[str, tuple[dict, float]]] = {}
    for arm, market, state, pnl in db.execute("SELECT * FROM state ORDER BY arm, market"):
        arms.setdefault(arm, {})[market] = (json.loads(state), pnl)
    return arms


def summarise(db: sqlite3.Connection, arm: str, rows: dict[str, tuple[dict, float]]) -> ArmResult:
    states = [s for s, _ in rows.values()]
    nets = [s["reward"] + pnl for s, pnl in rows.values()]
    low, high = total_ci(nets)
    online = max(s["minutes"] for s in states)
    fills = db.execute("SELECT COUNT(*) FROM fills WHERE arm = ?", (arm,)).fetchone()[0]
    return ArmResult(
        arm=arm,
        reward=sum(s["reward"] for s in states),
        trading=sum(pnl for _, pnl in rows.values()),
        net=sum(nets),
        low=low,
        high=high,
        fills=fills,
        capital=sum(s["capital_minutes"] for s in states) / max(online, 1),
        quoted=sum(s["minutes_quoted"] for s in states)
        / max(sum(s["minutes"] for s in states), 1),
    )


def verdict(days: float, n_markets: int, net: float, low: float) -> str:
    if days < MIN_DAYS or n_markets < MIN_MARKETS:
        return "NOT FINISHED"
    if net <= 0:
        return "KILL"
    return "PASS" if low > 0 else "INCONCLUSIVE"


def markout(db: sqlite3.Connection, arm: str, column: str) -> float | None:
    """Mid move in our favour after a fill, in cents per share (negative = picked off)."""
    row = db.execute(
        f"SELECT 100 * SUM(side * ({column} - price) * size) / SUM(size)"
        f" FROM fills WHERE arm = ? AND {column} IS NOT NULL",
        (arm,),
    ).fetchone()
    return row[0]


def render(db: sqlite3.Connection) -> str:
    arms = load(db)
    if not arms:
        return "no data yet"
    ticks = int(db.execute("SELECT value FROM meta WHERE key = 'ticks'").fetchone()[0])
    days = ticks / 1440
    n = len(arms["baseline"])
    out = [
        f"{days:.2f} online days, {n} markets. Simulated quotes, estimated rewards, no real orders.",
        "",
        "| Arm | Rewards | Trading | Net | 98.3% CI | Fills | 5m / 60m markout | Avg capital"
        " | Earning | Verdict |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for arm, rows in arms.items():
        r = summarise(db, arm, rows)
        marks = " / ".join(
            "n/a" if (m := markout(db, arm, c)) is None else f"{m:+.2f}c" for c in ("m5", "m60")
        )
        out.append(
            f"| {arm} | ${r.reward:,.2f} | ${r.trading:,.2f} | ${r.net:,.2f} "
            f"| [{r.low:,.2f}, {r.high:,.2f}] | {r.fills} | {marks} | ${r.capital:,.0f} "
            f"| {r.quoted:.0%} | {verdict(days, n, r.net, r.low)} |"
        )
    if "llm" in arms:
        out.append("")
        for other in ("baseline", "move"):
            diffs = [
                arms["llm"][m][0]["reward"] + arms["llm"][m][1] - s["reward"] - pnl
                for m, (s, pnl) in arms[other].items()
            ]
            low, high = total_ci(diffs)
            out.append(f"llm minus {other}: ${sum(diffs):,.2f} [{low:,.2f}, {high:,.2f}]")
        polls, errors, pulls = db.execute(
            "SELECT COUNT(*), COUNT(error), SUM(markets != '[]') FROM news"
        ).fetchone()
        out.append(f"news polls {polls}, with errors {errors}, that pulled a quote {pulls or 0}")
    else:
        out += ["", "No llm arm: LLM_BASE_URL and LLM_MODEL were not set when this run started."]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    print(render(db))


if __name__ == "__main__":
    main()
