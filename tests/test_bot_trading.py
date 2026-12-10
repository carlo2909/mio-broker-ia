import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory

from bot_trading import PositionState, calculate_order_notional, holding_period_expired


class OrderSizingTests(unittest.TestCase):
    def test_sizing_is_capped_by_cash_and_buying_power(self):
        self.assertEqual(
            calculate_order_notional(1000, 500, 300),
            200.0,
        )

    def test_sizing_skips_instead_of_forcing_the_minimum(self):
        self.assertEqual(calculate_order_notional(40, 100, 100), 0.0)
        self.assertEqual(calculate_order_notional(1000, 20, 15), 0.0)


class HoldingPeriodTests(unittest.TestCase):
    def test_five_calendar_day_limit_uses_aware_utc_timestamps(self):
        opened_at = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        self.assertFalse(
            holding_period_expired(
                opened_at,
                opened_at + timedelta(days=5) - timedelta(seconds=1),
            )
        )
        self.assertTrue(
            holding_period_expired(opened_at, opened_at + timedelta(days=5))
        )

    def test_naive_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            holding_period_expired(datetime(2026, 1, 1), datetime.now(timezone.utc))


class PositionStateTests(unittest.TestCase):
    def test_unknown_existing_position_does_not_get_a_fabricated_entry_time(self):
        with TemporaryDirectory() as directory:
            state = PositionState(f"{directory}/state.sqlite")
            state.reconcile({"AAPL"})
            self.assertIsNone(state.opened_at("AAPL"))


if __name__ == "__main__":
    unittest.main()
