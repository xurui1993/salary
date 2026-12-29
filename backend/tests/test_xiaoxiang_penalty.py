"""小象超市扣款明细分类、类型转换、汇总/明细双工作簿及剔除看板单元测试。"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
import tempfile
import unittest

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import xiaoxiang_penalty as xp


def _make_row(**overrides) -> dict:
    base = {
        'id': '12209333',
        'ctime': int(dt.datetime(2026, 12, 29, 17, 21, 51, tzinfo=xp._TZ).timestamp() * 1000),
        'firstRuleName': '服务质量',
        'secondRuleName': '操作类客诉',
        'thirdRuleName': '商品丢失、整单送错',
        'fourthRuleName': '商品丢失',
        'penaltyTimes': 1,
        'dataSourceName': '违规中心系统',
        'cityName': '深圳',
        'poiId': '10002279',
        'siteId': '2588',
        'siteName': '小象超市-万丰店-SZ0318',
        'supplierName': '深圳市麻豆人配送服务有限公司',
        'penaltyObjectType': 10,
        'penaltyObjectTypeDesc': '配送员',
        'violatorRoleName': '骑手',
        'violatorId': '152412',
        'violatorName': '许明红',
        'violationDate': int(dt.datetime(2026, 12, 26, 0, 0, 0, tzinfo=xp._TZ).timestamp() * 1000),
        'penaltyAmount': 250000,
        'goodsDamageAmount': 747000,
        'outOrderId': '1725003549524533',
        'judgeOrderType': '丢餐',
        'judgeOrderId': '199384218',
        'riskControlOrderId': None,
        'otherOrderId': None,
        'penaltyBillPeriod': None,
        'remark': '工单号：2610032543',
        'creator': 'system',
    }
    base.update(overrides)
    return base


class XiaoxiangPenaltyTest(unittest.TestCase):
    def test_classification_and_partner_exclusion(self):
        rows = [
            _make_row(id='1', firstRuleName='服务质量', secondRuleName='风控虚假类', thirdRuleName='虚假点送达', fourthRuleName='虚假点送达', judgeOrderType='虚假点送达'),
            _make_row(id='2', firstRuleName='服务质量', secondRuleName='操作类客诉', thirdRuleName='提前点送达被用户投诉', fourthRuleName='提前点送达被用户投诉', judgeOrderType='提前点送达'),
            _make_row(id='3', firstRuleName='货损买赔', secondRuleName='操作类客诉货损', thirdRuleName='取消单货损', fourthRuleName='取消单货损', judgeOrderType='取消订单'),
            _make_row(id='4', firstRuleName='合作商管理', secondRuleName='循环物资', thirdRuleName='循环物资', fourthRuleName='保温包', dataSourceName='循环物资数据', judgeOrderType=''),
            _make_row(id='5', firstRuleName='服务质量', secondRuleName='风控虚假类', thirdRuleName='虚假申诉', fourthRuleName='违规上报异常', judgeOrderType='违规补时'),
            _make_row(id='6', firstRuleName='服务质量', secondRuleName='风控虚假类', thirdRuleName='虚假申诉', fourthRuleName='门店提前交接', dataSourceName='线下导入', judgeOrderType=''),
            _make_row(id='7', firstRuleName='刷单', secondRuleName='刷单扣回', thirdRuleName='基础邮资', fourthRuleName='基础邮资', judgeOrderType='风控刷单'),
            _make_row(id='8', firstRuleName='督导扣罚', secondRuleName='督导检查', thirdRuleName='绿荫行动', fourthRuleName='未接受抽检', dataSourceName='线下导入', judgeOrderType=''),
            _make_row(id='9', firstRuleName='合作商管理', secondRuleName='保险垫付', thirdRuleName='保险垫付', fourthRuleName='保险垫付', penaltyObjectType=20, penaltyObjectTypeDesc='合作商'),
            _make_row(id='10', firstRuleName='督导扣罚', secondRuleName='形象', thirdRuleName='品牌形象', fourthRuleName='门前三包', penaltyObjectType=20, penaltyObjectTypeDesc='合作商'),
        ]
        classified, stats = xp.prepare_classified_rows(rows)
        self.assertEqual(stats['total_raw'], 10)
        self.assertEqual(stats['excluded_partner'], 2)
        self.assertEqual(stats['valid_rows'], 8)
        cat_by_id = {r['id']: cat for cat, r in classified}
        self.assertEqual(cat_by_id['1'], '虚假点送达')
        self.assertEqual(cat_by_id['2'], '客诉')
        self.assertEqual(cat_by_id['3'], '客诉')
        self.assertEqual(cat_by_id['4'], '保温包')
        self.assertEqual(cat_by_id['5'], '违规补时')
        self.assertEqual(cat_by_id['6'], '违规补时')
        self.assertEqual(cat_by_id['7'], '刷单')
        self.assertEqual(cat_by_id['8'], '督导扣罚')

    def test_filenames_single_and_cross_month(self):
        self.assertEqual(
            xp.build_output_filenames('2026-12-01', '2026-12-28', stamp='2026-12-29T10:00:00+08:00'),
            ('12月扣款明细汇总1229.xlsx', '12月扣款明细明细1229.xlsx'),
        )
        self.assertEqual(
            xp.build_output_filenames('2026-10-01', '2026-12-29', stamp=dt.date(2026, 12, 29)),
            ('10-12月扣款明细汇总1229.xlsx', '10-12月扣款明细明细1229.xlsx'),
        )

    def test_workbooks_structure_types_and_exclusion_board(self):
        rows = [
            _make_row(id='12209333', siteName='小象超市-万丰店-SZ0318', firstRuleName='服务质量', secondRuleName='操作类客诉'),
            _make_row(id='12209334', siteName='小象超市-江北店-HZ1014', firstRuleName='服务质量', secondRuleName='风控虚假类', thirdRuleName='虚假点送达', fourthRuleName='虚假点送达', judgeOrderType='虚假点送达'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, detail_path, stats = xp.write_penalty_workbooks(
                rows, '2026-12-01', '2026-12-28', tmp, stamp=dt.date(2026, 12, 29)
            )
            self.assertEqual(summary_path.name, '12月扣款明细汇总1229.xlsx')
            self.assertEqual(detail_path.name, '12月扣款明细明细1229.xlsx')
            self.assertEqual(stats['valid_rows'], 2)

            # 1. 校验汇总表：单子表、第1列扣罚分类 + 保留19列、已删9列、类型转换正确
            wb_sum = openpyxl.load_workbook(summary_path, data_only=False)
            self.assertEqual(wb_sum.sheetnames, ['扣款明细汇总'])
            ws_sum = wb_sum['扣款明细汇总']
            sum_headers = [cell.value for cell in ws_sum[1]]
            self.assertEqual(len(sum_headers), 20)
            self.assertEqual(sum_headers[0], '扣罚分类')
            for removed in ('门店id', '站点id', '合作商名称', '扣罚对象', '违规人员类型', '风控单号', '其他单号', '扣罚账期', '制单人'):
                self.assertNotIn(removed, sum_headers)

            # 第2行数据类型校验
            row2 = {h: ws_sum.cell(2, idx).value for idx, h in enumerate(sum_headers, 1)}
            self.assertEqual(row2['扣罚分类'], '客诉')
            self.assertIsInstance(row2['扣罚id'], int)
            self.assertEqual(row2['扣罚id'], 12209333)
            self.assertIsInstance(row2['违规人id'], int)
            self.assertEqual(row2['违规人id'], 152412)
            self.assertIsInstance(row2['判责单号'], int)
            self.assertEqual(row2['判责单号'], 199384218)
            self.assertIsInstance(row2['创建时间'], dt.datetime)
            self.assertIsInstance(row2['违规日期'], dt.datetime)
            self.assertEqual(row2['扣罚金额'], 25.0)
            self.assertEqual(row2['货损金额'], 74.7)
            # 16位订单号必须保持文本，防 Excel 截断丢精度
            self.assertIsInstance(row2['订单号'], str)
            self.assertEqual(row2['订单号'], '1725003549524533')

            # 2. 校验明细表：剔除看板 + 固定6个分类子表（空类留表头）
            wb_det = openpyxl.load_workbook(detail_path, data_only=False)
            self.assertEqual(
                wb_det.sheetnames,
                ['剔除看板', '客诉', '督导扣罚', '刷单', '保温包', '违规补时', '虚假点送达'],
            )
            ws_ks = wb_det['客诉']
            ks_headers = [cell.value for cell in ws_ks[1]]
            self.assertEqual(len(ks_headers), 21)
            self.assertNotIn('扣罚分类', ks_headers)
            self.assertEqual(ks_headers[-2:], ['是否剔除', '剔除原因'])
            self.assertEqual(ws_ks.max_row, 2)
            # 空分类（刷单）仅保留表头
            self.assertEqual(wb_det['刷单'].max_row, 1)

            # 校验剔除看板公式与站点汇总
            ws_board = wb_det['剔除看板']
            self.assertEqual(ws_board['A1'].value, '站点名称')
            self.assertEqual(ws_board['B1'].value, '剔除比例')
            self.assertEqual(ws_board['H1'].value, '扣款总数量')
            self.assertEqual(ws_board['N1'].value, '剔除数量')
            self.assertEqual(ws_board['A3'].value, '小象超市-万丰店-SZ0318')
            self.assertEqual(ws_board['A4'].value, '小象超市-江北店-HZ1014')
            self.assertEqual(ws_board['A5'].value, '合计')
            self.assertIn("COUNTIF('客诉'!$J:$J,$A3)", str(ws_board['H3'].value))
            self.assertIn("COUNTIFS('客诉'!$J:$J,$A3,'客诉'!$T:$T,\"是\")", str(ws_board['N3'].value))


if __name__ == '__main__':
    unittest.main()
