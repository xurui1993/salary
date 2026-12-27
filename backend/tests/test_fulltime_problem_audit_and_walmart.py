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
from fulltime_processor import (
    _update_month_anchor_cells,
    build_dongguan_rider_stats_table,
    build_payment_binding_map,
    build_separation_price_diff_table,
    compute_delivery_metrics,
    compute_ningbo_brand_orders,
    filter_dapeng_merchant_subsidy_orders,
    filter_dongguan_rtmart_reward_orders,
    filter_rtmart_attendance_rows,
    filter_tianjin_distance_subsidy_orders,
    filter_walmart_subsidy_orders,
    load_parttime_paid_dataframe,
)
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
                date_suffix="1227",
            )

            keys = {b["key"]: b for b in backups}
            self.assertIn("problem_detail", keys)
            self.assertIn("problem_summary", keys)
            self.assertEqual(keys["problem_detail"]["filename"], "11月问题单明细1227.xlsx")
            self.assertEqual(keys["problem_summary"]["filename"], "11月问题单汇总1227.xlsx")

            backup_dir = out_dir / "核算数据源"
            detail_out = backup_dir / "11月问题单明细1227.xlsx"
            summary_out = backup_dir / "11月问题单汇总1227.xlsx"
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
                date_suffix="1227",
            )
            keys = {b["key"]: b for b in backups}
            self.assertIn("problem_summary", keys)
            self.assertEqual(keys["problem_summary"]["filename"], "11月问题单汇总1227.xlsx")
            wb_s = openpyxl.load_workbook(Path(keys["problem_summary"]["path"]))
            self.assertEqual(wb_s.sheetnames, ["问题单汇总"])
            ws_s = wb_s["问题单汇总"]
            self.assertEqual(ws_s.freeze_panes, "A2")
            self.assertEqual(ws_s.cell(1, 1).fill.start_color.rgb, "FFF8CBAD")
            self.assertEqual(ws_s.cell(2, 1).font.name, "微软雅黑")
            wb_s.close()

    def test_problem_detail_and_summary_formatting_and_prepared_waybills(self) -> None:
        import datetime as dt
        import polars as pl
        from order_sources import _write_problem_deliverables

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. Verify problem detail & summary formatting (yyyy/m/d dates, 微软雅黑 everywhere, summary header/freeze/width)
            summary_df = pd.DataFrame([
                {"日期": dt.datetime(2026, 11, 3, 0, 0), "团队名称": "三亚站", "骑手id": "1001", "类型": "差评", "运单号": "WB1"},
            ])
            detail_bad = pd.DataFrame([
                {"日期": dt.datetime(2026, 11, 3, 14, 30, 0), "站点名称": "三亚站", "骑手id": "1001", "内容": "差评"},
            ])
            detail_late = pd.DataFrame([
                {"运单id": "WB1", "站点名称": "三亚站", "索赔原因": "", "用户下单时间": "2026-11-03 22:44:39"},
            ])
            targets = {
                "csv": tmp_dir / "三亚_问题单.csv",
                "summary": tmp_dir / "三亚_问题单汇总.xlsx",
                "detail": tmp_dir / "三亚_问题单明细.xlsx",
            }
            _write_problem_deliverables(summary_df, [("差评", detail_bad), ("不准时单", detail_late)], targets, csv_only=False)

            wb_d = openpyxl.load_workbook(targets["detail"])
            ws_bad = wb_d["差评"]
            self.assertEqual(ws_bad.cell(2, 1).number_format, "yyyy/m/d")
            self.assertEqual(ws_bad.cell(2, 1).font.name, "微软雅黑")
            self.assertIsInstance(ws_bad.cell(2, 3).value, int)
            ws_late = wb_d["不准时单"]
            for c_i in range(1, ws_late.max_column + 1):
                self.assertEqual(ws_late.cell(2, c_i).font.name, "微软雅黑")
            wb_d.close()

            wb_s = openpyxl.load_workbook(targets["summary"])
            ws_s = wb_s["问题单汇总"]
            self.assertEqual(ws_s.freeze_panes, "A2")
            self.assertEqual(ws_s.cell(1, 1).fill.start_color.rgb, "FFF8CBAD")
            self.assertEqual(ws_s.cell(2, 1).number_format, "yyyy/m/d")
            self.assertEqual(ws_s.cell(2, 1).font.name, "微软雅黑")
            self.assertIsInstance(ws_s.cell(2, 3).value, int)
            self.assertIsNotNone(ws_s.column_dimensions["A"].width)
            wb_s.close()

            # 2. Verify 核算数据源 outputs styled .xlsx for waybills & raw CSVs, and converts short IDs to int General
            prep_dir = tmp_dir / "原始资料" / "三亚" / "order_processed" / "prepared"
            prep_dir.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({
                "运单id": ["5483905378136402383", "5483904749923838718"],
                "骑手id": ["1168721536", "1011950342"],
                "站点id": ["917559482", "917559458"],
                "站点名称": ["三亚湾站", "海棠湾站"],
                "配送标品": ["饿了么-蜂鸟专送", "全城送"],
                "订单距离(km)": ["1.5", "3.2"],
            }).write_parquet(prep_dir / "01_waybills.parquet")
            ub_src = tmp_dir / "三亚_月度UB账单.xlsx"
            wb_ub = openpyxl.Workbook()
            ws_ub = wb_ub.active
            ws_ub.title = "批量离职明细"
            ws_ub.cell(1, 1, "骑手ID")
            ws_ub.cell(1, 2, "团队名称")
            ws_ub.cell(2, 1, "1168721536")
            ws_ub.cell(2, 2, "三亚麻豆人-商品街站_新专送")
            wb_ub.save(ub_src)
            wb_ub.close()
            inv_src = tmp_dir / "inv.xlsx"
            batch_src = tmp_dir / "batch.xlsx"
            part_src = tmp_dir / "part.xlsx"
            for p_copy in (inv_src, batch_src, part_src):
                p_copy.write_bytes(ub_src.read_bytes())
            fraud_csv = tmp_dir / "fraud.csv"
            pd.DataFrame([{"日期": "2026-11-03", "骑手id": "1168721536", "运单号": "5483905378136402383"}]).to_csv(
                fraud_csv, index=False, encoding="utf-8-sig"
            )

            backups = generate_monthly_audit_backups(
                owner="tester",
                city="三亚",
                month="2026-11",
                start="2026-11-01",
                end="2026-11-30",
                source_files={
                    "problem": [targets["csv"], targets["detail"], targets["summary"]],
                    "rider_monthly": [ub_src],
                    "invitation_records": [inv_src],
                    "lcmdr_batch_exit": [batch_src],
                    "lcmdr_part_price": [part_src],
                    "fraud": [fraud_csv],
                },
                target_dir=tmp_dir / "out2",
                exclude_separation=True,
                date_suffix="1227",
            )
            bmap = {b["key"]: b for b in backups}
            self.assertIn("waybill_detail", bmap)
            self.assertEqual(bmap["waybill_detail"]["filename"], "11月运单详情1227.xlsx")
            self.assertEqual(bmap["waybill_detail"]["total_rows"], 1)  # 1 excluded by fraud_csv
            self.assertTrue(Path(bmap["waybill_detail"]["files"][0]).is_file())
            self.assertEqual(bmap["rider_monthly"]["filename"], "11月月度UB账单1227.xlsx")
            self.assertEqual(bmap["invitation_records"]["filename"], "11月线上拉新1227.xlsx")
            self.assertEqual(bmap["lcmdr_batch_exit"]["filename"], "11月蓝橙批量离职1227.xlsx")
            self.assertEqual(bmap["lcmdr_part_price"]["filename"], "11月蓝橙兼职价格档案1227.xlsx")
            self.assertEqual(bmap["fraud"]["filename"], "11月欺诈单1227.xlsx")

            # Verify converted CSV -> styled xlsx has 微软雅黑 10pt, yyyy/m/d date, int rider_id, and text 19-digit waybill
            wb_f = openpyxl.load_workbook(tmp_dir / "out2" / "核算数据源" / "11月欺诈单1227.xlsx")
            ws_f = wb_f.active
            self.assertEqual(ws_f.freeze_panes, "A2")
            self.assertEqual(ws_f.cell(1, 1).fill.start_color.rgb, "FFF8CBAD")
            self.assertEqual(ws_f.cell(2, 1).number_format, "yyyy/m/d")
            self.assertIsInstance(ws_f.cell(2, 2).value, int)
            self.assertIsInstance(ws_f.cell(2, 3).value, str)
            wb_f.close()

            # Verify archived raw xlsx got unified formatting, int rider_id with format '0' (no E+13), and calibrated widths
            wb_b = openpyxl.load_workbook(tmp_dir / "out2" / "核算数据源" / "11月蓝橙批量离职1227.xlsx")
            ws_b = wb_b["批量离职明细"]
            self.assertEqual(ws_b.freeze_panes, "A2")
            self.assertEqual(ws_b.cell(1, 1).fill.start_color.rgb, "FFF8CBAD")
            self.assertEqual(ws_b.cell(1, 1).font.name, "微软雅黑")
            self.assertEqual(ws_b.cell(2, 1).font.name, "微软雅黑")
            self.assertIsInstance(ws_b.cell(2, 1).value, int)
            self.assertEqual(ws_b.cell(2, 1).number_format, "0")
            self.assertGreaterEqual(ws_b.column_dimensions["A"].width, 11.5)
            self.assertGreaterEqual(ws_b.column_dimensions["B"].width, 26.0)
            wb_b.close()

            # Verify 骑手考勤 converts 考勤日期 -> date(yyyy/m/d) and 14-digit 骑手ID -> int('0'), and 宁波 waybill -> .csv
            from fulltime_audit_backup import export_cleaned_attendance_xlsx, plan_audit_backup_items
            att_df = pd.DataFrame([
                {"站点ID": "917577575", "骑手ID": "90000300012345", "考勤日期": "2026-11-01"},
            ])
            att_xlsx = tmp_dir / "11月骑手考勤1227.xlsx"
            export_cleaned_attendance_xlsx(att_df, att_xlsx)
            wb_att = openpyxl.load_workbook(att_xlsx)
            ws_att = wb_att.active
            self.assertIsInstance(ws_att.cell(2, 1).value, int)
            self.assertEqual(ws_att.cell(2, 1).number_format, "0")
            self.assertEqual(ws_att.cell(2, 2).value, 90000300012345)
            self.assertEqual(ws_att.cell(2, 2).number_format, "0")
            self.assertEqual(ws_att.cell(2, 3).number_format, "yyyy/m/d")
            self.assertIsInstance(ws_att.cell(2, 3).value, (dt.date, dt.datetime))
            wb_att.close()

            nb_plan = plan_audit_backup_items("2026-11", {"problem": [targets["csv"]]}, city="宁波", date_suffix="1227")
            nb_wb = next(it for it in nb_plan if it["key"] == "waybill_detail")
            self.assertEqual(nb_wb["filename"], "11月运单详情1227.csv")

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


