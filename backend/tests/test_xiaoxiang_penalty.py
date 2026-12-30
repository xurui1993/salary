"""小象超市扣款明细分类、表头顺序、负数扣款金额、准时率全量剔除编号、剔除看板及价格档案单价筛选单元测试。"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
import tempfile
import unittest

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import xiaoxiang_penalty as xp
import lanorange_price_archive as lpa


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


def _make_monthly_row(**overrides) -> dict:
    base = {
        'rider_id': '39887',
        'rider_name': '邹小通',
        'site_id': '1640',
        'site_name': '小象超市-万丰店-SZ0318',
        'transport_push_order_cnt': '1622',
        'transport_end_order_cnt': '1612',
        'supplier_overtime_order_cnt': '78',
        'supplier_serious_overtime_order_cnt': '39',
        'supplier_transport_ontime_rate': '0.950678',
        'supplier_serious_overtime_rate': '0.024044',
        'supplier_illegal_point_finish_cnt': '1',
        'supplier_illegal_point_finish_rate': '0.000620',
        'fast_30min_delivery_order_rate': '0.607024',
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

    def test_workbooks_headers_deduct_amount_and_ontime_codes(self):
        rows = [
            _make_row(
                id='12209333',
                siteName='小象超市-万丰店-SZ0318',
                firstRuleName='服务质量',
                secondRuleName='操作类客诉',
                penaltyAmount=250000,
                goodsDamageAmount=747000,
            ),
            _make_row(
                id='12209334',
                siteName='小象超市-江北店-HZ1014',
                firstRuleName='刷单',
                secondRuleName='刷单扣回',
                thirdRuleName='基础邮资',
                fourthRuleName='基础邮资',
                judgeOrderType='风控刷单',
                penaltyAmount=50000,
                goodsDamageAmount=0,
            ),
        ]
        monthly_rows = [
            _make_monthly_row(rider_id='39887', site_name='小象超市-万丰店-SZ0318', transport_end_order_cnt='1612', supplier_transport_ontime_rate='0.9507'),
            _make_monthly_row(rider_id='90289', site_name='小象超市-江北店-HZ1014', transport_end_order_cnt='1360', supplier_transport_ontime_rate='0.9767'),
            _make_monthly_row(rider_id='90290', site_name='小象超市-江北店-HZ1014', transport_end_order_cnt='0', supplier_transport_ontime_rate='0.5000'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, detail_path, stats = xp.write_penalty_workbooks(
                rows, '2026-12-01', '2026-12-30', tmp,
                stamp=dt.date(2026, 12, 30),
                ontime_rows=monthly_rows,
            )
            self.assertEqual(summary_path.name, '12月扣款明细汇总1230.xlsx')
            self.assertEqual(detail_path.name, '12月扣款明细1230.xlsx')
            # 取消 96.5% 过滤后，2 条总单量 > 0 的有效骑手全部保留
            self.assertEqual(stats['ontime_rows'], 2)

            expected_base_headers = [
                '违规日期', '站点名称', '违规人id', '违规人姓名',
                '一级类目', '二级类目', '三级类目', '四级类目',
                '判责单类型', '订单号', '扣罚id', '备注',
                '扣罚金额', '货损金额', '扣款金额',
            ]

            wb_sum = openpyxl.load_workbook(summary_path, data_only=False)
            try:
                ws_sum = wb_sum['扣款明细汇总']
                sum_headers = [cell.value for cell in ws_sum[1]]
                self.assertEqual(sum_headers, ['扣罚分类', *expected_base_headers])
                self.assertEqual(ws_sum['A1'].fill.start_color.rgb, 'FFF8CBAD')
                # 第 2 行客诉：扣罚 25 + 货损 74.7 -> 扣款金额 -99.7
                self.assertEqual(ws_sum.cell(2, 14).value, 25.0)
                self.assertEqual(ws_sum.cell(2, 15).value, 74.7)
                self.assertEqual(ws_sum.cell(2, 16).value, -99.7)
                # 第 3 行刷单：固定扣款金额 -20.0
                self.assertEqual(ws_sum.cell(3, 14).value, 5.0)
                self.assertEqual(ws_sum.cell(3, 16).value, -20.0)

                ws_sum_ot = wb_sum['准时率']
                ot_sum_headers = [cell.value for cell in ws_sum_ot[1]]
                self.assertEqual(ot_sum_headers[-1], '剔除编号')
                self.assertEqual(ws_sum_ot.max_row, 3)
                sum_codes = [ws_sum_ot.cell(r, len(ot_sum_headers)).value for r in (2, 3)]
                self.assertEqual(sum_codes, ['ZSL2026123000001', 'ZSL2026123000002'])
            finally:
                wb_sum.close()

            wb_det = openpyxl.load_workbook(detail_path, data_only=False)
            try:
                ws_ks = wb_det['客诉']
                self.assertEqual([cell.value for cell in ws_ks[1]], [*expected_base_headers, '是否剔除', '剔除原因'])
                self.assertEqual(ws_ks.cell(2, 15).value, -99.7)
                self.assertEqual(ws_ks.cell(1, 16).fill.start_color.rgb, 'FFFFFF00')
                self.assertEqual(ws_ks.cell(1, 17).fill.start_color.rgb, 'FFFFFF00')

                ws_sd = wb_det['刷单']
                self.assertEqual(ws_sd.cell(2, 15).value, -20.0)

                ws_det_ot = wb_det['准时率']
                ot_det_headers = [cell.value for cell in ws_det_ot[1]]
                self.assertEqual(ot_det_headers[-3:], ['剔除编号', '是否剔除', '剔除原因'])
                det_codes = [ws_det_ot.cell(r, len(ot_det_headers) - 2).value for r in (2, 3)]
                self.assertEqual(det_codes, sum_codes)

                # 校验剔除看板站点列与剔除列引用随新列序自动更新（扣罚子表站点在 B 列，是否剔除在 P 列）
                ws_board = wb_det['剔除看板']
                self.assertIn("COUNTIF('客诉'!$B:$B,$A3)", str(ws_board['I3'].value))
                self.assertIn("COUNTIFS('客诉'!$B:$B,$A3,'客诉'!$P:$P,\"是\")", str(ws_board['P3'].value))
                # 准时率子表站点在 C 列，是否剔除在 M 列
                self.assertIn("COUNTIF('准时率'!$C:$C,$A3)", str(ws_board['O3'].value))
                self.assertIn("COUNTIFS('准时率'!$C:$C,$A3,'准时率'!$M:$M,\"是\")", str(ws_board['V3'].value))
            finally:
                wb_det.close()

    def test_price_archive_price_normalization_and_sorting(self):
        self.assertEqual(lpa._normalize_price_str('6.50'), '6.5')
        self.assertEqual(lpa._normalize_price_str(7.0), '7')
        self.assertEqual(lpa._normalize_price_str('¥5.250'), '5.25')
        self.assertEqual(
            lpa._sorted_unique_prices(['10.00', '6.50', '6.5', '5', '7.2', None, '']),
            ['5', '6.5', '7.2', '10'],
        )


if __name__ == '__main__':
    unittest.main()
