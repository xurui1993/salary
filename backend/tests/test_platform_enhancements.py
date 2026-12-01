"""全平台增强回归测试：统一排版、按资料多城市汇总、新蓝橙四项目过滤、任务耗时、限流并发重试。"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).parents[1]))

import download_concurrency as concurrency
import download_records
import excel_formatter
import lanorange_mdr_directory as mdr_dir
import multi_city_summary


class ExcelFormatterTests(unittest.TestCase):
    def test_format_workbook_applies_msyh_10_center_freeze_header_color_and_widths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sample.xlsx'
            wb = Workbook()
            ws = wb.active
            ws.title = '骑手档案'
            ws.append(['城市', '骑手姓名', '超长站点名称示例字段'])
            ws.append(['东莞', '张三', '广东省东莞市南城鸿福路测试站点001'])
            wb.save(path)
            wb.close()

            excel_formatter.format_workbook(path)

            out = load_workbook(path)
            try:
                sheet = out['骑手档案']
                self.assertEqual(sheet.freeze_panes, 'A2')
                header_cell = sheet['A1']
                self.assertEqual(header_cell.font.name, '微软雅黑')
                self.assertEqual(header_cell.font.size, 10)
                self.assertEqual(header_cell.alignment.horizontal, 'center')
                self.assertEqual(header_cell.alignment.vertical, 'center')
                self.assertEqual(header_cell.fill.fill_type, 'solid')
                self.assertTrue(str(header_cell.fill.start_color.rgb).endswith('F8CBAD'))

                data_cell = sheet['B2']
                self.assertEqual(data_cell.font.name, '微软雅黑')
                self.assertEqual(data_cell.font.size, 10)
                self.assertEqual(data_cell.alignment.horizontal, 'center')
                self.assertEqual(data_cell.alignment.vertical, 'center')
                self.assertGreater(sheet.column_dimensions['C'].width, sheet.column_dimensions['A'].width)
            finally:
                out.close()


class MultiCitySummaryTests(unittest.TestCase):
    def test_build_dataset_city_summary_merges_cities_with_unified_style(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f1 = root / '东莞骑手档案.xlsx'
            f2 = root / '深圳骑手档案.xlsx'
            for fp, city, rider in ((f1, '东莞', '张三'), (f2, '深圳', '李四')):
                wb = Workbook()
                ws = wb.active
                ws.title = '骑手档案'
                ws.append(['姓名', '城市'])
                ws.append([rider, city])
                wb.save(fp)
                wb.close()

            out_path = root / '多城市汇总_骑手档案.xlsx'
            _, merged_rows = multi_city_summary.build_dataset_city_summary(
                out_path, '骑手档案', [('东莞', f1), ('深圳', f2)]
            )
            self.assertEqual(merged_rows, 2)
            wb = load_workbook(out_path)
            try:
                self.assertIn('骑手档案', wb.sheetnames)
                self.assertIn('汇总说明', wb.sheetnames)
                ws = wb['骑手档案']
                self.assertEqual(ws.freeze_panes, 'A2')
                self.assertEqual([c.value for c in ws[1]], ['来源城市', '姓名', '城市'])
                self.assertTrue(str(ws['A1'].fill.start_color.rgb).endswith('F8CBAD'))
                self.assertEqual(ws['A1'].font.name, '微软雅黑')
                self.assertEqual(ws['A1'].font.size, 10)
                rows = [[c.value for c in r] for r in ws.iter_rows(min_row=2)]
                self.assertEqual(rows, [['东莞', '张三', '东莞'], ['深圳', '李四', '深圳']])
            finally:
                wb.close()

    def test_collect_summary_groups_splits_by_dataset_and_requires_two_cities(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('a1.xlsx', 'a2.xlsx', 'b1.xlsx'):
                (root / name).write_bytes(b'placeholder')
            files = [
                {'city': '东莞', 'dataset': 'lcmdr_archive', 'relative_path': 'a1.xlsx', 'start': '2026-12-01', 'end': '2026-12-01'},
                {'city': '深圳', 'dataset': 'lcmdr_archive', 'relative_path': 'a2.xlsx', 'start': '2026-12-01', 'end': '2026-12-01'},
                {'city': '东莞', 'dataset': 'lcmdr_exit', 'relative_path': 'b1.xlsx', 'start': '2026-12-01', 'end': '2026-12-01'},
            ]
            groups = multi_city_summary.collect_summary_groups(root, files)
            self.assertEqual(list(groups.keys()), [('lcmdr_archive', '')])
            self.assertEqual(len(groups[('lcmdr_archive', '')]), 2)


class MdrProjectFilterTests(unittest.TestCase):
    def test_fetch_keeps_only_four_allowed_projects(self):
        class FakeSession:
            def close(self):
                pass

        def respond(session, path, params, log=None):
            if path == '/admin/base/area/cities':
                return [{'id': 9, 'areaName': '广州市'}, {'id': 10, 'areaName': '深圳市'}, {'id': 11, 'areaName': '北京市'}]
            if path == '/admin/base/project/list':
                return [
                    {'projectCode': 'P_OTHER', 'projectName': '其他测试项目'},
                    {'projectCode': 'P_XX', 'projectName': '小象超市'},
                    {'projectCode': 'P_TB', 'projectName': '淘宝闪购'},
                    {'projectCode': 'P_CD', 'projectName': '闪购城代'},
                    {'projectCode': 'P_GX', 'projectName': '闪购高校'},
                ]
            if path == '/admin/base/project/cities':
                return [9, 10, 11]
            if path == '/admin/base/project/cities-by-project':
                code = dict(params).get('projectCode')
                if code == 'P_TB':
                    return [{'id': 9, 'areaName': '广州市'}]
                if code == 'P_XX':
                    return [{'id': 10, 'areaName': '深圳市'}]
                if code == 'P_OTHER':
                    return [{'id': 11, 'areaName': '北京市'}]
                return []
            if path == '/admin/base/point/list':
                if dict(params).get('cityId') == '9':
                    return [{'pointCode': 'S1', 'pointName': '天河站'}]
                return []
            return []

        with patch.object(mdr_dir, '_request', side_effect=respond), \
                patch('binding_source_auth.client', return_value=FakeSession()), \
                patch('binding_source_auth.identity', return_value={}):
            data = mdr_dir._fetch('v_proj')

        self.assertEqual([p['name'] for p in data['projects']], ['淘宝闪购', '闪购城代', '小象超市', '闪购高校'])
        self.assertEqual({c['name'] for c in data['cities']}, {'广州市', '深圳市'})


class TaskElapsedTimeTests(unittest.TestCase):
    def test_group_records_exposes_real_elapsed_seconds_and_updated_at(self):
        run = {
            'id': 'a' * 32,
            'status': 'success',
            'cities': ['东莞'],
            'datasets': ['lcmdr_archive'],
            'start': '2026-12-01',
            'end': '2026-12-01',
            'created_at': '2026-12-01T16:00:00+00:00',
            'finished_at': '2026-12-01T16:01:28+00:00',
            'last_activity_at': '2026-12-01T16:01:28+00:00',
            'elapsed_seconds': 88,
            'items': [{'city': '东莞', 'dataset': 'lcmdr_archive', 'start': '2026-12-01', 'end': '2026-12-01', 'status': 'success'}],
            'files': [],
        }
        records = download_records.group_records([run])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['updated_at'], '2026-12-01T16:01:28+00:00')
        self.assertEqual(records[0]['elapsed_seconds'], 88)


class AdaptiveConcurrencyTests(unittest.TestCase):
    def test_map_concurrent_retries_rate_limit_and_slows_down(self):
        attempts = {'a': 0, 'b': 0, 'c': 0}
        logs = []

        def worker(key):
            attempts[key] += 1
            if key == 'b' and attempts[key] == 1:
                raise RuntimeError('HTTP 429 Too Many Requests')
            return f'ok:{key}'

        results = concurrency.map_concurrent(
            ['a', 'b', 'c'],
            worker,
            max_workers=3,
            base_backoff=0.02,
            log=logs.append,
            label_fn=lambda k: k,
        )
        self.assertEqual(results, ['ok:a', 'ok:b', 'ok:c'])
        self.assertEqual(attempts['b'], 2)
        self.assertTrue(any('限流降速' in msg for msg in logs))


if __name__ == '__main__':
    unittest.main()
