import csv
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parents[1]))
import batch_detail
from delivery_fee_detail import (
    RIDER_DETAIL_HEADERS,
    SINGLE_TEAM_EXPORT_CAP,
    aggregate_delivery_fee_to_rider_detail,
    find_truncated_teams,
    is_completed_order_detail,
    split_date_range,
)
from fengshen_bill import BillCollectionError
from fengshen_http import FengshenHttpClient


class DeliveryFeeDetailAggregationTests(unittest.TestCase):
    def test_completed_order_filter_rules(self):
        self.assertTrue(is_completed_order_detail('完成单'))
        self.assertTrue(is_completed_order_detail('完成单-超时'))
        self.assertFalse(is_completed_order_detail('异常单-用户取消'))
        self.assertFalse(is_completed_order_detail('异常单-配送超时，系统标记异常'))
        self.assertFalse(is_completed_order_detail('异常单-用户退单'))
        self.assertFalse(is_completed_order_detail('配送失败'))
        self.assertFalse(is_completed_order_detail(''))

    def test_aggregate_delivery_fee_and_downstream_compatibility(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            src = Path(tmp) / '配送费.csv'
            out = Path(tmp) / '骑手数据明细_2026-12-01_2026-12-28.csv'
            with src.open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.writer(f)
                w.writerow(['账单时间', '团队ID', '团队名称', '骑手ID', '骑手名称', '详情'])
                w.writerow(['2026-12-01 10:00:00', '101', '站点A', '10001', '张三', '完成单'])
                w.writerow(['2026-12-01 12:30:00', '101', '站点A', '10001', '张三', '完成单-超时'])
                w.writerow(['2026-12-01 14:00:00', '101', '站点A', '10001', '张三', '异常单-用户取消'])
                w.writerow(['2026-12-02 09:00:00', '101', '站点A', '10001', '张三', '完成单'])
                w.writerow(['2026-12-02 11:00:00', '101', '站点A', '10002', '李四', '配送失败'])
                w.writerow(['2026-11-30 23:00:00', '101', '站点A', '10001', '张三', '完成单'])

            stats = aggregate_delivery_fee_to_rider_detail(src, out, '2026-12-01', '2026-12-28')
            self.assertEqual(stats['total_delivery_rows'], 6)
            self.assertEqual(stats['completed_order_rows'], 3)
            self.assertEqual(stats['excluded_non_completed_rows'], 2)
            self.assertEqual(stats['out_of_range_rows'], 1)
            self.assertEqual(stats['aggregated_rows'], 2)
            self.assertEqual(stats['riders'], 1)

            with out.open(encoding='utf-8-sig', newline='') as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], RIDER_DETAIL_HEADERS)
            self.assertEqual(rows[1], ['2026-12-01', '101', '站点A', '10001', '张三', '2'])
            self.assertEqual(rows[2], ['2026-12-02', '101', '站点A', '10001', '张三', '1'])

            # 验证与 binding_download.eligible_details 兼容
            import pandas as pd
            from binding_download import eligible_details
            plan = SimpleNamespace(city='三亚', start='2026-12-01', end='2026-12-28')
            df = pd.read_csv(out, dtype=str)
            elig = eligible_details(df, plan)
            self.assertEqual(len(elig), 2)
            self.assertEqual(int(elig['有效完成单'].sum()), 3)


class TruncationBisectTests(unittest.TestCase):
    def test_split_date_range(self):
        self.assertEqual(split_date_range('2026-12-01', '2026-12-04'), (('2026-12-01', '2026-12-02'), ('2026-12-03', '2026-12-04')))
        self.assertIsNone(split_date_range('2026-12-01', '2026-12-01'))

    def test_download_detail_period_bisects_when_team_hits_cap(self):
        calls = []

        def fake_download(method, url, target, *, body=None, **kwargs):
            s = body['params']['param']['startAt']
            e = body['params']['param']['endAt']
            calls.append((s, e))
            with target.open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.writer(f)
                w.writerow(RIDER_DETAIL_HEADERS)
                if s == '2026-12-01' and e == '2026-12-04':
                    # 模拟整段触发 2000 行截断
                    for idx in range(SINGLE_TEAM_EXPORT_CAP):
                        w.writerow(['2026-12-01', '101', '站点A', str(idx + 1), '骑手', '1'])
                else:
                    # 半段各 1200 行，合并后 2400 行
                    for idx in range(1200):
                        w.writerow([s, '101', '站点A', f'{s}_{idx}', '骑手', '1'])
            return target

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            client = Mock(spec=FengshenHttpClient, cancelled=threading.Event())
            client.download_request.side_effect = fake_download
            target = Path(tmp) / 'merged.csv'
            body = {'teamIds': [101], 'exportType': 2, 'fields': ['validCompleteCount']}
            batch_detail._download_detail_period(client, target, body, '2026-12-01', '2026-12-04', Path(tmp), 'b1')
            self.assertEqual(calls, [
                ('2026-12-01', '2026-12-04'),
                ('2026-12-01', '2026-12-02'),
                ('2026-12-03', '2026-12-04'),
            ])
            with target.open(encoding='utf-8-sig', newline='') as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows) - 1, 2400)
            self.assertEqual(find_truncated_teams(target, SINGLE_TEAM_EXPORT_CAP), {'101': 2400})

    def test_single_day_cap_raises_error(self):
        def fake_download(method, url, target, *, body=None, **kwargs):
            with target.open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.writer(f)
                w.writerow(RIDER_DETAIL_HEADERS)
                for idx in range(SINGLE_TEAM_EXPORT_CAP):
                    w.writerow(['2026-12-01', '101', '站点A', str(idx + 1), '骑手', '1'])
            return target

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            client = Mock(spec=FengshenHttpClient, cancelled=threading.Event())
            client.download_request.side_effect = fake_download
            target = Path(tmp) / 'day.csv'
            body = {'teamIds': [101], 'exportType': 2, 'fields': ['validCompleteCount']}
            with self.assertRaises(BillCollectionError) as raised:
                batch_detail._download_detail_period(client, target, body, '2026-12-01', '2026-12-01', Path(tmp), 'd1')
            self.assertIn('截断上限', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
