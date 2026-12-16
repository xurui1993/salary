import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from station_names import (
    build_applicant_match_mask,
    find_station_column_index,
    normalize_match_mode,
)
from payroll_queue import frozen_config
from parttime_source import SourceError


class TestPayrollMatchMode(unittest.TestCase):
    def test_normalize_match_mode_defaults_to_station_id(self):
        self.assertEqual(normalize_match_mode(None), "station_id")
        self.assertEqual(normalize_match_mode(""), "station_id")
        self.assertEqual(normalize_match_mode("station_id"), "station_id")
        self.assertEqual(normalize_match_mode("id_only"), "id_only")
        self.assertEqual(normalize_match_mode("ID_ONLY"), "id_only")
        self.assertEqual(normalize_match_mode("unknown"), "station_id")

    def test_find_station_column_index_skips_id_columns(self):
        cols = ["账单时间", "团队ID", "团队名称", "骑手ID"]
        self.assertEqual(find_station_column_index(cols), 2)
        self.assertEqual(find_station_column_index(["运单号", "骑手ID", "扣款金额"]), -1)
        self.assertEqual(find_station_column_index(["站点id", "所属站点", "骑手id"]), 1)

    def test_station_id_mode_filters_cross_station_and_supports_fallbacks(self):
        riders = ["1001", "1001", "1002", "1003"]
        dates = ["2026-11-01", "2026-11-01", "2026-11-01", "2026-11-01"]
        sites = ["三亚大东海站-UB", "三亚吉阳站-UB", "任意站点", ""]
        valid_sites = {
            ("1001", "2026-11-01"): {"大东海站"},
            ("1002", "2026-11-01"): {""},  # 申请名单站点为空 -> 回退 ID+日期
            ("1003", "2026-11-01"): {"海棠湾站"},  # 明细行站点为空 -> 回退 ID+日期
        }
        valid_dates = {
            "1001": {"2026-11-01"},
            "1002": {"2026-11-01"},
            "1003": {"2026-11-01"},
        }

        mask_station = build_applicant_match_mask(
            riders, dates, sites, valid_sites, valid_dates, match_mode="station_id"
        )
        self.assertEqual(mask_station, [True, False, True, True])

        # 无站点列时自动回退 ID+日期
        mask_no_col = build_applicant_match_mask(
            riders, dates, None, valid_sites, valid_dates, match_mode="station_id"
        )
        self.assertEqual(mask_no_col, [True, True, True, True])

        # 仅ID匹配模式忽略站点差异
        mask_id_only = build_applicant_match_mask(
            riders, dates, sites, valid_sites, valid_dates, match_mode="id_only"
        )
        self.assertEqual(mask_id_only, [True, True, True, True])

    def test_frozen_config_validates_and_defaults_payroll_match_mode(self):
        cfg_default = frozen_config({}, "fengshen")
        self.assertEqual(cfg_default["payrollMatchMode"], "station_id")

        cfg_id = frozen_config({"payrollMatchMode": "id_only"}, "manual")
        self.assertEqual(cfg_id["payrollMatchMode"], "id_only")

        with self.assertRaises(SourceError):
            frozen_config({"payrollMatchMode": "invalid"}, "fengshen")


if __name__ == "__main__":
    unittest.main()
