from pathlib import Path
import sys
import unittest

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import processor


class DailyRiderNameBackfillTest(unittest.TestCase):
    def test_fills_placeholder_names_by_rider_id(self):
        df = pd.DataFrame({
            '骑手ID': [881671, '893591.0', 123, '123'],
            '骑手姓名': ['全部', '', '王三', '王三'],
        })
        fixed = processor.backfill_daily_rider_names(
            df, {'881671': '王鹏', '893591': '张正非', '123': '李四'})
        self.assertEqual(fixed, 2)
        self.assertEqual(df['骑手姓名'].tolist(), ['王鹏', '张正非', '王三', '王三'])

    def test_unknown_rider_and_missing_inputs_are_noop(self):
        df = pd.DataFrame({'骑手ID': [999], '骑手姓名': ['全部']})
        self.assertEqual(processor.backfill_daily_rider_names(df, {}), 0)
        self.assertEqual(processor.backfill_daily_rider_names(df, {'1': 'x'}), 0)
        self.assertEqual(df['骑手姓名'].tolist(), ['全部'])
        self.assertEqual(processor.backfill_daily_rider_names(pd.DataFrame({'骑手ID': [1]}), {1: 'x'}), 0)


if __name__ == '__main__':
    unittest.main()