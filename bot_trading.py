import hashlib
import logging
import math
import os
import sqlite3
import fcntl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import CryptoBarsRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest
from sklearn.ensemble import RandomForestClassifier

LOG = logging.getLogger("bot_trading")
CRYPTO_SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD")
STOCK_SYMBOLS = ("TSLA", "NVDA", "AAPL")
MIN_TRADE_USD = 12.0
MAX_HOLDING_DAYS = 5
CASH_RESERVE_USD = 5.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def calculate_order_notional(
    portfolio_value: float,
    buying_power: float,
    cash: float,
    *,
    min_trade: float = MIN_TRADE_USD,
    reserve: float = CASH_RESERVE_USD,
) -> float:
    """Return a conservative order budget, or zero when it is below the minimum."""
    values = (portfolio_value, buying_power, cash, min_trade, reserve)
    if not all(np.isfinite(value) for value in values):
        raise ValueError("Portfolio values and sizing limits must be finite numbers.")
    if portfolio_value <= 0 or buying_power < 0 or cash < 0:
        return 0.0

    budget = min(
        portfolio_value * 0.20,
        max(0.0, buying_power - reserve),
        max(0.0, cash - reserve),
    )
    budget = math.floor(budget * 100) / 100
    return budget if budget >= min_trade else 0.0


def holding_period_expired(
    opened_at: datetime, now: datetime, max_days: int = MAX_HOLDING_DAYS
) -> bool:
    if opened_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("Position timestamps must include a timezone.")
    return now.astimezone(timezone.utc) - opened_at.astimezone(timezone.utc) >= timedelta(
        days=max_days
    )


def _features_and_signal(bars: pd.DataFrame) -> tuple[int, pd.Timestamp]:
    if bars.empty or "close" not in bars:
        raise ValueError("No closing-price bars were returned.")

    close = bars["close"].astype(float)
    features = pd.DataFrame(
        {
            "return_1d": close.pct_change(),
            "distance_ma5": close / close.rolling(5).mean() - 1.0,
            "distance_ma20": close / close.rolling(20).mean() - 1.0,
        },
        index=bars.index,
    )
    target = (close.shift(-1) > close).astype(float).rename("target")
    labelled = features.join(target).dropna()
    usable_features = features.dropna()

    if len(labelled) < 30 or usable_features.empty:
        raise ValueError("At least 30 labelled daily bars are required.")

    latest = usable_features.iloc[[-1]]
    training = labelled.loc[labelled.index < latest.index[0]]
    if len(training) < 30 or training["target"].nunique() < 2:
        raise ValueError("Insufficient labelled history to train both signal classes.")

    model = RandomForestClassifier(n_estimators=100, random_state=42, n_jobs=1)
    model.fit(training[features.columns], training["target"].astype(int))
    signal = int(model.predict(latest[features.columns])[0])
    return signal, pd.Timestamp(latest.index[0])


