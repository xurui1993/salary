"""Unit tests for four-tier Xiaoxiang ID card resolution and min(salary, lanorange) adjustment."""
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

import price_matching
import processor
import rider_identity


class RiderIdentityFourTierTests(unittest.TestCase):
    def _save_book(self, path: Path, headers, rows):
        wb = Workbook()
        ws = wb.active
        ws.append(headers)
        for row in rows:
            ws.append(row)
        wb.save(path)
        wb.close()

    def test_four_tier_priority_and_station_keyword_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Lighthouse archive
            self._save_book(
                root / '灯塔骑手档案1229.xlsx',
                ['所属站点', '骑手ID', '姓名', '身份证号', '手机号'],
                [
                    ['小象超市-荣盛店-CZ4002', '1001', '甲一', 'LH-CARD-1001', '13800001001'],
                ],
            )
            # LanOrange archive
            self._save_book(
                root / '全部城市新蓝橙骑手档案1229.xlsx',
                ['项目', '城市', '站点', '骑手ID', '姓名', '身份证号', '骑手类型', '在职状态', '招聘来源', '是否寒暑假工', '入职日期'],
                [
                    ['小象超市', '潮州', '荣盛站', '1001', '甲一', 'LC-CARD-1001', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    ['小象超市', '潮州', '荣盛站', '1002', '乙二', 'LC-CARD-1002', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    # Rider 1003 has mismatched rider_id in LanOrange, should hit station+name via keyword/core
                    ['小象超市', '潮州', '荣盛站', '9999', '丙三', 'LC-CARD-1003', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    ['小象超市', '惠州', '惠州金山湖站', '9998', '丁四', 'LC-CARD-1004', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    # Ambiguous duplicate name at same station -> must NOT match
                    ['小象超市', '潮州', '云梯站', '9901', '重名君', 'LC-DUP-A', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    ['小象超市', '潮州', '云梯站', '9902', '重名君', 'LC-DUP-B', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                    # Non-Xiaoxiang project row must be ignored
                    ['淘宝闪购', '潮州', '荣盛站', '1005', '外项人', 'LC-OTHER-PROJ', '兼职', '在职', '站点自招', '否', '2026-12-01'],
                ],
            )

            resolver = rider_identity.load_identity_resolver(root)
            kw = processor.XIAOXIANG_STATION_KEYWORD_MAP

            # Tier 1: Lighthouse wins over LanOrange & apply
            self.assertEqual(
                resolver.resolve_idcard('1001', '小象超市-荣盛店-CZ4002', '甲一', 'APPLY-1001', kw),
                'LH-CARD-1001',
            )
            # Tier 2: LanOrange by rider ID
            self.assertEqual(
                resolver.resolve_idcard('1002', '小象超市-荣盛店-CZ4002', '乙二', 'APPLY-1002', kw),
                'LC-CARD-1002',
            )
            # Tier 3a: LanOrange by station(keyword/store-station swap) + name
            self.assertEqual(
                resolver.resolve_idcard('1003', '小象超市-荣盛店-CZ4002', '丙三', 'APPLY-1003', kw),
                'LC-CARD-1003',
            )
            # Tier 3b: LanOrange by keyword map ('小象超市-金山湖店-HZ1005' -> '惠州金山湖站') + name
            self.assertEqual(
                resolver.resolve_idcard('1004', '小象超市-金山湖店-HZ1005', '丁四', 'APPLY-1004', kw),
                'LC-CARD-1004',
            )
            # Tier 3 ambiguity -> skip to Tier 4 (application fallback)
            self.assertEqual(
                resolver.resolve_idcard('1006', '小象超市-云梯店-CZ4001', '重名君', 'APPLY-1006', kw),
                'APPLY-1006',
            )
            # Non-Xiaoxiang project row ignored -> Tier 4 fallback
            self.assertEqual(
                resolver.resolve_idcard('1005', '小象超市-荣盛店-CZ4002', '外项人', 'APPLY-1005', kw),
                'APPLY-1005',
            )


class MinSalaryWithLanOrangeTests(unittest.TestCase):
    def test_clamp_salary_to_lanorange_and_append_remark(self):
        wb = Workbook()
        ws = wb.active
        ws.title = '配送所得表'
        ws.append(['标题'])
        ws.append(['骑手信息'])
        ws.append(['业务城市', '团队名称', '骑手ID', '骑手姓名', '备注', '薪资方案', '雇佣兵单价', '蓝橙单价'])
        # Row 4: lanorange < salary -> adjust and write remark
        ws.append(['潮州', '荣盛店', 1001, '张三', '', 5, 0.5, 4.2])
        # Row 5: lanorange > salary -> untouched
        ws.append(['潮州', '荣盛店', 1002, '李四', '', 4.2, 0, 4.5])
        # Row 6: lanorange == salary -> untouched
        ws.append(['潮州', '荣盛店', 1003, '王五', '', 4.5, 0, 4.5])
        # Row 7: multi-price string -> untouched
        ws.append(['潮州', '荣盛店', 1004, '赵六', '12.21单价4.2元；12.22单价4.5元', 5, 0, '4.2;4.5'])
        # Row 8: 无单价 -> untouched
        ws.append(['潮州', '荣盛店', 1005, '钱七', '12.21无单价', 5, 0, '无单价'])
        # Row 9: existing remark + lower lanorange -> append with '；'
        ws.append(['潮州', '荣盛店', 1006, '孙八', '已有备注', 6.5, 0.5, 6])

        logs = []
        changed = price_matching.apply_min_salary_with_lanorange(ws, log=lambda msg, *_: logs.append(msg))
        self.assertEqual(changed, 2)

        # Row 4 adjusted; 雇佣兵单价 untouched
        self.assertEqual(ws.cell(4, 6).value, 4.2)
        self.assertEqual(ws.cell(4, 7).value, 0.5)
        self.assertEqual(ws.cell(4, 5).value, '薪资方案变更：5→4.2（按蓝橙单价取小）')

        # Row 5, 6, 7, 8 untouched
        self.assertEqual(ws.cell(5, 6).value, 4.2)
        self.assertEqual(ws.cell(5, 5).value, '')
        self.assertEqual(ws.cell(6, 6).value, 4.5)
        self.assertEqual(ws.cell(7, 6).value, 5)
        self.assertEqual(ws.cell(7, 5).value, '12.21单价4.2元；12.22单价4.5元')
        self.assertEqual(ws.cell(8, 6).value, 5)
        self.assertEqual(ws.cell(8, 5).value, '12.21无单价')

        # Row 9 appended
        self.assertEqual(ws.cell(9, 6).value, 6)
        self.assertEqual(ws.cell(9, 7).value, 0.5)
        self.assertEqual(ws.cell(9, 5).value, '已有备注；薪资方案变更：6.5→6（按蓝橙单价取小）')
        self.assertTrue(any('回调 2 行' in m for m in logs))

    def test_end_to_end_xiaoxiang_and_taobao_min_salary_and_idcard(self):
        import test_optional_payroll_inputs as fixtures
        from openpyxl import load_workbook

        # 1. 小象超市端到端：验证四级身份证匹配（新蓝橙站点关键字+姓名兜底）+ 薪资方案取小回调 + 备注写入
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tpl = Workbook()
            ws_app = tpl.active
            ws_app.title = '申请名单'
            ws_app.append(['业务城市', '团队名称', '骑手ID', '骑手姓名', '完成单量', '开始日期', '结束日期', '薪资方案', '服务费率', '入职来源', '身份证号', '电话号', '备注', '结算类型'])
            ws_app.append(['小象', '小象超市-荣盛店-CZ4002', 836896, '张发军', 10, '2026-12-21', '2026-12-21', 6, 0, '站点自招', '', '15559939151', '周中6周末7', '周结'])
            ws_inc = tpl.create_sheet('配送所得表')
            ws_inc.append(['小象周结兼职'])
            ws_inc.append(['骑手信息'])
            ws_inc.append(['业务城市', '团队名称', '骑手ID', '骑手姓名', '日维度完成单', '备注', '薪资方案', '雇佣兵单价', '蓝橙单价', '收款人身份证号码', '收款人手机号码', '商翼绑定'])
            ws_inc.append([None] * 12)
            ws_inc.append(['合计'] + [None] * 11)
            tpl.create_sheet('保险费').append(['团队名称', '骑手ID', '骑手姓名', '出勤天数'])
            tpl.create_sheet('日维度单量').append(['日期'])
            tpl.create_sheet('配送单').append(['日期'])
            tpl.save(root / '小象-template.xlsx')
            tpl.close()

            # 小象日维度骑手分析
            daily = Workbook()
            ws_d = daily.active
            ws_d.append(['日期', '骑手ID', '骑手姓名', '所属站点', '配送完成单量'])
            ws_d.append(['日期', '骑手ID', '骑手姓名', '所属站点', '配送完成单量'])
            ws_d.append(['2026-12-21', 836896, '张发军', '小象超市-荣盛店-CZ4002', 10])
            daily.save(root / '配送费_2026-12-21.xlsx')
            daily.close()

            # 新蓝橙骑手档案（骑手ID 不同，依靠站点关键字 '荣盛站' + 姓名 '张发军' 命中）
            lc_arch = Workbook()
            ws_lc = lc_arch.active
            ws_lc.append(['项目', '城市', '站点', '骑手ID', '姓名', '身份证号', '骑手类型', '在职状态', '招聘来源', '是否寒暑假工', '入职日期'])
            ws_lc.append(['小象超市', '潮州', '荣盛站', '999999', '张发军', '53300119970308097X', '兼职', '在职', '站点自招', '否', '2026-12-01'])
            lc_arch.save(root / '全部城市新蓝橙骑手档案1229.xlsx')
            lc_arch.close()

            # 兼职价格档案（单价 5.5 < 薪资方案 6）
            price_wb = Workbook()
            ws_p = price_wb.active
            ws_p.title = '兼职价格档案明细'
            ws_p.append(['日期', '站点名称', '风神骑手ID', '骑手姓名', '价格', '身份证号'])
            ws_p.append(['2026-12-21', '荣盛站', '', '张发军', 5.5, '53300119970308097X'])
            price_wb.save(root / '价格档案.xlsx')
            price_wb.close()

            results, logs = [], []
            processor.process_rider_data(
                '小象', '周结', str(root), '',
                lambda msg, *_: logs.append(msg),
                lambda *_: None,
                lambda *val: results.append(val),
                fixtures.THEME,
                output_root=str(root / 'output'),
                strict_inputs=True,
                skip_binding_check=True,
            )
            self.assertEqual(results[-1][0], 'success', '\n'.join(logs))
            out_file = next(p for p in Path(results[-1][1]).glob('*.xlsx') if '蓝橙无单价&未绑名单' not in p.name)
            wb_out = load_workbook(out_file)
            try:
                ws_out = wb_out['配送所得表']
                headers = [ws_out.cell(3, c).value for c in range(1, ws_out.max_column + 1)]
                row4 = {headers[c - 1]: ws_out.cell(4, c).value for c in range(1, ws_out.max_column + 1) if headers[c - 1]}
                # 身份证由新蓝橙(站点关键字+姓名)补全
                self.assertEqual(row4['收款人身份证号码'], '53300119970308097X')
                # 蓝橙单价=5.5 < 原薪资方案=6 -> 回调为 5.5，备注写入变更记录（不包含申请名单备注）
                self.assertEqual(row4['蓝橙单价'], 5.5)
                self.assertEqual(row4['薪资方案'], 5.5)
                self.assertEqual(row4['备注'], '薪资方案变更：6→5.5（按蓝橙单价取小）')
            finally:
                wb_out.close()

        # 2. 淘宝专送端到端：验证 fengshen_processor 路径同样回调薪资方案并写变更备注
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tpl = Workbook()
            ws_app = tpl.active
            ws_app.title = '申请名单'
            ws_app.append(['业务城市', '团队名称', '骑手ID', '骑手姓名', '开始日期', '结束日期', '薪资方案', '结算类型'])
            ws_app.append(['测试城市', '测试站', '1001', '合成人员', '2026-08-01', '2026-08-01', '6.5+0.5', '半月结'])
            ws_inc = tpl.create_sheet('配送所得表')
            ws_inc.append(['测试城市半月结兼职'])
            ws_inc.append(['骑手信息'])
            ws_inc.append(['业务城市', '团队名称', '骑手ID', '骑手姓名', '备注', '薪资方案', '捆绑单价', '蓝橙单价'])
            ws_inc.append([None] * 8)
            ws_inc.append(['合计'] + [None] * 7)
            tpl.create_sheet('安全基金').append(['团队名称', '骑手ID', '骑手姓名', '出勤天数'])
            tpl.create_sheet('配送单').append(['日期'])
            tpl.create_sheet('日单量').append(['日期'])
            tpl.save(root / '兼职-template.xlsx')
            tpl.close()

            dlv = Workbook()
            ws_dlv = dlv.active
            ws_dlv.append(['账单时间', '团队ID', '团队名称', '骑手ID', '骑手名称', '详情', '运单号'])
            ws_dlv.append(['2026-08-01', 'T001', '测试站', '1001', '合成人员', '完成单', 'ORD-001'])
            dlv.save(root / '配送费.xlsx')
            dlv.close()

            price_wb = Workbook()
            ws_p = price_wb.active
            ws_p.title = '兼职价格档案明细'
            ws_p.append(['日期', '站点名称', '风神骑手ID', '骑手姓名', '价格'])
            ws_p.append(['2026-08-01', '测试站', '1001', '合成人员', 6])
            price_wb.save(root / '价格档案.xlsx')
            price_wb.close()

            results, logs = [], []
            processor.process_rider_data(
                '测试城市', '半月结', str(root), '',
                lambda msg, *_: logs.append(msg),
                lambda *_: None,
                lambda *val: results.append(val),
                fixtures.THEME,
                output_root=str(root / 'output'),
                strict_inputs=True,
                skip_binding_check=True,
                deductionRules=[{'城市': '测试城市', '团队名称': '测试站', '团队ID': 'T001', '安全基金': 10, '保险费': -0.5, '月费': 2.5}],
            )
            self.assertEqual(results[-1][0], 'success', '\n'.join(logs))
            out_file = next(p for p in Path(results[-1][1]).glob('*.xlsx') if '蓝橙无单价&未绑名单' not in p.name)
            wb_out = load_workbook(out_file)
            try:
                ws_out = wb_out['配送所得表']
                headers = [ws_out.cell(3, c).value for c in range(1, ws_out.max_column + 1)]
                row4 = {headers[c - 1]: ws_out.cell(4, c).value for c in range(1, ws_out.max_column + 1) if headers[c - 1]}
                # '6.5+0.5' 拆分为 薪资方案=6.5, 捆绑单价=0.5；蓝橙单价=6 < 6.5 -> 回调为 6，捆绑单价保持 0.5
                self.assertEqual(row4['蓝橙单价'], 6)
                self.assertEqual(row4['薪资方案'], 6)
                self.assertEqual(row4['捆绑单价'], 0.5)
                self.assertEqual(row4['备注'], '薪资方案变更：6.5→6（按蓝橙单价取小）')
            finally:
                wb_out.close()


if __name__ == '__main__':
    unittest.main()
