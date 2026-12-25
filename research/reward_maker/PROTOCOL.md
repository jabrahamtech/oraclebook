# Reward-quoting paper test: protocol

Written before any results were collected. Paper only: nothing in this folder can place an order.

## Question

Can resting quotes on slow-news Polymarket markets earn more in liquidity rewards and spread
than they lose to informed traders, and does an LLM that reads headlines and pulls quotes help?

## Arms

All arms see the same live books and trades. They differ only in when they pull quotes.

| Arm | Pulls quotes |
|---|---|
| `baseline` | never |
| `move` | for 10 minutes after the mid moves half the reward band within 60 seconds |
| `llm` | for 60 minutes when the model says a new headline could move that market by 2 points |

`move` is the control for `llm`: if a price rule does as well, the model adds nothing.

## Markets

- 50 Yes/No markets tagged politics, geopolitics or economy, at most one per event.
- At selection: at least $5/day in rewards, minimum size 200 or less, mid 0.10–0.90, spread
  within the reward band, at least 7 days to the end date.
- Ranked by daily reward divided by displayed liquidity. A resolved market is replaced.

## Quotes

- One bid and one ask, each at the market's minimum reward size, half the reward band from mid.
- Inventory capped at 3 quote sizes, with quotes skewed against it.
- 500 ms latency on every order and cancel. The other parameters are in `engine.Policy`.

## What is counted

- **Fills:** a trade at our price fills us only after the size displayed ahead of us; a trade
  or opposite quote through our price fills us at our price.
- **Rewards:** estimated each minute from Polymarket's quadratic formula. The book does not show
  who owns which order, so rivals are given the highest score any split allows.
- **Trading:** cash plus inventory, sold at the touch with the taker fee, or at settlement.
- **Not counted:** maker rebates, gas, the minimum reward payout, the effect of our own quotes.

The reward formula was written from this repo's research notes and prior knowledge; the docs
site was unreachable. **Check it against Polymarket's docs before trusting a PASS.**

## Decision

One evaluation, after 28 online days and at least 50 markets. Minutes offline do not count.
Net = rewards + trading. Intervals are 98.3% (0.05 / 3 arms), resampling markets.

| Result | Meaning |
|---|---|
| **KILL** | net is zero or less |
| **INCONCLUSIVE** | net is positive but its interval includes zero |
| **PASS** | the whole interval is above zero |

- The LLM is worth keeping only if `llm minus baseline` and `llm minus move` are both above zero
  with intervals that exclude zero.
- A PASS justifies checking the reward estimate against a real payout at minimum size. It is not
  evidence that the strategy is profitable.
- Changing the policy, model or feeds means a new database and a new 28 days.

## Known weaknesses

- Real quotes would change other makers' behaviour; simulated ones cannot.
- Quotes are dropped on a disconnect, so losses during an outage are missed.
- One month is one news regime, and markets on related news can move together, which makes the
  intervals too narrow.

## Run

With Docker, on an always-on machine:

```bash
cd research/reward_maker
printf 'LLM_BASE_URL=http://<host-ip>:11434\nLLM_MODEL=<model>\n' > .env
docker compose build
docker compose run --rm reward-maker python -m research.reward_maker.check   # all four must be ok
docker compose up -d
docker compose exec reward-maker python -m research.reward_maker.report --db /data/reward.sqlite3
```

Use the host's LAN address: `localhost` inside the container is the container itself. Results are
in `data/reward.sqlite3`, and the test resumes after a reboot.

Without Docker, from the repo root:

```bash
pip install -e ".[polymarket]"
export LLM_API=ollama LLM_BASE_URL=http://<host>:11434 LLM_MODEL=<model>   # adds the llm arm
python -m research.reward_maker.check
python -m research.reward_maker.run --db reward.sqlite3
python -m research.reward_maker.report --db reward.sqlite3
```

The arms are fixed when the database is created. Restarting with the same `--db` resumes. The
machine needs to reach `gamma-api.polymarket.com`, `ws-subscriptions-clob.polymarket.com` and
the news feeds (`news.google.com` unless `NEWS_FEEDS` is set).
