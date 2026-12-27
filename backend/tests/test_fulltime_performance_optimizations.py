"""Regression tests for full-time payroll throughput & pipelining optimizations."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import openpyxl
from openpyxl.worksheet.formula import ArrayFormula
import pandas as pd

from download_jobs import DownloadManager
from download_service import NATIVE_FORMATTED_DATASETS
from fulltime_audit_backup import (
    export_cleaned_attendance_xlsx,
    export_cleaned_delivery_bill_csv,
)
from fulltime_fast_writer import FAST_SHEET_MIN_ROWS, FulltimeFastSheetWriter
from fulltime_processor import (
    _build_lanorange_status_map,
    _compile_formula_template,
    _norm_station_key,
    _normalize_df_station_parens,
    _write_dataframe_to_sheet,
    compute_delivery_metrics,
)
from fulltime_queue import FulltimePayrollQueue
from fulltime_template_spec import SheetSpec, _classify_source_role


class TestFulltimePerformanceOptimizations(unittest.TestCase):
    def test_platform_lane_splits_fengshen_orders_and_bills(self):
        self.assertEqual(DownloadManager._platform_lane({"datasets": ["problem", "fraud"]}), "fengshen_orders")
        self.assertEqual(
            DownloadManager._platform_lane({"datasets": ["problem", "fraud", "delivery_waybill"]}),
            "fengshen_orders",
        )
        self.assertEqual(
            DownloadManager._platform_lane({"datasets": ["rider_monthly", "delivery_fee", "attendance_detail"]}),
            "fengshen_bills",
        )
        self.assertEqual(
            DownloadManager._platform_lane({"datasets": ["problem", "rider_monthly"]}),
            "fengshen",
        )
        self.assertEqual(
            DownloadManager._platform_lane({"datasets": ["lcmdr_archive", "lcmdr_exit"]}),
            "lanorange_mdr",
        )

    def test_attendance_detail_is_natively_formatted(self):
        self.assertIn("attendance_detail", NATIVE_FORMATTED_DATASETS)

    def test_fast_sheet_writer_preserves_headers_types_and_formulas(self):
        n_rows = FAST_SHEET_MIN_ROWS + 50
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "fast_out.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "配送单"
            ws.append(["骑手ID", "姓名", "日期", "金额", "普通公式", "数组公式"])
            ws.cell(row=2, column=1, value=1001)
            ws.cell(row=2, column=2, value="样例")
            ws.cell(row=2, column=3, value=dt.date(2026, 11, 1))
            ws.cell(row=2, column=4, value=12.5)
            ws.cell(row=2, column=5, value="=D2*2")
            ws.cell(row=2, column=6, value=ArrayFormula("F2", '=IF(D2>0,"有效","无")'))

            spec = SheetSpec(
                name="配送单",
                kind="source",
                role="delivery_fee",
                header_row=1,
                data_start_row=2,
                headers=["骑手ID", "姓名", "日期", "金额", "普通公式", "数组公式"],
            )
            df = pd.DataFrame({
                "骑手ID": list(range(1, n_rows + 1)),
                "姓名": [f"骑手<{i}>&测试" for i in range(1, n_rows + 1)],
                "日期": [dt.date(2026, 11, 1 + (i % 28)) for i in range(n_rows)],
                "金额": [round(i * 1.5, 2) for i in range(1, n_rows + 1)],
            })

            writer = FulltimeFastSheetWriter(scratch_root=Path(td) / "tmp")
            try:
                cnt = _write_dataframe_to_sheet(ws, spec, df, fast_writer=writer)
                self.assertEqual(cnt, n_rows)
                self.assertIn("配送单", writer.staged_sheet_names)
                writer.save_workbook(wb, out_path)
                wb.close()
            finally:
                writer.cleanup()

            check_wb = openpyxl.load_workbook(out_path, read_only=True, data_only=False)
            try:
                cws = check_wb["配送单"]
                rows = list(cws.iter_rows(values_only=True))
                self.assertEqual(len(rows), n_rows + 1)
                self.assertEqual(rows[0], ("骑手ID", "姓名", "日期", "金额", "普通公式", "数组公式"))
                # First data row (row 2)
                self.assertEqual(rows[1][0], 1)
                self.assertEqual(rows[1][1], "骑手<1>&测试")
                self.assertEqual(rows[1][3], 1.5)
                self.assertEqual(rows[1][4], "=D2*2")
                # Last data row (row n_rows + 1)
                last_r = n_rows + 1
                self.assertEqual(rows[-1][0], n_rows)
                self.assertEqual(rows[-1][1], f"骑手<{n_rows}>&测试")
                self.assertEqual(rows[-1][4], f"=D{last_r}*2")
                arr_val = rows[-1][5]
                arr_text = arr_val.text if isinstance(arr_val, ArrayFormula) else str(arr_val)
                self.assertIn(f"D{last_r}>0", arr_text)
            finally:
                check_wb.close()

    def test_retry_task_reuses_existing_ready_materials(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ready_file = root / "bill.xlsx"
            ready_file.write_bytes(b"dummy")
            q = FulltimePayrollQueue(root=root, autostart=False)
            task = {
                "id": "ft_test_retry",
                "wid": "w1",
                "owner": "u1",
                "city": "天津",
                "month": "2026-11",
                "required_datasets": ["rider_monthly", "delivery_fee", "payment_binding"],
                "skip_payment_binding": True,
                "use_cache": True,
                "status": "error",
                "hidden": False,
                "created_ts": 1.0,
                "materials": [
                    {
                        "key": "rider_monthly",
                        "label": "风神账单",
                        "status": "ready",
                        "elapsed_seconds": 8.5,
                        "filename": "bill.xlsx",
                        "detail": "已就绪（1 个文件）",
                        "run_id": "r1",
                        "file_id": "f1",
                        "file_paths": [str(ready_file)],
                    },
                    {
                        "key": "delivery_fee",
                        "label": "配送费",
                        "status": "error",
                        "elapsed_seconds": 12.0,
                        "filename": "",
                        "detail": "网络超时",
                    },
                    {
                        "key": "payment_binding",
                        "label": "骑手支付绑定",
                        "status": "skipped",
                        "elapsed_seconds": None,
                        "filename": "",
                        "detail": "已按选项跳过",
                    },
                ],
            }
            q._save(task)
            retried = q.retry_task("w1", "ft_test_retry")
            by_key = {m["key"]: m for m in retried["materials"]}
            self.assertEqual(retried["status"], "queued")
            self.assertEqual(by_key["rider_monthly"]["status"], "ready")
            self.assertEqual(by_key["rider_monthly"]["file_paths"], [str(ready_file)])
            self.assertEqual(by_key["delivery_fee"]["status"], "pending")
            self.assertEqual(by_key["payment_binding"]["status"], "skipped")

            # When use_cache=False (default), retry must NOT reuse old ready materials
            task_nocache = {**task, "id": "ft_test_retry_nocache", "use_cache": False}
            q._save(task_nocache)
            retried_nc = q.retry_task("w1", "ft_test_retry_nocache")
            by_key_nc = {m["key"]: m for m in retried_nc["materials"]}
            self.assertEqual(by_key_nc["rider_monthly"]["status"], "pending")
            self.assertEqual(by_key_nc["delivery_fee"]["status"], "pending")
            self.assertEqual(by_key_nc["payment_binding"]["status"], "skipped")

    def test_a5_role_detection_and_station_parens(self):
        # 韶关同时存在「次月骑手详情」和「11月骑手详情」，11月骑手详情必须归为当月 rider_detail_curr
        all_names = ["风神账单1210", "次月骑手详情", "11月骑手详情"]
        self.assertEqual(_classify_source_role("次月骑手详情", all_names), "rider_detail_next")
        self.assertEqual(_classify_source_role("11月骑手详情", all_names), "rider_detail_curr")

        df = pd.DataFrame({"团队名称": ["麻豆人-大润发韶关店（淘鲜达店配）_新专送"]})
        norm = _normalize_df_station_parens(df)
        self.assertEqual(norm["团队名称"].iloc[0], "麻豆人-大润发韶关店(淘鲜达店配)_新专送")
        self.assertEqual(
            _norm_station_key("天津-麻豆人-梅江会展中心站_新专送"),
            _norm_station_key("天津麻豆人-梅江会展中心站-UB"),
        )

    def test_rule3_lanorange_type_change_filtered_by_settlement_month(self):
        frames = {
            "lcmdr_type_change": pd.DataFrame([
                {"骑手ID": "1001", "变更类型": "兼职转全职", "生效日期": "2026-11-15"},
                {"骑手ID": "1002", "变更类型": "全职转兼职", "生效日期": "2026-10-20"},
                {"骑手ID": "1003", "变更类型": "兼职转全职", "生效日期": "2026-12-03"},
            ])
        }
        smap = _build_lanorange_status_map(frames, month="2026-11")
        self.assertEqual(smap["1001"]["change_info"], "兼职转全职")
        self.assertNotIn("1002", smap)
        self.assertNotIn("1003", smap)

    def test_a3_dongguan_delivery_split_metrics(self):
        # 2026-11-02 is Monday (weekday), 2026-11-07 is Saturday (weekend)
        delivery_df = pd.DataFrame([
            {"账单时间": "2026-11-02", "团队名称": "常平站", "骑手ID": "2001", "详情": "完成单", "运单号": "W1"},
            {"账单时间": "2026-11-02", "团队名称": "常平站", "骑手ID": "2001", "详情": "完成单-超时", "运单号": "W2"},
            {"账单时间": "2026-11-07", "团队名称": "常平站", "骑手ID": "2001", "详情": "完成单-超时", "运单号": "W3"},
            {"账单时间": "2026-11-07", "团队名称": "常平站", "骑手ID": "2001", "详情": "完成单", "运单号": "W4"},
            {"账单时间": "2026-11-07", "团队名称": "常平站", "骑手ID": "2001", "详情": "异常单-用户取消", "运单号": "W5"},
        ])
        problem_df = pd.DataFrame([
            {"类型": "超时", "运单号": "W2"},
            {"类型": "T10", "运单号": "W3"},
        ])
        fraud_df = pd.DataFrame([{"运单号": "W4"}])
        m = compute_delivery_metrics(delivery_df, problem_df, fraud_df=fraud_df)
        # pure_valid=1 (W1), timeout=1 (W2), t10=1 (W3), weekday=2 (W1,W2), weekend=1 (W3); W4 fraud excluded, W5 abnormal excluded
        self.assertEqual(m["split_by_team_rider"][("常平站", "2001")], (1, 1, 1, 2, 1))
        self.assertEqual(m["fraud_excluded"], 1)

    def test_cleaned_audit_backups_delivery_and_attendance(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            delivery_df = pd.DataFrame([
                {"账单时间": "2026-11-02", "团队名称": "测试站（A）", "骑手ID": "3001", "详情": "完成单", "运单号": "D1"},
                {"账单时间": "2026-11-02", "团队名称": "测试站（A）", "骑手ID": "3001", "详情": "完成单-超时", "运单号": "D2"},
                {"账单时间": "2026-11-02", "团队名称": "测试站（A）", "骑手ID": "3001", "详情": "完成单", "运单号": "D3"},
                {"账单时间": "2026-11-02", "团队名称": "测试站（A）", "骑手ID": "3001", "详情": "异常单-取消", "运单号": "D4"},
            ])
            problem_df = pd.DataFrame([{"类型": "不准时单", "运单号": "D2"}])
            fraud_df = pd.DataFrame([{"运单号": "D3"}])
            out_csv = td_p / "11月测试整月配送账单.csv"
            stats = export_cleaned_delivery_bill_csv(delivery_df, out_csv, problem_df=problem_df, fraud_df=fraud_df)
            self.assertEqual(stats["total_rows"], 2)
            self.assertEqual(stats["valid_rows"], 1)
            self.assertEqual(stats["late_rows"], 1)
            self.assertEqual(stats["fraud_excluded"], 1)
            res_df = pd.read_csv(out_csv, dtype=str)
            self.assertEqual(list(res_df["配送单分类"]), ["完成单", "完成单-不准时"])
            self.assertEqual(res_df["团队名称"].iloc[0], "测试站(A)")

            att_df = pd.DataFrame([
                {"站点名称": "测试站（A）", "骑手ID": "3001", "时段": "全天", "是否排班": "排班", "是否达成": "达成"},
                {"站点名称": "测试站（A）", "骑手ID": "3001", "时段": "午高峰", "是否排班": "排班", "是否达成": "未达成"},
            ])
            out_xlsx = td_p / "11月测试整月骑手考勤.xlsx"
            cnt = export_cleaned_attendance_xlsx(att_df, out_xlsx)
            self.assertEqual(cnt, 2)
            wb = openpyxl.load_workbook(out_xlsx, read_only=True)
            rows = list(wb.active.iter_rows(values_only=True))
            wb.close()
            self.assertEqual(len(rows), 3)  # header + 2 full rows (not truncated!)
            self.assertEqual(rows[1][0], "测试站(A)")

    def test_daily_attendance_summary_sheet_headers_and_cross_station_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            out_xlsx = Path(td) / "11月骑手考勤1227.xlsx"
            att_df = pd.DataFrame([
                # 11-01: 骑手1001 仅在副站B有记录（非重复日，保留副站B）
                {"站点ID": "200", "站点名称": "副站（B）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-01",
                 "时段": "全天", "是否排班": "排班", "是否达成": "达成", "出勤得分": 8, "完单量": 20, "有效在线时长": "08小时30分钟", "有效在线时长_1": 8.5},
                {"站点ID": "200", "站点名称": "副站（B）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-01",
                 "时段": "午高峰", "是否排班": "排班", "是否达成": "达成", "出勤得分": 3, "完单量": 8, "有效在线时长": "02小时30分钟", "有效在线时长_1": 2.5},
                # 11-02: 骑手1001 同时在主站A（月全天总单100）和副站B（月全天总单30）出现 -> 仅保留主站A
                {"站点ID": "100", "站点名称": "主站（A）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-02",
                 "时段": "全天", "是否排班": "排班", "是否达成": "达成", "出勤得分": 10, "完单量": 60, "有效在线时长": "09小时00分钟", "有效在线时长_1": 9.0},
                {"站点ID": "100", "站点名称": "主站（A）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-02",
                 "时段": "晚高峰", "是否排班": "排班", "是否达成": "未达成", "出勤得分": 0, "完单量": 5, "有效在线时长": "01小时15分钟", "有效在线时长_1": 1.25},
                {"站点ID": "200", "站点名称": "副站（B）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-02",
                 "时段": "全天", "是否排班": "排班", "是否达成": "达成", "出勤得分": 5, "完单量": 10, "有效在线时长": "03小时00分钟", "有效在线时长_1": 3.0},
                # 11-03: 骑手1001 在主站A休息（无午/晚高峰记录）-> 达成留空、时长填0
                {"站点ID": "100", "站点名称": "主站（A）", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-11-03",
                 "时段": "全天", "是否排班": "休息", "是否达成": None, "出勤得分": 0, "完单量": 40, "有效在线时长": "00小时00分钟", "有效在线时长_1": 0.0},
            ])
            cnt = export_cleaned_attendance_xlsx(att_df, out_xlsx)
            self.assertEqual(cnt, 6)
            wb = openpyxl.load_workbook(out_xlsx, data_only=False)
            self.assertEqual(wb.sheetnames, ["整月骑手考勤", "日出勤汇总"])
            ws = wb["日出勤汇总"]
            headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
            self.assertEqual(headers, [
                "考勤日期", "站点名称", "骑手ID", "骑手姓名",
                "全天排班", "全天出勤得分", "全天完单量",
                "全天达成", "全天有效在线时长",
                "午高峰达成", "午高峰有效在线时长",
                "晚高峰达成", "晚高峰有效在线时长",
            ])
            rows = [tuple(ws.cell(r, c).value for c in range(1, 14)) for r in range(2, ws.max_row + 1)]
            wb.close()
            self.assertEqual(len(rows), 3)
            # 11-01 保留原副站B
            self.assertEqual(rows[0][1], "副站(B)")
            self.assertEqual(rows[0][2], 1001)
            self.assertEqual(rows[0][7], "达成")
            self.assertAlmostEqual(rows[0][8], 8.5, places=2)
            self.assertEqual(rows[0][9], "达成")
            self.assertAlmostEqual(rows[0][10], 2.5, places=2)
            self.assertIn(rows[0][11], (None, ""))
            self.assertAlmostEqual(rows[0][12], 0.0, places=2)
            # 11-02 同日跨站去重，保留主站A
            self.assertEqual(rows[1][1], "主站(A)")
            self.assertEqual(rows[1][6], 60)
            self.assertEqual(rows[1][7], "达成")
            self.assertAlmostEqual(rows[1][8], 9.0, places=2)
            self.assertIn(rows[1][9], (None, ""))
            self.assertAlmostEqual(rows[1][10], 0.0, places=2)
            self.assertEqual(rows[1][11], "未达成")
            self.assertAlmostEqual(rows[1][12], 1.25, places=2)
            # 11-03 休息日保留，无高峰达成留空、时长0
            self.assertEqual(rows[2][1], "主站(A)")
            self.assertEqual(rows[2][4], "休息")
            self.assertIn(rows[2][9], (None, ""))
            self.assertAlmostEqual(rows[2][10], 0.0, places=2)

    def test_parallel_polars_xlsx_split_writes_all_parts_and_cleans_temp_parquets(self):
        import polars as pl
        from fulltime_audit_backup import _write_xlsx_split_polars

        with tempfile.TemporaryDirectory() as td:
            out_xlsx = Path(td) / "12月配送单1227.xlsx"
            pl_df = pl.DataFrame({
                "日期": [f"2026-12-{i:02d}" for i in range(1, 13)],
                "骑手ID": [str(1000 + i) for i in range(1, 13)],
                "运单号": [f"WB{i:06d}" for i in range(1, 13)],
                "配送单分类": ["完成单" if i % 2 else "完成单-不准时" for i in range(1, 13)],
            })
            done_events: list[tuple[int, int, str, int]] = []
            written = _write_xlsx_split_polars(
                pl_df,
                out_xlsx,
                "整月配送账单",
                max_rows=5,
                part_done_cb=lambda idx, tot, name, rcnt, _el: done_events.append((idx, tot, name, rcnt)),
                parallel_workers=2,
            )
            self.assertEqual([p.name for p in written], [
                "12月配送单1227-1.xlsx",
                "12月配送单1227-2.xlsx",
                "12月配送单1227-3.xlsx",
            ])
            self.assertEqual(len(done_events), 3)
            self.assertEqual(sum(ev[3] for ev in done_events), 12)
            # 确认临时 parquet 已清理
            self.assertEqual(list(Path(td).glob("*.parquet")), [])
            wb1 = openpyxl.load_workbook(written[0], data_only=False)
            ws1 = wb1.active
            self.assertEqual(ws1.cell(2, 1).number_format, "yyyy/m/d")
            self.assertEqual(ws1.cell(2, 2).value, 1001)
            self.assertEqual(ws1.cell(2, 3).font.name, "微软雅黑")
            wb1.close()

    def test_delivery_amount_is_numeric_and_waybill_csv_wraps_long_ids(self):
        from fulltime_audit_backup import (
            _export_cleaned_delivery_bill_from_csv_paths,
            export_cleaned_waybills_csv,
        )

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) 配送单 CSV -> XLSX：金额列必须是常规数值（float/int），不是文本
            raw_deliv_csv = td_p / "raw_deliv.csv"
            raw_deliv_csv.write_text(
                "运单号,骑手ID,团队名称,详情,金额,基础配送费\n"
                "'4331243154553253765,1001,测试站（A）,完成单,'12.50,8\n"
                "'4331243154553253766,1002,测试站（A）,完成单,6.00,'5.25\n",
                encoding="utf-8-sig",
            )
            out_deliv_xlsx = td_p / "12月配送单1227.xlsx"
            stats = _export_cleaned_delivery_bill_from_csv_paths([raw_deliv_csv], out_deliv_xlsx)
            self.assertEqual(stats["total_rows"], 2)
            wb = openpyxl.load_workbook(out_deliv_xlsx, data_only=False)
            ws = wb.active
            self.assertEqual(ws.cell(2, 1).value, "4331243154553253765")
            self.assertIsInstance(ws.cell(2, 5).value, (int, float))
            self.assertAlmostEqual(ws.cell(2, 5).value, 12.5, places=2)
            self.assertIsInstance(ws.cell(2, 6).value, (int, float))
            self.assertAlmostEqual(ws.cell(2, 6).value, 8.0, places=2)
            self.assertAlmostEqual(ws.cell(3, 6).value, 5.25, places=2)
            wb.close()

            # 2) 运单详情 CSV（方案A）：移除前导 '，15位以上长ID写为 ="..."，短ID保持纯数字无 '
            wb_df = pd.DataFrame([
                {"运单id": "'4331243154553253765", "订单号": "'8023756238123456789", "骑手id": "'1020001234", "站点名称": "测试站（A）"},
            ])
            out_wb_csv = td_p / "12月运单详情1227.csv"
            cnt = export_cleaned_waybills_csv(
                owner="super",
                city="宁波",
                start="2026-12-01",
                end="2026-12-31",
                out_csv=out_wb_csv,
                waybill_df=wb_df,
            )
            self.assertEqual(cnt, 1)
            csv_text = out_wb_csv.read_text(encoding="utf-8-sig")
            self.assertNotIn("'4331243154553253765", csv_text)
            self.assertIn('=""4331243154553253765""', csv_text)
            self.assertIn(",1020001234,", csv_text)

    def test_attendance_excludes_separation_and_penalty_cleans_amount_and_fraud(self):
        from fulltime_audit_backup import (
            _export_cleaned_penalty_xlsx,
            plan_audit_backup_items,
        )

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) 骑手考勤剔除「取分离」站点（两张子表同步剔除）
            att_df = pd.DataFrame([
                {"站点名称": "宁波-主站", "骑手姓名": "张三", "骑手ID": "1001", "考勤日期": "2026-12-01",
                 "时段": "全天", "是否排班": "排班", "是否达成": "达成", "出勤得分": 10, "完单量": 30, "有效在线时长_1": 8.0},
                {"站点名称": "宁波-取分离站点", "骑手姓名": "李四", "骑手ID": "1002", "考勤日期": "2026-12-01",
                 "时段": "全天", "是否排班": "排班", "是否达成": "达成", "出勤得分": 10, "完单量": 20, "有效在线时长_1": 6.0},
            ])
            att_xlsx = td_p / "12月骑手考勤1228.xlsx"
            cnt = export_cleaned_attendance_xlsx(att_df, att_xlsx, exclude_separation=True)
            self.assertEqual(cnt, 1)
            wb = openpyxl.load_workbook(att_xlsx, data_only=False)
            self.assertEqual(wb.sheetnames, ["整月骑手考勤", "日出勤汇总"])
            self.assertEqual(wb["整月骑手考勤"].max_row, 2)
            self.assertEqual(wb["日出勤汇总"].max_row, 2)
            self.assertEqual(wb["日出勤汇总"].cell(2, 2).value, "宁波-主站")
            wb.close()

            # 2) 违规扣款：金额列转常规数值 + 剔除「业务类型=欺诈单」
            raw_pen = td_p / "penalty.csv"
            raw_pen.write_text(
                "账单时间,团队名称,骑手ID,金额,业务类型,运单号\n"
                "2026-12-01,宁波站（A）,1001,'-39.18,索赔,'4331223675413245189\n"
                "2026-12-01,宁波站（A）,1002,'-100.00,欺诈单,'4331223675413245190\n"
                "2026-12-02,宁波站（A）,1003,'-12.5,抽检,'4331223675413245191\n",
                encoding="utf-8-sig",
            )
            out_pen = td_p / "12月违规扣款1228.xlsx"
            written = _export_cleaned_penalty_xlsx([raw_pen], out_pen)
            self.assertEqual(len(written), 1)
            wb_p = openpyxl.load_workbook(out_pen, data_only=False)
            ws_p = wb_p.active
            self.assertEqual(ws_p.max_row, 3)  # 欺诈单已剔除
            self.assertIsInstance(ws_p.cell(2, 4).value, (int, float))
            self.assertAlmostEqual(ws_p.cell(2, 4).value, -39.18, places=2)
            self.assertAlmostEqual(ws_p.cell(3, 4).value, -12.5, places=2)
            self.assertEqual(ws_p.cell(2, 5).value, "索赔")
            self.assertEqual(ws_p.cell(2, 6).value, "4331223675413245189")
            wb_p.close()

            # 3) 全城市配送单与运单详情统一规划为 .csv（包括深圳）
            dummy = td_p / "dummy.csv"
            dummy.write_text("a\n1\n", encoding="utf-8")
            planned = plan_audit_backup_items(
                "2026-12",
                {"delivery_fee": [dummy], "problem": [dummy]},
                city="深圳",
                date_suffix="1228",
            )
            by_key = {it["key"]: it["filename"] for it in planned}
            self.assertEqual(by_key["delivery_fee"], "12月配送单1228.csv")
            self.assertEqual(by_key["waybill_detail"], "12月运单详情1228.csv")


if __name__ == "__main__":
    unittest.main()
