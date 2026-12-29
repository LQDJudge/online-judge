from decimal import Decimal

from django.test import SimpleTestCase
from django.utils.translation import override

from judge.utils.points import format_points


class PointDisplayTests(SimpleTestCase):
    def test_points_keep_significant_digits_and_local_decimal_separator(self):
        with override("en"):
            self.assertEqual(format_points(20.0), "20")
            self.assertEqual(format_points(20.5), "20.5")
            self.assertEqual(format_points(Decimal("20.125")), "20.13")
            self.assertEqual(format_points(0.001), "0")
            self.assertEqual(format_points(10.001, 3), "10.001")
            self.assertEqual(format_points(100, 0), "100")
            self.assertEqual(format_points(20.75, 1), "20.8")
        with override("vi"):
            self.assertEqual(format_points(20.5), "20,5")
            self.assertEqual(format_points(20), "20")
