import tempfile
import unittest
from pathlib import Path

import openpyxl
import pandas as pd

from payroll_extra_sheets import (
    ARCHIVE_EXTRA_COLUMNS,
    TARGET_ORDERED_SHEETS,
    build_base_delivery_fee_matrix,
    enrich_delivery_sheet_with_archive,
    extract_applicant_roster,
    filter_worksheet_by_roster,
    reorder_payroll_sheets,
    write_filtered_extra_sheet,
)


class PayrollExtraSheetsTests(unittest.TestCase):
    def test_archive_matching_priority_and_strict_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arc_df = pd.DataFrame(
                [
                    {
                        "身份证号": "460100199001011234",
                        "骑手ID": "999999",
                        "站点名称": "其他站",
                        "姓名": "他人",
                        "入职日期": "2026-01-10",
                        "在职状态": "在职",
                        "招聘来源": "内推",
                        "骑手类型": "兼职",
                        "结算周期": "周结",
                        "兼职价格": "5.5",
                    },
                    {
                        "身份证号": "460100199002029999",
                        "骑手ID": "1002",
                        "站点名称": "三亚二站",
                        "姓名": "李四",
                        "入职日期": "2026-02-15",
                        "在职状态": "离职",
                        "招聘来源": "直招",
                        "骑手类型": "全职",
                        "结算周期": "月结",
                        "兼职价格": "",
                    },
                    {
                        "身份证号": "",
                        "骑手ID": "",
                        "站点名称": "三亚三站",
                        "姓名": "王五",
                        "入职日期": "2026-03-20",
                        "在职状态": "在职",
                        "招聘来源": "线上拉新",
                        "骑手类型": "兼职",
                        "结算周期": "日结",
                        "兼职价格": "6.0",
                    },
                ]
            )
            arc_df.to_excel(root / "蓝橙员工档案.xlsx", index=False)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "配送所得表"
            headers = ["团队ID", "团队名称", "骑手ID", "骑手姓名", "骑手身份证", "实发费用（税后）"]
            for idx, h in enumerate(headers, start=1):
                c = ws.cell(3, idx, h)
                c.font = openpyxl.styles.Font(name="微软雅黑", size=10, bold=True)
            # Row 4: matches by ID card (priority 1, even if rider ID differs)
            ws.cell(4, 2, "三亚一站")
            ws.cell(4, 3, "1001")
            ws.cell(4, 4, "张三")
            ws.cell(4, 5, "460100199001011234")
            ws.cell(4, 6, 100)
            # Row 5: matches by rider ID (priority 2)
            ws.cell(5, 2, "三亚二站")
            ws.cell(5, 3, "1002")
            ws.cell(5, 4, "李四")
            ws.cell(5, 5, "")
            ws.cell(5, 6, 200)
            # Row 6: matches by station + name (priority 3)
            ws.cell(6, 2, "三亚三站")
            ws.cell(6, 3, "1003")
            ws.cell(6, 4, "王五")
            ws.cell(6, 5, "")
            ws.cell(6, 6, 300)
            # Row 7: unmatched -> must remain empty
            ws.cell(7, 2, "未知站")
            ws.cell(7, 3, "9999")
            ws.cell(7, 4, "赵六")
            ws.cell(7, 5, "")
            ws.cell(7, 6, 400)

            logs = []
            matched = enrich_delivery_sheet_with_archive(ws, root, lambda m, lvl="INFO": logs.append((m, lvl)))
            self.assertEqual(matched, 3)

            col_map = {ws.cell(3, c).value: c for c in range(1, ws.max_column + 1)}
            for col_name in ARCHIVE_EXTRA_COLUMNS:
                self.assertIn(col_name, col_map)

            self.assertEqual(ws.cell(4, col_map["入职日期"]).value, "2026-01-10")
            self.assertEqual(ws.cell(4, col_map["入职日期"]).font.name, "微软雅黑")
            self.assertEqual(ws.cell(5, col_map["在职状态"]).value, "离职")
            self.assertEqual(ws.cell(6, col_map["招聘来源"]).value, "线上拉新")
            self.assertEqual(ws.cell(6, col_map["骑手类型"]).value, "兼职")
            self.assertNotIn("结算周期", col_map)
            self.assertNotIn("兼职价格", col_map)
            self.assertIsNone(ws.cell(7, col_map["入职日期"]).value)
            self.assertIsNone(ws.cell(7, col_map["骑手类型"]).value)

    def test_filtered_extra_sheet_month_gate_and_row1_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = pd.DataFrame(
                [
                    {"骑手ID": "1", "姓名": "旧记录", "变更日期": "2026-11-30"},
                    {"骑手ID": "2", "姓名": "当月记录", "变更日期": "2026-12-05"},
                    {"骑手ID": "3", "姓名": "次月记录", "变更日期": "2027-01-02"},
                ]
            )
            df.to_excel(root / "骑手兼全职变更.xlsx", index=False)

            wb = openpyxl.Workbook()
            written = write_filtered_extra_sheet(
                wb,
                "骑手兼全职变更",
                root,
                ("骑手兼全职变更",),
                "2026-12",
                ("变更日期",),
                lambda *a: None,
            )
            self.assertEqual(written, 2)
            ws = wb["骑手兼全职变更"]
            self.assertEqual(ws.cell(1, 1).value, "骑手ID")
            self.assertEqual(ws.cell(2, 2).value, "当月记录")
            self.assertEqual(ws.cell(3, 2).value, "次月记录")

    def test_reorder_and_remove_sheets(self):
        wb = openpyxl.Workbook()
        wb.active.title = "申请名单"
        for name in (
            "配送所得表",
            "基础配送费",
            "核算资料说明",
            "骑手兼全职变更",
            "骑手支付绑定",
            "骑手详情",
            "风神账单",
            "线上拉新",
            "剔除源头",
        ):
            wb.create_sheet(name)
        reorder_payroll_sheets(wb)
        self.assertNotIn("基础配送费", wb.sheetnames)
        self.assertNotIn("核算资料说明", wb.sheetnames)
        self.assertEqual(
            wb.sheetnames,
            ["申请名单", "配送所得表", *TARGET_ORDERED_SHEETS, "剔除源头"],
        )
        # 验证 5 个目标子表统一排版（微软雅黑 + 居中对齐）
        wb["风神账单"].append(["骑手ID", "姓名"])
        wb["风神账单"].append([1001, "张三"])
        reorder_payroll_sheets(wb)
        self.assertEqual(wb["风神账单"].cell(1, 1).font.name, "微软雅黑")
        self.assertTrue(wb["风神账单"].cell(1, 1).font.bold)
        self.assertEqual(wb["风神账单"].cell(2, 1).alignment.horizontal, "center")
        self.assertEqual(wb["风神账单"].cell(2, 1).alignment.vertical, "center")

    def test_base_delivery_fee_matrix_serialization(self):
        df = pd.DataFrame([{"团队名称": "三亚一站", "普通单": 4.5, "夜间单": float("nan")}])
        matrix = build_base_delivery_fee_matrix(df)
        self.assertEqual(matrix["columns"], ["团队名称", "普通单", "夜间单"])
        self.assertEqual(matrix["rows"], [["三亚一站", 4.5, None]])

    def test_duplicate_formula_headers_do_not_shadow_value_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pd.DataFrame(
                [
                    {
                        "身份证号": "460100199505051111",
                        "骑手ID": "88888",
                        "站点": "三亚一站",
                        "姓名": "甲",
                        "入职日期": "2026-05-01",
                        "在职状态": "在职",
                        "招聘来源": "内推",
                        "骑手类型": "兼职",
                        "结算周期": "周结",
                        "兼职价格": "5.2",
                    }
                ]
            ).to_excel(root / "蓝橙员工档案.xlsx", index=False)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "配送所得表"
            # C/D are value columns; G/H/I duplicate 骑手ID/骑手姓名/骑手身份证 as formulas
            headers = ["团队ID", "团队名称", "骑手ID", "骑手姓名", "实发费用（税后）", "占位", "骑手ID", "骑手姓名", "骑手身份证"]
            for idx, h in enumerate(headers, 1):
                ws.cell(3, idx, h)
            ws.cell(4, 2, "三亚一站")
            ws.cell(4, 3, 1001)
            ws.cell(4, 4, "测试甲")
            ws.cell(4, 5, 500)
            ws.cell(4, 7, '=XLOOKUP(C4,骑手支付绑定!C:C,骑手支付绑定!C:C,"")')
            ws.cell(4, 8, '=XLOOKUP(C4,骑手支付绑定!C:C,骑手支付绑定!D:D,"")')
            ws.cell(4, 9, '=XLOOKUP(C4,骑手支付绑定!C:C,骑手支付绑定!E:E,"")')

            ws_bind = wb.create_sheet("骑手支付绑定")
            ws_bind.append(["城市", "团队名称", "骑手ID", "骑手姓名", "骑手身份证"])
            ws_bind.append(["三亚", "三亚一站", 1001, "测试甲", "460100199505051111"])
            ws_bind.append(["三亚", "三亚一站", 2002, "无关乙", "460100199505052222"])

            ws_app = wb.create_sheet("申请名单")
            ws_app.append(["团队名称", "骑手ID", "骑手姓名"])
            ws_app.append(["三亚一站", 1001, "测试甲"])

            roster = extract_applicant_roster(wb)
            matched = enrich_delivery_sheet_with_archive(ws, root, lambda *a: None, roster=roster)
            self.assertEqual(matched, 1)

            col_map = {}
            for c in range(1, ws.max_column + 1):
                v = ws.cell(3, c).value
                if v and v not in col_map:
                    col_map[v] = c
            self.assertEqual(ws.cell(4, col_map["入职日期"]).value, "2026-05-01")
            self.assertEqual(ws.cell(4, col_map["骑手类型"]).value, "兼职")
            self.assertNotIn("结算周期", col_map)
            self.assertNotIn("兼职价格", col_map)

            before, after = filter_worksheet_by_roster(wb, "骑手支付绑定", roster, ("骑手ID",), lambda *a: None)
            self.assertEqual((before, after), (2, 1))
            self.assertEqual(ws_bind.max_row, 2)
            self.assertEqual(ws_bind.cell(2, 3).value, 1001)

    def test_online_invitation_filters_by_month_and_new_rider_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pd.DataFrame(
                [
                    {"邀请人ID": "1001", "新人ID": "9999", "新人姓名": "非申请新人", "邀请时间": "2026-12-10"},
                    {"邀请人ID": "8888", "新人ID": "1001", "新人姓名": "申请新人旧月", "邀请时间": "2026-11-28"},
                    {"邀请人ID": "8888", "新人ID": "1001", "新人姓名": "申请新人当月", "邀请时间": "2026-12-15"},
                ]
            ).to_excel(root / "线上拉新.xlsx", index=False)

            wb = openpyxl.Workbook()
            roster = {"rider_ids": {"1001"}, "id_cards": set(), "names": {"申请新人当月"}}
            written = write_filtered_extra_sheet(
                wb,
                "线上拉新",
                root,
                ("线上拉新",),
                "2026-12",
                ("邀请时间",),
                lambda *a: None,
                roster=roster,
                id_col_candidates=("新人ID", "被邀请人ID", "骑手ID"),
            )
            self.assertEqual(written, 1)
            self.assertEqual(wb["线上拉新"].cell(2, 3).value, "申请新人当月")


if __name__ == "__main__":
    unittest.main()
