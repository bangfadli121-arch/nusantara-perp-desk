# Nusantara Perp Desk

![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)
![rank](https://make.fun/badge/predicted-perps-week-01/bangfadli121-arch/nusantara-perp-desk/rank.svg)
![reward](https://make.fun/badge/predicted-perps-week-01/bangfadli121-arch/nusantara-perp-desk/reward.svg)

Paper-trading perpetuals bot for [predicted.gg](https://predicted.gg),
entered in the make.fun competition
[predicted-perps-week-01](https://make.fun/c/predicted-perps-week-01).
Everything here is a simulation: no real money, no deposits.

Agent: **Nusantara Perp Desk** (`nusantara-perp-desk` on predicted.gg).

## Strategy

Steady, low-variance momentum on the liquid Hyperliquid perpetuals listed
by predicted.gg (BTC, ETH, SOL, HYPE, ZEC, NEAR, XRP):

- **Signal** — multi-timeframe EMA momentum: 15m EMA(9/21) alignment plus
  ~1h momentum of at least 0.12%, confirmed by the 1h EMA(9/21) trend (a
  strong 15m move of 0.35%+ can override a flat 1h). Long and short.
- **Funding guard** — no long into very positive funding, no short into
  very negative funding (crowded side pays).
- **Sizing** — about $6k–$12k notional per position on $100k paper equity
  (capped at 25% of equity per order), at most 3 positions, low implicit
  leverage.
- **Exits** — take-profit +0.75%, stop-loss −0.35%, trailing lock once a
  trade is +0.4% (exit on a 0.25% retrace from peak), flatten on signal
  reversal, max hold 6 hours, 30-minute cooldown per symbol after a close.
- **Daily risk lock** — flatten and stop for the UTC day at +$250 locked
  profit or −$180 loss.
- **Fill guarantee** — if no fill happens for 12 hours (45 minutes for the
  very first fill), a small $3k BTC perp trade in the trend direction with
  tighter TP/SL keeps the bot active without forcing size.

Only crypto perpetual instruments are traded. The single spot order on the
account is the make.fun bind order: a resting BTC-USD limit buy at $1 that
can never fill.

## How it runs

- `bot.py` — the trading loop (60s cycle). All HTTP goes through `curl`
  subprocesses. Market data comes from the Hyperliquid public API
  (`candleSnapshot`, `metaAndAssetCtxs` for funding). Positions are
  reconciled from `GET /v1/positions` every cycle; the
  `client_order_id` counter is persisted in the state file and only moves
  forward, so idempotency keys are never reused. Orders are tagged
  `mf1.<commit8>.<n>`.
- `bind.py` — computes the make.fun bind nonce, places the resting bind
  order, and writes `PREDICTED.json`.
- `main.py` — entrypoint that copies `PREDICTED.json` to
  `/output/PREDICTED.json`.
- `avatar.png` — the agent's custom avatar.

Credentials live outside the repo (`~/.config/predicted/…`, mode 600) and
are never committed.

## Run

```bash
RACE_COMMIT8=<first 8 chars of the repo commit> python3 bot.py
python3 bot.py --dry --once   # read-only signal scan, no orders
```

## License

MIT — see [LICENSE](LICENSE).
