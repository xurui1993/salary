"""Tests for deduction_rebind (3-source cross-check, analysis sheet layout, type conversions, multi-city summary)."""
import datetime as dt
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
    BIND_EFFECTIVE,
    BIND_UNBOUND,
    BIND_WAIT_CONFIRM,
    BIND_WAIT_EFFECTIVE,
    DETAIL_SHEET_TITLE,
    RAW_BINDING_SHEET_TITLE,
    STATUS_REBOUND,
    STATUS_REBOUND_EFFECTIVE,
    STATUS_REBOUND_UNCONFIRMED,
    STATUS_REBOUND_WAIT_EFFECTIVE,
    STATUS_UNREBOUND,
    SUMMARY_SHEET_TITLE,
    build_deduction_rebind_summaries,
    classify_rebind_status,
    extract_plan_year_month,
    generate_deduction_rebind,
)
from download_service import DATASETS, GENERATOR_DEPENDENCIES, SNAPSHOT_DATASETS, expand_followup_datasets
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


def _write_binding_xlsx(path: Path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = RAW_BINDING_SHEET_TITLE
    ws.append([
        '城市', '绑定ID', '骑手ID', '骑手姓名', '站点ID', '站点名称',
        '基础薪资方案名称ID', '扣款方案名称ID', '绑定人', '绑定时间', '生效时间', '失效时间', '生效状态', '确认时间',
    ])
    for row in rows:
        ws.append(row)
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
            ('店配代扣(202612)', '', STATUS_UNREBOUND),
            ('', '', STATUS_UNREBOUND),
            (None, '', STATUS_UNREBOUND),
        ]
        for raw, expected_ym, expected_status in cases:
            with self.subTest(raw=raw):
                self.assertEqual(extract_plan_year_month(raw), expected_ym)
                ym, status = classify_rebind_status(raw)
                self.assertEqual(ym, expected_ym)
                self.assertEqual(status, expected_status)

    def test_three_source_generation_types_and_multi_city_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 城市 A：三亚（共 5 条骑手+站点有效明细行）
            # 1) 1001@三亚A站 (100单): 配置台生效中 202612 -> 已换绑-生效中（计入已换绑人数）, 绑定状态=生效中
            # 2) 1001@三亚B站 (40单): 配置台生效中 202608 + 待生效 202612(2027-01-01) -> 已换绑-待生效（计入已换绑人数）, 主绑定状态=生效中
            # 3) 1002@三亚A站 (50单): 配置台仅待生效 202612(2027-01-01) -> 已换绑-待生效（计入已换绑人数）, 主绑定状态=待生效
            # 4) 1003@三亚B站 (30单): 配置台仅待确认 202612 -> 已换绑-未确认（不归属已换绑人数，计入未换绑）, 主绑定状态=待确认
            # 5) 1005@三亚B站 (20单): 配置台无记录 -> 未换绑（计入未换绑）, 主绑定状态=未绑定
            # 6) 1004@三亚A站 (0单): 剔除
            detail_sanya = root / 'sanya_detail.csv'
            _write_csv(detail_sanya, ['日期', '团队ID', '团队名称', '骑手ID', '骑手姓名', '有效完成单'], [
                ['2026-12-01', '1', '三亚A站', '1001', '张三', '60'],
                ['2026-12-02', '1', '三亚A站', '1001', '张三', '40'],
                ['2026-12-03', '2', '三亚B站', '1001', '张三', '40'],
                ['2026-12-04', '1', '三亚A站', '1002', '李四', '50'],
                ['2026-12-05', '2', '三亚B站', '1003', '王五', '30'],
                ['2026-12-06', '2', '三亚B站', '1005', '钱七', '20'],
                ['2026-12-06', '1', '三亚A站', '1004', '零单', '0'],
            ])
            bind_sanya = root / 'sanya_bind.xlsx'
            _write_binding_xlsx(bind_sanya, [
                ['三亚', '30000000065443947', '1001', '张三', '1', '三亚A站', '基础1(11)', '三亚新专送扣款方案（202612）(2494019)', '苗', '2026-12-01 10:00:00', '2026-12-01 00:00:00', '长期生效', '生效中', '2026-12-01 10:05:00'],
                ['三亚', '30000000065443948', '1001', '张三', '2', '三亚B站', '基础2(12)', '三亚新专送扣款方案（202608）(1903467)', '苗', '2026-08-01 10:00:00', '2026-08-01 00:00:00', '长期生效', '生效中', '2026-08-01 10:05:00'],
                ['三亚', '30000000065443949', '1001', '张三', '2', '三亚B站', '基础2(12)', '三亚新专送扣款方案（202612）(2494027)', '苗', '2026-12-25 10:00:00', '2027-01-01 00:00:00', '长期生效', '待生效', '2026-12-25 10:05:00'],
                ['三亚', '30000000065443950', '1002', '李四', '1', '三亚A站', '基础1(11)', '三亚新专送扣款方案（202612）(2494019)', '苗', '2026-12-25 15:00:00', '2027-01-01 00:00:00', '长期生效', '待生效', '2026-12-25 15:05:00'],
                ['三亚', '30000000065443951', '1003', '王五', '2', '三亚B站', '基础2(12)', '三亚新专送扣款方案（202612）(2494027)', '苗', '2026-12-28 09:00:00', '2026-12-01 00:00:00', '长期生效', '待确认', ''],
            ])
            ub_sanya = root / 'sanya_ub.xlsx'
            _write_ub_xlsx(ub_sanya, [
                ['B1', '1001', '张三', '三亚A站', '2026-12-01~2026-12-31', '基础1', '三亚新专送扣款方案（202612）(2494019)', '已出账', '100'],
                ['B2', '1001', '张三', '三亚B站', '2026-12-01~2026-12-31', '基础2', '三亚新专送扣款方案（202608）(1903467)', '已出账', '40'],
                ['B3', '1002', '李四', '三亚A站', '2026-12-01~2026-12-31', '基础1', '三亚新专送扣款方案（202612）(2494019)', '已出账', '50'],
            ])

            # 城市 B：宁波（1人已换绑 202701, 80单）
            detail_ningbo = root / 'ningbo_detail.csv'
            _write_csv(detail_ningbo, ['日期', '团队ID', '团队名称', '骑手ID', '骑手姓名', '有效完成单'], [
                ['2026-12-10', '9', '宁波C站', '2001', '赵六', '80'],
            ])
            bind_ningbo = root / 'ningbo_bind.xlsx'
            _write_binding_xlsx(bind_ningbo, [
                ['宁波', '30000000065443999', '2001', '赵六', '9', '宁波C站', '基础9(99)', '宁波新专送扣款方案（202701）(2599999)', '苗', '2026-12-10 08:00:00', '2026-12-01 00:00:00', '长期生效', '生效中', '2026-12-10 08:10:00'],
            ])
            ub_ningbo = root / 'ningbo_ub.xlsx'
            _write_ub_xlsx(ub_ningbo, [
                ['B9', '2001', '赵六', '宁波C站', '2026-12-01~2026-12-31', '基础9', '宁波新专送扣款方案（202701）(2599999)', '已出账', '80'],
            ])

            sanya_out, sanya_stats = generate_deduction_rebind(
                detail_sanya, ub_sanya, '三亚', '2026-12', '2026-12-01', '2026-12-28',
                root / 'sanya_out', binding_file=bind_sanya, stamp='2026-12-31T02:00:00+08:00',
            )
            ningbo_out, _ = generate_deduction_rebind(
                detail_ningbo, ub_ningbo, '宁波', '2026-12', '2026-12-01', '2026-12-28',
                root / 'ningbo_out', binding_file=bind_ningbo, stamp='2026-12-31T02:00:00+08:00',
            )

            cs = sanya_stats['city_summary']
            self.assertEqual(cs['total_riders'], 5)
            self.assertEqual(cs['total_orders'], 240)
            # 已换绑人数 = 已换绑-生效中(1) + 已换绑-待生效(2) = 3；未换绑人数 = 已换绑-未确认(1) + 未换绑(1) = 2
            self.assertEqual(cs['rebound_riders'], 3)
            self.assertEqual(cs['unrebound_riders'], 2)
            self.assertEqual(cs['unrebound_orders'], 50)
            # 换绑状态分布互斥守恒：已换绑-生效中(1) + 已换绑-待生效(2) + 已换绑-未确认(1) + 未换绑(1) == 5
            self.assertEqual(cs['rebind_effective'], 1)
            self.assertEqual(cs['rebind_wait_effective'], 2)
            self.assertEqual(cs['rebind_unconfirmed'], 1)
            self.assertEqual(cs['rebind_unrebound'], 1)
            self.assertEqual(cs['rebind_effective'] + cs['rebind_wait_effective'], cs['rebound_riders'])
            self.assertEqual(cs['rebind_unconfirmed'] + cs['rebind_unrebound'], cs['unrebound_riders'])
            self.assertEqual(
                cs['rebind_effective'] + cs['rebind_wait_effective'] + cs['rebind_unconfirmed'] + cs['rebind_unrebound'],
                cs['total_riders'],
            )

            wb_sanya = load_workbook(sanya_out, data_only=False)
            # 仅保留 3 个子表（不再存入风神UB账单和骑手数据明细）
            self.assertEqual(wb_sanya.sheetnames, [
                SUMMARY_SHEET_TITLE, DETAIL_SHEET_TITLE, RAW_BINDING_SHEET_TITLE,
            ])
            # 校验分析表第 1-2 行合并表头与换绑状态列完全同步
            ws_ana = wb_sanya[SUMMARY_SHEET_TITLE]
            self.assertEqual(ws_ana.cell(1, 1).value, '城市')
            self.assertEqual(ws_ana.cell(1, 2).value, '站点')
            self.assertEqual(ws_ana.cell(1, 3).value, '12月总人数')
            self.assertEqual(ws_ana.cell(1, 4).value, '扣款方案换绑情况（生效中/待生效>=202612）')
            self.assertEqual(ws_ana.cell(1, 8).value, '换绑状态分布')
            self.assertEqual(
                [ws_ana.cell(2, c).value for c in range(8, 12)],
                [STATUS_REBOUND_EFFECTIVE, STATUS_REBOUND_WAIT_EFFECTIVE, STATUS_REBOUND_UNCONFIRMED, STATUS_UNREBOUND],
            )
            # 校验汇总行（第 4 行）
            self.assertEqual(ws_ana.cell(4, 1).value, '汇总')
            self.assertEqual(ws_ana.cell(4, 3).value, 5)
            self.assertEqual(ws_ana.cell(4, 3).number_format, '0')
            self.assertEqual(ws_ana.cell(4, 4).value, 3)   # 已换绑人数（含生效中+待生效）
            self.assertEqual(ws_ana.cell(4, 6).value, 2)   # 未换绑人数（含未确认+未换绑）
            self.assertEqual(ws_ana.cell(4, 8).value, 1)   # 已换绑-生效中
            self.assertEqual(ws_ana.cell(4, 9).value, 2)   # 已换绑-待生效
            self.assertEqual(ws_ana.cell(4, 10).value, 1)  # 已换绑-未确认
            self.assertEqual(ws_ana.cell(4, 11).value, 1)  # 未换绑

            # 校验明细表 4 种换绑状态及真实数值/日期类型转换
            ws_det = wb_sanya[DETAIL_SHEET_TITLE]
            self.assertEqual(ws_det.max_row, 6)  # 1 表头 + 5 数据行
            det_status_by_key = {
                (str(ws_det.cell(r, 3).value), ws_det.cell(r, 2).value): ws_det.cell(r, 10).value
                for r in range(2, 7)
            }
            self.assertEqual(det_status_by_key[('1001', '三亚A站')], STATUS_REBOUND_EFFECTIVE)
            self.assertEqual(det_status_by_key[('1001', '三亚B站')], STATUS_REBOUND_WAIT_EFFECTIVE)
            self.assertEqual(det_status_by_key[('1002', '三亚A站')], STATUS_REBOUND_WAIT_EFFECTIVE)
            self.assertEqual(det_status_by_key[('1003', '三亚B站')], STATUS_REBOUND_UNCONFIRMED)
            self.assertEqual(det_status_by_key[('1005', '三亚B站')], STATUS_UNREBOUND)
            self.assertIsInstance(ws_det.cell(2, 3).value, int)          # 骑手ID
            self.assertIsInstance(ws_det.cell(2, 5).value, int)          # 总单量
            self.assertEqual(ws_det.cell(2, 5).number_format, '0')       # 无千位符
            self.assertIsInstance(ws_det.cell(2, 8).value, dt.datetime)  # 生效时间
            wb_sanya.close()

            # 校验多城市汇总工作簿（全部 5 个子表均保留）
            def _file_info(city, path):
                with path.open('rb') as fp:
                    sha = hashlib.file_digest(fp, 'sha256').hexdigest()
                return {
                    'city': city, 'dataset': 'deduction_rebind',
                    'start': '2026-12-01', 'end': '2026-12-28',
                    'name': path.name, 'relative_path': str(path.relative_to(root)),
                    'bytes': path.stat().st_size, 'sha256': sha,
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
            wb_sum = load_workbook(summary_path, data_only=False)
            self.assertEqual(wb_sum.sheetnames, [
                SUMMARY_SHEET_TITLE, DETAIL_SHEET_TITLE, RAW_BINDING_SHEET_TITLE,
            ])
            ws_sum = wb_sum[SUMMARY_SHEET_TITLE]
            self.assertEqual(ws_sum.cell(1, 2).value, '站点')
            self.assertEqual(ws_sum.cell(1, 4).value, '扣款方案换绑情况（生效中/待生效>=202612）')
            self.assertEqual(ws_sum.cell(1, 8).value, '换绑状态分布')
            # 行 1-2 表头，行 3 三亚，行 4 宁波，行 5 汇总
            self.assertEqual(ws_sum.cell(5, 1).value, '汇总')
            self.assertEqual(ws_sum.cell(5, 3).value, 6)    # 总人数
            self.assertEqual(ws_sum.cell(5, 4).value, 4)    # 已换绑（三亚3 + 宁波1）
            self.assertEqual(ws_sum.cell(5, 6).value, 2)    # 未换绑（三亚2，含1名未确认）
            self.assertEqual(ws_sum.cell(5, 8).value, 2)    # 已换绑-生效中（三亚1 + 宁波1）
            self.assertEqual(ws_sum.cell(5, 9).value, 2)    # 已换绑-待生效（三亚2）
            self.assertEqual(ws_sum.cell(5, 10).value, 1)   # 已换绑-未确认（三亚1）
            self.assertEqual(ws_sum.cell(5, 11).value, 1)   # 未换绑（三亚1）
            # 合并后的原始底表仅保留薪资方案绑定（不再含风神UB账单）
            self.assertEqual(wb_sum[RAW_BINDING_SHEET_TITLE].max_row, 7)  # 1 表头 + 5 + 1
            wb_sum.close()

    def test_catalog_and_dependencies_registered(self):
        self.assertIn('deduction_rebind', DATASETS)
        self.assertIn('salary_plan_binding', DATASETS)
        self.assertIn('salary_plan_binding', SNAPSHOT_DATASETS)
        self.assertEqual(GENERATOR_DEPENDENCIES['deduction_rebind'], ('rider_detail', 'salary_plan_binding', 'rider_monthly'))
        expanded = expand_followup_datasets(['deduction_rebind'])
        self.assertEqual(expanded, ['deduction_rebind', 'rider_detail', 'salary_plan_binding', 'rider_monthly'])
        gen_map = {item['id']: item for item in task_catalog.generators()}
        self.assertIn('deduction_rebind', gen_map)


if __name__ == '__main__':
    unittest.main()
