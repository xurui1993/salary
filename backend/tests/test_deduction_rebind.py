"""Tests for deduction_rebind: plan YM extraction, rider-station matching, single-city and multi-city workbooks."""
import hashlib
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from deduction_rebind import (
    DETAIL_SHEET_TITLE,
    RAW_DETAIL_SHEET_TITLE,
    RAW_UB_SHEET_TITLE,
    STATUS_REBOUND,
    STATUS_UNREBOUND,
    SUMMARY_SHEET_TITLE,
    build_deduction_rebind_summaries,
    classify_rebind_status,
    extract_plan_year_month,
    generate_deduction_rebind,
)
from download_service import DATASETS, GENERATOR_DEPENDENCIES, expand_followup_datasets
import task_catalog


def _write_csv(path: Path, header, rows):
    lines = [','.join(header)]
    for row in rows:
        lines.append(','.join(str(v) for v in row))
    path.write_text('\n'.join(lines), encoding='utf-8-sig')


def _write_ub_xlsx(path: Path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = '骑手薪资文件'
    ws.append([
        '账单ID', '骑手ID', '骑手姓名', '代理商ID', '骑手所属站点ID', '骑手所属站点名称',
        '账单周期', '在职时间', '基础薪资方案名称ID', '扣款方案名称ID', '账单状态', '代扣代付计税方式', '总单量',
    ])
    for row in rows:
        ws.append([row[0], row[1], row[2], '99001', '88001', row[3], row[4], '2026-01-01', row[5], row[6], row[7], '劳务', row[8]])
    wb.save(path)


class DeductionRebindTests(unittest.TestCase):
    def test_extract_plan_year_month_and_classification(self):
        cases = [
            ('三亚新专送扣款方案（202612）(2494019)', '202612', STATUS_REBOUND),
            ('上海新专送扣款方案（202701）(2510001)', '202701', STATUS_REBOUND),
            ('东莞城市扣款方案202608启(1903179)', '202608', STATUS_UNREBOUND),
            ('奉化银泰新-202611(2399999)', '202611', STATUS_UNREBOUND),
            ('慈溪-吾悦广场-2026(2436435)', '', STATUS_UNREBOUND),
            ('2026深圳新专送扣款方案(2492251)', '', STATUS_UNREBOUND),
            ('店配代扣(202612)', '', STATUS_UNREBOUND),  # 括号内末尾数字是方案 ID，不作为方案年月
            ('', '', STATUS_UNREBOUND),
            (None, '', STATUS_UNREBOUND),
        ]
        for raw, expected_ym, expected_status in cases:
            with self.subTest(raw=raw):
                self.assertEqual(extract_plan_year_month(raw), expected_ym)
                ym, status = classify_rebind_status(raw)
                self.assertEqual(ym, expected_ym)
                self.assertEqual(status, expected_status)

    def test_generate_single_and_multi_city_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 城市 A：三亚
            # - 1001 跨两站：A站已换绑(202612, 100单)，B站未换绑(202608, 40单) -> 不去重展开为 2 行
            # - 1002 在A站：特殊方案名不含6位年月(50单) -> 未换绑
            # - 1003 在B站：UB账单中无记录(30单) -> 未换绑
            # - 1004 有效完成单为 0 -> 不纳入名单
            detail_sanya = root / 'sanya_detail.csv'
            _write_csv(detail_sanya, ['日期', '团队ID', '团队名称', '骑手ID', '骑手姓名', '有效完成单'], [
                ['2026-12-01', '1', '三亚A站', '1001', '张三', '60'],
                ['2026-12-02', '1', '三亚A站', '1001', '张三', '40'],
                ['2026-12-03', '2', '三亚B站', '1001', '张三', '40'],
                ['2026-12-04', '1', '三亚A站', '1002', '李四', '50'],
                ['2026-12-05', '2', '三亚B站', '1003', '王五', '30'],
                ['2026-12-06', '1', '三亚A站', '1004', '零单', '0'],
            ])
            ub_sanya = root / 'sanya_ub.xlsx'
            _write_ub_xlsx(ub_sanya, [
                ['B1', '1001', '张三', '三亚A站', '2026-12-01~2026-12-31', '基础1', '三亚新专送扣款方案（202612）(2494019)', '已出账', 999],
                ['B2', '1001', '张三', '三亚B站', '2026-12-01~2026-12-31', '基础2', '三亚新专送扣款方案（202608）(1903467)', '已出账', 888],
                ['B3', '1002', '李四', '三亚A站', '2026-12-01~2026-12-31', '基础3', '店配代扣(2288603)', '已出账', 777],
            ])

            # 城市 B：宁波（1人已换绑 202701, 80单）
            detail_ningbo = root / 'ningbo_detail.csv'
            _write_csv(detail_ningbo, ['日期', '团队ID', '团队名称', '骑手ID', '骑手姓名', '有效完成单'], [
                ['2026-12-10', '9', '宁波C站', '2001', '赵六', '80'],
            ])
            ub_ningbo = root / 'ningbo_ub.xlsx'
            _write_ub_xlsx(ub_ningbo, [
                ['B9', '2001', '赵六', '宁波C站', '2026-12-01~2026-12-31', '基础9', '宁波新专送扣款方案（202701）(2599999)', '已出账', 120],
            ])

            sanya_out, sanya_stats = generate_deduction_rebind(
                detail_sanya, ub_sanya, '三亚', '2026-12', '2026-12-01', '2026-12-28',
                root / 'sanya_out', stamp='2026-12-31T02:00:00+08:00',
            )
            ningbo_out, ningbo_stats = generate_deduction_rebind(
                detail_ningbo, ub_ningbo, '宁波', '2026-12', '2026-12-01', '2026-12-28',
                root / 'ningbo_out', stamp='2026-12-31T02:00:00+08:00',
            )

            # 校验单城统计口径（总人数=4明细行，总单量=220来自骑手明细而非UB账单）
            cs = sanya_stats['city_summary']
            self.assertEqual(cs['total_riders'], 4)
            self.assertEqual(cs['total_orders'], 220)
            self.assertEqual(cs['rebound_riders'], 1)
            self.assertEqual(cs['rebound_orders'], 100)
            self.assertEqual(cs['unrebound_riders'], 3)
            self.assertEqual(cs['unrebound_orders'], 120)

            wb_sanya = load_workbook(sanya_out, data_only=True)
            self.assertEqual(wb_sanya.sheetnames, [
                SUMMARY_SHEET_TITLE, DETAIL_SHEET_TITLE, RAW_UB_SHEET_TITLE, RAW_DETAIL_SHEET_TITLE,
            ])
            detail_ws = wb_sanya[DETAIL_SHEET_TITLE]
            self.assertEqual(detail_ws.max_row, 5)  # 1 表头 + 4 数据行
            wb_sanya.close()

            # 校验多城市汇总生成
            def _file_info(city, path):
                with path.open('rb') as fp:
                    sha = hashlib.file_digest(fp, 'sha256').hexdigest()
                return {
                    'city': city,
                    'dataset': 'deduction_rebind',
                    'start': '2026-12-01',
                    'end': '2026-12-28',
                    'name': path.name,
                    'relative_path': str(path.relative_to(root)),
                    'bytes': path.stat().st_size,
                    'sha256': sha,
                }

            config = {
                'cities': ['三亚', '宁波'],
                'datasets': ['deduction_rebind'],
                'archive_created_at': '2026-12-31T02:00:00+08:00',
            }
            items = [
                {'city': '三亚', 'dataset': 'deduction_rebind', 'start': '2026-12-01', 'end': '2026-12-28', 'status': 'success'},
                {'city': '宁波', 'dataset': 'deduction_rebind', 'start': '2026-12-01', 'end': '2026-12-28', 'status': 'success'},
            ]
            files = [_file_info('三亚', sanya_out), _file_info('宁波', ningbo_out)]
            summaries = build_deduction_rebind_summaries(root, config, files, items, threading.Event())
            self.assertEqual(len(summaries), 1)
            summary_path = root / summaries[0]['relative_path']
            self.assertTrue(summary_path.is_file())
            self.assertEqual(summaries[0]['included_cities'], ['三亚', '宁波'])

            wb_sum = load_workbook(summary_path, data_only=True)
            self.assertEqual(wb_sum.sheetnames, [SUMMARY_SHEET_TITLE, DETAIL_SHEET_TITLE])
            ws_sum = wb_sum[SUMMARY_SHEET_TITLE]
            # 行 1 标题，行 2 表头，行 3 三亚，行 4 宁波，行 5 合计
            self.assertEqual(ws_sum.cell(5, 1).value, '合计')
            self.assertEqual(ws_sum.cell(5, 2).value, 5)
            self.assertEqual(ws_sum.cell(5, 3).value, 300)
            self.assertEqual(ws_sum.cell(5, 4).value, 2)
            self.assertEqual(ws_sum.cell(5, 7).value, 3)
            ws_det = wb_sum[DETAIL_SHEET_TITLE]
            self.assertEqual(ws_det.max_row, 6)  # 1 表头 + 5 数据行
            wb_sum.close()

    def test_catalog_and_dependencies_registered(self):
        self.assertIn('deduction_rebind', DATASETS)
        self.assertEqual(GENERATOR_DEPENDENCIES['deduction_rebind'], ('rider_detail', 'rider_monthly'))
        expanded = expand_followup_datasets(['deduction_rebind'])
        self.assertEqual(expanded, ['deduction_rebind', 'rider_detail', 'rider_monthly'])
        gen_map = {item['id']: item for item in task_catalog.generators()}
        self.assertIn('deduction_rebind', gen_map)
        self.assertEqual(gen_map['deduction_rebind']['label'], '扣款方案换绑情况')


if __name__ == '__main__':
    unittest.main()
