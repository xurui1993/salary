"""Phase 2 unit tests for full-time payroll:
- 11-city standardized template verification
- Lanorange exit matching & N-3 3-state abnormal evaluation
- 5-Sheet roster export
- Salary plan persistence & in-place workbook backfill
- One-click live data refresh (MMDD suffix + formula rewrite + abnormal refresh + manual preservation)
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

import openpyxl
from openpyxl.worksheet.formula import ArrayFormula
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from fulltime_abnormal_exit import compute_abnormal_and_exit_remarks
from fulltime_live_refresh import refresh_fulltime_live_sheets
from fulltime_plan_store import (
    apply_salary_plan_inplace,
    list_salary_plans,
    load_salary_plan,
    parse_salary_plan_file,
    save_salary_plan,
)
from fulltime_processor import apply_live_sheet_date_suffix
from fulltime_roster_export import export_fulltime_roster_workbook
from fulltime_template_spec import inspect_fulltime_template


def _build_synthetic_fulltime_workbook(path: Path) -> None:
    """Create a realistic minimal full-time payroll workbook with summary + live source + manual sheets."""
    wb = openpyxl.Workbook()

    # 1. 配送所得表 (summary — 2-row header: row 1 title/subtotal, row 2 headers, row 3+ data)
    ws_inc = wb.active
    ws_inc.title = "配送所得表"
    ws_inc.append(["汇总", "", "", "", "", "", "", ""])
    ws_inc.append([
        "站点名称", "骑手ID", "骑手姓名", "有效完成单", "绑定状态",
        "自定义手工调整", "是否异常", "蓝橙离职流程备注",
    ])
    ws_inc.append([
        "测试站点A", 1001, "张三",
        "=SUMIFS(风神骑手账单!C:C,风神骑手账单!A:A,B3)",
        "=VLOOKUP(B3,骑手支付绑定!A:B,2,0)",
        88.5, "", "",
    ])
    ws_inc.append([
        "测试站点A", 1002, "李四",
        "=SUMIFS(风神骑手账单!C:C,风神骑手账单!A:A,B4)",
        "=VLOOKUP(B4,骑手支付绑定!A:B,2,0)",
        0, "", "【离职】骑手离职：2026-11-28已通过(自离)",
    ])
    ws_inc["D5"] = ArrayFormula("D5", "=SUM(风神骑手账单!C2:C3)")

    # 2. 基本提成 (summary with non-formula salary plan & first run date + formula col)
    ws_bc = wb.create_sheet("基本提成")
    ws_bc.append(["站点名称", "骑手ID", "骑手姓名", "当月薪资方案", "首跑日期", "薪资方案备注", "线上薪资方案"])
    ws_bc.append(["测试站点A", 1001, "张三", "", "", "", "=VLOOKUP(B2,风神骑手账单!A:D,4,0)"])
    ws_bc.append(["测试站点A", 1002, "李四", "", "", "", "=VLOOKUP(B3,风神骑手账单!A:D,4,0)"])

    # 3. 实时底表: 风神骑手账单, 骑手支付绑定, 骑手详情, 有效出勤天
    ws_bill = wb.create_sheet("风神骑手账单")
    ws_bill.append(["骑手ID", "团队名称", "有效完成单", "基础薪资方案名称"])
    ws_bill.append([1001, "测试站点A", 100, "老方案A"])
    ws_bill.append([1002, "测试站点A", 50, "老方案B"])

    ws_bind = wb.create_sheet("骑手支付绑定")
    ws_bind.append(["骑手ID", "绑定状态"])
    ws_bind.append([1001, "未绑定"])
    ws_bind.append([1002, "未绑定"])

    ws_next = wb.create_sheet("骑手详情")
    ws_next.append(["骑手ID", "日期", "有效完成单"])
    ws_next.append([1001, "2026-12-01", 10])
    ws_next.append([1002, "2026-12-01", 5])

    ws_curr = wb.create_sheet("有效出勤天")
    ws_curr.append(["骑手ID", "日期", "有效完成单"])
    ws_curr.append([1001, "2026-11-30", 20])
    ws_curr.append([1002, "2026-11-25", 15])

    # 4. 手工表: 住宿 (must remain 100% untouched)
    ws_manual = wb.create_sheet("住宿")
    ws_manual.append(["骑手ID", "房租扣款"])
    ws_manual.append([1001, 300])

    wb.save(path)
    wb.close()


class TestFulltimePhase2(unittest.TestCase):
    def test_all_11_templates_standardized_and_have_abnormal_columns(self):
        tpl_dir = ROOT / "system_templates" / "fulltime"
        templates = sorted(tpl_dir.glob("*-全职template.xlsx"))
        self.assertEqual(len(templates), 11)

        for tpl_path in templates:
            spec = inspect_fulltime_template(tpl_path)
            wb = openpyxl.load_workbook(tpl_path, read_only=True, data_only=False)
            try:
                names = wb.sheetnames
                # No trailing spaces in sheet names
                for sn in names:
                    self.assertEqual(sn, sn.strip(), f"{tpl_path.name} has trailing whitespace in sheet {sn!r}")

                # Every template has 配送所得表 with 是否异常 & 蓝橙离职流程备注
                inc_spec = next((s for s in spec.summary_sheets if s.role == "delivery_income"), None)
                self.assertIsNotNone(inc_spec, f"{tpl_path.name} missing delivery_income sheet")
                ws_inc = wb[inc_spec.name]
                hdr_vals = [
                    str(c.value or "").strip()
                    for c in next(ws_inc.iter_rows(min_row=inc_spec.header_row, max_row=inc_spec.header_row))
                ]
                self.assertIn("是否异常", hdr_vals, f"{tpl_path.name} missing 是否异常")
                self.assertIn("蓝橙离职流程备注", hdr_vals, f"{tpl_path.name} missing 蓝橙离职流程备注")

                # Canonical live source sheet names
                roles = {s.role: s.name for s in spec.source_sheets}
                self.assertEqual(roles.get("rider_monthly"), "风神骑手账单", tpl_path.name)
                if "payment_binding" in roles:
                    self.assertEqual(roles["payment_binding"], "骑手支付绑定", tpl_path.name)
                if "rider_detail_next" in roles:
                    self.assertEqual(roles["rider_detail_next"], "骑手详情", tpl_path.name)
            finally:
                wb.close()

    def test_abnormal_exit_tiered_matching_return_rider_and_n3_states(self):
        roster = [
            {"team": "龙华站_新专送", "rider_id": "101", "rider_name": "张三"},  # active + valid exit -> 疑似回流复跑
            {"team": "龙华站_新专送", "rider_id": "102", "rider_name": "李四"},  # inactive + ID card batch exit -> 异常-有离职流程
            {"team": "南山站", "rider_id": "103", "rider_name": "王五"},          # inactive + exit_report (name+station) -> 异常-有离职流程
            {"team": "南山站", "rider_id": "104", "rider_name": "赵六"},          # inactive + rejected exit -> 异常-无离职流程（重点预警）
            {"team": "宝安站", "rider_id": "105", "rider_name": "孙七"},          # active + old exit before newer onboard -> ignored -> 正常
            {"team": "福田站", "rider_id": "106", "rider_name": "重名甲"},        # duplicate name without station -> not falsely matched
            {"team": "罗湖站", "rider_id": "107", "rider_name": "重名甲"},
        ]

        frames = {
            "rider_detail_next": pd.DataFrame([
                {"骑手ID": "101", "日期": "2026-12-10", "有效完成单": 12},
                {"骑手ID": "102", "日期": "2026-12-02", "有效完成单": 5},
                {"骑手ID": "103", "日期": "2026-12-03", "有效完成单": 3},
                {"骑手ID": "104", "日期": "2026-12-01", "有效完成单": 2},
                {"骑手ID": "105", "日期": "2026-12-09", "有效完成单": 8},
                {"骑手ID": "106", "日期": "2026-12-01", "有效完成单": 1},
                {"骑手ID": "107", "日期": "2026-12-10", "有效完成单": 10},
            ]),
            "lcmdr_archive": pd.DataFrame([
                {"骑手ID": "101", "身份证号": "ID101", "在职状态": "离职", "入职日期": "2026-01-01"},
                {"骑手ID": "102", "身份证号": "ID102", "在职状态": "离职", "入职日期": "2026-02-01"},
                {"骑手ID": "103", "身份证号": "ID103", "在职状态": "在职", "入职日期": "2026-03-01"},
                {"骑手ID": "104", "身份证号": "ID104", "在职状态": "在职", "入职日期": "2026-03-01"},
                {"骑手ID": "105", "身份证号": "ID105", "在职状态": "在职", "入职日期": "2026-11-20"},
            ]),
            "lcmdr_exit": pd.DataFrame([
                {"骑手ID": "101", "解除申请日期": "2026-11-25", "审核状态": "已通过", "解除合作类别": "自离"},
                {"骑手ID": "104", "解除申请日期": "2026-12-02", "审核状态": "已驳回", "解除合作类别": "辞职"},
                # Pre-onboarding exit for return rider 105 -> must be ignored
                {"骑手ID": "105", "解除申请日期": "2026-11-10", "审核状态": "已通过", "解除合作类别": "辞职"},
                # Out-of-window exit (before prev month 1st = 2026-10-01) -> must be ignored
                {"骑手ID": "101", "解除申请日期": "2026-09-15", "审核状态": "已通过", "解除合作类别": "历史离职"},
            ]),
            "lcmdr_batch_exit": pd.DataFrame([
                # Matched by ID card (no rider_id)
                {"骑手ID": "", "身份证号": "ID102", "最后跑单日": "2026-12-02", "状态": "已完成", "解除合作类别": "批量清理"},
            ]),
            "lcmdr_exit_report": pd.DataFrame([
                {"发起人": "王五", "站点名称": "南山站-UB", "提交时间": "2026-12-04", "审批状态": "审批中", "离职类型": "主动离职"},
                # Ambiguous duplicate name with unknown station -> must NOT match 106 or 107
                {"发起人": "重名甲", "站点名称": "未知站", "提交时间": "2026-12-04", "审批状态": "已通过", "离职类型": "自离"},
            ]),
        }

        res = compute_abnormal_and_exit_remarks(roster, frames, month="2026-11")
        self.assertEqual(res["latest_date_n"], "2026-12-10")
        by_rid = res["by_rid"]

        # 101: active (>= 12-07) + valid exit -> 正常 + 疑似回流复跑; 09-15 out-of-window excluded
        self.assertEqual(by_rid["101"]["abnormal_status"], "正常")
        self.assertIn("疑似回流复跑", by_rid["101"]["exit_remark"])
        self.assertNotIn("2026-09-15", by_rid["101"]["exit_remark"])

        # 102: inactive + ID card matched batch exit -> 异常-有离职流程
        self.assertEqual(by_rid["102"]["abnormal_status"], "异常-有离职流程")
        self.assertIn("批量离职：2026-12-02已完成(批量清理)", by_rid["102"]["exit_remark"])

        # 103: inactive + name+normalized station exit_report -> 异常-有离职流程
        self.assertEqual(by_rid["103"]["abnormal_status"], "异常-有离职流程")
        self.assertIn("离职报备：2026-12-04审批中(主动离职)", by_rid["103"]["exit_remark"])

        # 104: inactive + rejected exit -> 异常-无离职流程（重点预警）, remark still visible
        self.assertEqual(by_rid["104"]["abnormal_status"], "异常-无离职流程（重点预警）")
        self.assertIn("已驳回", by_rid["104"]["exit_remark"])

        # 105: return rider (newer onboard 11-20 > exit 11-10) -> exit ignored
        self.assertEqual(by_rid["105"]["abnormal_status"], "正常")
        self.assertEqual(by_rid["105"]["exit_remark"], "")

        # 106: ambiguous name not matched -> 异常-无离职流程（重点预警）, empty remark
        self.assertEqual(by_rid["106"]["abnormal_status"], "异常-无离职流程（重点预警）")
        self.assertEqual(by_rid["106"]["exit_remark"], "")

    def test_roster_export_and_salary_plan_store_and_inplace_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            roster = [
                {
                    "team": "测试站点A", "rider_id": "1001", "rider_name": "张三",
                    "employment_type": "全职", "work_status": "在职", "change_info": "", "leave_info": "",
                },
                {
                    "team": "测试站点A", "rider_id": "1002", "rider_name": "李四",
                    "employment_type": "全职", "work_status": "离职", "change_info": "", "leave_info": "离职",
                },
            ]
            frames = {
                "rider_monthly": pd.DataFrame([
                    {"骑手ID": "1001", "团队名称": "测试站点A", "有效完成单": 120, "基础薪资方案名称": "老方案A"},
                    {"骑手ID": "1002", "团队名称": "测试站点A", "有效完成单": 45, "基础薪资方案名称": "老方案B"},
                ]),
                "rider_detail_prev": pd.DataFrame([
                    {"骑手ID": "1001", "日期": "2026-10-05", "有效完成单": 10},
                    {"骑手ID": "1001", "日期": "2026-10-06", "有效完成单": 12},
                ]),
                "lcmdr_part_price": pd.DataFrame([
                    {"骑手ID": "1002", "单价": "6.5"},
                ]),
                "lcmdr_archive": pd.DataFrame([
                    {"骑手ID": "1001", "在职状态": "在职"},
                ]),
            }
            roster_xlsx = tmp_dir / "深圳_2026-11_发薪名单与方案判定.xlsx"
            exp_meta = export_fulltime_roster_workbook(
                city="深圳",
                month="2026-11",
                roster=roster,
                frames=frames,
                abnormal_info={"by_rid": {"1001": {"abnormal_status": "正常", "exit_remark": ""}}},
                out_path=roster_xlsx,
            )
            self.assertEqual(exp_meta["roster_rows"], 2)
            self.assertTrue(roster_xlsx.is_file())

            # Verify 5 sheets exist and simulate finance filling 当月薪资方案 + 首跑日期
            wb_r = openpyxl.load_workbook(roster_xlsx)
            self.assertEqual(
                wb_r.sheetnames,
                ["发薪名单", "上月骑手详情", "蓝橙价格档案", "蓝橙员工档案", "风神骑手账单"],
            )
            ws_r = wb_r["发薪名单"]
            headers = [ws_r.cell(1, c).value for c in range(1, ws_r.max_column + 1)]
            plan_c = headers.index("当月薪资方案") + 1
            first_c = headers.index("首跑日期") + 1
            note_c = headers.index("薪资方案备注") + 1
            ws_r.cell(2, plan_c, value="全职A档")
            ws_r.cell(2, first_c, value="2026-08-15")
            ws_r.cell(2, note_c, value="老骑手")
            ws_r.cell(3, plan_c, value="兼职6.5元")
            wb_r.save(roster_xlsx)
            wb_r.close()

            # Parse & persist to isolated SQLite under tmp_dir
            parsed = parse_salary_plan_file(roster_xlsx)
            self.assertEqual(parsed["total_rows"], 2)
            self.assertEqual(parsed["filled_plan_rows"], 2)
            self.assertEqual(parsed["filled_date_rows"], 1)

            save_salary_plan(tmp_dir, wid="ws1", city="深圳", month="2026-11", filename=roster_xlsx.name, parsed=parsed)
            loaded = load_salary_plan(tmp_dir, wid="ws1", city="深圳", month="2026-11")
            self.assertIsNotNone(loaded)
            listed = list_salary_plans(tmp_dir, wid="ws1", month="2026-11")
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["city"], "深圳")

            # In-place backfill into payroll workbook
            wb_path = tmp_dir / "深圳全职工资表.xlsx"
            _build_synthetic_fulltime_workbook(wb_path)
            bf = apply_salary_plan_inplace(wb_path, city="深圳", plan_map=loaded)
            self.assertIn("基本提成", bf["updated_sheets"])
            self.assertEqual(bf["matched_plan_cells"], 2)
            self.assertEqual(bf["matched_date_cells"], 1)

            wb_after = openpyxl.load_workbook(wb_path)
            try:
                ws_bc = wb_after["基本提成"]
                self.assertEqual(ws_bc["D2"].value, "全职A档")
                self.assertEqual(ws_bc["E2"].value.date() if isinstance(ws_bc["E2"].value, dt.datetime) else ws_bc["E2"].value, dt.date(2026, 8, 15))
                self.assertEqual(ws_bc["F2"].value, "老骑手")
                self.assertEqual(ws_bc["D3"].value, "兼职6.5元")
                # Formula column untouched
                self.assertEqual(ws_bc["G2"].value, "=VLOOKUP(B2,风神骑手账单!A:D,4,0)")
                # Manual sheet untouched
                self.assertEqual(wb_after["住宿"]["B2"].value, 300)
            finally:
                wb_after.close()

    def test_live_refresh_updates_sheets_suffix_formulas_abnormal_and_preserves_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wb_path = tmp_dir / "测试全职工资表.xlsx"
            _build_synthetic_fulltime_workbook(wb_path)

            # Prepare fresh source CSV/XLSX files for override
            bill_csv = tmp_dir / "rider_monthly.csv"
            pd.DataFrame([
                {"骑手ID": "1001", "团队名称": "测试站点A", "有效完成单": 222, "基础薪资方案名称": "新方案A"},
                {"骑手ID": "1002", "团队名称": "测试站点A", "有效完成单": 88, "基础薪资方案名称": "新方案B"},
            ]).to_csv(bill_csv, index=False)

            bind_csv = tmp_dir / "payment_binding.csv"
            pd.DataFrame([
                {"骑手ID": "1001", "绑定状态": "已绑定"},
                {"骑手ID": "1002", "绑定状态": "已绑定"},
            ]).to_csv(bind_csv, index=False)

            next_csv = tmp_dir / "rider_detail_next.csv"
            pd.DataFrame([
                {"骑手ID": "1001", "日期": "2026-12-15", "有效完成单": 15},
                {"骑手ID": "1002", "日期": "2026-12-05", "有效完成单": 5},
            ]).to_csv(next_csv, index=False)

            arc_csv = tmp_dir / "lcmdr_archive.csv"
            pd.DataFrame([
                {"骑手ID": "1001", "身份证号": "ID1", "在职状态": "在职", "入职日期": "2026-01-01"},
                {"骑手ID": "1002", "身份证号": "ID2", "在职状态": "离职", "入职日期": "2026-01-01"},
            ]).to_csv(arc_csv, index=False)

            exit_csv = tmp_dir / "lcmdr_exit.csv"
            pd.DataFrame([
                {"骑手ID": "1002", "解除申请日期": "2026-12-06", "审核状态": "已通过", "解除合作类别": "自离"},
            ]).to_csv(exit_csv, index=False)

            # First refresh with date_suffix = 1215
            res1 = refresh_fulltime_live_sheets(
                owner="tester",
                city="深圳",
                month="2026-11",
                workbook_path=wb_path,
                targets=["rider_monthly", "payment_binding", "rider_detail_next", "lcmdr_exit_live"],
                date_suffix="1215",
                source_files_override={
                    "rider_monthly": [bill_csv],
                    "payment_binding": [bind_csv],
                    "rider_detail_next": [next_csv],
                    "lcmdr_archive": [arc_csv],
                    "lcmdr_exit": [exit_csv],
                },
            )
            self.assertTrue(res1["success"])
            self.assertTrue(Path(res1["backup_file"]).is_file())
            self.assertEqual(res1["renamed_sheets"].get("风神骑手账单"), "风神骑手账单1215")
            self.assertEqual(res1["renamed_sheets"].get("骑手支付绑定"), "骑手支付绑定1215")
            self.assertEqual(res1["renamed_sheets"].get("骑手详情"), "骑手详情1215")

            wb1 = openpyxl.load_workbook(wb_path)
            try:
                self.assertIn("风神骑手账单1215", wb1.sheetnames)
                self.assertIn("骑手支付绑定1215", wb1.sheetnames)
                self.assertIn("骑手详情1215", wb1.sheetnames)

                ws_inc = wb1["配送所得表"]
                # Cross-sheet formulas rewritten (single-cell CSE sanitized to standard formula)
                self.assertEqual(ws_inc["D3"].value, "=SUMIFS(风神骑手账单1215!C:C,风神骑手账单1215!A:A,B3)")
                self.assertEqual(ws_inc["E3"].value, "=VLOOKUP(B3,骑手支付绑定1215!A:B,2,0)")
                d5_val = ws_inc["D5"].value
                d5_formula = d5_val.text if isinstance(d5_val, ArrayFormula) else d5_val
                self.assertEqual(d5_formula, "=SUM(风神骑手账单1215!C2:C3)")

                # Manual column & manual sheet 100% preserved
                self.assertEqual(ws_inc["F3"].value, 88.5)
                self.assertEqual(wb1["住宿"]["B2"].value, 300)

                # Abnormal & exit remark updated
                self.assertEqual(ws_inc["G3"].value, "正常")
                self.assertEqual(ws_inc["G4"].value, "异常-有离职流程")
                self.assertIn("骑手离职：2026-12-06已通过(自离)", ws_inc["H4"].value)

                # Fresh data written into renamed sheet
                self.assertEqual(wb1["风神骑手账单1215"]["C2"].value, 222)
                self.assertEqual(wb1["骑手支付绑定1215"]["B2"].value, "已绑定")
            finally:
                wb1.close()

            # Second partial refresh (only rider_detail_next -> 1220, without lcmdr_exit_live)
            next_csv2 = tmp_dir / "rider_detail_next2.csv"
            pd.DataFrame([
                {"骑手ID": "1001", "日期": "2026-12-19", "有效完成单": 20},
                {"骑手ID": "1002", "日期": "2026-12-05", "有效完成单": 5},
            ]).to_csv(next_csv2, index=False)

            res2 = refresh_fulltime_live_sheets(
                owner="tester",
                city="深圳",
                month="2026-11",
                workbook_path=wb_path,
                targets=["rider_detail_next"],
                date_suffix="1220",
                source_files_override={"rider_detail_next": [next_csv2]},
            )
            self.assertEqual(res2["renamed_sheets"], {"骑手详情1215": "骑手详情1220"})

            wb2 = openpyxl.load_workbook(wb_path)
            try:
                # Only 骑手详情 updated to 1220; others remain 1215
                self.assertIn("风神骑手账单1215", wb2.sheetnames)
                self.assertIn("骑手支付绑定1215", wb2.sheetnames)
                self.assertIn("骑手详情1220", wb2.sheetnames)
                # Existing 蓝橙离职流程备注 preserved and 1002 remains 异常-有离职流程
                ws_inc2 = wb2["配送所得表"]
                self.assertEqual(ws_inc2["G4"].value, "异常-有离职流程")
                self.assertIn("骑手离职：2026-12-06已通过(自离)", ws_inc2["H4"].value)
            finally:
                wb2.close()

    def test_stalled_fengshen_batch_auto_resubmits_once(self):
        import threading
        import time
        from types import SimpleNamespace
        from fengshen_http_reports import ReportHttpCollector
        from fengshen_orders import OrderRequest

        with tempfile.TemporaryDirectory() as tmp:
            batch_dir = Path(tmp) / "2026-11-01_2026-11-07"
            batch_dir.mkdir(parents=True)
            (batch_dir / "http_submission.json").write_text('{"old":1}', encoding="utf-8")
            (batch_dir / "task.json").write_text('{"task_id":"10001"}', encoding="utf-8")

            submit_calls = []
            logs = []
            now_ms = int(time.time() * 1000)

            class FakeClient:
                cancelled = threading.Event()
                def checkpoint(self):
                    pass
                def assert_city(self, agency_id):
                    pass
                def submit_once(self, url, body, receipt_path, scope):
                    submit_calls.append(scope)
                    receipt = {"started_at": now_ms / 1000.0 - 1.0, "finished_at": now_ms / 1000.0 + 1.0}
                    Path(receipt_path).write_text('{"new":2}', encoding="utf-8")
                    return {}, receipt

            collector = ReportHttpCollector(
                FakeClient(), timeout=60, poll_interval=0.1, log=logs.append, stall_resubmit_seconds=0.05
            )
            task_list_state = {
                "rows": [
                    {"id": 10001, "exportTime": now_ms - 5000, "fileName": "old.xlsx", "statusDesc": "导出中", "status": 0}
                ]
            }
            def fake_tasks():
                if submit_calls and len(task_list_state["rows"]) == 1:
                    task_list_state["rows"].append(
                        {"id": 10002, "exportTime": now_ms, "fileName": "new.xlsx", "statusDesc": "导出成功", "status": 1}
                    )
                return list(task_list_state["rows"])

            collector._tasks = fake_tasks

            req = OrderRequest("2026-11-01", "2026-11-07", "31030156")
            item = {
                "request": req,
                "directory": batch_dir,
                "state": {"task_id": "10001", "failure_phase": "waiting_export", "submission_state": "submitted"},
                "manifest": {},
                "manifest_path": batch_dir / "manifest.json",
                "matched": task_list_state["rows"][0],
                "submitted_at": time.monotonic() - 1.0,  # already past 0.05s stall threshold
                "deadline": time.monotonic() + 60,
                "resubmit_count": 0,
                "timings": {},
            }
            active = {0: item}

            # First poll triggers stalled auto-resubmit and associates new task 10002
            finished1 = collector._poll_batches(active)
            self.assertEqual(finished1, [])
            self.assertEqual(len(submit_calls), 1)
            self.assertEqual(item["resubmit_count"], 1)
            self.assertEqual(item["state"]["task_id"], "10002")
            self.assertTrue((batch_dir / "http_submission_stalled_1.json").is_file())
            self.assertTrue((batch_dir / "task_stalled_1.json").is_file())
            self.assertTrue(any("自动放弃旧导出并重新提交" in m for m in logs))

            # Second poll sees 10002 succeeded!
            finished2 = collector._poll_batches(active)
            self.assertEqual(finished2, [0])
            self.assertEqual(len(submit_calls), 1)


if __name__ == "__main__":
    unittest.main()
