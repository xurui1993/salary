"""Unit tests for Xiaoxiang supermarket abnormal-rider follow-up report."""
from pathlib import Path
import sys
import tempfile
import unittest

from openpyxl import Workbook, load_workbook

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import download_jobs as dj
import download_service as ds
import task_catalog as tc
from xiaoxiang_abnormal_followup import generate_xiaoxiang_abnormal_followup


def _save_xlsx(path: Path, sheet_name: str, header: list, rows: list[list]):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(header)
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()


class XiaoxiangAbnormalFollowupTest(unittest.TestCase):
    def test_catalog_and_validation(self):
        self.assertIn('xiaoxiang_abnormal_followup', tc.GENERATORS)
        self.assertEqual(len(ds.XIAOXIANG_FOLLOWUP_DEPENDENCIES), 5)
        self.assertNotIn('xiaoxiang_attendance_detail', ds.XIAOXIANG_FOLLOWUP_DEPENDENCIES)
        cfg = ds.validate_request({
            'task_kind': 'generate',
            'generation_target': 'xiaoxiang_abnormal_followup',
            'datasets': ['xiaoxiang_abnormal_followup'],
            'cities': ['全部城市'],
            'start': '2026-12-01',
            'end': '2026-12-23',
        })
        self.assertEqual(cfg['cities'], ['全部城市'])
        self.assertEqual(cfg['datasets'], ['xiaoxiang_abnormal_followup'])
        self.assertEqual(cfg['mdr_projects'], ['小象超市'])

        expanded = ds.expand_followup_datasets(cfg['datasets'])
        for dep in ds.XIAOXIANG_FOLLOWUP_DEPENDENCIES:
            self.assertIn(dep, expanded)
        self.assertNotIn('xiaoxiang_attendance_detail', expanded)

        # Verify delivery_scope_error allows per-city & summary workbooks
        self.assertIsNone(dj.delivery_scope_error(
            {'city': '深圳', 'dataset': 'xiaoxiang_abnormal_followup', 'start': '2026-12-01', 'end': '2026-12-23'},
            cfg, '.xlsx',
        ))
        self.assertIsNone(dj.delivery_scope_error(
            {'city': '多城市汇总', 'dataset': 'xiaoxiang_abnormal_followup', 'artifact_role': 'summary',
             'start': '2026-12-01', 'end': '2026-12-23'},
            cfg, '.xlsx',
        ))

    def test_generate_per_city_and_summary_workbooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 日维度骑手分析（覆盖：灯塔直接匹配、蓝橙按骑手ID补全、蓝橙按站点+姓名唯一补全、同站同名冲突置空、0单剔除）
            daily_path = root / 'rider_daily.xlsx'
            _save_xlsx(daily_path, '日维度骑手分析',
                       ['日期', '骑手ID', '骑手名称', '配送站点ID', '配送站点name', '配送完成单量'],
                       [
                           ['2026-12-20', 101, '张三', 769, '小象超市-康正店-SZ0170', 30],
                           ['2026-12-23', 101, '张三', 769, '小象超市-康正店-SZ0170', 25],
                           ['2026-12-18', 102, '李四', 769, '小象超市-康正店-SZ0170', 12],  # 距 12-23 >= 3 天未出勤
                           ['2026-12-23', 103, '零单王', 769, '小象超市-康正店-SZ0170', 0],  # 0 单应整行剔除
                           ['2026-12-23', 104, '赵六', 769, '小象超市-康正店-SZ0170', 18],  # 灯塔无证 -> 蓝橙骑手ID补全
                           ['2026-12-23', 105, '钱七', 769, '小象超市-康正店-SZ0170', 20],  # 灯塔无证且蓝橙无ID -> 站点+姓名唯一补全
                           ['2026-12-23', 106, '重名甲', 769, '小象超市-康正店-SZ0170', 15],  # 蓝橙同站同名2个不同证 -> 保持为空
                           ['2026-12-23', 201, '王五', 1594, '小象超市-大亚湾店-HZ1004', 40],  # 商翼未绑 + 蓝橙未入职
                       ])

            # 2. 小象骑手档案（104/105/106 缺失身份证号）
            xx_arch_path = root / 'rider_archive.xlsx'
            _save_xlsx(xx_arch_path, '骑手档案',
                       ['所属站点', '骑手ID', '姓名', '身份证号', '手机号', '入职时间'],
                       [
                           ['小象超市-康正店-SZ0170', 101, '张三', '440300199001010011', '13800000001', '2026-12-05'],
                           ['小象超市-康正店-SZ0170', 102, '李四', '440300199001010022', '13800000002', '2026-10-01'],
                           ['小象超市-康正店-SZ0170', 103, '零单王', '440300199001010033', '13800000003', '2026-11-01'],
                           ['小象超市-大亚湾店-HZ1004', 201, '王五', '441300199001010044', '13800000004', '2026-12-10'],
                       ])

            # 3. 商翼白泽员工资料
            baize_path = root / 'baize.xlsx'
            _save_xlsx(baize_path, '企业灵工',
                       ['姓名', '身份证号', '小组名称', '状态'],
                       [
                           ['张三', '440300199001010011', '小象超市', '已签约'],
                           ['李四', '440300199001010022', '小象超市', '已签约'],
                           ['赵六', '440300199001010055', '小象超市', '已签约'],
                           ['钱七', '440300199001010066', '小象超市', '已签约'],
                       ])

            # 4. 新蓝橙骑手档案
            lc_arch_path = root / 'lcmdr_archive.xlsx'
            _save_xlsx(lc_arch_path, '骑手档案',
                       ['项目', '城市', '站点', '骑手ID', '姓名', '身份证号', '骑手类型', '兼职价格',
                        '入职日期', '推荐人身份证号', '三方公司', '招聘来源', '在职状态', '是否寒暑假工'],
                       [
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '101', '张三', '440300199001010011',
                            '兼职', None, '2026-12-05', None, None, '内推', '在职', '否'],
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '102', '李四', '440300199001010022',
                            '全职', None, '2026-10-01', None, None, '自招', '在职', '否'],
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '104', '赵六', '440300199001010055',
                            '全职', None, '2026-11-15', None, None, '自招', '在职', '否'],
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '', '钱七', '440300199001010066',
                            '全职', None, '2026-11-20', None, None, '自招', '在职', '否'],
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '', '重名甲', '440300199001010077',
                            '全职', None, '2026-11-01', None, None, '自招', '在职', '否'],
                           ['小象超市', '深圳市', '小象超市-康正店-SZ0170', '', '重名甲', '440300199001010088',
                            '全职', None, '2026-11-02', None, None, '自招', '在职', '否'],
                       ])

            # 5. 新蓝橙兼职价格档案（含日期与站点：张三仅 12-20 有单价，12-23 无单价 -> 备注列应显示 23日无单价）
            lc_price_path = root / 'lcmdr_part_price.xlsx'
            _save_xlsx(lc_price_path, '兼职价格档案',
                       ['项目', '城市', '日期', '站点', '骑手ID', '姓名', '身份证号', '单价'],
                       [
                           ['小象超市', '深圳市', '2026-12-20', '小象超市-康正店-SZ0170', '101', '张三', '440300199001010011', 5.5],
                       ])

            outputs = generate_xiaoxiang_abnormal_followup(
                {
                    'rider_daily': daily_path,
                    'rider_archive': xx_arch_path,
                    'baize_employees': baize_path,
                    'lcmdr_archive': lc_arch_path,
                    'lcmdr_part_price': lc_price_path,
                },
                month='2026-12',
                output_dir=root / 'out',
            )

            cities = [item['city'] for item in outputs]
            self.assertEqual(cities, ['惠州', '深圳', '多城市汇总'])

            # Check summary workbook
            summary_path = outputs[-1]['path']
            wb = load_workbook(summary_path, data_only=True)
            try:
                self.assertEqual(wb.sheetnames, [
                    '分析表',
                    '12月小象异常骑手跟进表',
                    '12月小象骑手档案',
                    '12月日维度骑手分析',
                    '12月商翼绑定情况',
                    '12月新蓝橙兼职价格档案',
                    '12月新蓝橙骑手档案',
                ])
                for forbidden in ('说明', '风神薪资方案绑定', '电动车住宿租用', '骑手出勤明细'):
                    self.assertFalse(any(forbidden in s for s in wb.sheetnames))

                main_ws = wb['12月小象异常骑手跟进表']
                headers = [main_ws.cell(3, c).value for c in range(1, main_ws.max_column + 1)]
                self.assertEqual(len(headers), 17)
                for forbidden_col in (
                    '12月排班天数', '12月有效出勤天', '出勤合格率', '出勤异常天数', '出勤异常明细', '累计出勤小时数',
                    '内推已发', '地推已发', '新人奖已发', '兼转全已发',
                    '是否需跟进城市维护', '备注', '城市是否维护', '维护日期',
                ):
                    self.assertNotIn(forbidden_col, headers)
                self.assertEqual(headers[-1], '入职日期')
                # 风神主表表头配色校验
                self.assertEqual(main_ws['A1'].fill.fgColor.rgb[-6:], '00B0F0')
                self.assertEqual(main_ws['A3'].fill.fgColor.rgb[-6:], 'FBE5D6')
                self.assertEqual(main_ws['Q3'].fill.fgColor.rgb[-6:], 'FFFF00')

                # Zero-order rider (103) must be dropped -> 6 riders remain
                rows = [
                    [main_ws.cell(r, c).value for c in range(1, main_ws.max_column + 1)]
                    for r in range(4, main_ws.max_row + 1)
                ]
                self.assertEqual(len(rows), 6)
                by_id = {int(r[2]): r for r in rows}
                self.assertNotIn(103, by_id)

                # 张三 (101): 兼职 12-20 有价、12-23 无价 -> J列=是、不触发异常(否)、P列显示「23日无单价」
                self.assertEqual(by_id[101][4], '440300199001010011')
                self.assertEqual(by_id[101][9], '是')
                self.assertEqual(by_id[101][10], '是')
                self.assertEqual(by_id[101][12], 55)
                self.assertEqual(by_id[101][14], '否')
                self.assertEqual(by_id[101][15], '23日无单价')

                # 李四 (102): 3天以上未出勤 -> 含具体天数与末次日期
                self.assertEqual(by_id[102][14], '是')
                self.assertIn('连续未出勤5天（末次12-18）', by_id[102][15])

                # 赵六 (104): 蓝橙骑手ID补全身份证 -> 匹配全职且商翼已绑定
                self.assertEqual(by_id[104][4], '440300199001010055')
                self.assertEqual(by_id[104][5], '全职')
                self.assertEqual(by_id[104][10], '是')
                self.assertEqual(by_id[104][14], '否')

                # 钱七 (105): 蓝橙无骑手ID，按站点+姓名唯一锁定身份证
                self.assertEqual(by_id[105][4], '440300199001010066')
                self.assertEqual(by_id[105][5], '全职')
                self.assertEqual(by_id[105][10], '是')
                self.assertEqual(by_id[105][14], '否')

                # 重名甲 (106): 同站点同名对应2个不同身份证 -> 不唯一，置空；入职日期为新蓝橙未入职，原因标注缺身份证号
                self.assertIsNone(by_id[106][4])
                self.assertEqual(by_id[106][6], '新蓝橙未入职')
                self.assertEqual(by_id[106][16], '新蓝橙未入职')
                self.assertIn('新蓝橙未入职（缺身份证号）', by_id[106][15])
                self.assertIn('商翼未签约（缺身份证号）', by_id[106][15])

                # 王五 (201): 有身份证但蓝橙未入职 + 商翼未签约；入职日期不再回退灯塔时间
                self.assertEqual(by_id[201][10], '否')
                self.assertEqual(by_id[201][14], '是')
                self.assertEqual(by_id[201][16], '新蓝橙未入职')
                self.assertIn('新蓝橙未入职（档案未匹配）', by_id[201][15])
                self.assertIn('商翼未签约', by_id[201][15])

                # 验证多城市汇总分析表：风神四色两行表头 + 城市汇总块 -> 蓝色「汇总」行 -> 站点明细块
                ana_ws = wb['分析表']
                self.assertEqual(ana_ws.max_column, 13)
                self.assertEqual(ana_ws['A1'].fill.fgColor.rgb[-6:], 'FFFF00')
                self.assertEqual(ana_ws['C1'].fill.fgColor.rgb[-6:], '92D050')
                self.assertEqual(ana_ws['H1'].fill.fgColor.rgb[-6:], 'FFFF00')
                self.assertEqual(ana_ws['K1'].fill.fgColor.rgb[-6:], 'FFC000')
                # 行 3-4 为城市块（惠州、深圳，B 列为 '/'），行 5 为蓝色「汇总」行，行 6-7 为站点明细块
                self.assertEqual(ana_ws.cell(3, 1).value, '惠州')
                self.assertEqual(ana_ws.cell(3, 2).value, '/')
                self.assertEqual(ana_ws.cell(4, 1).value, '深圳')
                self.assertEqual(ana_ws.cell(4, 2).value, '/')
                self.assertEqual(ana_ws.cell(5, 1).value, '汇总')
                self.assertEqual(ana_ws.cell(5, 1).fill.fgColor.rgb[-6:], '00B0F0')
                self.assertEqual(ana_ws.cell(5, 3).value, 6)  # 总跑单骑手 6 人
                self.assertEqual(ana_ws.cell(5, 8).value, 3)  # 异常骑手人数：李四、重名甲、王五
                self.assertEqual(ana_ws.cell(5, 9).value, 2)  # 在职状态异常：重名甲、王五
                self.assertEqual(ana_ws.cell(5, 10).value, 1)  # 3天以上未出勤：李四
                self.assertEqual(ana_ws.cell(5, 13).value, 1)  # 首跑仅计蓝橙当月入职（张三），王五不计入
                self.assertEqual(ana_ws.cell(6, 2).value, '小象超市-大亚湾店-HZ1004')
                self.assertEqual(ana_ws.cell(7, 2).value, '小象超市-康正店-SZ0170')
            finally:
                wb.close()

            # Check single-city workbook analysis sheet (站点明细 + 蓝色合计行)
            sz_wb = load_workbook(outputs[1]['path'], data_only=True)
            try:
                sz_ana = sz_wb['分析表']
                self.assertEqual(sz_ana.cell(3, 1).value, '深圳')
                self.assertEqual(sz_ana.cell(3, 2).value, '小象超市-康正店-SZ0170')
                self.assertEqual(sz_ana.cell(4, 2).value, '合计')
                self.assertEqual(sz_ana.cell(4, 2).fill.fgColor.rgb[-6:], '00B0F0')
            finally:
                sz_wb.close()

    def test_update_item_accepts_multi_city_files_for_all_cities_target(self):
        import hashlib
        import time
        import download_jobs as dj

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captured = []

            def fake_executor(config, run_dir, log, cancelled, update_item):
                gen_dir = Path(run_dir) / '小象异常跟进成品'
                gen_dir.mkdir(parents=True, exist_ok=True)
                published = []
                for city, role in (('惠州', None), ('深圳', None), ('多城市汇总', 'summary')):
                    f = gen_dir / f'{city}12月小象异常骑手跟进明细表.xlsx'
                    payload = f'xlsx-{city}'.encode('utf-8')
                    f.write_bytes(payload)
                    entry = {
                        'city': city,
                        'dataset': 'xiaoxiang_abnormal_followup',
                        'start': '2026-12-01',
                        'end': '2026-12-24',
                        'name': f.name,
                        'relative_path': str(f.relative_to(run_dir)),
                        'bytes': len(payload),
                        'sha256': hashlib.sha256(payload).hexdigest(),
                    }
                    if role:
                        entry['artifact_role'] = role
                    published.append(entry)
                update_item({
                    'city': '全部城市',
                    'dataset': 'xiaoxiang_abnormal_followup',
                    'start': '2026-12-01',
                    'end': '2026-12-24',
                    'status': 'success',
                    'phase': 'completed',
                    'files': published,
                })
                captured.extend(published)
                return published

            manager = dj.DownloadManager(
                root / 'tasks.sqlite3',
                root / 'out',
                executor_fn=fake_executor,
            )
            try:
                cfg = ds.validate_request({
                    'task_kind': 'generate',
                    'generation_target': 'xiaoxiang_abnormal_followup',
                    'datasets': ['xiaoxiang_abnormal_followup'],
                    'cities': ['惠州', '深圳'],
                    'start': '2026-12-01',
                    'end': '2026-12-24',
                })
                run = manager.create('owner1', cfg, request_id='req_xx_mc_1')
                run_id = run['id']
                deadline = time.time() + 10
                while time.time() < deadline:
                    updated = manager.get_run('owner1', run_id)
                    if updated['status'] in ('completed', 'partial', 'error', 'cancelled'):
                        break
                    time.sleep(0.05)
                target = next(i for i in updated['items'] if i['dataset'] == 'xiaoxiang_abnormal_followup')
                self.assertEqual(target['status'], 'success', updated.get('logs'))
                self.assertEqual(len(captured), 3)
                self.assertEqual(
                    {f['city'] for f in updated['files'] if f['dataset'] == 'xiaoxiang_abnormal_followup'},
                    {'惠州', '深圳', '多城市汇总'},
                )
            finally:
                manager.shutdown(wait=True)


if __name__ == '__main__':
    unittest.main()
