[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/tqthinh704/harbor-bayes-markets/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/tqthinh704/harbor-bayes-markets/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

# Harbor Bayes Markets

A Python standard-library paper trader for the [make.fun prediction markets race](https://make.fun/bounty/predicted-predictions-week-01). It matches active Predicted.gg binary instruments to exact Polymarket outcome tokens. Entries require a two-sided live order book and a fresh Predicted.gg instrument check. Missing, ambiguous, or disputed matches are skipped.

The strategy buys liquid contracts at asks from 0.860 to 0.988 with spreads at or below 0.025. It favors contracts ending by January 3 UTC, then widens the horizon if fewer than ten distinct events qualify. It ranks edge to par by time to expiry and spread. To limit variance under MPPM (gamma = 10), it sizes entries at roughly 3.8–4.8% of equity, caps initial event and gross exposure at 5% and 55% of equity, and allows a maximum of 14 positions and four new entries per cycle. It uses cash only and takes one side per event.

The trader takes profit at bids of 0.994 or above and stops out after an eight-cent drop from entry to mid. It also manages eligible close-only exits. An event normally cools down for 90 minutes, or six hours after a stop. A 2.5% drawdown from the UTC day's observed equity peak halts entries for the day. New entries stop at 20:00 UTC on January 2, 2027.

Every limit order uses a tag of the form `mf1.<commit8>.<seq>`. The trader saves the tag and order before submission and advances the sequence even on explicit rejection. It reserves uncertain orders until exact-ID reconciliation confirms the outcome and positions reflect any fills. Venue working buys count against portfolio limits and are canceled at the drawdown brake, the entry cutoff, or market expiry. The locked state file also preserves outcome tokens so held positions can still use live bids for exits after leaving the Gamma catalog. Keep the same state file across restarts.

## Local use

Use Python 3.10.9 or 3.13. The root entrypoint validates the existing receipt and copies its original bytes. In the sandbox it reads from `MAKEFUN_BOT_DIR` (default `/bot`) and writes to `MAKEFUN_OUTPUT_DIR` (default `/output`).

```sh
python -m unittest discover -s tests -v
python -m py_compile main.py python/bind.py python/main.py
python main.py --output ./out/PREDICTED.json
```

For live paper trading, provide `PREDICTED_API_KEY` (or `CT_API_KEY`) and `RACE_COMMIT8` (eight lowercase hex characters) in the process environment. Optional settings are `POLL_INTERVAL_SEC` (10–300, default 60), `STATE_FILE` (default `bot-state.json`), and `PREDICTED_API_URL` (or `CT_API_URL`) for an HTTPS API override. Set `ONCE=1` for a single cycle, which can submit or cancel paper orders.

```sh
python python/main.py
```
