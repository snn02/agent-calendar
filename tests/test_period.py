import unittest
from datetime import date
from agent_calendar.period import bounds


class PeriodTests(unittest.TestCase):
    def test_week_starts_monday_crossing_year(self):
        start, end = bounds(date(2027, 1, 1), "week", "UTC")
        self.assertEqual(start.isoformat(), "2026-12-28T00:00:00+00:00")
        self.assertEqual(end.isoformat(), "2027-01-04T00:00:00+00:00")

    def test_month_leap_year(self):
        start, end = bounds(date(2028, 2, 20), "month", "UTC")
        self.assertEqual((end.date() - start.date()).days, 29)

    def test_reject_unknown_view(self):
        with self.assertRaises(ValueError):
            bounds(date(2026, 1, 1), "year", "UTC")


if __name__ == "__main__":
    unittest.main()