class TestCitySpecificCoveredSheets(unittest.TestCase):
    def test_beijing_and_tianjin_classify_online_activity_income(self) -> None:
        for city in ("北京", "天津"):
            tpl = ROOT_DIR / "system_templates" / "fulltime" / f"{city}-全职template.xlsx"
            if not tpl.is_file():
                self.skipTest(f"{tpl.name} not present")
            spec = inspect_fulltime_template(tpl, city=city)
            inv = spec.source_by_role("invitation_records")
            self.assertIsNotNone(inv, f"{city} should classify 线上内推 as invitation_records")
            assert inv is not None
            self.assertEqual(inv.name, "线上内推")
            self.assertIn("invitation_records", spec.required_datasets)
            self.assertGreater(len(inv.formula_cols), 0)

    def test_tianjin_rtmart_attendance_spec_and_filter(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "天津-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("天津-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="天津")
        rtm = spec.source_by_role("rtmart_attendance")
        self.assertIsNotNone(rtm)
        assert rtm is not None
        self.assertEqual(rtm.name, "大润发有效出勤")
        self.assertIn("rider_detail", spec.required_datasets)
        # Cols Q(17), R(18), S(19) must remain formula columns
        for col_idx in (17, 18, 19):
            self.assertIn(col_idx, rtm.formula_cols)

        raw_detail = pd.DataFrame(
            [
                {"日期": "2026-11-01", "骑手ID": "1001", "团队名称": "天津麻豆人-大润发站_新专送", "有效在线时长": "08:30:00"},
                {"日期": "2026-11-01", "骑手ID": "1002", "团队名称": "天津麻豆人-梅江站_新专送", "有效在线时长": "09:00:00"},
            ]
        )
        filtered = filter_rtmart_attendance_rows(raw_detail)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered.iloc[0]["骑手ID"], "1001")
        # Raw duration string must be preserved for Col Q SUBSTITUTE formula
        self.assertEqual(filtered.iloc[0]["有效在线时长"], "08:30:00")

    def test_shanghai_and_guangzhou_separation_price_diff_spec_and_builder(self) -> None:
        for city in ("上海", "广州"):
            tpl = ROOT_DIR / "system_templates" / "fulltime" / f"{city}-全职template.xlsx"
            if not tpl.is_file():
                self.skipTest(f"{tpl.name} not present")
            spec = inspect_fulltime_template(tpl, city=city)
            sep = spec.source_by_role("separation_price_diff")
            self.assertIsNotNone(sep, f"{city} should classify 取送分离差价")
            assert sep is not None
            self.assertEqual(sep.name, "取送分离差价")
            self.assertEqual(sep.headers[:3], ["团队名称", "订单标签", "基础配送费"])
            self.assertIn("delivery_fee", spec.required_datasets)

        delivery_df = pd.DataFrame(
            [
                {"团队名称": "上海站A", "订单标签": "主站大网", "基础配送费": "5.0", "详情": "完成单"},
                {"团队名称": "上海站A", "订单标签": "主站大网", "基础配送费": "5.0", "详情": "完成单"},
                {"团队名称": "上海站A", "订单标签": "主站大网", "基础配送费": "4.5", "详情": "完成单"},
                {"团队名称": "上海站A", "订单标签": "取分离送货单,主站大网", "基础配送费": "3.8", "详情": "完成单-超时"},
                {"团队名称": "上海站A", "订单标签": "送分离取货单,主站大网", "基础配送费": "2.2", "详情": "完成单"},
                {"团队名称": "上海站A", "订单标签": "主站大网", "基础配送费": "9.9", "详情": "取消单"},
            ]
        )
        tbl = build_separation_price_diff_table(delivery_df)
        self.assertEqual(list(tbl.columns), ["团队名称", "订单标签", "基础配送费"])
        lookup = {(r["团队名称"], r["订单标签"]): r["基础配送费"] for _, r in tbl.iterrows()}
        self.assertEqual(lookup[("上海站A", "主站大网")], 5.0)
        self.assertEqual(lookup[("上海站A", "取分离送货单,主站大网")], 3.8)
        self.assertEqual(lookup[("上海站A", "送分离取货单,主站大网")], 2.2)

    def test_shenzhen_dapeng_merchant_subsidy_spec_and_filter(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "深圳-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("深圳-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="深圳")
        dp = spec.source_by_role("dapeng_merchant_subsidy")
        self.assertIsNotNone(dp)
        assert dp is not None
        self.assertEqual(dp.name, "大鹏较场尾南澳商家补贴")
        self.assertIn(16, dp.formula_cols)

        delivery_df = pd.DataFrame(
            [
                {"团队名称": "深圳麻豆人-大鹏站_新专送", "骑手ID": "101", "详情": "完成单", "运单号": "DP1"},
                {"团队名称": "深圳麻豆人-大鹏站_新专送", "骑手ID": "102", "详情": "完成单-超时", "运单号": "DP2"},
                {"团队名称": "深圳麻豆人-大鹏站_新专送", "骑手ID": "102", "详情": "完成单", "运单号": "DP3"},
                {"团队名称": "深圳麻豆人-大鹏站_新专送", "骑手ID": "103", "详情": "取消单", "运单号": "DP4"},
                {"团队名称": "深圳麻豆人-新沙站_新专送", "骑手ID": "104", "详情": "完成单", "运单号": "NS1"},
            ]
        )
        fraud_df = pd.DataFrame([{"运单id": "DP3"}])
        filtered, stats = filter_dapeng_merchant_subsidy_orders(delivery_df, fraud_df=fraud_df)
        self.assertEqual(stats["dapeng_rows"], 2)
        self.assertEqual(stats["fraud_excluded"], 1)
        self.assertEqual(stats["dapeng_riders"], 2)
        self.assertEqual(list(filtered["运单号"]), ["DP1", "DP2"])

    def test_ningbo_brands_and_external_order_reward_sheet(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "宁波-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("宁波-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="宁波")
        ext_sum = next((s for s in spec.summary_sheets if s.role == "external_order_reward"), None)
        self.assertIsNotNone(ext_sum)
        assert ext_sum is not None
        self.assertEqual(ext_sum.name, "外单奖励明细")

        delivery_df = pd.DataFrame(
            [
                # 星巴克/麦当劳/肯德基: 仅统计开放平台 + 门店名称包含关键字
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N1", "订单来源": "开放平台", "门店名称": "臻选星巴克专星送(银泰店)"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N2", "订单来源": "饿了么", "门店名称": "星巴克(主站单)"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N3", "订单来源": "开放平台", "门店名称": "宁波麦当劳首南中路餐厅"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N4", "订单来源": "开放平台", "门店名称": "肯德基-万达店"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N5", "订单来源": "饿了么", "门店名称": "肯德基-万达店"},
                # 必胜客/沃尔玛/喜茶: 不限订单来源
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N6", "订单来源": "饿了么", "门店名称": "必胜客-龙湖店"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N7", "订单来源": "饿了么", "门店名称": "沃尔玛(四明中路店)"},
                {"团队名称": "宁波站A", "骑手ID": "1", "详情": "完成单", "运单号": "N8", "订单来源": "饿了么", "门店名称": "喜茶(印象城店)"},
            ]
        )
        res = compute_ningbo_brand_orders(delivery_df)
        self.assertEqual(res["totals"]["星巴克"], 1)
        self.assertEqual(res["totals"]["麦当劳"], 1)
        self.assertEqual(res["totals"]["肯德基"], 1)
        self.assertEqual(res["totals"]["必胜客"], 1)
        self.assertEqual(res["totals"]["沃尔玛"], 1)
        self.assertEqual(res["totals"]["喜茶"], 1)
        self.assertEqual(res["by_team_rider"]["星巴克"][("宁波站A", "1")], 1)

    def test_dongguan_rtmart_reward_spec_and_filter(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "东莞-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("东莞-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="东莞")
        dg = spec.source_by_role("dongguan_rtmart_reward")
        self.assertIsNotNone(dg)
        assert dg is not None
        self.assertEqual(dg.name, "大润发奖励")
        self.assertIn(8, dg.formula_cols)

        delivery_df = pd.DataFrame(
            [
                {"团队名称": "麻豆人-大润发东莞清溪店（淘鲜达店配)_新专送", "骑手ID": "201", "详情": "完成单", "运单号": "DG1", "订单距离(km)": 4.5},
                {"团队名称": "麻豆人-大润发东莞清溪店（淘鲜达店配)_新专送", "骑手ID": "201", "详情": "完成单", "运单号": "DG2", "订单距离(km)": 2.1},
                {"团队名称": "麻豆人-塘厦站_新专送", "骑手ID": "202", "详情": "完成单", "运单号": "DG3", "订单距离(km)": 5.0},
            ]
        )
        filtered, stats = filter_dongguan_rtmart_reward_orders(delivery_df)
        self.assertEqual(stats["rtmart_rows"], 2)
        self.assertEqual(stats["distance_ge4_rows"], 1)

    def test_tianjin_distance_subsidy_spec_and_filter(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "天津-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("天津-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="天津")
        tj = spec.source_by_role("tianjin_distance_subsidy")
        self.assertIsNotNone(tj)
        assert tj is not None
        self.assertEqual(tj.name, "距离补贴（线下）")

        delivery_df = pd.DataFrame(
            [
                {"团队名称": "天津-麻豆人-中山路站_新专送", "骑手ID": "301", "详情": "完成单", "运单号": "TJ1", "距离": 5.2},
                {"团队名称": "天津-麻豆人-王串场站_新专送", "骑手ID": "302", "详情": "完成单-超时", "运单号": "TJ2", "距离": 5.0},
                {"团队名称": "天津-麻豆人-中山路站_新专送", "骑手ID": "301", "详情": "完成单", "运单号": "TJ3", "距离": 4.99},
                {"团队名称": "麻豆人-天津大润发大沽南路店（淘鲜达店配）_新专送", "骑手ID": "303", "详情": "完成单", "运单号": "TJ4", "距离": 6.5},
            ]
        )
        filtered, stats = filter_tianjin_distance_subsidy_orders(delivery_df)
        self.assertEqual(stats["subsidy_rows"], 2)
        self.assertEqual(list(filtered["运单号"]), ["TJ1", "TJ2"])
        self.assertEqual(list(filtered["距离补贴"]), [2, 2])
        self.assertEqual(stats["subsidy_wb_set"], {"TJ1", "TJ2"})

    def test_all_11_cities_classify_parttime_paid_and_loader(self) -> None:
        import json
        import sqlite3

        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        for city in all_cities:
            tpl = ROOT_DIR / "system_templates" / "fulltime" / f"{city}-全职template.xlsx"
            if not tpl.is_file():
                continue
            spec = inspect_fulltime_template(tpl, city=city)
            pt = spec.source_by_role("parttime_paid")
            self.assertIsNotNone(pt, f"{city} should classify 兼职已发 as parttime_paid")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "backend/.local_downloads/payroll_queue.sqlite3"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            batch_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            out_dir = root / "outputs/payroll_batches/download_shared" / batch_id
            out_dir.mkdir(parents=True, exist_ok=True)

            # Build a mock completed part-time payroll workbook
            pt_xlsx = out_dir / "深圳11.01-11.15半月结兼职.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "配送所得表"
            ws.append(["深圳11.01-11.15半月结兼职"])
            ws.append(["配送所得"])
            ws.append(["团队ID", "团队名称", "骑手ID", "骑手姓名", "完成单", "完成单-不准时", "总单量", "蓝橙单价"])
            ws.append(["100", "深圳麻豆人-大芬站_新专送", "313936508", "张加梁", 220, 15, 235, "7.5"])
            ws.append(["", "合计", "", "", 220, 15, 235, ""])
            wb.save(pt_xlsx)

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, wid TEXT, owner TEXT, status TEXT, hidden INT, created TEXT, body TEXT)")
            task_body = {
                "id": "t1",
                "wid": "download_shared",
                "owner": "u1",
                "status": "completed",
                "hidden": False,
                "batch_id": batch_id,
                "plan": {"city": "深圳", "month": "2026-11", "start": "2026-11-01", "end": "2026-11-15", "cycle": "半月结"},
            }
            conn.execute(
                "INSERT INTO tasks VALUES (?,?,?,?,?,?,?)",
                ("t1", "download_shared", "u1", "completed", 0, "2026-11-16", json.dumps(task_body, ensure_ascii=False)),
            )
            conn.commit()
            conn.close()

            df, stats = load_parttime_paid_dataframe(root, city="深圳", month="2026-11")
            self.assertEqual(stats["batches"], 1)
            self.assertEqual(stats["rows"], 1)
            self.assertEqual(df.iloc[0]["骑手ID"], 313936508)
            self.assertEqual(df.iloc[0]["总单量"], 235)
            self.assertEqual(df.iloc[0]["结算单价"], "7.5")
            self.assertEqual(df.iloc[0]["结算周期"], "11.1-11.15")
            self.assertEqual(df.iloc[0]["结算类型"], "半月结")

    def test_dongguan_rider_stats_spec_and_aggregation(self) -> None:
        tpl = ROOT_DIR / "system_templates" / "fulltime" / "东莞-全职template.xlsx"
        if not tpl.is_file():
            self.skipTest("东莞-全职template.xlsx not present")
        spec = inspect_fulltime_template(tpl, city="东莞")
        rs = spec.source_by_role("dongguan_rider_stats")
        self.assertIsNotNone(rs)
        assert rs is not None
        self.assertEqual(rs.name, "骑手详情统计")
        self.assertIn("rider_detail", spec.required_datasets)

        raw_detail = pd.DataFrame(
            [
                {"日期": "2026-11-01", "骑手ID": "287267524", "骑手姓名": "王成钢", "团队ID": "917655995", "团队名称": "麻豆人-瑞幸咖啡", "活跃天数": 1, "有效在线时长": "12:26'1''", "午高峰有效在线时长": "2:0'0''", "晚高峰有效在线时长": "2:0'1''", "有效完成单": 28, "好评数": 1},
                {"日期": "2026-11-01", "骑手ID": "1110922192", "骑手姓名": "邓秀云", "团队ID": "917655995", "团队名称": "麻豆人-瑞幸咖啡", "活跃天数": 1, "有效在线时长": "10:0'0''", "午高峰有效在线时长": "2:0'0''", "晚高峰有效在线时长": "2:0'0''", "有效完成单": 500, "好评数": 4},
                {"日期": "2026-11-02", "骑手ID": "1110922192", "骑手姓名": "邓秀云", "团队ID": "917655995", "团队名称": "麻豆人-瑞幸咖啡", "活跃天数": 1, "有效在线时长": "10:0'0''", "午高峰有效在线时长": "2:0'0''", "晚高峰有效在线时长": "2:0'0''", "有效完成单": 568, "好评数": 5},
            ]
        )
        tbl = build_dongguan_rider_stats_table(raw_detail, month="2026-11")
        self.assertEqual(len(tbl), 2)
        by_id = {r["骑手ID"]: r for _, r in tbl.iterrows()}
        self.assertEqual(by_id[287267524]["好评数"], 1)
        self.assertEqual(by_id[287267524]["好评率"], 0.0357)
        self.assertEqual(by_id[1110922192]["有效完成单"], 1068)
        self.assertEqual(by_id[1110922192]["好评数"], 9)
        self.assertEqual(by_id[1110922192]["好评率"], 0.0084)

    def test_deliver_sep_orders_and_integer_date_serial_and_payment_binding_map(self) -> None:
        # 1. 取分离单 & 送分离单 aggregation
        delivery_df = pd.DataFrame(
            [
                {"账单时间": "2026-11-01", "团队名称": "宁波东裕站", "骑手ID": "101", "详情": "完成单", "运单号": "S1", "订单标签": "取分离送货单,主站大网"},
                {"账单时间": "2026-11-01", "团队名称": "宁波东裕站", "骑手ID": "101", "详情": "完成单", "运单号": "S2", "订单标签": "送分离取货单,主站大网"},
                {"账单时间": "2026-11-02", "团队名称": "宁波东裕站", "骑手ID": "101", "详情": "完成单", "运单号": "S3", "订单标签": "送分离取货单,主站大网"},
                {"账单时间": "2026-11-02", "团队名称": "宁波东裕站", "骑手ID": "101", "详情": "完成单", "运单号": "S4", "订单标签": "主站大网"},
            ]
        )
        m = compute_delivery_metrics(delivery_df)
        self.assertEqual(m["sep_order_rows"], 1)
        self.assertEqual(m["deliver_sep_order_rows"], 2)
        self.assertEqual(m["sep_orders_by_team_rider"][("宁波东裕站", "101")], 1)
        self.assertEqual(m["deliver_sep_orders_by_team_rider"][("宁波东裕站", "101")], 2)

        # 2. Integer Excel date serial anchor update on non-analysis sheets (北京/天津/广州)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "所有补贴"
        ws["A1"] = "团队名称"
        ws["T1"] = 46327  # 2026-11-01
        ws["X1"] = 46356  # 2026-11-30
        updated = _update_month_anchor_cells(wb, "2026-12")
        self.assertEqual(updated, 2)
        self.assertEqual(ws["T1"].value, 46357)  # 2026-12-01
        self.assertEqual(ws["X1"].value, 46387)  # 2026-12-31

        # 3. Payment binding map for 5 non-formula columns in 配送所得表
        pb_df = pd.DataFrame(
            [
                {
                    "骑手ID": "101",
                    "风神绑定": "支付宝",
                    "发薪平台绑定": "已签约",
                    "绑定情况": "已绑定",
                    "收款人身份证号码": "'441427200001010011",
                    "收款人手机号码": "'13800138000",
                }
            ]
        )
        pb_map = build_payment_binding_map(pb_df)
        self.assertEqual(pb_map["101"]["fengshen_bind"], "支付宝")
        self.assertEqual(pb_map["101"]["platform_bind"], "已签约")
        self.assertEqual(pb_map["101"]["bind_status"], "已绑定")
        self.assertEqual(pb_map["101"]["payee_idcard"], "441427200001010011")
        self.assertEqual(pb_map["101"]["payee_phone"], "13800138000")

    def test_sanya_dynamic_year_formulas_and_cross_month_headers(self) -> None:
        # 1. Verify Sanya template no longer hardcodes DATE(2026, ...)
        p_sy = ROOT_DIR / "system_templates" / "fulltime" / "三亚-全职template.xlsx"
        if p_sy.is_file():
            wb_sy = openpyxl.load_workbook(p_sy, data_only=False)
            for sn, coord in (("所有补贴", "X2"), ("安全基金", "F2"), ("安全基金", "G2")):
                f = str(wb_sy[sn][coord].value or "")
                self.assertNotIn("DATE(2026", f)
                self.assertIn("YEAR(MAX(有效出勤天!A:A))", f)
            wb_sy.close()

        # 2. Verify cross-month header refresh keeps MATCH targets aligned
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "配送所得表"
        ws1["A2"] = "11月配送所得"
        ws1["B2"] = "10月备注"
        ws2 = wb.create_sheet("基本提成")
        ws2["A1"] = "11月薪资方案"
        ws2["B1"] = "11月配送所得"
        updated = _update_month_anchor_cells(wb, "2027-01")
        self.assertEqual(updated, 4)
        self.assertEqual(ws1["A2"].value, "1月配送所得")
        self.assertEqual(ws1["B2"].value, "12月备注")
        self.assertEqual(ws2["A1"].value, "1月薪资方案")
        self.assertEqual(ws2["B1"].value, "1月配送所得")

    def test_all_11_cities_rider_monthly_unified_row1_header_row2_data(self) -> None:
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        for city in all_cities:
            tpl = ROOT_DIR / "system_templates" / "fulltime" / f"{city}-全职template.xlsx"
            if not tpl.is_file():
                continue
            spec = inspect_fulltime_template(tpl, city=city)
            rm = spec.source_by_role("rider_monthly")
            self.assertIsNotNone(rm)
            assert rm is not None
            self.assertEqual(rm.header_row, 1, f"{city} 风神骑手账单 header_row should be 1")
            self.assertEqual(rm.data_start_row, 2, f"{city} 风神骑手账单 data_start_row should be 2")

            if city in ("北京", "天津", "深圳"):
                wb = openpyxl.load_workbook(tpl, data_only=False)
                self.assertEqual(wb["风神骑手账单"]["H2"].value, "=F2&B2")
                self.assertEqual(wb["风神骑手账单"].freeze_panes, "A2")
                for sn in wb.sheetnames:
                    ws = wb[sn]
                    for r in range(1, ws.max_row + 1):
                        for c in range(1, ws.max_column + 1):
                            v = ws.cell(r, c).value
                            if isinstance(v, str):
                                self.assertNotIn("风神骑手账单!$4:$4", v, f"{city} {sn}!R{r}C{c} still refs $4:$4")
                wb.close()

    def test_all_11_cities_shared_sheet_names_and_headers_unified(self) -> None:
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        for city in all_cities:
            tpl = ROOT_DIR / "system_templates" / "fulltime" / f"{city}-全职template.xlsx"
            if not tpl.is_file():
                continue
            spec = inspect_fulltime_template(tpl, city=city)
            sf = next((s for s in spec.summary_sheets if s.role == "safety_fund"), None)
            self.assertIsNotNone(sf)
            assert sf is not None
            self.assertEqual(sf.name, "安全基金", f"{city} safety_fund sheet name should be 安全基金")
            pt = spec.source_by_role("parttime_paid")
            self.assertIsNotNone(pt)
            assert pt is not None
            self.assertEqual(pt.name, "兼职已发", f"{city} parttime_paid sheet name should be 兼职已发")
            inv = spec.source_by_role("invitation_records")
            if inv is not None:
                self.assertEqual(inv.name, "线上内推", f"{city} invitation_records sheet name should be 线上内推")
            for s in spec.summary_sheets:
                if s.role == "external_order_reward":
                    continue
                for h in s.headers:
                    h_s = str(h or "")
                    self.assertNotIn("非峰卡", h_s, f"{city} {s.name} still has typo 非峰卡: {h_s}")
                    self.assertNotIn(h_s.strip(), ("调整帐", "调整项", "云优绑定", "商翼绑定"), f"{city} {s.name} header not unified: {h_s}")


if __name__ == "__main__":
    unittest.main()
