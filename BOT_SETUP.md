# Trading bot

`bot_trading.py` runs **one scan and exits**. Schedule it externally; it no longer
loops forever inside a process. It supports Alpaca crypto and US equities only.
Alpaca does not accept EUR/USD or USD/JPY as tradable FX symbols.

## Configuration

Set `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the host's secret manager.
Paper trading is the default. Live trading requires both `ALPACA_PAPER=false`
and the explicit `ALPACA_ALLOW_LIVE_TRADING=YES` opt-in.

The SQLite file selected by `BOT_STATE_DB` stores processed daily bars and
position entry times. Keep it on persistent storage; a file lock prevents
overlapping scans that share that file. For positions already open on first run,
the original entry time cannot be recovered from Alpaca's position response.
Seed their actual UTC entry times into the `position_state` table before relying
on the five-day limit. If a position's age is unknown, the bot will not add to
it and will log an error; bearish-signal exits remain enabled.

The five-day limit is five calendar days in UTC. If an equity market is closed,
the bot waits until it opens before submitting an exit; no market order can
guarantee execution while the exchange is closed.

## Scheduling

GitHub Actions cron can launch hourly one-shot jobs, but its schedule is
best-effort and each hosted runner is temporary. This bot's SQLite state must
therefore be moved to durable shared storage before using ephemeral runners.
For unattended operation with local SQLite state, use a host with a persistent
disk and a scheduler. No free host guarantees a continuously available,
punctual trading process.
