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
                # 三亚不再单独生成/拉取 delivery_waybill（全城送）文件，直接从全量运单回填距离
                self.assertNotIn("delivery_waybill", spec.required_datasets)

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
        ws_sf["A1"] = "11月出勤天"  # 跨月全表同步刷新为目标月份表头，保持 MATCH 一致

        ws_an = wb.create_sheet("分析")
        ws_an["A1"] = "2026年11月麻豆人专送骑手配送所得分析表"
        ws_an["AW1"] = 46356  # Excel 序列日期 2026-11-30

        updated = _update_month_anchor_cells(wb, "2026-12")
        self.assertEqual(updated, 5)
        self.assertEqual(ws_sf["K1"].value, dt.datetime(2026, 12, 31, 0, 0))
        self.assertEqual(ws_sf["L1"].value, dt.date(2026, 12, 1))
        self.assertEqual(ws_sf["A1"].value, "12月出勤天")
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

    def test_all_11_templates_have_analysis_sheet_and_unified_styles(self):
        from fulltime_analysis import PROTECTED_HEADER_SHEETS, RULE_PROTECTED_SHEETS, TWO_ROW_SUMMARY_SHEETS

        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        for city in all_cities:
            wb = openpyxl.load_workbook(ft_dir / f"{city}-全职template.xlsx", data_only=False)
            try:
                self.assertEqual(wb.sheetnames[0], "分析", f"{city} first sheet should be 分析")
                self.assertNotIn("分析表", wb.sheetnames, f"{city} should unify 分析表 -> 分析")
                ws_an = wb["分析"]
                self.assertEqual(ws_an.freeze_panes, "B4", f"{city} 分析 freeze_panes")
                self.assertEqual(ws_an.max_column, 51, f"{city} 分析 should have 51 columns (A..AY)")
                self.assertIsInstance(ws_an["AW1"].value, int, f"{city} 分析 AW1 month-end serial")
                self.assertEqual(ws_an.cell(ws_an.max_row, 1).value, "汇总", f"{city} 分析 last row should be 汇总")

                # 配送所得表必须具备 骑手日薪 或 日均 列，且保留财务原表表头自动换行设置
                ws_ds = wb["配送所得表"]
                ds_r2 = [str(ws_ds.cell(2, c).value or "").strip() for c in range(1, ws_ds.max_column + 1)]
                self.assertTrue(any("骑手日薪" in h or h == "日均" for h in ds_r2), f"{city} missing 骑手日薪/日均")
                ds_wrap_cnt = sum(
                    1
                    for c in range(1, ws_ds.max_column + 1)
                    if ws_ds.cell(2, c).alignment and ws_ds.cell(2, c).alignment.wrap_text
                )
                self.assertGreaterEqual(ds_wrap_cnt, 30, f"{city} 配送所得表 should preserve finance wrap_text headers")

                for sn in wb.sheetnames:
                    ws = wb[sn]
                    if sn in ("分析", "泉州签字版2605执行") or ws.sheet_state != "visible":
                        continue
                    if sn in TWO_ROW_SUMMARY_SHEETS:
                        self.assertEqual(ws.freeze_panes, "A3", f"{city}:{sn} freeze_panes")
                    else:
                        self.assertEqual(ws.freeze_panes, "A2", f"{city}:{sn} freeze_panes")

                    # 第 1 行美化色校验（非核心 6 表与规则表一律 #F8CBAD）
                    if sn not in PROTECTED_HEADER_SHEETS and sn not in RULE_PROTECTED_SHEETS:
                        c1 = ws.cell(1, 1)
                        self.assertEqual(c1.fill.fill_type, "solid", f"{city}:{sn} row1 should have solid fill")
                        self.assertEqual(c1.fill.start_color.rgb, "FFF8CBAD", f"{city}:{sn} row1 fill color")

                    # 字体大小/样式/居中校验（完整保留模板原有 wrap_text 不做改动）
                    hr = 2 if sn in TWO_ROW_SUMMARY_SHEETS else 1
                    dr = hr + 1
                    c_hdr = ws.cell(hr, 1)
                    self.assertEqual(c_hdr.font.name, "微软雅黑", f"{city}:{sn} hdr font")
                    self.assertEqual(c_hdr.font.size, 10, f"{city}:{sn} hdr font size")
                    self.assertEqual(c_hdr.alignment.horizontal, "center", f"{city}:{sn} hdr align h")
                    self.assertEqual(c_hdr.alignment.vertical, "center", f"{city}:{sn} hdr align v")
                    if ws.max_row >= dr:
                        for col_i in range(1, min(ws.max_column, 30) + 1):
                            dc = ws.cell(dr, col_i)
                            if dc.value is not None:
                                self.assertEqual(dc.font.name, "微软雅黑", f"{city}:{sn} data font")
                                self.assertEqual(dc.font.size, 10, f"{city}:{sn} data size")
                                self.assertEqual(dc.alignment.horizontal, "center", f"{city}:{sn} data align h")
            finally:
                wb.close()

    def test_unify_layout_preserves_heights_wrap_text_and_locks_wrapped_column_widths(self):
        from openpyxl.styles import Alignment
        from fulltime_analysis import unify_fulltime_workbook_styles

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "配送所得表"
        ws.row_dimensions[1].height = 27.0
        ws.row_dimensions[2].height = 33.0
        ws.row_dimensions[3].height = None

        # Col A: wrapped header with finance width 11.2 -> must stay locked at 11.2
        ws.cell(2, 1, "11月线上排班内单量").alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.cell(3, 1, "=SUM(B3:B3)").alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions["A"].width = 11.2

        # Col B: non-wrapped short data col -> compact auto-fit (< 7.5, not bloated to 8.5+)
        ws.cell(2, 2, "是否").alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        ws.cell(3, 2, "是").alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        ws.column_dimensions["B"].width = 18.0

        # Col C: non-wrapped formula col with template width 14.0 -> max(14.0, compact_hdr)
        ws.cell(2, 3, "实发").alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        ws.cell(3, 3, "=A3*2").alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
        ws.column_dimensions["C"].width = 14.0

        unify_fulltime_workbook_styles(wb)

        # Row heights completely untouched
        self.assertEqual(ws.row_dimensions[1].height, 27.0)
        self.assertEqual(ws.row_dimensions[2].height, 33.0)
        self.assertIsNone(ws.row_dimensions[3].height)

        # Wrap text preserved on both header and data row
        self.assertTrue(ws.cell(2, 1).alignment.wrap_text)
        self.assertTrue(ws.cell(3, 1).alignment.wrap_text)
        self.assertFalse(ws.cell(2, 2).alignment.wrap_text)

        # Wrapped col locked to finance width; non-wrapped short col compacted; formula col >= tpl_w
        self.assertEqual(ws.column_dimensions["A"].width, 11.2)
        self.assertLess(ws.column_dimensions["B"].width, 7.0)
        self.assertEqual(ws.column_dimensions["C"].width, 14.0)

    def test_base_unit_price_excludes_fraud_and_uses_amount_for_rtmart(self):
        delivery_df = pd.DataFrame([
            # 非大润发站点：按 基础配送费 求均值，排除欺诈单与非完成单，按运单号去重
            {"账单时间": "2026-11-01", "团队名称": "上海麻豆人-徐汇站_新专送", "骑手ID": "101", "详情": "普通完成单", "运单号": "WB1", "基础配送费": 6.0, "金额": 9.0},
            {"账单时间": "2026-11-01", "团队名称": "上海麻豆人-徐汇站_新专送", "骑手ID": "101", "详情": "普通完成单", "运单号": "WB1", "基础配送费": 6.0, "金额": 9.0},  # 重复去重
            {"账单时间": "2026-11-01", "团队名称": "上海麻豆人-徐汇站_新专送", "骑手ID": "102", "详情": "普通完成单", "运单号": "WB2", "基础配送费": 7.0, "金额": 10.0},
            {"账单时间": "2026-11-01", "团队名称": "上海麻豆人-徐汇站_新专送", "骑手ID": "103", "详情": "普通完成单", "运单号": "WB3", "基础配送费": 20.0, "金额": 20.0},  # 欺诈单剔除
            # 大润发站点：按 金额 列求均值，同样排除欺诈单
            {"账单时间": "2026-11-01", "团队名称": "东莞麻豆人-大润发南城店_新专送", "骑手ID": "201", "详情": "完成单", "运单号": "WB4", "基础配送费": 4.0, "金额": 5.5},
            {"账单时间": "2026-11-01", "团队名称": "东莞麻豆人-大润发南城店_新专送", "骑手ID": "202", "详情": "完成单", "运单号": "WB5", "基础配送费": 4.0, "金额": 6.5},
            {"账单时间": "2026-11-01", "团队名称": "东莞麻豆人-大润发南城店_新专送", "骑手ID": "203", "详情": "完成单", "运单号": "WB6", "基础配送费": 4.0, "金额": 99.0},  # 欺诈单剔除
        ])
        fraud_df = pd.DataFrame([{"运单号": "WB3"}, {"运单号": "WB6"}])
        metrics = compute_delivery_metrics(delivery_df, fraud_df=fraud_df)
        self.assertAlmostEqual(metrics["base_unit_price_by_team"]["上海麻豆人-徐汇站_新专送"], 6.5, places=2)
        self.assertAlmostEqual(metrics["base_unit_price_by_team"]["东莞麻豆人-大润发南城店_新专送"], 6.0, places=2)

    def test_runtime_analysis_dynamic_expansion_and_base_unit_price_writeback(self):
        tpl = PROJECT_ROOT / "system_templates" / "fulltime" / "北京-全职template.xlsx"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bill_csv = tmp_dir / "bill.csv"
            deliv_csv = tmp_dir / "deliv.csv"
            fraud_csv = tmp_dir / "fraud.csv"
            pd.DataFrame([
                {"账单ID": "B1", "骑手ID": "1001", "骑手姓名": "甲", "骑手所属站点名称": "北京站A", "排班内单量": 50, "排班外单量": 5, "骑手有效出勤天": 20},
                {"账单ID": "B2", "骑手ID": "1002", "骑手姓名": "乙", "骑手所属站点名称": "北京大润发站B", "排班内单量": 40, "排班外单量": 0, "骑手有效出勤天": 15},
            ]).to_csv(bill_csv, index=False, encoding="utf-8-sig")
            pd.DataFrame([
                {"账单时间": "2026-12-01", "团队名称": "北京站A", "骑手ID": "1001", "详情": "完成单", "运单号": "W1", "基础配送费": 5.2, "金额": 8.0},
                {"账单时间": "2026-12-01", "团队名称": "北京站A", "骑手ID": "1001", "详情": "完成单", "运单号": "W2", "基础配送费": 5.6, "金额": 8.0},
                {"账单时间": "2026-12-01", "团队名称": "北京大润发站B", "骑手ID": "1002", "详情": "完成单", "运单号": "W3", "基础配送费": 3.0, "金额": 6.4},
                {"账单时间": "2026-12-01", "团队名称": "北京大润发站B", "骑手ID": "1002", "详情": "完成单", "运单号": "W4", "基础配送费": 3.0, "金额": 99.0},
            ]).to_csv(deliv_csv, index=False, encoding="utf-8-sig")
            pd.DataFrame([{"运单号": "W4"}]).to_csv(fraud_csv, index=False, encoding="utf-8-sig")

            res = run_fulltime_calculation(
                city="北京",
                month="2026-12",
                template_path=tpl,
                source_files={"rider_monthly": [bill_csv], "delivery_fee": [deliv_csv], "fraud": [fraud_csv]},
                output_dir=tmp_dir / "out",
                date_suffix="1227",
            )
            wb = openpyxl.load_workbook(res["out_file"], data_only=False)
            try:
                ws_an = wb["分析"]
                self.assertEqual(ws_an["A1"].value, "2026年12月麻豆人专送骑手配送所得分析表")
                self.assertEqual(ws_an["AW1"].value, 46387)
                # Row 4 & 5: 北京站A (5.4), 北京大润发站B (6.4), Row 6: 汇总
                teams_written = {ws_an.cell(r, 1).value: ws_an.cell(r, 21).value for r in (4, 5)}
                self.assertAlmostEqual(teams_written["北京站A"], 5.4, places=2)
                self.assertAlmostEqual(teams_written["北京大润发站B"], 6.4, places=2)
                self.assertEqual(ws_an["A6"].value, "汇总")
                self.assertEqual(ws_an["B6"].value, "=SUM(B4:B5)")
                self.assertIn("风神骑手账单1227!", str(ws_an["AK4"].value))
                self.assertEqual(wb["配送所得表"].freeze_panes, "A3")
                self.assertEqual(wb["基本提成"].freeze_panes, "A2")
                self.assertEqual(wb["风神骑手账单1227"].cell(1, 1).fill.start_color.rgb, "FFF8CBAD")
            finally:
                wb.close()

    def test_p0_1_p0_3_p0_6_and_p1_5_automations(self):
        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"

        # P0-1: 天津 新人奖骑手详情 识别为 newcomer_rider_detail 且保留 R/S/T 公式列
        tj_spec = inspect_fulltime_template(ft_dir / "天津-全职template.xlsx", city="天津")
        nc = tj_spec.source_by_role("newcomer_rider_detail")
        self.assertIsNotNone(nc)
        assert nc is not None
        self.assertEqual(nc.name, "新人奖骑手详情")
        for col_idx in (18, 19, 20):
            self.assertIn(col_idx, nc.formula_cols)

        # P0-3 (模板统一): 上海 基本提成!AB1 已改为 兼转全日期
        wb_sh = openpyxl.load_workbook(ft_dir / "上海-全职template.xlsx", read_only=True, data_only=False)
        try:
            self.assertEqual(wb_sh["基本提成"]["AB1"].value, "兼转全日期")
            self.assertEqual(wb_sh["安全基金"]["L1"].value, '=MONTH(K1)=VALUE(LEFT(D1,FIND("月",D1)-1))')
        finally:
            wb_sh.close()

        # P0-6: 东莞/宁波 安全基金 两位数月份公式修复
        for city, cell_ref, dt_ref in (("东莞", "N1", "M1"), ("宁波", "N1", "M1")):
            wb_c = openpyxl.load_workbook(ft_dir / f"{city}-全职template.xlsx", read_only=True, data_only=False)
            try:
                self.assertEqual(wb_c["安全基金"][cell_ref].value, f'=MONTH({dt_ref})=VALUE(LEFT(D1,FIND("月",D1)-1))')
            finally:
                wb_c.close()

        # P0-3 (运行时): 蓝橙兼全职变更日期自动回填至 基本提成 兼转全日期列
        from fulltime_processor import _build_lanorange_status_map
        lo_map = _build_lanorange_status_map(
            {
                "lcmdr_type_change": pd.DataFrame([
                    {"骑手ID": "8801", "变更类型": "兼职转全职", "生效日期": "2026-12-15"},
                ])
            },
            month="2026-12",
        )
        self.assertEqual(lo_map["8801"]["change_date"], "2026-12-15")
        wb_bt = openpyxl.Workbook()
        ws_bt = wb_bt.active
        ws_bt.title = "基本提成"
        ws_bt.append(["团队名称", "骑手ID", "骑手姓名", "兼转全日期"])
        bt_spec = SheetSpec(name="基本提成", kind="summary", role="basic_commission", header_row=1, data_start_row=2, headers=["团队名称", "骑手ID", "骑手姓名", "兼转全日期"])
        _write_summary_roster_to_sheet(
            ws_bt,
            bt_spec,
            [{"team": "上海站", "rider_id": "8801", "rider_name": "张三", "change_date": "2026-12-15"}],
            city="上海",
        )
        self.assertEqual(ws_bt["D2"].value, dt.date(2026, 12, 15))

        # P1-5: 跨月自动重命名含 10月/11月 的子表名并同步重写跨表引用
        wb_m = openpyxl.Workbook()
        ws_main = wb_m.active
        ws_main.title = "配送所得表"
        ws_main["A3"] = "=SUMIFS('11月内推奖励'!M:M,'11月内推奖励'!F:F,C3)+'10月超发扣回'!E2"
        wb_m.create_sheet("11月内推奖励")
        wb_m.create_sheet("10月超发扣回")
        _update_month_anchor_cells(wb_m, "2026-12")
        self.assertIn("12月内推奖励", wb_m.sheetnames)
        self.assertIn("11月超发扣回", wb_m.sheetnames)
        self.assertNotIn("11月内推奖励", wb_m.sheetnames)
        self.assertIn("12月内推奖励!", wb_m["配送所得表"]["A3"].value)
        self.assertIn("11月超发扣回!", wb_m["配送所得表"]["A3"].value)

    def test_p0_2_lanorange_archive_columns_and_severe_defect_fixes(self):
        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")
        required_lo = ("在职状态", "招聘来源", "是否寒暑假工", "骑手类型")
        for city in all_cities:
            wb = openpyxl.load_workbook(ft_dir / f"{city}-全职template.xlsx", data_only=False)
            try:
                # 无 #REF! 损坏名称管理器
                for dn in wb.defined_names.values():
                    self.assertNotIn("#REF!", str(dn.attr_text or ""), f"{city} has #REF! definedName {dn.name}")
                ws_ds = wb["配送所得表"]
                r2 = {str(ws_ds.cell(2, c).value or "").strip() for c in range(1, ws_ds.max_column + 1)}
                for col_name in required_lo:
                    self.assertIn(col_name, r2, f"{city} 配送所得表 missing {col_name}")
                if city == "韶关":
                    self.assertIn("SUMIFS(违规索赔!", str(wb["所有扣款"]["F3"].value or ""))
                    self.assertIn("YEAR($K$1)", str(wb["安全基金"]["E2"].value or ""))
                    self.assertIn("MONTH($K$1)", str(wb["安全基金"]["E2"].value or ""))
                elif city == "深圳":
                    self.assertIn("安全基金!$N$1", str(wb["所有补贴"]["E2"].value or ""))
                elif city == "北京":
                    self.assertIn("基本提成!$AG$1", str(wb["新人保护单价"]["J2"].value or ""))
                    self.assertIn("TRUE,0", str(wb["新人保护单价"]["J2"].value or ""))
            finally:
                wb.close()

        # 台州单格月份整数锚点 AJ1=11 跨月同步刷新为 12
        wb_tz = openpyxl.load_workbook(ft_dir / "台州-全职template.xlsx", data_only=False)
        try:
            self.assertEqual(wb_tz["所有扣款"]["AJ1"].value, 11)
            _update_month_anchor_cells(wb_tz, "2026-12")
            self.assertEqual(wb_tz["所有扣款"]["AJ1"].value, 12)
        finally:
            wb_tz.close()

        # 运行时蓝橙 4 字段 + 蓝橙流程自动回填至 配送所得表
        from fulltime_processor import _build_lanorange_status_map
        lo_map = _build_lanorange_status_map(
            {
                "lcmdr_archive": pd.DataFrame([
                    {"骑手ID": "7701", "在职状态": "在职", "招聘来源": "内推", "是否寒暑假工": "否", "骑手类型": "全职"},
                ]),
                "lcmdr_exit": pd.DataFrame([
                    {"骑手ID": "7701", "离职类型": "正常离职"},
                ]),
            },
            month="2026-12",
        )
        self.assertEqual(lo_map["7701"]["work_status"], "在职")
        self.assertEqual(lo_map["7701"]["recruit_source"], "内推")
        self.assertEqual(lo_map["7701"]["vacation_worker"], "否")
        self.assertEqual(lo_map["7701"]["employment_type"], "全职")

        wb_di = openpyxl.Workbook()
        ws_di = wb_di.active
        ws_di.title = "配送所得表"
        hdrs = ["团队名称", "骑手ID", "骑手姓名", "在职状态", "招聘来源", "是否寒暑假工", "骑手类型", "蓝橙流程"]
        ws_di.append(["基础信息"] * len(hdrs))
        ws_di.append(hdrs)
        di_spec = SheetSpec(name="配送所得表", kind="summary", role="delivery_income", header_row=2, data_start_row=3, headers=hdrs)
        _write_summary_roster_to_sheet(
            ws_di,
            di_spec,
            [{
                "team": "泉州站",
                "rider_id": "7701",
                "rider_name": "李四",
                **lo_map["7701"],
            }],
            city="泉州",
        )
        self.assertEqual(ws_di["D3"].value, "在职")
        self.assertEqual(ws_di["E3"].value, "内推")
        self.assertEqual(ws_di["F3"].value, "否")
        self.assertEqual(ws_di["G3"].value, "全职")
        self.assertEqual(ws_di["H3"].value, "正常离职")

    def test_dynamism_next_month_headers_shenzhen_year_anchors_and_paid_flag(self):
        ft_dir = PROJECT_ROOT / "system_templates" / "fulltime"
        all_cities = ("三亚", "上海", "东莞", "北京", "台州", "天津", "宁波", "广州", "泉州", "深圳", "韶关")

        # 1. 全 11 城 配送所得表 均具备带公式的「是否发放」列
        for city in all_cities:
            wb = openpyxl.load_workbook(ft_dir / f"{city}-全职template.xlsx", read_only=True, data_only=False)
            try:
                ws_ds = wb["配送所得表"]
                r2 = next(ws_ds.iter_rows(min_row=2, max_row=2, max_col=90, values_only=True))
                r3 = next(ws_ds.iter_rows(min_row=3, max_row=3, max_col=90, values_only=True))
                paid_idx = next((i for i, h in enumerate(r2) if str(h or "").strip() == "是否发放"), None)
                self.assertIsNotNone(paid_idx, f"{city} 配送所得表 missing 是否发放")
                v3 = r3[paid_idx]
                txt = v3.text if isinstance(v3, ArrayFormula) else str(v3 or "")
                self.assertTrue(txt.startswith("="), f"{city} 配送所得表 是否发放 should have formula, got {txt!r}")
                if city == "深圳":
                    sf_i2 = str(wb["安全基金"]["I2"].value or "")
                    self.assertIn("YEAR(F2)=YEAR($N$1)", sf_i2)
                    self.assertNotIn("YEAR(F2)=2026", sf_i2)
            finally:
                wb.close()

        # 2. 次月 12月 表头跨月单遍刷新（10->11, 11->12, 12->1）+ 上海/东莞/宁波 MAX/MIN 日期锚点后台动态填入
        wb_dyn = openpyxl.Workbook()
        ws_ds = wb_dyn.active
        ws_ds.title = "配送所得表"
        ws_ds.append(["基础信息", "基础信息", "基础信息"])
        ws_ds.append(["10月备注", "11月总单量", "12月出勤天"])
        ws_sf = wb_dyn.create_sheet("安全基金")
        ws_sf["K1"] = "=MAX(有效出勤天!A:A)"
        ws_sub = wb_dyn.create_sheet("所有补贴")
        ws_sub["V1"] = "=MIN(有效出勤天!A:A)"
        ws_ext = wb_dyn.create_sheet("外单奖励明细")
        ws_ext["R1"] = "=EDATE(MAX(有效出勤天!A:A)+1,-1)"

        _update_month_anchor_cells(wb_dyn, "2026-12")
        self.assertEqual(ws_ds["A2"].value, "11月备注")
        self.assertEqual(ws_ds["B2"].value, "12月总单量")
        self.assertEqual(ws_ds["C2"].value, "1月出勤天")
        self.assertEqual(ws_sf["K1"].value, dt.date(2026, 12, 31))
        self.assertEqual(ws_sub["V1"].value, dt.date(2026, 12, 1))
        self.assertEqual(ws_ext["R1"].value, dt.date(2026, 12, 1))


if __name__ == "__main__":
    unittest.main()
