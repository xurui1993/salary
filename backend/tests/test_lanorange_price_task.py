import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
import lanorange_price_task as pt


class TestLanorangePriceTaskHelpers(unittest.TestCase):
    def test_parse_month_text_formats(self):
        self.assertEqual(pt.parse_month_text('2027年1月'), ('2027-01', None))
        self.assertEqual(pt.parse_month_text('2027年12月'), ('2027-12', None))
        self.assertEqual(pt.parse_month_text('2027-01'), ('2027-01', None))
        self.assertEqual(pt.parse_month_text('2027/3'), ('2027-03', None))
        val, err = pt.parse_month_text('2027-13')
        self.assertIsNone(val)
        self.assertIsNotNone(err)

    def test_parse_week_segments_screenshot_format(self):
        raw = '1.1-1.10；1.11-1.17；1.18-1.24；1.25-1.31'
        segs, err = pt.parse_week_segments_text(raw, '2027-01')
        self.assertIsNone(err)
        self.assertEqual(
            segs,
            [
                {'start': '2027-01-01', 'end': '2027-01-10'},
                {'start': '2027-01-11', 'end': '2027-01-17'},
                {'start': '2027-01-18', 'end': '2027-01-24'},
                {'start': '2027-01-25', 'end': '2027-01-31'},
            ],
        )
        self.assertEqual(pt.format_week_segments_short(segs), raw)

    def test_parse_week_segments_platform_text_format(self):
        raw = '12-01至12-06、12-07至12-13、12-14至12-20、12-21至12-31'
        segs, err = pt.parse_week_segments_text(raw, '2026-12')
        self.assertIsNone(err)
        self.assertEqual(
            segs,
            [
                {'start': '2026-12-01', 'end': '2026-12-06'},
                {'start': '2026-12-07', 'end': '2026-12-13'},
                {'start': '2026-12-14', 'end': '2026-12-20'},
                {'start': '2026-12-21', 'end': '2026-12-31'},
            ],
        )

    def test_parse_week_segments_five_segments_custom(self):
        raw = '1.1-1.6; 1.7-1.13; 1.14-1.20; 1.21-1.27; 1.28-1.31'
        segs, err = pt.parse_week_segments_text(raw, '2027-01')
        self.assertIsNone(err)
        self.assertEqual(len(segs), 5)
        self.assertEqual(segs[-1]['end'], '2027-01-31')

    def test_parse_week_segments_gap_rejected(self):
        raw = '1.1-1.10；1.12-1.17；1.18-1.24；1.25-1.31'
        segs, err = pt.parse_week_segments_text(raw, '2027-01')
        self.assertEqual(segs, [])
        self.assertIn('不能有间隔', err or '')

    def test_validate_week_segments_incomplete_month_rejected(self):
        with self.assertRaises(HTTPException):
            pt.validate_week_segments(
                '2027-01',
                [
                    {'start': '2027-01-01', 'end': '2027-01-15'},
                    {'start': '2027-01-16', 'end': '2027-01-30'},
                ],
            )

    def test_parse_price_cap_decimal_precision(self):
        dec, err = pt._parse_price_cap('6.5')
        self.assertIsNone(err)
        self.assertEqual(f'{dec:.2f}', '6.50')

        dec_bad, err_bad = pt._parse_price_cap('6.555')
        self.assertIsNone(dec_bad)
        self.assertIn('两位小数', err_bad or '')

        dec_zero, err_zero = pt._parse_price_cap('0')
        self.assertIsNone(dec_zero)
        self.assertIn('大于 0', err_zero or '')


if __name__ == '__main__':
    unittest.main()
