# AlphaStrike paper-trading bots

Paper-trading experiments on the public AlphaStrike Solana Signals Telegram channel and on new pump.fun coins.
**No wallet and no real money:** every trade is simulated, with fees, slippage and network costs.

| File | What it does |
|---|---|
| `paper_bot.py` | Reads the channel's public web page (`t.me/s/<channel>`, no login). When a coin address first appears, each strategy in `config.json` "buys" at the live DexScreener price, then exits by its own take-profit / stop-loss / max-hold rules. |
| `aware_bot.py` (`aware_config.json`) | "Aware" bots that share risk checks and smart exits: follow every signal, follow only signals that pass RugCheck and early price checks, or ignore the channel and pick new pump.fun coins. `aware_bot_v1.py` is the earlier version. |
| `learner_bot.py` | Self-learning pump.fun picker: records every rising coin's features, follows it for an hour and scores 12 entry/exit policies. |
| `onchain.py`, `wsfeed.py` | On-chain and live price feed helpers. |
| `trades.csv`, `summary.txt` | Results of the paper run from 19 to 26 Dec 2026. |
| `aware/`, `aware-v1/`, `learner/`, `learner-v0/` | Each bot's simulated trades, decisions (`events.ndjson`), saved state and summary. |

Run with Python 3: `python paper_bot.py` (settings in `config.json`). The channel's post texts and the console logs are not
included.

---
MIT licence (see `LICENSE`); bundled third-party libraries keep their own licences.