class PositionState:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS position_state (
                    symbol TEXT PRIMARY KEY,
                    opened_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_bars (
                    symbol TEXT PRIMARY KEY,
                    bar_time TEXT NOT NULL
                )
                """
            )

    def reconcile(self, open_symbols: set[str]) -> None:
        with sqlite3.connect(self.path) as connection:
            rows = connection.execute("SELECT symbol FROM position_state").fetchall()
            stored_symbols = {row[0] for row in rows}
            for symbol in stored_symbols - open_symbols:
                connection.execute(
                    "DELETE FROM position_state WHERE symbol = ?", (symbol,)
                )
            for symbol in open_symbols - stored_symbols:
                LOG.warning(
                    "%s is already open but has no saved entry time; seed its actual "
                    "UTC entry time in the state database before relying on the "
                    "five-day limit.",
                    symbol,
                )

    def opened_at(self, symbol: str) -> datetime | None:
        with sqlite3.connect(self.path) as connection:
            row = connection.execute(
                "SELECT opened_at FROM position_state WHERE symbol = ?", (symbol,)
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def record_entry(self, symbol: str, opened_at: datetime) -> None:
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """
                INSERT INTO position_state (symbol, opened_at) VALUES (?, ?)
                ON CONFLICT(symbol) DO NOTHING
                """,
                (symbol, opened_at.astimezone(timezone.utc).isoformat()),
            )

    def bar_was_processed(self, symbol: str, bar_time: pd.Timestamp) -> bool:
        with sqlite3.connect(self.path) as connection:
            row = connection.execute(
                "SELECT bar_time FROM processed_bars WHERE symbol = ?", (symbol,)
            ).fetchone()
        return row is not None and row[0] == bar_time.isoformat()

    def mark_bar_processed(self, symbol: str, bar_time: pd.Timestamp) -> None:
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """
                INSERT INTO processed_bars (symbol, bar_time) VALUES (?, ?)
                ON CONFLICT(symbol) DO UPDATE SET bar_time = excluded.bar_time
                """,
                (symbol, bar_time.isoformat()),
            )


def _extract_bars(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if frame.empty:
        return frame
    if isinstance(frame.index, pd.MultiIndex):
        symbol_level = "symbol" if "symbol" in frame.index.names else 0
        try:
            return frame.xs(symbol, level=symbol_level)
        except KeyError:
            return frame.iloc[0:0]
    return frame


def _order_client_id(symbol: str, side: OrderSide, bar_time: pd.Timestamp) -> str:
    digest = hashlib.sha256(symbol.encode("utf-8")).hexdigest()[:10]
    date_part = bar_time.strftime("%Y%m%d")
    return f"bot-{digest}-{side.value}-{date_part}"


def _build_trading_client() -> TradingClient:
    api_key = os.getenv("APCA_API_KEY_ID")
    secret_key = os.getenv("APCA_API_SECRET_KEY")
    if not api_key or not secret_key:
        raise RuntimeError(
            "Set APCA_API_KEY_ID and APCA_API_SECRET_KEY as environment secrets."
        )

    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() not in {
        "0",
        "false",
        "no",
    }
    if not paper and os.getenv("ALPACA_ALLOW_LIVE_TRADING") != "YES":
        raise RuntimeError(
            "Live trading is blocked. Set ALPACA_ALLOW_LIVE_TRADING=YES only "
            "after explicitly reviewing the risks."
        )
    return TradingClient(api_key=api_key, secret_key=secret_key, paper=paper)


@contextmanager
def _single_run_lock(database_path: str):
    lock_path = Path(database_path + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another bot scan is already running.") from error
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def esegui_scansione_cloud() -> None:
    database_path = os.getenv("BOT_STATE_DB", "bot_state.sqlite")
    with _single_run_lock(database_path):
        _esegui_scansione_cloud(database_path)


def _esegui_scansione_cloud(database_path: str) -> None:
    now = utc_now()
    LOG.info("Starting one bot scan at %s", now.isoformat())

    client = _build_trading_client()
    crypto_data = CryptoHistoricalDataClient()
    stock_data = StockHistoricalDataClient(
        api_key=os.environ["APCA_API_KEY_ID"],
        secret_key=os.environ["APCA_API_SECRET_KEY"],
    )
    account = client.get_account()
    portfolio_value = float(account.portfolio_value)
    cash = float(account.cash)
    buying_power = float(account.buying_power)
    remaining_buying_power = buying_power
    remaining_cash = cash
    per_trade_cap = calculate_order_notional(
        portfolio_value, remaining_buying_power, remaining_cash
    )

    LOG.info(
        "Portfolio $%.2f; cash $%.2f; buying power $%.2f; per-trade cap $%.2f",
        portfolio_value,
        cash,
        buying_power,
        per_trade_cap,
    )

    positions = {position.symbol: position for position in client.get_all_positions()}
    state = PositionState(database_path)
    state.reconcile(set(positions))
    pending_orders = client.get_orders(
        filter=GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
    )
    pending_symbols = {order.symbol for order in pending_orders}

    clock = client.get_clock()
    stocks_market_open = bool(clock.is_open)
    end = now - timedelta(hours=12)
    start = end - timedelta(days=365)

    for symbol in (*CRYPTO_SYMBOLS, *STOCK_SYMBOLS):
        is_crypto = symbol in CRYPTO_SYMBOLS
        if not is_crypto and not stocks_market_open:
            LOG.info("US equity market is closed; skipping orders for %s.", symbol)

        try:
            if is_crypto:
                request = CryptoBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=TimeFrame.Day,
                    start=start,
                    end=end,
                )
                result = crypto_data.get_crypto_bars(request)
            else:
                request = StockBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=TimeFrame.Day,
                    start=start,
                    end=end,
                )
                result = stock_data.get_stock_bars(request)

            bars = _extract_bars(result.df, symbol)
            signal, bar_time = _features_and_signal(bars)
            position = positions.get(symbol)
            has_position = position is not None
            opened_at = state.opened_at(symbol) if has_position else None
            expired = bool(
                opened_at and holding_period_expired(opened_at, now)
            )

            if symbol in pending_symbols:
                LOG.info("%s has a pending order; no duplicate order submitted.", symbol)
                continue

            if expired:
                if not is_crypto and not stocks_market_open:
                    continue
                LOG.info("Closing %s due to maximum holding period.", symbol)
                client.close_position(symbol)
                state.mark_bar_processed(symbol, bar_time)
                continue

            if state.bar_was_processed(symbol, bar_time):
                LOG.info("%s: this completed daily bar was already processed.", symbol)
                continue

            if has_position and opened_at is None and signal == 1:
                LOG.error(
                    "%s has no recorded entry time; skipping until its UTC entry "
                    "time is added to the state database.",
                    symbol,
                )
                state.mark_bar_processed(symbol, bar_time)
                continue

            should_close = has_position and signal == 0
            if should_close:
                if not is_crypto and not stocks_market_open:
                    continue
                LOG.info("Closing %s due to bearish signal.", symbol)
                client.close_position(symbol)
                state.mark_bar_processed(symbol, bar_time)
                continue

            if has_position or signal == 0:
                state.mark_bar_processed(symbol, bar_time)
                continue

            if not is_crypto and not stocks_market_open:
                continue

            order_notional = calculate_order_notional(
                portfolio_value, remaining_buying_power, remaining_cash
            )
            if order_notional < MIN_TRADE_USD:
                LOG.info(
                    "%s: available funds are below the $%.2f minimum; skipping.",
                    symbol,
                    MIN_TRADE_USD,
                )
                state.mark_bar_processed(symbol, bar_time)
                continue

            side = OrderSide.BUY
            order_id = _order_client_id(symbol, side, bar_time)
            time_in_force = TimeInForce.GTC if is_crypto else TimeInForce.DAY
            if is_crypto:
                close_price = float(bars["close"].iloc[-1])
                quantity = round(order_notional / close_price, 8)
                if quantity <= 0 or quantity * close_price < MIN_TRADE_USD:
                    LOG.warning(
                        "%s: calculated crypto quantity is below the trade minimum; skipping.",
                        symbol,
                    )
                    state.mark_bar_processed(symbol, bar_time)
                    continue
                order = MarketOrderRequest(
                    symbol=symbol,
                    qty=quantity,
                    side=side,
                    time_in_force=time_in_force,
                    client_order_id=order_id,
                )
            else:
                order = MarketOrderRequest(
                    symbol=symbol,
                    notional=order_notional,
                    side=side,
                    time_in_force=time_in_force,
                    client_order_id=order_id,
                )

            submitted = client.submit_order(order_data=order)
            state.record_entry(symbol, now)
            state.mark_bar_processed(symbol, bar_time)
            LOG.info(
                "Submitted order %s for %s (%s).",
                submitted.id,
                symbol,
                order_id,
            )
            remaining_buying_power = max(0.0, remaining_buying_power - order_notional)
            remaining_cash = max(0.0, remaining_cash - order_notional)
        except Exception:
            LOG.exception("Failed while processing %s; no fallback order was placed.", symbol)


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    esegui_scansione_cloud()
