import os
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl
from openpyxl.cell.rich_text import CellRichText
from openpyxl.styles import Font

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fast_price_refresh import (
    REMARK_ARROW_COLOR,
    REMARK_NEW_COLOR,
    REMARK_OLD_COLOR,
    REMARK_PREFIX_COLOR,
    _has_existing_price,
    apply_fast_price_refresh,
    build_openpyxl_price_change_remark,
    can_use_fast_ooxml_refresh,
)


def _build_sample_salary_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws_daily = wb.active
    ws_daily.title = '日单量'
    ws_daily.append(['账单日期', '团队名称', '骑手ID', '骑手姓名', '身份证号', '蓝橙单价'])
    # r1: 原无单价 -> 补齐 5.5
    ws_daily.append(['2026-12-01', '三亚一队', '1001', '张三', 'ID1001', '无单价'])
    # r2: 原空值 -> 补齐 6
    ws_daily.append(['2026-12-01', '三亚一队', '1002', '李四', 'ID1002', None])
    # r3: 原 5.5 -> 变更为 6
    ws_daily.append(['2026-12-01', '三亚一队', '1003', '王五', 'ID1003', 5.5])
    # r4: 原 5.5 -> 变更为无单价
    ws_daily.append(['2026-12-01', '三亚一队', '1004', '赵六', 'ID1004', 5.5])
    # r5: 原 7 -> 不变
    ws_daily.append(['2026-12-01', '三亚一队', '1005', '钱七', 'ID1005', 7])

    ws_income = wb.create_sheet('配送所得表')
    ws_income.append(['配送所得汇总'])
    ws_income.append([''])
    ws_income.append(['序号', '团队名称', '骑手ID', '骑手姓名', '薪资方案', '蓝橙单价', '备注'])
    rows = [
        [1, '三亚一队', '1001', '张三', '兼职', '无单价', '1日无单价'],
        [2, '三亚一队', '1002', '李四', '兼职', None, None],
        [3, '三亚一队', '1003', '王五', '兼职', 5.5, '旧备注'],
        [4, '三亚一队', '1004', '赵六', '兼职', 5.5, '原正常'],
        [5, '三亚一队', '1005', '钱七', '兼职', 7, '人工备注'],
    ]
    base_font = Font(name='微软雅黑', size=10)
    for row in rows:
        ws_income.append(row)
        for col in range(1, 8):
            ws_income.cell(row=ws_income.max_row, column=col).font = base_font

    wb.save(path)


