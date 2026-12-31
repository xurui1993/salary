"""小象超市问题单扣罚（全量保留、加回扣罚对象、负数扣款金额、准时率剔除编号）、原生28列扣款明细及价格档案单价筛选单元测试。"""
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
        'subscribe_partner_advance_arrive_order_cnt': '2',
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
    def test_keep_all_rows_and_classification(self):
        rows = [
            _make_row(id='1', firstRuleName='服务质量', secondRuleName='风控虚假类', thirdRuleName='虚假点送达', fourthRuleName='虚假点送达', judgeOrderType='虚假点送达'),
            _make_row(id='2', firstRuleName='服务质量', secondRuleName='操作类客诉', thirdRuleName='提前点送达被用户投诉', fourthRuleName='提前点送达被用户投诉', judgeOrderType='提前点送达'),
            _make_row(id='3', firstRuleName='合作商管理', secondRuleName='循环物资', thirdRuleName='循环物资', fourthRuleName='冰粒膜', penaltyObjectType=20, penaltyObjectTypeDesc='合作商'),
            _make_row(id='4', firstRuleName='督导扣罚', secondRuleName='形象', thirdRuleName='品牌形象', fourthRuleName='门前三包', penaltyObjectType=20, penaltyObjectTypeDesc='合作商'),
            _make_row(id='5', firstRuleName='合作商管理', secondRuleName='保险垫付', thirdRuleName='保险垫付', fourthRuleName='保险垫付', penaltyObjectType=20, penaltyObjectTypeDesc='合作商'),
            _make_row(id='6', firstRuleName='刷单', secondRuleName='刷单扣回', thirdRuleName='基础邮资', fourthRuleName='基础邮资', judgeOrderType='风控刷单'),
        ]
        classified, stats = xp.prepare_classified_rows(rows)
        self.assertEqual(stats['total_raw'], 6)
        self.assertEqual(stats['valid_rows'], 6)
        self.assertEqual(stats['excluded_partner'], 0)
        self.assertEqual(stats['partner_rows'], 3)
        cat_by_id = {r['id']: cat for cat, r in classified}
        self.assertEqual(cat_by_id['1'], '虚假点送达')
        self.assertEqual(cat_by_id['2'], '客诉')
        self.assertEqual(cat_by_id['3'], '保温包')
        self.assertEqual(cat_by_id['4'], '督导扣罚')
        self.assertEqual(cat_by_id['5'], '其他')
        self.assertEqual(cat_by_id['6'], '刷单')

    def test_workbooks_headers_with_penalty_object_and_raw_export(self):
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
            _make_row(
                id='12209335',
                siteName='小象超市-江北店-HZ1014',
                firstRuleName='督导扣罚',
                secondRuleName='形象',
                thirdRuleName='品牌形象',
                fourthRuleName='门前三包',
                penaltyObjectType=20,
                penaltyObjectTypeDesc='合作商',
                penaltyAmount=1000000,
                goodsDamageAmount=0,
            ),
        ]
        monthly_rows = [
            _make_monthly_row(rider_id='39887', site_name='小象超市-万丰店-SZ0318', transport_end_order_cnt='1612', supplier_transport_ontime_rate='0.9507'),
            _make_monthly_row(rider_id='90289', site_name='小象超市-江北店-HZ1014', transport_end_order_cnt='1360', supplier_transport_ontime_rate='0.9767'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, detail_path, stats = xp.write_penalty_workbooks(
                rows, '2026-11-01', '2026-11-30', tmp,
                stamp=dt.date(2026, 12, 30),
                ontime_rows=monthly_rows,
            )
            self.assertEqual(summary_path.name, '11月问题单扣罚汇总1230.xlsx')
            self.assertEqual(detail_path.name, '11月问题单扣罚1230.xlsx')
            self.assertEqual(stats['valid_rows'], 3)

            expected_base_headers = [
                '违规日期', '站点名称', '违规人id', '违规人姓名',
                '一级类目', '二级类目', '三级类目', '四级类目',
                '判责单类型', '订单号', '扣罚对象', '扣罚id', '备注',
                '扣罚金额', '货损金额', '扣款金额',
            ]

            wb_sum = openpyxl.load_workbook(summary_path, data_only=False)
            try:
                ws_sum = wb_sum['扣款明细汇总']
                self.assertEqual([c.value for c in ws_sum[1]], ['扣罚分类', *expected_base_headers])
                self.assertEqual(ws_sum.cell(2, 12).value, '配送员')
                self.assertEqual(ws_sum.cell(4, 12).value, '合作商')
                self.assertEqual(ws_sum.cell(2, 17).value, -99.7)
                self.assertEqual(ws_sum.cell(3, 17).value, -20.0)
                self.assertEqual(ws_sum.cell(4, 17).value, -100.0)

                ws_sum_ot = wb_sum['准时率']
                self.assertEqual(
                    [c.value for c in ws_sum_ot[1]],
                    [
                        '骑手ID', '骑手姓名', '站点名称', '推配送单量', '总单量',
                        '合作商配送超时单量', '合作商预约单提前送达单量', '合作商配送准时率', '剔除编号',
                    ],
                )
                self.assertEqual(ws_sum_ot.cell(2, 4).value, 1622)
                self.assertEqual(ws_sum_ot.cell(2, 7).value, 2)
                self.assertEqual(ws_sum_ot.cell(2, 9).value, 'ZSL2026123000001')
            finally:
                wb_sum.close()

            wb_det = openpyxl.load_workbook(detail_path, data_only=False)
            try:
                ws_dd = wb_det['督导扣罚']
                self.assertEqual([c.value for c in ws_dd[1]], [*expected_base_headers, '是否剔除', '剔除原因'])
                self.assertEqual(ws_dd.max_row, 2)
                self.assertEqual(ws_dd.cell(2, 11).value, '合作商')
                self.assertEqual(ws_dd.cell(1, 17).fill.start_color.rgb, 'FFFFFF00')

                ws_det_ot = wb_det['准时率']
                self.assertEqual(
                    [c.value for c in ws_det_ot[1]],
                    [
                        '骑手ID', '骑手姓名', '站点名称', '推配送单量', '总单量',
                        '合作商配送超时单量', '合作商预约单提前送达单量', '合作商配送准时率', '剔除编号',
                        '是否剔除', '剔除原因',
                    ],
                )
                ws_board = wb_det['剔除看板']
                self.assertIn("COUNTIF('准时率'!$C:$C,$A3)", str(ws_board['O3'].value))
                self.assertIn("COUNTIFS('准时率'!$C:$C,$A3,'准时率'!$J:$J,\"是\")", str(ws_board['V3'].value))
            finally:
                wb_det.close()

            # 原生 28 列扣款明细导出校验
            raw_path = xp.write_raw_penalty_workbook(rows, Path(tmp) / '扣款明细_2026-11-01_2026-11-30.xlsx')
            wb_raw = openpyxl.load_workbook(raw_path, data_only=False)
            try:
                self.assertEqual(wb_raw.sheetnames, ['扣款明细'])
                ws_raw = wb_raw['扣款明细']
                self.assertEqual(len([c.value for c in ws_raw[1]]), 28)
                self.assertEqual(ws_raw.max_row, 4)
                self.assertEqual(ws_raw['A1'].fill.start_color.rgb, 'FFF8CBAD')
            finally:
                wb_raw.close()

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
