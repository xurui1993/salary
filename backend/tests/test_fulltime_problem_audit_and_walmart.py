from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

import openpyxl
import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fulltime_audit_backup import (
    _split_problem_xlsx_sources,
    generate_monthly_audit_backups,
)
from fulltime_processor import filter_walmart_subsidy_orders
from fulltime_template_spec import inspect_fulltime_template


class TestFulltimeProblemAuditBackup(unittest.TestCase):
    def test_dual_problem_files_detail_and_summary_for_any_city(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_dir = tmp_dir / "src"
            out_dir = tmp_dir / "out"
            src_dir.mkdir(parents=True, exist_ok=True)

            # Build a multi-sheet problem detail workbook (matching order_sources standard)
            detail_src = src_dir / "宁波26年11月问题单.xlsx"
            wb_detail = openpyxl.Workbook()
            ws_board = wb_detail.active
            ws_board.title = "剔除看板"
            ws_board.append(["团队名称", "准时", "差评"])
            ws_board.append(["宁波站", 1, 1])
            ws_late = wb_detail.create_sheet("不准时单")
            ws_late.append(["团队名称", "运单号", "是否剔除", "剔除原因"])
            ws_late.append(["宁波站", "WB001", None, None])
            ws_bad = wb_detail.create_sheet("差评单")
            ws_bad.append(["团队名称", "运单号", "是否剔除", "剔除原因"])
            ws_bad.append(["宁波站", "WB002", None, None])
            wb_detail.save(detail_src)

            # Build a single-sheet summary workbook
            summary_src = src_dir / "宁波26年11月问题单(汇总).xlsx"
            wb_sum = openpyxl.Workbook()
            ws_sum = wb_sum.active
            ws_sum.title = "问题单汇总"
            ws_sum.append(["日期", "团队名称", "骑手id", "骑手姓名", "类型", "运单号"])
            ws_sum.append(["2026-11-01", "宁波站", "1001", "张三", "不准时单", "WB001"])
            ws_sum.append(["2026-11-02", "宁波站", "1002", "李四", "差评单", "WB002"])
            wb_sum.save(summary_src)

            # Build standard 8-col CSV
            csv_src = src_dir / "宁波_问题单_2026-11-01至2026-11-30.csv"
            pd.DataFrame(
                [
                    {"日期": "2026-11-01", "团队名称": "宁波站", "骑手id": "1001", "骑手姓名": "张三", "类型": "不准时单", "运单号": "WB001"},
                    {"日期": "2026-11-02", "团队名称": "宁波站", "骑手id": "1002", "骑手姓名": "李四", "类型": "差评单", "运单号": "WB002"},
                ]
            ).to_csv(csv_src, index=False, encoding="utf-8-sig")

            backups = generate_monthly_audit_backups(
                owner="tester",
                city="宁波",
                month="2026-11",
                start="2026-11-01",
                end="2026-11-30",
                source_files={"problem": [csv_src, detail_src, summary_src]},
                target_dir=out_dir,
                exclude_separation=True,
            )

            keys = {b["key"]: b for b in backups}
            self.assertIn("problem_detail", keys)
            self.assertIn("problem_summary", keys)
            self.assertEqual(keys["problem_detail"]["filename"], "2026-11_宁波_问题单明细.xlsx")
            self.assertEqual(keys["problem_summary"]["filename"], "2026-11_宁波_问题单(汇总).xlsx")

            backup_dir = out_dir / "查账底表"
            detail_out = backup_dir / "2026-11_宁波_问题单明细.xlsx"
            summary_out = backup_dir / "2026-11_宁波_问题单(汇总).xlsx"
            self.assertTrue(detail_out.is_file())
            self.assertTrue(summary_out.is_file())

            wb_d = openpyxl.load_workbook(detail_out, read_only=True)
            self.assertEqual(wb_d.sheetnames, ["剔除看板", "不准时单", "差评单"])
            wb_d.close()

            wb_s = openpyxl.load_workbook(summary_out, read_only=True)
            self.assertEqual(wb_s.sheetnames, ["问题单汇总"])
            wb_s.close()

    def test_csv_only_fallback_writes_summary_named_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_src = tmp_dir / "深圳_问题单_2026-11-01至2026-11-30.csv"
            pd.DataFrame(
                [
                    {"日期": "2026-11-01", "团队名称": "深圳站", "骑手id": "2001", "骑手姓名": "王五", "类型": "差评单", "运单号": "WB009"},
                ]
            ).to_csv(csv_src, index=False, encoding="utf-8-sig")

            backups = generate_monthly_audit_backups(
                owner="tester",
                city="深圳",
                month="2026-11",
                start="2026-11-01",
                end="2026-11-30",
                source_files={"problem": [csv_src]},
                target_dir=tmp_dir / "out",
                exclude_separation=True,
            )
            keys = {b["key"]: b for b in backups}
            self.assertIn("problem_summary", keys)
            self.assertEqual(keys["problem_summary"]["filename"], "2026-11_深圳_问题单(汇总).xlsx")
            wb_s = openpyxl.load_workbook(Path(keys["problem_summary"]["path"]), read_only=True)
            self.assertEqual(wb_s.sheetnames, ["问题单汇总"])
            wb_s.close()

    def test_split_problem_xlsx_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            p_detail = d / "深圳26年11月问题单.xlsx"
            p_summary = d / "深圳26年11月问题单(汇总).xlsx"
            p_csv = d / "深圳_问题单.csv"
            for p in (p_detail, p_summary, p_csv):
                p.write_bytes(b"x")
            details, summaries = _split_problem_xlsx_sources([p_csv, p_detail, p_summary])
            self.assertEqual(details, [p_detail])
            self.assertEqual(summaries, [p_summary])


class TestShenzhenWalmartSubsidy(unittest.TestCase):
    def test_shenzhen_template_classifies_walmart_sheet(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "深圳-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("深圳-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="深圳")
        walmart_sheet = spec.source_by_role("walmart_subsidy")
        self.assertIsNotNone(walmart_sheet)
        assert walmart_sheet is not None
        self.assertEqual(walmart_sheet.name, "沃尔玛补贴")
        self.assertIn("delivery_fee", spec.required_datasets)
        self.assertIn("fraud", spec.required_datasets)

    def test_filter_walmart_subsidy_orders(self) -> None:
        delivery_df = pd.DataFrame(
            [
                # Keep: completed Walmart store
                {"团队名称": "深圳麻豆人-新沙站_新专送", "骑手ID": "101", "详情": "完成单", "运单号": "WB1", "门店名称": "沃尔玛(宝安沙井店)"},
                # Keep: completed-timeout Walmart store
                {"团队名称": "深圳麻豆人-大芬站_新专送", "骑手ID": "102", "详情": "完成单-超时", "运单号": "WB2", "门店名称": "沃尔玛(布吉大芬店)"},
                # Drop: duplicate waybill
                {"团队名称": "深圳麻豆人-新沙站_新专送", "骑手ID": "101", "详情": "完成单", "运单号": "'WB1", "门店名称": "沃尔玛(宝安沙井店)"},
                # Drop: fraud order
                {"团队名称": "深圳麻豆人-松岗站_新专送", "骑手ID": "103", "详情": "完成单", "运单号": "WB3", "门店名称": "沃尔玛(东方大道店)"},
                # Drop: non-completed order
                {"团队名称": "深圳麻豆人-横岗站_新专送", "骑手ID": "104", "详情": "取消单", "运单号": "WB4", "门店名称": "沃尔玛(保康路店)"},
                # Drop: nearby merchant whose name contains 沃尔玛 but does not start with 沃尔玛
                {"团队名称": "深圳麻豆人-大芬站_新专送", "骑手ID": "105", "详情": "完成单", "运单号": "WB5", "门店名称": "永和大王·现磨豆浆日日鲜·卤肉饭(大芬沃尔玛店FSZ022店)"},
                {"团队名称": "深圳麻豆人-大芬站_新专送", "骑手ID": "106", "详情": "完成单", "运单号": "WB6", "门店名称": "绝味鸭脖(龙岗大芬沃尔玛店)"},
            ]
        )
        fraud_df = pd.DataFrame([{"运单id": "WB3"}])

        filtered, stats = filter_walmart_subsidy_orders(delivery_df, fraud_df=fraud_df)
        self.assertEqual(stats["total_delivery"], 7)
        self.assertEqual(stats["fraud_excluded"], 1)
        self.assertEqual(stats["walmart_rows"], 2)
        self.assertEqual(stats["walmart_stores"], 2)
        self.assertEqual(stats["walmart_riders"], 2)
        self.assertEqual(list(filtered["运单号"]), ["WB1", "WB2"])


if __name__ == "__main__":
    unittest.main()