class FastPriceRefreshRemarkTests(unittest.TestCase):
    def test_has_existing_price(self):
        self.assertFalse(_has_existing_price(None))
        self.assertFalse(_has_existing_price(''))
        self.assertFalse(_has_existing_price('无单价'))
        self.assertFalse(_has_existing_price('  无单价  '))
        self.assertFalse(_has_existing_price('nan'))
        self.assertTrue(_has_existing_price(5.5))
        self.assertTrue(_has_existing_price('6'))
        self.assertTrue(_has_existing_price('5.5;6'))

    def test_fast_ooxml_refresh_remark_rules_and_rich_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            salary_path = Path(tmp) / 'salary.xlsx'
            _build_sample_salary_workbook(salary_path)
            self.assertTrue(can_use_fast_ooxml_refresh(str(salary_path)))

            price_idcard = {
                '2026-12-01_三亚一队_ID1001': '5.5',
                '2026-12-01_三亚一队_ID1002': '6',
                '2026-12-01_三亚一队_ID1003': '6',
                # ID1004 缺失 -> 刷为无单价
                '2026-12-01_三亚一队_ID1005': '7',
            }
            ok, _msg, stats = apply_fast_price_refresh(str(salary_path), price_idcard, {}, {})
            self.assertTrue(ok)
            self.assertEqual(stats['income_price_changed'], 4)
            # 仅 r3 (5.5->6) 和 r4 (5.5->无单价) 触发调价备注；r1/r2 原为无单价/空不触发
            self.assertEqual(stats['income_remark_changed'], 2)

            wb = openpyxl.load_workbook(salary_path, rich_text=True)
            ws = wb['配送所得表']

            # r1 (row 4): 无单价 -> 5.5，单价标红，原备注保留不动
            self.assertEqual(ws.cell(4, 6).value, 5.5)
            self.assertEqual(ws.cell(4, 6).font.color.rgb, 'FFFF0000')
            self.assertEqual(ws.cell(4, 7).value, '1日无单价')

            # r2 (row 5): 空 -> 6，单价标红，备注仍为空
            self.assertEqual(ws.cell(5, 6).value, 6)
            self.assertEqual(ws.cell(5, 6).font.color.rgb, 'FFFF0000')
            self.assertIsNone(ws.cell(5, 7).value)

            # r3 (row 6): 5.5 -> 6，富文本【调价】5.5 → 6
            self.assertEqual(ws.cell(6, 6).value, 6)
            r3_remark = ws.cell(6, 7).value
            self.assertIsInstance(r3_remark, CellRichText)
            self.assertEqual(str(r3_remark), '【调价】5.5 → 6')
            self.assertEqual(len(r3_remark), 4)

            prefix, old_run, arrow, new_run = r3_remark
            self.assertEqual(prefix.text, '【调价】')
            self.assertTrue(prefix.font.b)
            self.assertEqual(prefix.font.color.rgb, REMARK_PREFIX_COLOR)
            self.assertEqual(prefix.font.rFont, '微软雅黑')
            self.assertEqual(prefix.font.sz, 10)

            self.assertEqual(old_run.text, '5.5')
            self.assertTrue(old_run.font.strike)
            self.assertEqual(old_run.font.color.rgb, REMARK_OLD_COLOR)

            self.assertEqual(arrow.text, ' → ')
            self.assertEqual(arrow.font.color.rgb, REMARK_ARROW_COLOR)

            self.assertEqual(new_run.text, '6')
            self.assertTrue(new_run.font.b)
            self.assertEqual(new_run.font.color.rgb, REMARK_NEW_COLOR)

            # r4 (row 7): 5.5 -> 无单价，富文本【调价】5.5 → 无单价
            self.assertEqual(ws.cell(7, 6).value, '无单价')
            r4_remark = ws.cell(7, 7).value
            self.assertIsInstance(r4_remark, CellRichText)
            self.assertEqual(str(r4_remark), '【调价】5.5 → 无单价')
            self.assertTrue(r4_remark[1].font.strike)
            self.assertEqual(r4_remark[1].font.color.rgb, REMARK_OLD_COLOR)
            self.assertTrue(r4_remark[3].font.b)
            self.assertEqual(r4_remark[3].font.color.rgb, REMARK_NEW_COLOR)

            # r5 (row 8): 7 -> 7 未变，原备注保留
            self.assertEqual(ws.cell(8, 6).value, 7)
            self.assertEqual(ws.cell(8, 7).value, '人工备注')
            wb.close()

    def test_openpyxl_fallback_rich_text_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'fallback.xlsx'
            wb = openpyxl.Workbook()
            ws = wb.active
            cell = ws.cell(1, 1)
            cell.font = Font(name='微软雅黑', size=11)
            cell.value = build_openpyxl_price_change_remark('5.5', '6.2', cell.font)
            wb.save(path)

            reloaded = openpyxl.load_workbook(path, rich_text=True)
            val = reloaded.active.cell(1, 1).value
            self.assertIsInstance(val, CellRichText)
            self.assertEqual(str(val), '【调价】5.5 → 6.2')
            self.assertEqual(val[0].font.color.rgb, REMARK_PREFIX_COLOR)
            self.assertTrue(val[0].font.b)
            self.assertEqual(val[1].font.color.rgb, REMARK_OLD_COLOR)
            self.assertTrue(val[1].font.strike)
            self.assertEqual(val[2].font.color.rgb, REMARK_ARROW_COLOR)
            self.assertEqual(val[3].font.color.rgb, REMARK_NEW_COLOR)
            self.assertTrue(val[3].font.b)
            reloaded.close()


if __name__ == '__main__':
    unittest.main()
