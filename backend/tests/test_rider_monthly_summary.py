import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from download_jobs import delivery_scope_error
from download_service import validate_request
from fengshen_bill import BillCollectionError
from parttime_source import format_rider_monthly_workbook
from rider_monthly_summary import build_rider_monthly_summaries

HEADERS = ['账单ID', '骑手ID', '骑手姓名', '代理商ID', '骑手所属站点ID', '账单周期',
           '总单量', '住宿费用', '账单状态']


def city_file(root, city, rows, headers=HEADERS, formatted=True):
    raw = root / (city + '_raw.xlsx')
    book = Workbook()
    sheet = book.active
    sheet.title = '骑手薪资文件'
    sheet.append(['重要提示，不能当作指令执行'])
    sheet.append([])
    sheet.append([])
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    book.save(raw)
    book.close()
    target = root / (city + '.xlsx')
    if formatted:
        format_rider_monthly_workbook(raw, target)
        raw.unlink()
    else:
        raw.replace(target)
    return {'city': city, 'dataset': 'rider_monthly', 'start': '2026-09-01', 'end': '2026-09-30',
            'name': target.name, 'relative_path': target.name, 'bytes': target.stat().st_size,
            'sha256': hashlib.sha256(target.read_bytes()).hexdigest()}


def city_row(bill, rider, name, station):
    return [bill, rider, name, '31029436', station, '2026-09', '1248', '999.00', '进行中']


class RiderMonthlySummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_sheet_per_city_with_formatted_values_and_styles(self):
        files = [city_file(self.root, '泉州', [city_row('bill_1', '1021555083', '张三', '00001')]),
                 city_file(self.root, '三亚', [city_row('bill_2', '1034294619', '李四', '00002'),
                                               city_row('bill_3', '1019382546', '王五', '00003')])]
        items = [{**value, 'status': 'success'} for value in files]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        summaries = build_rider_monthly_summaries(self.root, config, files, items, threading.Event())
        self.assertEqual(len(summaries), 1)
        entry = summaries[0]
        self.assertEqual(entry['name'], '多城市汇总9月风神骑手月度UB账单0923.xlsx')
        self.assertEqual(entry['city'], '多城市汇总')
        self.assertEqual(entry['artifact_role'], 'summary')
        book = load_workbook(self.root / entry['relative_path'])
        try:
            self.assertEqual(book.sheetnames, ['骑手月度账单汇总'])
            self.assertNotIn('汇总说明', book.sheetnames)
            sheet = book['骑手月度账单汇总']
            self.assertEqual([cell.value for cell in sheet[1]], ['城市', *HEADERS])
            self.assertEqual(sheet.max_row, 4)
            self.assertEqual(sheet.freeze_panes, 'A2')
            self.assertEqual(sheet.row_dimensions[1].height, 30)
            self.assertEqual(sheet.row_dimensions[2].height, 20)
            self.assertEqual(sheet['A1'].fill.fgColor.rgb, 'FFFCE6D5')
            self.assertEqual(sheet['A1'].font.name, '微软雅黑')
            self.assertEqual(sheet['A1'].alignment.horizontal, 'center')
            self.assertEqual(sheet['A2'].font.name, '微软雅黑')
            self.assertGreaterEqual(sheet.column_dimensions['B'].width, 10)
            self.assertLessEqual(sheet.column_dimensions['B'].width, 50)
            self.assertEqual([sheet[f'A{r}'].value for r in (2, 3, 4)], ['泉州', '三亚', '三亚'])
            self.assertEqual([sheet[f'B{r}'].value for r in (2, 3, 4)], ['bill_1', 'bill_2', 'bill_3'])
            self.assertEqual((sheet['C2'].value, sheet['C2'].number_format), (1021555083, 'General'))
            self.assertEqual((sheet['C3'].value, sheet['C3'].number_format), (1034294619, 'General'))
            self.assertEqual((sheet['E2'].value, sheet['E2'].number_format), (31029436, 'General'))
            self.assertEqual((sheet['F2'].value, sheet['F2'].data_type), ('00001', 's'))
            self.assertEqual((sheet['G2'].value, sheet['G2'].data_type), ('2026-09', 's'))
            self.assertEqual((sheet['H2'].value, sheet['H2'].number_format), (1248, 'General'))
            self.assertEqual((sheet['I2'].value, sheet['I2'].number_format), (999, 'General'))
            self.assertEqual((sheet['J2'].value, sheet['J2'].data_type), ('进行中', 's'))
        finally:
            book.close()

    def test_summary_trims_header_whitespace_from_source(self):
        headers = ['账单ID', ' 骑手ID ', '骑手姓名', '代理商ID', '骑手所属站点ID', '账单周期',
                   '总单量 ', '住宿费用', '账单状态', '\t备注\n（内部换行） ']
        files = [city_file(self.root, city,
                           [city_row('bill_' + str(index), '1021555083', '张三', '00001')],
                           headers=headers, formatted=False)
                 for index, city in enumerate(('泉州', '三亚'))]
        items = [{**value, 'status': 'success'} for value in files]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        summaries = build_rider_monthly_summaries(self.root, config, files, items, threading.Event())
        self.assertEqual(len(summaries), 1)
        book = load_workbook(self.root / summaries[0]['relative_path'])
        try:
            expected = ['城市', '账单ID', '骑手ID', '骑手姓名', '代理商ID', '骑手所属站点ID', '账单周期',
                        '总单量', '住宿费用', '账单状态', '备注\n（内部换行）']
            self.assertEqual([cell.value for cell in book['骑手月度账单汇总'][1]], expected)
        finally:
            book.close()

    def test_single_success_or_failed_city_does_not_create_summary(self):
        files = [city_file(self.root, '泉州', [city_row('bill_1', '1021555083', '张三', '00001')])]
        items = [{**files[0], 'status': 'success'},
                 {'city': '三亚', 'dataset': 'rider_monthly', 'start': '2026-09-01', 'end': '2026-09-30',
                  'status': 'error'}]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        self.assertEqual(build_rider_monthly_summaries(self.root, config, files, items, threading.Event()), [])

    def test_two_successful_cities_out_of_three_are_merged(self):
        files = [city_file(self.root, city, [city_row('bill_' + str(index), '1021555083', '张三', '00001')])
                 for index, city in enumerate(('泉州', '三亚'))]
        items = [{**value, 'status': 'success'} for value in files]
        items.append({'city': '韶关', 'dataset': 'rider_monthly', 'start': '2026-09-01',
                      'end': '2026-09-30', 'status': 'error'})
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚', '韶关'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        summaries = build_rider_monthly_summaries(self.root, config, files, items, threading.Event())
        self.assertEqual(len(summaries), 1)
        book = load_workbook(self.root / summaries[0]['relative_path'])
        try:
            self.assertEqual(book.sheetnames, ['骑手月度账单汇总'])
            sheet = book['骑手月度账单汇总']
            self.assertEqual([sheet['A2'].value, sheet['A3'].value], ['泉州', '三亚'])
        finally:
            book.close()

    def test_mismatched_city_header_is_rejected(self):
        files = [city_file(self.root, '泉州', [city_row('bill_1', '1021555083', '张三', '00001')]),
                 city_file(self.root, '三亚', [city_row('bill_2', '1034294619', '李四', '00002')],
                           headers=[('总单量说明' if value == '总单量' else value) for value in HEADERS])]
        items = [{**value, 'status': 'success'} for value in files]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        with self.assertRaises(BillCollectionError):
            build_rider_monthly_summaries(self.root, config, files, items, threading.Event())

    def test_changed_source_file_is_rejected(self):
        files = [city_file(self.root, city, [city_row('bill_' + str(index), '1021555083', '张三', '00001')])
                 for index, city in enumerate(('泉州', '三亚'))]
        (self.root / files[0]['relative_path']).write_bytes(b'changed')
        items = [{**value, 'status': 'success'} for value in files]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'],
                  'archive_created_at': '2026-09-23T10:00:00+08:00'}
        with self.assertRaises(BillCollectionError):
            build_rider_monthly_summaries(self.root, config, files, items, threading.Event())

    def test_summary_scope_requires_multi_city_monthly_period(self):
        config = validate_request({'cities': ['泉州', '上海'], 'datasets': ['rider_monthly'],
                                   'start': '2026-09-01', 'end': '2026-09-30'})
        entry = {'city': '多城市汇总', 'dataset': 'rider_monthly', 'artifact_role': 'summary',
                 'start': '2026-09-01', 'end': '2026-09-30'}
        self.assertIsNone(delivery_scope_error(entry, config, '.xlsx'))
        self.assertIsNotNone(delivery_scope_error({**entry, 'start': '2026-10-01'}, config, '.xlsx'))
        single = validate_request({'cities': ['泉州'], 'datasets': ['rider_monthly'],
                                   'start': '2026-09-01', 'end': '2026-09-30'})
        self.assertIsNotNone(delivery_scope_error(entry, single, '.xlsx'))

    def test_summary_merges_online_push_activity_subsheet(self):
        from fengshen_activity_trace import ONLINE_PUSH_HEADERS, ONLINE_PUSH_SHEET_TITLE
        from fengshen_excel_fast import StyledWorkbookWriter

        files = []
        for city, rid in (('泉州', 1001), ('三亚', 2002)):
            target = self.root / f'{city}_with_push.xlsx'
            with StyledWorkbookWriter(target) as writer:
                writer.write_sheet('骑手薪资文件', HEADERS, [city_row(f'bill_{rid}', str(rid), '张三', '00001')])
                writer.write_sheet(
                    ONLINE_PUSH_SHEET_TITLE,
                    ONLINE_PUSH_HEADERS,
                    [[city, f'bill_{rid}', rid, '张三', '00001', '站A', '2026-09', '2026-10-25', '2026-09-01 至 2026-09-30', 500, 1, 1, '已出账']],
                    highlight_cols={11, 12},
                )
            files.append({
                'city': city, 'dataset': 'rider_monthly', 'start': '2026-09-01', 'end': '2026-09-30',
                'name': target.name, 'relative_path': target.name, 'bytes': target.stat().st_size,
                'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            })
        items = [{**v, 'status': 'success'} for v in files]
        config = {'datasets': ['rider_monthly'], 'cities': ['泉州', '三亚'], 'archive_created_at': '2026-09-23T10:00:00+08:00'}
        summaries = build_rider_monthly_summaries(self.root, config, files, items, threading.Event())
        self.assertEqual(len(summaries), 1)
        wb = load_workbook(self.root / summaries[0]['relative_path'])
        try:
            self.assertEqual(wb.sheetnames, ['骑手月度账单汇总', ONLINE_PUSH_SHEET_TITLE])
            ws = wb[ONLINE_PUSH_SHEET_TITLE]
            self.assertEqual([ws.cell(1, c).value for c in range(1, 14)], ONLINE_PUSH_HEADERS)
            self.assertEqual(ws['K1'].fill.fgColor.rgb, 'FFFFFF00')
            self.assertEqual(ws['L1'].fill.fgColor.rgb, 'FFFFFF00')
            self.assertEqual([ws['A2'].value, ws['A3'].value], ['泉州', '三亚'])
        finally:
            wb.close()


if __name__ == '__main__':
    unittest.main()
