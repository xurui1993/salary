"""Unit tests for full-time payroll template inspection, calculation engine, and queue storage."""
import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

import openpyxl
from openpyxl.worksheet.formula import ArrayFormula
import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from delivery_store import DeliveryStore
from fulltime_processor import (
    _coerce_source_dataframe_types,
    _filter_attendance_detail,
    _read_problem_workbook,
    _update_month_anchor_cells,
    _write_dataframe_to_sheet,
    _write_summary_roster_to_sheet,
    build_full_staff_roster,
    compute_delivery_metrics,
    filter_all_city_send_with_distance,
    merge_cross_station_attendance,
    run_fulltime_calculation,
)
from fulltime_queue import fulltime_category_dir
from fulltime_template_spec import SheetSpec, inspect_fulltime_template


class TestFulltimePayroll(unittest.TestCase):
    def test_builtin_templates_spec_detection(self):
        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        for city in all_cities:
            expect_all_city = city == "三亚"
            tpl = ft_dir / f"{city}-全职template.xlsx"
            self.assertTrue(tpl.is_file(), f"missing builtin template: {tpl}")
            spec = inspect_fulltime_template(tpl, city=city)
            self.assertEqual(spec.uses_all_city_send, expect_all_city, f"{city} uses_all_city_send mismatch")
            self.assertIn("rider_monthly", spec.required_datasets)
            self.assertIn("lcmdr_archive", spec.required_datasets)
            self.assertIn("lcmdr_exit", spec.required_datasets)
            self.assertIn("lcmdr_leave", spec.required_datasets)
            self.assertIn("lcmdr_type_change", spec.required_datasets)
            self.assertGreaterEqual(len(spec.source_sheets), 5, f"{city} source sheets too few")
            self.assertGreaterEqual(len(spec.summary_sheets), 5, f"{city} summary sheets too few")
            if expect_all_city:
                self.assertIn("delivery_waybill", spec.required_datasets)

    def test_full_staff_roster_excludes_zero_bill_orders(self):
        bill_df = pd.DataFrame([
            {"骑手所属站点名称": "站点A", "骑手ID": "1001", "骑手姓名": "张三", "排班内单量": 120, "排班外单量": 10},
            {"骑手所属站点名称": "站点A", "骑手ID": "1002", "骑手姓名": "李四", "排班内单量": 0, "排班外单量": 0},
            {"骑手所属站点名称": "站点A", "骑手ID": "1003", "骑手姓名": "王五", "排班内单量": 0, "排班外单量": 0},
        ])
        delivery_df = pd.DataFrame([
            {"团队名称": "站点B", "骑手ID": "1001", "骑手名称": "张三", "详情": "完成单"},
            {"团队名称": "站点A", "骑手ID": "1003", "骑手名称": "王五", "详情": "完成单"},
            {"团队名称": "站点C_取分离", "骑手ID": "1001", "骑手名称": "张三", "详情": "完成单"},
        ])
        lo_status = {"1001": {"employment_type": "全职", "work_status": "在职", "leave_info": "", "change_info": ""}}
        roster, stats = build_full_staff_roster(bill_df, delivery_df, lo_status, exclude_separation=True)
        rids = {r["rider_id"] for r in roster}
        # 1002 风神账单 0 单且配送单无单量 -> 排除；1003 风神账单 0 单但配送单有完成单 -> 保留
        self.assertEqual(rids, {"1001", "1003"})
        self.assertEqual(stats["excluded_zero_bill_riders"], 1)
        teams = {r["team"] for r in roster}
        self.assertEqual(teams, {"站点A", "站点B"})

    def test_full_staff_roster_excludes_zero_order_station_row_for_cross_station_rider(self):
        bill_df = pd.DataFrame([
            {"骑手所属站点名称": "泉州麻豆人-鞋都站_新专送", "骑手ID": "1095665079", "骑手姓名": "王东", "总单量": 417},
            {"骑手所属站点名称": "泉州麻豆人-中骏站_新专送", "骑手ID": "1095665079", "骑手姓名": "王东", "总单量": 0},
        ])
        roster, stats = build_full_staff_roster(bill_df, pd.DataFrame(), {}, exclude_separation=True)
        self.assertEqual(len(roster), 1)
        self.assertEqual(roster[0]["team"], "泉州麻豆人-鞋都站_新专送")
        self.assertEqual(stats["excluded_zero_station_rows"], 1)

    def test_problem_workbook_normalizes_all_sheets(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "problem.xlsx"
            with pd.ExcelWriter(p, engine="openpyxl") as writer:
                pd.DataFrame([{"团队名称": "总计"}]).to_excel(writer, sheet_name="剔除看板", index=False)
                pd.DataFrame([{
                    "日期": dt.datetime(2026, 11, 4),
                    "运单号": "5483905006385412885",
                    "骑手id": "1142536028",
                    "配送员姓名": "黄鹏",
                    "团队名称": "东海站",
                    "违规类型": "送达不通知",
                    "违规原因": "详细描述",
                }]).to_excel(writer, sheet_name="差评", index=False)
                pd.DataFrame([{
                    "日期": dt.datetime(2026, 11, 6),
                    "运单号": "5628039537767856500",
                    "骑手id": "1016126549",
                    "配送员姓名": "魏进兴",
                    "团队名称": "中骏站",
                    "违规类型": "违规取消",
                    "违规原因": "骑士虚假报备",
                }]).to_excel(writer, sheet_name="物流责", index=False)
                pd.DataFrame([{
                    "运单完成时间": dt.datetime(2026, 11, 7, 22, 46, 43),
                    "运单id": "5628050324399110524",
                    "骑手id": "1076935414",
                    "骑手名称": "陈诗航",
                    "站点名称": "鞋都站",
                    "超平台期望送达时长": "00:06:24",
                }]).to_excel(writer, sheet_name="不准时单", index=False)
            df = _read_problem_workbook(p)
            self.assertEqual(len(df), 3)
            self.assertEqual(list(df["类型"]), ["差评", "物流责", "不准时单"])
            self.assertEqual(df.loc[0, "事件原因"], "送达不通知")
            self.assertEqual(df.loc[1, "事件原因"], "骑士虚假报备")
            self.assertEqual(df.loc[2, "团队名称"], "鞋都站")
            self.assertEqual(df.loc[2, "配送员姓名"], "陈诗航")
            self.assertEqual(df.loc[2, "运单号"], "5628050324399110524")
            self.assertEqual(df.loc[2, "事件原因"], "超平台T6分钟24秒")

    def test_attendance_filter_and_duplicate_header_and_type_coercion(self):
        att_df = pd.DataFrame([
            {"站点ID": "917582609", "站点名称": "鞋都站", "骑手ID": "246419508", "考勤日期": "2026-11-27", "时段": "全天", "是否排班": "排班", "是否达成": "达成", "有效在线时长": "09小时29分钟", "有效在线时长.1": "9.48"},
            {"站点ID": "917582609", "站点名称": "鞋都站", "骑手ID": "246419508", "考勤日期": "2026-11-27", "时段": "午高峰", "是否排班": "排班", "是否达成": "达成", "有效在线时长": "02小时00分钟", "有效在线时长.1": "2.0"},
            {"站点ID": "917582609", "站点名称": "鞋都站", "骑手ID": "246419508", "考勤日期": "2026-11-28", "时段": "全天", "是否排班": "排班", "是否达成": "未达成", "有效在线时长": "03小时00分钟", "有效在线时长.1": "3.0"},
        ])
        filtered, raw_cnt = _filter_attendance_detail(att_df)
        self.assertEqual(raw_cnt, 3)
        self.assertEqual(len(filtered), 1)
        coerced = _coerce_source_dataframe_types("attendance_detail", filtered)
        self.assertEqual(coerced.loc[0, "骑手ID"], 246419508)
        self.assertEqual(coerced.loc[0, "考勤日期"], dt.date(2026, 11, 27))
        self.assertAlmostEqual(float(coerced.loc[0, "有效在线时长.1"]), 9.48, places=2)

        det_df = _coerce_source_dataframe_types("rider_detail_curr", pd.DataFrame([{
            "日期": "2026/11/1", "骑手ID": "190983387", "有效在线时长": "11:53'51''", "午高峰有效在线时长": "2:0'0''", "有效完成单": "50",
        }]))
        self.assertEqual(det_df.loc[0, "日期"], dt.date(2026, 11, 1))
        self.assertEqual(det_df.loc[0, "骑手ID"], 190983387)
        self.assertAlmostEqual(float(det_df.loc[0, "有效在线时长"]), 11.897, places=3)
        self.assertAlmostEqual(float(det_df.loc[0, "午高峰有效在线时长"]), 2.0, places=3)
        self.assertEqual(det_df.loc[0, "有效完成单"], 50)

        wb = openpyxl.Workbook()
        ws = wb.active
        headers = ["站点名称", "骑手ID", "有效在线时长", "有效在线时长"]
        for c, h in enumerate(headers, 1):
            ws.cell(row=1, column=c, value=h)
        spec = SheetSpec(name=ws.title, kind="source", role="attendance_detail", header_row=1, data_start_row=2, headers=headers)
        _write_dataframe_to_sheet(ws, spec, coerced)
        self.assertEqual(ws["C2"].value, "09小时29分钟")
        self.assertAlmostEqual(float(ws["D2"].value), 9.48, places=2)

    def test_array_formula_and_summary_city_site_id_columns(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        headers = ["城市", "站点", "ID", "骑手", "提成"]
        for c, h in enumerate(headers, 1):
            ws.cell(row=2, column=c, value=h)
        ws["E3"] = ArrayFormula(ref="E3", text='=IF(SUM(COUNTIFS(C3,{"1","2"})),10,0)')
        spec = SheetSpec(name=ws.title, kind="summary", role="bill_adjustment", header_row=2, data_start_row=3, headers=headers)
        roster = [
            {"team": "三亚站", "rider_id": "1001", "rider_name": "张三"},
            {"team": "三亚站", "rider_id": "1002", "rider_name": "李四"},
        ]
        cnt = _write_summary_roster_to_sheet(ws, spec, roster, city="三亚")
        self.assertEqual(cnt, 2)
        self.assertEqual(ws["A3"].value, "三亚")
        self.assertEqual(ws["B3"].value, "三亚站")
        self.assertEqual(ws["C3"].value, 1001)
        self.assertEqual(ws["D3"].value, "张三")
        self.assertIsInstance(ws["E4"].value, ArrayFormula)
        self.assertEqual(ws["E4"].value.ref, "E4")
        self.assertIn("C4", ws["E4"].value.text)

    def test_builtin_templates_cleaned_and_free_of_deprecated_sheets_and_filters(self):
        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"
        deprecated_qz = {
            "鞋都排班内外单量明细11.27-11.30",
            "鞋都骑手详情11.27-11.30",
            "全勤分摊表",
            "提成分摊表",
            "骑手出勤",
        }
        for city in ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关"):
            wb = openpyxl.load_workbook(ft_dir / f"{city}-全职template.xlsx", data_only=False)
            try:
                for sn in wb.sheetnames:
                    ws = wb[sn]
                    self.assertFalse(ws.auto_filter and ws.auto_filter.ref, f"{city}:{sn} still has auto_filter")
                    self.assertEqual(sum(1 for rd in ws.row_dimensions.values() if rd.hidden), 0, f"{city}:{sn} has hidden rows")
                    self.assertEqual(sum(1 for cd in ws.column_dimensions.values() if cd.hidden), 0, f"{city}:{sn} has hidden cols")
                    for row in ws.iter_rows():
                        for c in row:
                            v = c.value
                            txt = v.text if isinstance(v, ArrayFormula) else (v if isinstance(v, str) and v.startswith("=") else None)
                            if txt:
                                self.assertNotIn("#REF!", txt, f"{city}:{sn}!{c.coordinate} has #REF!")
                if city == "泉州":
                    self.assertTrue(deprecated_qz.isdisjoint(set(wb.sheetnames)))
                    self.assertIn("泉州签字版2605执行", wb.sheetnames)
                    self.assertEqual(wb["泉州签字版2605执行"].sheet_state, "hidden")
                    basic_hdrs = [str(wb["基本提成"].cell(1, c).value or "").strip() for c in range(1, wb["基本提成"].max_column + 1)]
                    self.assertNotIn("麻豆人提成分摊", basic_hdrs)
                    self.assertEqual(wb["基本提成"]["Q2"].value, "=SUM(N2,O2,P2)")
                    self.assertEqual(wb["基本提成"]["L2"].value, "=SUM(J2:K2)")
                    sub_hdrs = [str(wb["所有补贴"].cell(1, c).value or "").strip() for c in range(1, wb["所有补贴"].max_column + 1)]
                    for removed_col in ("麻豆人总出勤天", "紫椴总出勤天", "麻豆人分摊占比", "紫椴分摊占比", "麻豆人全勤奖分摊", "紫椴全勤奖分摊"):
                        self.assertNotIn(removed_col, sub_hdrs)
                    self.assertEqual(wb["所有补贴"]["N2"].value, '=IF(L2="是",0,SUM(D2:K2))')
                    self.assertEqual(wb["所有补贴"]["R2"].value, "=SUM(D2:K2)")
                    self.assertEqual(wb["所有补贴"]["U2"].value, "=SUMIFS(有效出勤天!R:R,有效出勤天!B:B,B2,有效出勤天!F:F,A2)")
                elif city == "三亚":
                    self.assertEqual(wb["基本提成"]["F2"].value, "=SUM(D2:E2)")
                elif city in ("上海", "北京"):
                    self.assertNotIn("配送单", wb.sheetnames)
                    self.assertIsNone(wb["安全基金"]["D2"].value)
                elif city == "天津":
                    self.assertNotIn("风神账单1214", wb.sheetnames)
                    self.assertIsNone(wb["安全基金"]["D2"].value)
                elif city == "深圳":
                    self.assertNotIn("1214线上账单", wb.sheetnames)
            finally:
                wb.close()

    def test_update_month_anchor_cells_updates_dates_and_analysis_title(self):
        wb = openpyxl.Workbook()
        ws_sf = wb.active
        ws_sf.title = "安全基金"
        ws_sf["K1"] = dt.datetime(2026, 11, 30, 0, 0)
        ws_sf["L1"] = dt.date(2026, 11, 1)
        ws_sf["A1"] = "11月出勤天"  # 表头文字不应被改动，确保 MATCH 安全

        ws_an = wb.create_sheet("分析")
        ws_an["A1"] = "2026年11月麻豆人专送骑手配送所得分析表"
        ws_an["AW1"] = 46356  # Excel 序列日期 2026-11-30

        updated = _update_month_anchor_cells(wb, "2026-12")
        self.assertEqual(updated, 4)
        self.assertEqual(ws_sf["K1"].value, dt.datetime(2026, 12, 31, 0, 0))
        self.assertEqual(ws_sf["L1"].value, dt.date(2026, 12, 1))
        self.assertEqual(ws_sf["A1"].value, "11月出勤天")
        self.assertEqual(ws_an["A1"].value, "2026年12月麻豆人专送骑手配送所得分析表")
        self.assertEqual(ws_an["AW1"].value, 46387)  # 2026-12-31

    def test_delivery_metrics_populates_basic_commission_and_safety_fund(self):
        delivery_df = pd.DataFrame([
            # 骑手 1001 在主站A 跑2天共3单（其中1单不准时），在辅站B 跑1天共1单（且与主站不同日期 -> 总出勤3天归主站A）
            {"账单时间": "2026-11-01 10:00:00", "团队名称": "主站A", "骑手ID": "1001", "详情": "普通完成单", "运单号": "WB01"},
            {"账单时间": "2026-11-01 12:00:00", "团队名称": "主站A", "骑手ID": "1001", "详情": "普通完成单", "运单号": "WB02"},
            {"账单时间": "2026-11-02 11:00:00", "团队名称": "主站A", "骑手ID": "1001", "详情": "普通完成单", "运单号": "WB03"},
            {"账单时间": "2026-11-02 11:00:00", "团队名称": "主站A", "骑手ID": "1001", "详情": "普通完成单", "运单号": "WB03"},  # 重复运单去重
            {"账单时间": "2026-11-02 13:00:00", "团队名称": "主站A", "骑手ID": "1001", "详情": "取消单补贴", "运单号": "WB04"},  # 非完成单忽略
            {"账单时间": "2026-11-03 09:00:00", "团队名称": "辅站B", "骑手ID": "1001", "详情": "普通完成单", "运单号": "WB05"},
        ])
        problem_df = pd.DataFrame([
            {"类型": "不准时单", "运单号": "WB02"},
            {"类型": "差评", "运单号": "WB01"},
        ])
        metrics = compute_delivery_metrics(delivery_df, problem_df)
        self.assertTrue(metrics["has_data"])
        self.assertEqual(metrics["orders_by_team_rider"][("主站A", "1001")], (2, 1))
        self.assertEqual(metrics["orders_by_team_rider"][("辅站B", "1001")], (1, 0))
        # A-2 口径：安全基金 11月出勤天按骑手在各站点的实际跑单天数分别统计（主站A 2天，辅站B 1天）
        self.assertEqual(metrics["attendance_by_team_rider"][("主站A", "1001")], 2)
        self.assertEqual(metrics["attendance_by_team_rider"][("辅站B", "1001")], 1)

        # 端到端验证泉州模板回填「基本提成 J/K/L」与「安全基金 F」
        tpl = PROJECT_ROOT / "system_templates" / "fulltime" / "泉州-全职template.xlsx"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bill_csv = tmp_dir / "bill.csv"
            deliv_csv = tmp_dir / "delivery.csv"
            prob_csv = tmp_dir / "problem.csv"
            pd.DataFrame([
                {"账单ID": "B1", "骑手ID": "1001", "骑手姓名": "张三", "骑手所属站点名称": "主站A", "总单量": 3},
                {"账单ID": "B2", "骑手ID": "1001", "骑手姓名": "张三", "骑手所属站点名称": "辅站B", "总单量": 1},
            ]).to_csv(bill_csv, index=False, encoding="utf-8-sig")
            delivery_df.to_csv(deliv_csv, index=False, encoding="utf-8-sig")
            problem_df.to_csv(prob_csv, index=False, encoding="utf-8-sig")

            res = run_fulltime_calculation(
                city="泉州",
                month="2026-11",
                template_path=tpl,
                source_files={"rider_monthly": [bill_csv], "delivery_fee": [deliv_csv], "problem": [prob_csv]},
                output_dir=tmp_dir / "out",
            )
            wb = openpyxl.load_workbook(res["out_file"], data_only=False)
            try:
                ws_b = wb["基本提成"]
                ws_f = wb["安全基金"]
                # 按 (team, rid) 排序：row 2 = 主站A, row 3 = 辅站B
                rows_b = {ws_b.cell(r, 1).value: (ws_b.cell(r, 10).value, ws_b.cell(r, 11).value, ws_b.cell(r, 12).value) for r in (2, 3)}
                self.assertEqual(rows_b["主站A"], (2, 1, "=SUM(J2:K2)"))
                self.assertEqual(rows_b["辅站B"], (1, 0, "=SUM(J3:K3)"))
                rows_f = {ws_f.cell(r, 1).value: ws_f.cell(r, 6).value for r in (2, 3)}
                self.assertEqual(rows_f["主站A"], 2)
                self.assertEqual(rows_f["辅站B"], 1)
            finally:
                wb.close()

            # 缺配送费时留空并输出 WARNING 日志
            logs = []
            res_no_deliv = run_fulltime_calculation(
                city="泉州",
                month="2026-11",
                template_path=tpl,
                source_files={"rider_monthly": [bill_csv]},
                output_dir=tmp_dir / "out2",
                log_cb=lambda m, lvl: logs.append((lvl, m)),
            )
            self.assertTrue(any(lvl == "WARNING" and "配送费" in m for lvl, m in logs))
            wb2 = openpyxl.load_workbook(res_no_deliv["out_file"], data_only=False)
            try:
                self.assertIsNone(wb2["基本提成"]["J2"].value)
                self.assertIsNone(wb2["安全基金"]["F2"].value)
            finally:
                wb2.close()

    def test_cross_station_attendance_merges_into_main_station(self):
        detail_df = pd.DataFrame([
            {"日期": "2026-11-01", "骑手ID": "2001", "骑手姓名": "王五", "团队名称": "主站", "有效在线时长": 5.5, "有效完成单": 20},
            {"日期": "2026-11-01", "骑手ID": "2001", "骑手姓名": "王五", "团队名称": "副站", "有效在线时长": 3.0, "有效完成单": 8},
            {"日期": "2026-11-02", "骑手ID": "2001", "骑手姓名": "王五", "团队名称": "主站", "有效在线时长": 8.0, "有效完成单": 30},
            {"日期": "2026-11-03", "骑手ID": "2001", "骑手姓名": "王五", "团队名称": "副站", "有效在线时长": 7.0, "有效完成单": 10},
        ])
        merged, stats = merge_cross_station_attendance(detail_df)
        self.assertEqual(stats["cross_riders"], 1)
        self.assertEqual(stats["merged_cross_days"], 2)
        self.assertEqual(len(merged), 3)
        day1 = merged[merged["日期"] == "2026-11-01"].iloc[0]
        self.assertEqual(day1["团队名称"], "主站")
        self.assertAlmostEqual(float(day1["有效在线时长"]), 8.5, places=3)
        self.assertEqual(int(day1["有效完成单"]), 28)
        day3 = merged[merged["日期"] == "2026-11-03"].iloc[0]
        self.assertEqual(day3["团队名称"], "主站")

    def test_sanya_all_city_send_filter_and_distance_backfill(self):
        delivery_df = pd.DataFrame([
            {"运单号": "WB001", "标品": "全城送", "团队名称": "三亚站", "骑手ID": "3001"},
            {"运单号": "WB002", "标品": "专送", "团队名称": "三亚站", "骑手ID": "3001"},
            {"运单号": "WB003", "标品": "全城送-夜宵", "团队名称": "三亚站", "骑手ID": "3002"},
        ])
        waybill_df = pd.DataFrame([
            {"运单号": "WB001", "配送距离(米)": 4500},
            {"运单号": "WB003", "配送距离(米)": 1200},
        ])
        filtered, stats = filter_all_city_send_with_distance(delivery_df, waybill_df)
        self.assertEqual(stats["total_delivery"], 3)
        self.assertEqual(stats["all_city_send_rows"], 2)
        self.assertEqual(stats["distance_matched"], 2)
        self.assertEqual(list(filtered["运单号"]), ["WB001", "WB003"])
        self.assertEqual(list(filtered["全城送距离(km)"]), [4.5, 1.2])

    def test_end_to_end_calculation_preserves_formulas_and_publishes_to_category_dir(self):
        tpl = PROJECT_ROOT / "system_templates" / "fulltime" / "韶关-全职template.xlsx"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bill_csv = tmp_dir / "bill.csv"
            pd.DataFrame([
                {"账单ID": "B1", "骑手ID": "9001", "骑手姓名": "甲", "骑手所属站点名称": "韶关站", "排班内单量": 100, "排班外单量": 5},
                {"账单ID": "B2", "骑手ID": "9002", "骑手姓名": "乙", "骑手所属站点名称": "韶关站", "排班内单量": 80, "排班外单量": 0},
                {"账单ID": "B3", "骑手ID": "9003", "骑手姓名": "零单", "骑手所属站点名称": "韶关站", "排班内单量": 0, "排班外单量": 0},
            ]).to_csv(bill_csv, index=False, encoding="utf-8-sig")

            out_dir = tmp_dir / "stage"
            res = run_fulltime_calculation(
                city="韶关",
                month="2026-11",
                template_path=tpl,
                source_files={"rider_monthly": [bill_csv]},
                output_dir=out_dir,
            )
            out_path = Path(res["out_file"])
            self.assertTrue(out_path.is_file())
            self.assertEqual(res["stats"]["riders"], 2)
            self.assertEqual(res["stats"]["excluded_zero_bill_riders"], 1)

            wb = openpyxl.load_workbook(out_path, data_only=False)
            try:
                ws_basic = wb["基本提成"]
                # 第2、3行分别为 9001 和 9002，且右侧内置公式已完整平移保留
                self.assertEqual(str(ws_basic["B2"].value), "9001")
                self.assertEqual(str(ws_basic["B3"].value), "9002")
                self.assertTrue(str(ws_basic["D2"].value or "").startswith("="))
                self.assertTrue(str(ws_basic["D3"].value or "").startswith("="))
                self.assertIn("3", str(ws_basic["D3"].value))
            finally:
                wb.close()

            store = DeliveryStore(tmp_dir / "deliveries.sqlite3", tmp_dir / "outputs")
            cat_dir = fulltime_category_dir("韶关", "2026-11", store=store)
            self.assertEqual(cat_dir.parts[-4:], ("全职核算", "淘宝闪购", "韶关", "2026-11"))
            dest = store.publish(
                "fulltime:w:1",
                "2026-12-19T23:59:00+08:00",
                "全职核算_韶关_2026-11",
                [{"run_id": "fulltime:w:1", "id": "fulltime_payroll", "path": str(out_path), "name": out_path.name}],
                include_manifest=False,
                shared_folder=cat_dir,
            )
            self.assertEqual(dest, cat_dir)
            self.assertTrue((cat_dir / out_path.name).is_file())


if __name__ == "__main__":
    unittest.main()
