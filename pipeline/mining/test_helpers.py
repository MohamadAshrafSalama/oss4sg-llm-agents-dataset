"""Offline unit tests for the small mining helpers."""

import datetime
import unittest
from copy import deepcopy

import collect
import run_all


class HelperTests(unittest.TestCase):
    def test_years_before(self):
        self.assertEqual(
            collect.years_before(datetime.date(2025, 5, 12), 3),
            datetime.date(2022, 5, 12),
        )
        self.assertEqual(
            collect.years_before(datetime.date(2024, 2, 29), 1),
            datetime.date(2023, 2, 28),
        )

    def test_parse_date_utc(self):
        stamp = collect.parse_date("2024-02-29T12:34:56Z")
        self.assertEqual(stamp, datetime.datetime(2024, 2, 29, 12, 34, 56, tzinfo=datetime.timezone.utc))
        self.assertEqual(stamp.utcoffset(), datetime.timedelta(0))

    def test_digest_ignores_key_order_but_not_values(self):
        digest = collect.digest({"language": "Go", "count": 2})
        self.assertEqual(digest, collect.digest({"count": 2, "language": "Go"}))
        self.assertNotEqual(digest, collect.digest({"count": 3, "language": "Go"}))

    def test_ordering_is_repeatable_and_cycles_through_cells(self):
        # More than twelve entries per cell also exercises the remaining tail.
        pool = [
            {"id": i, "_candidate_probability": 0.25 + i / 100, "_proxy_cell": [i % 3]}
            for i in range(40)
        ]
        first = run_all.ordering(deepcopy(pool), seed=19)
        second = run_all.ordering(deepcopy(pool), seed=19)
        ids = [row["id"] for row in first]
        self.assertEqual(ids, [row["id"] for row in second])
        self.assertCountEqual(ids, [row["id"] for row in pool])
        for start in (0, 3):
            self.assertCountEqual(
                [row["_proxy_cell"] for row in first[start : start + 3]],
                [[0], [1], [2]],
            )
