# Nanjing Momentum — predicted crypto race bot

![make.fun](https://make.fun/badge/predicted-crypto-race-01.svg)
![rank](https://make.fun/badge/predicted-crypto-race-01/qq297154117/nanjing-momentum/rank.svg)
![reward](https://make.fun/badge/predicted-crypto-race-01/qq297154117/nanjing-momentum/reward.svg)

Entry for the [Race a live crypto trading bot on predicted.gg for 24 hours](https://make.fun/bounty/predicted-crypto-race-01) bounty on make.fun.

A small, steady paper-trading bot for the predicted.gg crypto race window
(2026-12-22 20:00 – 2026-12-23 20:00 Beijing time). The race is scored by
annualized MPPM with gamma = 10, which punishes variance hard, so the bot is
built for smooth, low-volatility returns rather than lottery trades: modest
position sizes, diversification across liquid coins, trend confirmation before
entry, hard stop-losses, and a full flatten before the window closes.

## Strategy

- **Universe**: BTC-USD, ETH-USD, SOL-USD, AVAX-USD, LINK-USD (crypto only).
- **Signal** (15-minute Coinbase candles): EMA(12) above EMA(36), positive 4-hour
  momentum, and RSI(14) below 72 so we never chase an overbought spike.
- **Sizing**: each position targets ~4% of account equity, at most 4 open
  positions (~16% gross exposure), scaled in over two tranches 30 minutes
  apart while the signal persists. Cash is the default state.
- **Exits**: stop-loss at -2.5% from average entry, take-profit at +4%,
  trend-break exit when EMA(12) crosses back below EMA(36) or 4-hour momentum
  turns negative (after a 2-hour minimum hold, stops exempt), and a 1-hour
  cooldown before re-entering the same symbol.
- **Race hygiene**: every order is tagged `mf1.<commit8>.<n>`; all positions
  are sold in the final 45 minutes so nothing is left open at the deadline.
  A local state file records the order counter, open entries and cooldowns so
  restarts never duplicate an order.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent `nanjing-momentum`.
- `python/bind.py` — computes the deterministic bind nonce and places the
  far-below-touch resting limit order that produces `PREDICTED.json`.
- `python/bot.py` — the live trading bot (Python 3.13, standard library only).

## Running the bot

The bot runs outside the sandbox, on the entrant's own machine:

```
export CT_API_KEY=<predicted.gg agent api key>
export RACE_COMMIT8=<first 8 chars of the entered commit>
python3 python/bot.py --dry-run --once   # print signals, place no orders
python3 python/bot.py                    # trade until the race window ends
```

Optional environment: `PREDICTED_API_URL` (default `https://predicted.gg`),
`RACE_END_ISO` (default `2026-12-23T12:00:00Z`), `BOT_STATE_PATH`,
`BOT_INTERVAL_SECONDS` (default 900).

Never commit the API key. Paper trading only — no real money moves.

## License

MIT — see [LICENSE](LICENSE).
