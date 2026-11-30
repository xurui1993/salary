from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import xiaoxiang_activity as activity
from download_service import get_options, validate_request


SITE_HEADER = [
    '活动ID', '活动名称', '活动类型', '活动时间', '商类型', '资金来源', '推结算时间',
    '站点名称', '站点ID', '城市', '商ID', '商名称', '是否报名', '报名时间',
    '站已报名人数', '活动已报名人数', '限制报名人数', '报名状态', '活动状态',
    '站预估奖励金额（元）', '站-推荐人奖励（元）', '站-被推荐人奖励（元）',
    '站-推荐人总数', '站-被推荐人数（本站）', '奖励更新时间', '活动创建人',
]
PERSON_HEADER = [
    '活动ID', '活动名称', '活动类型', '活动时间', '商类型', '资金来源', '推结算时间',
    '站点名称', '站点ID', '是否报名', '报名时间', '站点已报名人数', '活动已报名人数',
    '城市ID', '商ID', '商名称', '限制报名人数', '报名状态', '活动状态',
    '站点预估奖励金额（元）', '站-推荐人奖励（元）', '站-被推荐人奖励（元）',
    '站-推荐人总数', '站-被推荐人数（本站）', '奖励类型', '骑手ID', '骑手Mis', '骑手名字',
    '报名时间', '预估奖励金额（元/人）', '活动内有效完单量', '被推荐人/推荐人mis',
    '被推荐人/推荐人ID', '被推荐人/推荐人名称', '被推荐人/推荐人所在站ID',
    '被推荐人/推荐人所在站名称', '推荐入职时间', '1期-奖励（元）', '1期-任务详情',
    '1期-结算', '2期-奖励（元）', '2期-任务详情', '2期-结算', '3期-奖励（元）',
    '3期-任务详情', '3期-结算', '奖励更新时间', '活动创建人',
]
SITE_ROW = [
    '11460.0', '【兼职薪资】华南-深圳-麻豆人', '时段活动', '2026-11-23 00:00:00 - 2026-11-30 23:59:59',
    '小象-加盟商', '小象平台', '20261201', '小象超市-鸿业店-SZ0263', '1215.0', '深圳', '106.0',
    '深圳市麻豆人配送服务有限公司', '否', '-', '0.0', '0.0', '0.0', '无需报名', '已发布',
    '11021.50', '-', '-', '0.0', '0.0', '2026-11-27 00:00:00', 'ls_zhuyi72',
]
PERSON_ROW = [
    '4477.0', '收入加速卡核销-6月', '收入加速卡活动', '2026-06-01 - 2026-06-30 23:59:59',
    '小象-加盟商', '小象平台', '2026-07-01', '小象超市-塘尾站-SZ0109', '493.0', '是',
    '2026-06-30 00:00:00 - 2026-06-30 23:59:59', '32.0', '32.0', '7.0', '106.0',
    '深圳市麻豆人配送服务有限公司', '0.0', '已结束', '已结束', '393.50', '', '', '', '', '主活动',
    '377065.0', 'ls_xiefangbao', '谢方保', '2026-06-30 19:10:40', '7.50', '15.0', '', '', '', '', '',
    '', '', '', '', '', '', '', '', '', '2026-07-01 00:00:00', 'system',
]


def platform_workbook(path, header, row, title_row='活动导出说明'):
    book = Workbook()
    sheet = book.active
    sheet.title = '导出'
    sheet.append([title_row])
    sheet.append(header)
    sheet.append(row)
    book.save(path)


class ReadAndRebuildTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_read_source_skips_title_row_and_drops_trailing_blanks(self):
        source = self.root / 'site.xlsx'
        platform_workbook(source, SITE_HEADER, SITE_ROW)
        header, rows = activity._read_source(source, activity._TARGETS[activity.SITE_DATASET])
        self.assertEqual(header, SITE_HEADER)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], '11460.0')

    def test_values_convert_ids_and_numbers(self):
        spec = activity._TARGETS[activity.SITE_DATASET]
        values = [activity._value(name, spec, value) for name, value in zip(SITE_HEADER, SITE_ROW)]
        self.assertEqual(values[0], 11460)
        self.assertEqual(values[8], 1215)
        self.assertEqual(values[14], 0)
        self.assertEqual(values[19], 11021.5)
        self.assertEqual(values[6], '20261201')
        self.assertEqual(values[13], '-')

    def test_person_duplicate_time_columns_keep_position(self):
        spec = activity._TARGETS[activity.PERSON_DATASET]
        self.assertEqual(PERSON_HEADER.count('报名时间'), 2)
        values = [activity._value(name, spec, value) for name, value in zip(PERSON_HEADER, PERSON_ROW)]
        self.assertEqual(values[10], '2026-06-30 00:00:00 - 2026-06-30 23:59:59')
        self.assertEqual(values[28], '2026-06-30 19:10:40')
        self.assertEqual(values[25], 377065)
        self.assertEqual(values[28], '2026-06-30 19:10:40')
        self.assertEqual(values[29], 7.5)

    def test_rebuild_applies_daily_style(self):
        spec = activity._TARGETS[activity.PERSON_DATASET]
        header, rows = activity._read_source(
            self._person_source(), spec)
        records = [[activity._value(name, spec, value) for name, value in zip(header, row)] for row in rows]
        target = self.root / 'out.xlsx'
        info = activity._write_workbook(header, records, target, spec['sheet_title'], None)
        self.assertEqual((info['rows'], info['columns']), (1, len(PERSON_HEADER)))
        book = load_workbook(target)
        sheet = book[book.sheetnames[0]]
        self.assertEqual(sheet.title, '活动报名骑手名单')
        self.assertEqual(sheet.freeze_panes, 'A2')
        cell = sheet.cell(row=1, column=1)
        self.assertEqual(cell.font.name, '微软雅黑')
        self.assertEqual(cell.font.size, 10)
        self.assertEqual(cell.alignment.horizontal, 'center')
        self.assertEqual(cell.fill.fgColor.rgb, 'FFFDEADA')
        self.assertEqual(sheet.cell(row=2, column=1).value, 4477)
        book.close()

    def _person_source(self):
        source = self.root / 'person.xlsx'
        platform_workbook(source, PERSON_HEADER, PERSON_ROW)
        return source

    def test_output_name_uses_publish_time(self):
        spec = activity._TARGETS[activity.SITE_DATASET]
        stamp = int(datetime(2026, 11, 27, 16, 53, 58, tzinfo=timezone(timedelta(hours=8)))
                    .timestamp() * 1000)
        self.assertEqual(activity._output_name(spec, stamp), '平台活动站维度_20261127-1653.xlsx')

    def test_missing_required_columns_rejected(self):
        source = self.root / 'broken.xlsx'
        platform_workbook(source, ['活动ID', '活动名称'], ['1', 'x'])
        with self.assertRaises(activity.LighthouseError):
            activity._read_source(source, activity._TARGETS[activity.SITE_DATASET])


class NoticePickTest(unittest.TestCase):
    def test_pick_newest_matching_after_trigger(self):
        records = [
            {'id': 1, 'title': '骑手活动-站维度数据', 'publishTime': 1000, 'fileUrl': 'u1'},
            {'id': 2, 'title': '骑手活动-站维度数据', 'publishTime': 9000, 'fileUrl': 'u2'},
            {'id': 3, 'title': '活动报名记录下载', 'publishTime': 9500, 'fileUrl': 'u3'},
            {'id': 4, 'title': '骑手活动-站维度数据', 'publishTime': 9500, 'fileUrl': ''},
        ]
        picked = activity._pick_notice(records, '骑手活动-站维度数据', 8000)
        self.assertEqual(picked['id'], 2)
        # 触发时间前 5 秒内生成的通知仍视为本次触发结果（容忍时钟偏差）。
        self.assertEqual(activity._pick_notice(records, '骑手活动-站维度数据', 10000)['id'], 2)
        self.assertIsNone(activity._pick_notice(records, '骑手活动-站维度数据', 20000))


class RegistrationTest(unittest.TestCase):
    TODAY = date(2026, 11, 27)

    def test_validate_accepts_snapshot_datasets_without_dates(self):
        for dataset in (activity.SITE_DATASET, activity.PERSON_DATASET):
            with self.subTest(dataset=dataset):
                config = validate_request({'datasets': [dataset]}, today=self.TODAY)
                self.assertEqual(config['datasets'], [dataset])
                self.assertEqual(config['cities'], ['全部城市'])
                self.assertEqual(config['start'], self.TODAY.isoformat())
                self.assertEqual(config['end'], self.TODAY.isoformat())
                self.assertNotIn('xiaoxiang_all_dates', config)

    def test_both_activity_datasets_in_one_request(self):
        config = validate_request(
            {'datasets': [activity.SITE_DATASET, activity.PERSON_DATASET],
             'start': '2026-10-01', 'end': '2026-10-02'}, today=self.TODAY)
        self.assertEqual(config['datasets'], [activity.SITE_DATASET, activity.PERSON_DATASET])
        self.assertEqual(config['start'], self.TODAY.isoformat())

    def test_options_group_is_xiaoxiang(self):
        options = {item['id']: item for item in get_options()['datasets']}
        for dataset in (activity.SITE_DATASET, activity.PERSON_DATASET):
            self.assertEqual(options[dataset]['group'], 'xiaoxiang')
            self.assertEqual(options[dataset]['scope'], 'all')

    def test_archive_labels_registered(self):
        import download_archive as archive
        self.assertEqual(archive.LABELS[activity.SITE_DATASET], '平台活动站维度')
        self.assertEqual(archive.LABELS[activity.PERSON_DATASET], '平台活动人维度')
        self.assertIn('灯塔', archive.task_archive_label([activity.SITE_DATASET]))
        self.assertEqual(archive.artifact_scope({'dataset': activity.SITE_DATASET,
                                                 'start': '2026-11-27', 'end': '2026-11-27'}),
                         ('当前快照', ''))


if __name__ == '__main__':
    unittest.main()