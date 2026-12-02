"""Credit refill boundaries and the clock's behavior across successive reviews."""

from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase

from judge.auto_review.credits import balance_from_charges


class ReviewCreditClockTests(SimpleTestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def balance(self, hours, charges):
        return balance_from_charges(
            [self.start + timedelta(hours=hour) for hour in charges],
            now=self.start + timedelta(hours=hours),
        )

    def test_full_balance_has_no_timer(self):
        result = self.balance(0, [])
        self.assertEqual(result.remaining, 3)
        self.assertIsNone(result.next_refill_at)

    def test_refills_at_exact_24_hour_boundaries_without_waiting_for_zero(self):
        for hours, remaining, next_hours in (
            (23.999, 1, 24),
            (24, 2, 48),
            (48, 3, None),
            (240, 3, None),
        ):
            with self.subTest(hours=hours):
                result = self.balance(hours, [0, 1])
                self.assertEqual(result.remaining, remaining)
                self.assertEqual(
                    result.next_refill_at,
                    (
                        self.start + timedelta(hours=next_hours)
                        if next_hours is not None
                        else None
                    ),
                )

    def test_exhaustion_restores_one_then_caps_at_three(self):
        for hours, remaining in ((23, 0), (24, 1), (48, 2), (72, 3)):
            self.assertEqual(self.balance(hours, [0, 1, 2]).remaining, remaining)

    def test_spending_does_not_reset_an_existing_timer(self):
        result = self.balance(25, [0, 1, 2, 25])
        self.assertEqual(result.remaining, 0)
        self.assertEqual(result.next_refill_at, self.start + timedelta(hours=48))

    def test_spending_after_full_refill_starts_a_new_clock(self):
        result = self.balance(100, [0, 100])
        self.assertEqual(result.remaining, 2)
        self.assertEqual(result.next_refill_at, self.start + timedelta(hours=124))

    def test_charge_at_refill_boundary_uses_the_restored_credit(self):
        result = self.balance(24, [24, 2, 1, 0])
        self.assertEqual(result.remaining, 0)
        self.assertEqual(result.next_refill_at, self.start + timedelta(hours=48))
