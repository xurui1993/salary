"""定时任务调度器、漏跑自动补跑与兼职核算历史备份复用测试。"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).parents[1]))

import payroll_inputs
import scheduled_downloads as sched


class ScheduledDownloadsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'scheduled_test.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_presets_seeded_with_two_monthly_backup_plans(self):
        jobs = sched.list_jobs(self.db_path)
        self.assertEqual(len(jobs), 2)
        by_key = {j['preset_key']: j for j in jobs}
        self.assertIn('monthly_reports', by_key)
        self.assertIn('monthly_payroll_backup', by_key)
        self.assertEqual(by_key['monthly_reports']['day_of_month'], 1)
        self.assertEqual(by_key['monthly_reports']['run_time'], '02:00')
        self.assertEqual(
            by_key['monthly_reports']['datasets'],
            ['problem', 'payment_binding', 'abnormal_followup'],
        )
        self.assertEqual(by_key['monthly_payroll_backup']['run_time'], '03:00')
        self.assertEqual(
            by_key['monthly_payroll_backup']['datasets'],
            ['delivery_fee', 'penalty', 'rider_monthly', 'fraud', 'lanorange_part_price'],
        )
        self.assertTrue(by_key['monthly_reports']['catch_up_missed'])

    def test_crud_and_manual_time_update(self):
        created = sched.create_job(
            {
                'name': '每周五问题单备份',
                'schedule_type': 'weekly',
                'day_of_week': 5,
                'run_time': '21:30',
                'period_mode': 'current_month',
                'city_mode': 'custom',
                'cities': ['东莞市', '深圳'],
                'datasets': ['problem'],
            },
            owner='admin',
            db_path=self.db_path,
        )
        self.assertEqual(created['cities'], ['东莞', '深圳'])
        self.assertEqual(created['run_time'], '21:30')

        updated = sched.update_job(
            created['id'],
            {'schedule_type': 'monthly', 'day_of_month': 3, 'run_time': '05:45'},
            owner='admin',
            db_path=self.db_path,
        )
        self.assertEqual(updated['day_of_month'], 3)
        self.assertEqual(updated['run_time'], '05:45')
        self.assertTrue(sched.delete_job(created['id'], self.db_path))
        self.assertIsNone(sched.get_job(created['id'], self.db_path))

    def test_target_period_previous_month_handles_january_rollover(self):
        jan = dt.datetime(2027, 1, 1, 2, 0, tzinfo=sched.SHANGHAI)
        period, start_iso, end_iso = sched.compute_target_period('previous_month', jan)
        self.assertEqual((period, start_iso, end_iso), ('2026-12', '2026-12-01', '2026-12-31'))

        override_p, s2, e2 = sched.compute_target_period('previous_month', jan, override_month='2026-09')
        self.assertEqual((override_p, s2, e2), ('2026-09', '2026-09-01', '2026-09-30'))

    def test_missed_run_auto_catch_up_and_first_seed_guard(self):
        # 1) 计划早在 11 月创建，12 月 1 号 02:00 关机错过，12 月 2 号 09:30 开机 -> 触发 catch_up
        old_job = {
            'enabled': True,
            'schedule_type': 'monthly',
            'day_of_month': 1,
            'run_time': '02:00',
            'catch_up_missed': True,
            'last_run_period': '2026-11',
            'created_at': '2026-11-15T00:00:00+08:00',
            'updated_at': '2026-11-15T00:00:00+08:00',
        }
        now_dec2 = dt.datetime(2026, 12, 2, 9, 30, tzinfo=sched.SHANGHAI)
        due, mode, slot = sched.evaluate_due(old_job, now_dec2)
        self.assertTrue(due)
        self.assertEqual(mode, 'catch_up')
        self.assertEqual(slot, '2026-12')

        # 2) 已执行过 2026-12 槽位 -> 不重复触发
        already_done = {**old_job, 'last_run_period': '2026-12'}
        due2, _, _ = sched.evaluate_due(already_done, now_dec2)
        self.assertFalse(due2)

        # 3) 12 月 2 号刚新建/初始化的计划 -> 不意外补跑 12 月 1 号历史槽位
        fresh_job = {
            **old_job,
            'last_run_period': '',
            'created_at': '2026-12-02T09:00:00+08:00',
            'updated_at': '2026-12-02T09:00:00+08:00',
        }
        due3, _, _ = sched.evaluate_due(fresh_job, now_dec2)
        self.assertFalse(due3)

    def test_historical_backup_indexing_and_payroll_reuse(self):
        run_root = Path(self.tmp.name) / 'run_archive'
        run_root.mkdir(parents=True, exist_ok=True)
        excel_path = run_root / '东莞配送费2026-08-01至2026-08-31.xlsx'
        wb = Workbook()
        ws = wb.active
        ws.append(['骑手ID', '骑手姓名', '账单时间', '配送费'])
        ws.append(['10001', '张三', '2026-08-15', 120.5])
        wb.save(excel_path)
        wb.close()

        count = sched.record_historical_backups(
            'run123456',
            run_root,
            [{
                'id': 'file1',
                'city': '东莞',
                'dataset': 'delivery_fee',
                'relative_path': excel_path.name,
                'name': excel_path.name,
                'start': '2026-08-01',
                'end': '2026-08-31',
                'sha256': 'abc',
            }],
            source='scheduled',
            db_path=self.db_path,
        )
        self.assertEqual(count, 1)
        summary = sched.summarize_backups(self.db_path)
        self.assertEqual(summary[0]['month'], '2026-08')
        self.assertEqual(summary[0]['city_count'], 1)

        # 验证兼职核算能够自动命中并复用该历史备份
        batch_dir = Path(self.tmp.name) / 'payroll_batch'
        (batch_dir / 'input').mkdir(parents=True, exist_ok=True)
        state = {
            'plan': {'city': '东莞', 'month': '2026-08', 'start': '2026-08-01', 'end': '2026-08-31'},
            'items': {'delivery_fee': {'label': '配送费', 'status': 'pending'}},
            'execution_logs': [],
        }
        with patch.object(sched, 'DB_PATH', self.db_path):
            reused = payroll_inputs._try_reuse_historical_backup(
                batch_dir, state, 'delivery_fee', reason='账期超出风神可抓取范围'
            )
        self.assertTrue(reused)
        self.assertEqual(state['items']['delivery_fee']['status'], 'ready')
        self.assertTrue(state['items']['delivery_fee']['reused_backup'])
        self.assertTrue((batch_dir / 'input' / state['items']['delivery_fee']['file']).is_file())
        self.assertTrue(any('已自动复用 2026-08 历史备份' in e['text'] for e in state['execution_logs']))


if __name__ == '__main__':
    unittest.main()
