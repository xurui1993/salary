import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import payroll_proxies


class PayrollProxyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / '薪资代领.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.append(['城市名称', '代领月份', '流程状态', '启停用', '骑手身份证', '代领人身份证'])
        rows = [
            ['三亚', '2026-11', '审核通过', '启用', '110101199001010011', '220101199001010011'],
            ['三亚市', '2026-11', '审批中', '启用', '110101199001010022', '220101199001010022'],
            ['三亚', '2026-11', '审核通过', '停用', '110101199001010033', '220101199001010033'],
            ['三亚', '2026-11', '驳回', '启用', '110101199001010044', '220101199001010044'],
            ['海口', '2026-11', '审核通过', '启用', '110101199001010055', '220101199001010055'],
        ]
        for row in rows:
            sheet.append(row)
        book.save(self.path)
        book.close()
        self.total = len(rows)

    def test_only_enabled_approved_or_pending_cards_for_city_and_month(self):
        cards = payroll_proxies._cards(self.path, '2026-11', '三亚', self.total)
        self.assertEqual(cards, {'110101199001010011', '110101199001010022'})

    def test_row_count_and_month_mismatch_stop_filtering(self):
        with self.assertRaisesRegex(RuntimeError, '行数'):
            payroll_proxies._cards(self.path, '2026-11', '三亚', self.total + 1)
        with self.assertRaisesRegex(RuntimeError, '非目标月份'):
            payroll_proxies._cards(self.path, '2026-12', '三亚')

    def test_proxy_cards_keeps_loaded_months_and_reports_missing_months(self):
        with patch.object(payroll_proxies, '_load_month', side_effect=[{'A'}, RuntimeError('蓝橙不可用')]):
            data, warnings = payroll_proxies.proxy_cards('三亚', '2026-08-01', '2026-09-30')
        self.assertEqual(data['requested'], ['2026-08', '2026-09'])
        self.assertEqual(data['loaded'], ['2026-08'])
        self.assertEqual(data['months'], {'2026-08': {'A'}})
        self.assertEqual(len(warnings), 1)
        self.assertIn('2026-09', warnings[0])


if __name__ == '__main__':
    unittest.main()