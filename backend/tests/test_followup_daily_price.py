import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from abnormal_followup import build_followup_summaries, generate_abnormal_followup
from followup_workbook import HEADERS, MERGES, create_followup_workbook
import rider_archive


UB_HEADERS = [
    '账单ID', '骑手ID', '骑手姓名', '代理商ID', '骑手所属站点ID',
    '骑手所属站点名称', '账单周期', '在职时间', '基础薪资方案名称ID',
    '扣款方案名称ID', '排班内单量', '排班外单单量', '住宿费用（只能下调）',
    '车辆租金（只能下调）', '账单状态', '非一口价单量', '一口价单量', '总单量',
]

ARCHIVE_HEADERS = list(rider_archive.COLUMNS)


def _write_book(path: Path, sheets: dict[str, list[list]]):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    wb.save(path)
    wb.close()


def _detail_row(day, rider, name, team, orders):
    return [day, rider, name, None, None, team] + [None] * 10 + [orders]


def _ub_row(bill, rider, name, team, salary='方案A(1)', deduction='扣款A(1)'):
    return [bill, rider, name, None, None, team, '2026-10', None, salary, deduction] + [None] * 8


class FollowupDailyPriceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _build_city_sources(self, city: str, prefix: str):
        city_dir = self.root / prefix
        city_dir.mkdir(parents=True, exist_ok=True)
        binding = city_dir / 'binding.xlsx'
        _write_book(binding, {
            '10月骑手绑定情况': [
                ['城市', '团队名称', '骑手ID', '骑手姓名', '骑手身份证', '发薪平台绑定', '绑定情况'],
                [city, f'{city}一组', 'R001', '兼职全有价', f'ID_{prefix}_01', '已绑定', '已绑定'],
                [city, f'{city}一组', 'R002', '兼职部分无价', f'ID_{prefix}_02', '已绑定', '已绑定'],
                [city, f'{city}一组', 'R003', '兼职全无价', f'ID_{prefix}_03', '已绑定', '已绑定'],
                [city, f'{city}一组店', 'R004', '兼职核心名回退', f'ID_{prefix}_04', '已绑定', '已绑定'],
                [city, f'{city}一组', 'R005', '全职骑手', f'ID_{prefix}_05', '已绑定', '已绑定'],
                [city, f'{city}一组', 'R006', '未入职骑手', f'ID_{prefix}_06', '未绑定', '未绑定'],
                [city, f'{city}一组', 'R007', '重名骑手', f'ID_{prefix}_07', '已绑定', '已绑定'],
                [city, f'{city}一组', 'R008', '重名骑手', f'ID_{prefix}_08', '已绑定', '已绑定'],
            ],
            '骑手详情表': [
                ['日期', '骑手ID', '骑手姓名', '骑手手机号', '团队ID', '团队名称',
                 '所属管理分组', '骑手等级', '最新入职时间', '最新离职时间', '在职状态',
                 '入职时长', '活跃天数', '有效在线时长', '午高峰有效在线时长',
                 '晚高峰有效在线时长', '有效完成单'],
                # R001: 1日(5元), 2日(0单不校验), 3日(4.5元) -> 全部有价 -> 否, 4.5；5, None
                _detail_row('2026-10-01', 'R001', '兼职全有价', f'{city}一组', 5),
                _detail_row('2026-10-02', 'R001', '兼职全有价', f'{city}一组', 0),
                _detail_row('2026-10-03', 'R001', '兼职全有价', f'{city}一组', 4),
                # R002: 1,2,3日无价, 4日有价(5元), 6日无价, 7日价格为0(无价) -> 是, 5, 1-3日；6-7日
                _detail_row('2026-10-01', 'R002', '兼职部分无价', f'{city}一组', 2),
                _detail_row('2026-10-02', 'R002', '兼职部分无价', f'{city}一组', 3),
                _detail_row('2026-10-03', 'R002', '兼职部分无价', f'{city}一组', 1),
                _detail_row('2026-10-04', 'R002', '兼职部分无价', f'{city}一组', 6),
                _detail_row('2026-10-06', 'R002', '兼职部分无价', f'{city}一组', 2),
                _detail_row('2026-10-07', 'R002', '兼职部分无价', f'{city}一组', 4),
                # R003: 1日, 4日, 5日 全无价 -> 是, 无单价, 1日；4-5日
                _detail_row('2026-10-01', 'R003', '兼职全无价', f'{city}一组', 3),
                _detail_row('2026-10-04', 'R003', '兼职全无价', f'{city}一组', 2),
                _detail_row('2026-10-05', 'R003', '兼职全无价', f'{city}一组', 1),
                # R004: 站点核心名回退(详情是「一组店」, 价格是「一组站」) + 唯一姓名匹配 -> 否, 6, None
                _detail_row('2026-10-07', 'R004', '兼职核心名回退', f'{city}一组店', 5),
                # R005: 全职 -> 否, None, None
                _detail_row('2026-10-07', 'R005', '全职骑手', f'{city}一组', 10),
                # R006: 未入职 -> 否, None, None
                _detail_row('2026-10-07', 'R006', '未入职骑手', f'{city}一组', 8),
                # R007 & R008: 同日同站重名，价格表只有姓名没有ID/身份证 -> 不可误匹配姓名 -> 均判 是, 无单价, 7日
                _detail_row('2026-10-07', 'R007', '重名骑手', f'{city}一组', 3),
                _detail_row('2026-10-07', 'R008', '重名骑手', f'{city}一组', 2),
            ],
            '骑手信息表': [
                ['骑手ID', '姓名', '手机号', '身份证'],
                ['R001', '兼职全有价', '13800000001', f'ID_{prefix}_01'],
                ['R002', '兼职部分无价', '13800000002', f'ID_{prefix}_02'],
                ['R003', '兼职全无价', '13800000003', f'ID_{prefix}_03'],
                ['R004', '兼职核心名回退', '13800000004', f'ID_{prefix}_04'],
                ['R005', '全职骑手', '13800000005', f'ID_{prefix}_05'],
                ['R006', '未入职骑手', '13800000006', f'ID_{prefix}_06'],
                ['R007', '重名骑手', '13800000007', f'ID_{prefix}_07'],
                ['R008', '重名骑手', '13800000008', f'ID_{prefix}_08'],
            ],
        })
        ub = city_dir / 'ub.xlsx'
        _write_book(ub, {
            '骑手薪资文件': [
                ['提示'],
                ['基础信息', city],
                ['方案信息', '2026-10'],
                UB_HEADERS,
                _ub_row('B1', 'R001', '兼职全有价', f'{city}一组'),
                _ub_row('B2', 'R002', '兼职部分无价', f'{city}一组'),
                _ub_row('B3', 'R003', '兼职全无价', f'{city}一组'),
                _ub_row('B4', 'R004', '兼职核心名回退', f'{city}一组店'),
                _ub_row('B5', 'R005', '全职骑手', f'{city}一组'),
                _ub_row('B6', 'R006', '未入职骑手', f'{city}一组'),
                _ub_row('B7', 'R007', '重名骑手', f'{city}一组'),
                _ub_row('B8', 'R008', '重名骑手', f'{city}一组'),
            ],
        })
        price = city_dir / 'price.xlsx'
        _write_book(price, {
            '价格档案': [
                ['城市名称', '日期', '站点名称', '风神骑手ID', '骑手姓名', '兼职价格', '身份证号'],
                # R001: 1日按风神骑手ID匹配 5元，3日按身份证匹配 4.5元
                [f'{city}市', '2026-10-01', f'{city}一组', 'R001', '兼职全有价', 5, ''],
                [f'{city}市', '2026-10-03', f'{city}一组', '', '兼职全有价', 4.5, f'ID_{prefix}_01'],
                # R002: 4日有5元，7日为0元（视为无单价）
                [f'{city}市', '2026-10-04', f'{city}一组', 'R002', '兼职部分无价', 5, f'ID_{prefix}_02'],
                [f'{city}市', '2026-10-07', f'{city}一组', 'R002', '兼职部分无价', 0, f'ID_{prefix}_02'],
                # R004: 站点名「一组站」与详情「一组店」核心名一致，且按唯一姓名匹配 6元
                [f'{city}市', '2026-10-07', f'{city}一组站', '', '兼职核心名回退', 6, ''],
                # R007/R008: 价格表仅靠姓名，同日同站有两人重名，不应命中
                [f'{city}市', '2026-10-07', f'{city}一组', '', '重名骑手', 5.5, ''],
            ],
        })
        archive = city_dir / 'archive.xlsx'
        _write_book(archive, {
            '骑手档案': [
                ARCHIVE_HEADERS,
                ['U+B', city, f'{city}一组', 'R001', '兼职全有价', f'ID_{prefix}_01', '兼职', 5, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组', 'R002', '兼职部分无价', f'ID_{prefix}_02', '兼职', 5, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组', 'R003', '兼职全无价', f'ID_{prefix}_03', '兼职', 0, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组店', 'R004', '兼职核心名回退', f'ID_{prefix}_04', '兼职', 6, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组', 'R005', '全职骑手', f'ID_{prefix}_05', '全职', 0, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组', 'R007', '重名骑手', f'ID_{prefix}_07', '兼职', 5.5, '2026-09-01', None, None, '内推', '在职', '否'],
                ['U+B', city, f'{city}一组', 'R008', '重名骑手', f'ID_{prefix}_08', '兼职', 5.5, '2026-09-01', None, None, '内推', '在职', '否'],
            ],
        })
        goods = city_dir / 'goods.xlsx'
        _write_book(goods, {
            '电动车住宿租用': [
                ['站点名称', '站点id', '骑手姓名', '骑手id', '手机号', '物资大类', '物资类型',
                 '租用数量', '租用时间', '登记人', '备注', '状态'],
            ],
        })
        return binding, ub, price, archive, goods

    def test_workbook_schema_has_33_columns(self):
        book = create_followup_workbook('2026-10')
        self.addCleanup(book.close)
        ws = book['10月异常骑手跟进表']
        self.assertEqual(len(HEADERS), 33)
        self.assertEqual(ws.max_column, 33)
        self.assertEqual(ws['J3'].value, '兼职无单价报备骑手')
        self.assertEqual(ws['K3'].value, '蓝橙单价')
        self.assertEqual(ws['L3'].value, '蓝橙无单价日期')
        self.assertEqual(ws['M3'].value, '发薪工具是否绑定')
        self.assertEqual(ws['P3'].value, '10月最后出勤日')
        self.assertEqual(ws['Q3'].value, '是否异常骑手')
        self.assertEqual(ws['AG3'].value, '入职日期')
        self.assertEqual(set(map(str, ws.merged_cells.ranges)), set(MERGES))

    def test_daily_price_validation_and_multi_city_summary(self):
        out_dir = self.root / 'out'
        sanya_target = generate_abnormal_followup(
            *self._build_city_sources('三亚', 'sy'),
            '三亚', '2026-10', out_dir, stamp=dt.date(2026, 10, 23),
        )
        haikou_target = generate_abnormal_followup(
            *self._build_city_sources('海口', 'hk'),
            '海口', '2026-10', out_dir, stamp=dt.date(2026, 10, 23),
        )

        wb = load_workbook(sanya_target, data_only=False)
        try:
            ws = wb['10月异常骑手跟进表']
            self.assertEqual(ws.max_column, 33)
            self.assertEqual(ws['J3'].value, '兼职无单价报备骑手')
            self.assertEqual(ws['K3'].value, '蓝橙单价')
            self.assertEqual(ws['L3'].value, '蓝橙无单价日期')
            self.assertEqual(ws['AG3'].value, '入职日期')

            by_rider = {}
            for r in range(4, ws.max_row + 1):
                rid = str(ws.cell(r, 3).value)
                by_rider[rid] = [ws.cell(r, c).value for c in range(1, 34)]

            # R001: 兼职全部有价（多单价升序中文分号拼接）
            self.assertEqual(by_rider['R001'][9:12], ['否', '4.5；5', None])
            # R002: 兼职部分无价（照实回填已匹配单价，无单价日期连续段合并），且不因无单价判异常
            self.assertEqual(by_rider['R002'][9:12], ['是', 5, '1-3日；6-7日'])
            self.assertEqual(by_rider['R002'][16], '否')
            self.assertIn(by_rider['R002'][17], (None, ''))
            # R003: 兼职全月无单价 -> 蓝橙单价填「无单价」
            self.assertEqual(by_rider['R003'][9:12], ['是', '无单价', '1日；4-5日'])
            # R004: 站点核心名 + 唯一姓名回退命中
            self.assertEqual(by_rider['R004'][9:12], ['否', 6, None])
            # R005(全职) & R006(未入职): 固定「否」且 K/L 留空
            self.assertEqual(by_rider['R005'][9:12], ['否', None, None])
            self.assertEqual(by_rider['R006'][9:12], ['否', None, None])
            # R007 & R008: 同日同站重名不误匹配姓名
            self.assertEqual(by_rider['R007'][9:12], ['是', '无单价', '7日'])
            self.assertEqual(by_rider['R008'][9:12], ['是', '无单价', '7日'])
            # 验证顺延后的日期列（P=16, AG=33）
            self.assertEqual(by_rider['R002'][15], dt.datetime(2026, 10, 7))
            self.assertEqual(by_rider['R002'][32], dt.datetime(2026, 9, 1))
            self.assertEqual(by_rider['R006'][32], '新蓝橙未入职')

            # 分析表 L 列（兼职无单价报备骑手）统计：R002, R003, R007, R008 共 4 人
            analysis = wb['分析表']
            total_row = analysis.max_row
            self.assertEqual(analysis.cell(total_row, 2).value, '合计')
            self.assertEqual(analysis.cell(total_row, 12).value, 4)
        finally:
            wb.close()

        # 多城市汇总验证
        config = {'datasets': ['abnormal_followup'], 'cities': ['三亚', '海口'], 'archive_created_at': dt.date(2026, 10, 23)}
        files = [
            {'city': '三亚', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'end': '2026-10-31', 'relative_path': sanya_target.name},
            {'city': '海口', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'end': '2026-10-31', 'relative_path': haikou_target.name},
        ]
        items = [
            {'city': '三亚', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'status': 'success'},
            {'city': '海口', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'status': 'success'},
        ]
        summaries = build_followup_summaries(out_dir, config, files, items, cancelled=None)
        self.assertEqual(len(summaries), 1)
        summary_wb = load_workbook(out_dir / summaries[0]['relative_path'], data_only=False)
        try:
            s_main = summary_wb['10月异常骑手跟进表']
            self.assertEqual(s_main.max_column, 33)
            self.assertEqual(s_main.max_row, 3 + 16)
            # 确认三亚 R002 和海口 R002 在汇总表中 K/L/AG 列均保留正确
            r002_rows = [
                [s_main.cell(r, c).value for c in range(1, 34)]
                for r in range(4, s_main.max_row + 1)
                if str(s_main.cell(r, 3).value) == 'R002'
            ]
            self.assertEqual(len(r002_rows), 2)
            for row_vals in r002_rows:
                self.assertEqual(row_vals[9:12], ['是', 5, '1-3日；6-7日'])
                self.assertEqual(row_vals[32], dt.datetime(2026, 9, 1))
            s_analysis = summary_wb['分析表']
            # 汇总行在第 5 行（两城 + 汇总行）：L 列应为 4 + 4 = 8
            self.assertEqual(s_analysis.cell(5, 1).value, '汇总')
            self.assertEqual(s_analysis.cell(5, 12).value, 8)
        finally:
            summary_wb.close()
        self.assertIn('（全职）', sanya_target.name)
        self.assertIn('（全职）', summaries[0]['name'])

    def test_parttime_mode_dependencies_workbook_and_summary(self):
        from download_jobs import _fingerprint
        from download_service import expand_followup_datasets

        self.assertEqual(
            set(expand_followup_datasets(['abnormal_followup'], 'parttime')),
            {'abnormal_followup', 'payment_binding', 'lcmdr_part_price', 'lcmdr_archive'},
        )
        self.assertIn('rider_monthly', expand_followup_datasets(['abnormal_followup'], 'fulltime'))
        self.assertIn('goods_rent', expand_followup_datasets(['abnormal_followup'], 'fulltime'))

        base_cfg = {
            'cities': ['三亚'], 'datasets': ['abnormal_followup'],
            'start': '2026-10-01', 'end': '2026-10-31', 'months': ['2026-10'],
        }
        self.assertNotEqual(
            _fingerprint(base_cfg),
            _fingerprint({**base_cfg, 'followup_mode': 'parttime'}),
        )

        out_dir = self.root / 'out_pt'
        sy_bind, _, sy_price, sy_arch, _ = self._build_city_sources('三亚', 'sypt')
        hk_bind, _, hk_price, hk_arch, _ = self._build_city_sources('海口', 'hkpt')

        # 兼职模式无需 ub_file 和 goods_file
        sanya_pt = generate_abnormal_followup(
            sy_bind, None, sy_price, sy_arch, None,
            '三亚', '2026-10', out_dir, stamp=dt.date(2026, 10, 23), followup_mode='parttime',
        )
        haikou_pt = generate_abnormal_followup(
            hk_bind, None, hk_price, hk_arch, None,
            '海口', '2026-10', out_dir, stamp=dt.date(2026, 10, 23), followup_mode='parttime',
        )
        self.assertEqual(sanya_pt.name, '三亚10月异常骑手跟进明细表（兼职）1023.xlsx')

        wb = load_workbook(sanya_pt, data_only=False)
        try:
            self.assertEqual(len(wb.sheetnames), 7)
            self.assertNotIn('10月风神薪资方案绑定', wb.sheetnames)
            self.assertNotIn('10月电动车住宿租用', wb.sheetnames)

            ws = wb['10月异常骑手跟进表']
            self.assertEqual(ws.max_column, 17)
            self.assertEqual(ws['J3'].value, '兼职无单价报备骑手')
            self.assertEqual(ws['K3'].value, '蓝橙单价')
            self.assertEqual(ws['L3'].value, '蓝橙无单价日期')
            self.assertEqual(ws['M3'].value, '发薪工具是否绑定')
            self.assertEqual(ws['P3'].value, '10月最后出勤日')
            self.assertEqual(ws['Q3'].value, '入职日期')

            analysis = wb['分析表']
            self.assertEqual(analysis.max_column, 9)
            self.assertEqual(
                [analysis.cell(1, c).value for c in (1, 2, 3, 8, 9)],
                ['城市', '站点', '10月跑单骑手类型', '兼职无单价报备骑手', '发薪工具未绑骑手数量'],
            )
            self.assertEqual(
                [analysis.cell(2, c).value for c in range(3, 8)],
                ['跑单骑手', '兼职骑手', '全职骑手', '跑单未入职骑手', '兼职占比'],
            )
            total_row = analysis.max_row
            self.assertEqual(analysis.cell(total_row, 2).value, '合计')
            # R001..R008 共 8 人跑单，其中兼职 6 人、全职 1 人、未入职 1 人；兼职无单价 4 人；发薪未绑 1 人(R006)
            self.assertEqual([analysis.cell(total_row, c).value for c in (3, 4, 5, 6, 8, 9)], [8, 6, 1, 1, 4, 1])
        finally:
            wb.close()

        config = {
            'datasets': ['abnormal_followup'],
            'cities': ['三亚', '海口'],
            'followup_mode': 'parttime',
            'archive_created_at': dt.date(2026, 10, 23),
        }
        files = [
            {'city': '三亚', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'end': '2026-10-31', 'relative_path': sanya_pt.name},
            {'city': '海口', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'end': '2026-10-31', 'relative_path': haikou_pt.name},
        ]
        items = [
            {'city': '三亚', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'status': 'success'},
            {'city': '海口', 'dataset': 'abnormal_followup', 'start': '2026-10-01', 'status': 'success'},
        ]
        summaries = build_followup_summaries(out_dir, config, files, items, cancelled=None)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]['name'], '多城市汇总10月异常骑手跟进明细表（兼职）1023.xlsx')
        swb = load_workbook(out_dir / summaries[0]['relative_path'], data_only=False)
        try:
            self.assertEqual(len(swb.sheetnames), 7)
            s_main = swb['10月异常骑手跟进表']
            self.assertEqual(s_main.max_column, 17)
            self.assertEqual(s_main.max_row, 3 + 16)
            s_an = swb['分析表']
            self.assertEqual(s_an.max_column, 9)
            # 2 个城市行 + 1 个汇总行(第5行) + 站点明细行(4行) = 9 行
            self.assertEqual(s_an.cell(5, 1).value, '汇总')
            self.assertEqual([s_an.cell(5, c).value for c in (3, 4, 5, 6, 8, 9)], [16, 12, 2, 2, 8, 2])
            self.assertEqual(s_an.max_row, 9)
        finally:
            swb.close()

    def test_scheduled_job_persists_followup_mode(self):
        import scheduled_downloads as sd

        db_path = self.root / 'sched.sqlite3'
        created = sd.create_job(
            {
                'name': '兼职异常跟进定时',
                'datasets': ['abnormal_followup'],
                'followup_mode': 'parttime',
            },
            owner='tester',
            db_path=db_path,
        )
        self.assertEqual(created['followup_mode'], 'parttime')
        updated = sd.update_job(created['id'], {'followup_mode': 'fulltime'}, owner='tester', db_path=db_path)
        self.assertEqual(updated['followup_mode'], 'fulltime')

    def test_download_job_manager_preserves_followup_mode_in_config_and_items(self):
        from download_jobs import DownloadManager

        def noop_executor(*_args, **_kwargs):
            return []

        mgr = DownloadManager(
            db_path=self.root / 'jobs' / 'jobs.sqlite3',
            output_root=self.root / 'jobs_out',
            executor_fn=noop_executor,
        )
        self.addCleanup(mgr.shutdown)
        run = mgr.create(
            'tester',
            {
                'cities': ['三亚'],
                'datasets': ['abnormal_followup'],
                'start': '2026-10-01',
                'end': '2026-10-31',
                'months': ['2026-10'],
                'task_kind': 'generate',
                'generation_target': 'abnormal_followup',
                'exclude_separation': True,
                'followup_mode': 'parttime',
            },
        )
        self.assertEqual(run.get('followup_mode'), 'parttime')
        item_datasets = {item['dataset'] for item in run['items']}
        self.assertEqual(
            item_datasets,
            {'abnormal_followup', 'payment_binding', 'lcmdr_part_price', 'lcmdr_archive'},
        )
        self.assertNotIn('rider_monthly', item_datasets)
        self.assertNotIn('goods_rent', item_datasets)


if __name__ == '__main__':
    unittest.main()
