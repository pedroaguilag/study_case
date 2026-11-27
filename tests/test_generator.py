import json
import random
import unittest
from datetime import date

from generator.src.generator.main import MAX_FILE_BYTES, MIN_FILE_BYTES, build_file, utc_dates


class GeneratorTests(unittest.TestCase):
    def test_build_file_uses_valid_random_size_and_is_jsonl(self):
        for case in range(20):
            with self.subTest(case=case):
                content = build_file(date(2026, 11, 26), random.Random(case))
                self.assertGreaterEqual(len(content), MIN_FILE_BYTES)
                self.assertLessEqual(len(content), MAX_FILE_BYTES)
                events = [json.loads(line) for line in content.splitlines()]
                self.assertGreaterEqual(len(events), 8)
                self.assertTrue(all(event["event_timestamp"].startswith("2026-11-26T") for event in events))
                self.assertTrue(all(isinstance(event["details"], str) for event in events))
                self.assertTrue(all({"product_id", "quantity", "sales_channel"}.issubset(event) for event in events))
                self.assertTrue(all(not {"customer_id", "order_id", "amount", "currency"}.intersection(event) for event in events))

    def test_dates_are_three_consecutive_days_ending_today(self):
        self.assertEqual(utc_dates(date(2026, 11, 26)), [date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)])

if __name__ == "__main__":
    unittest.main()
