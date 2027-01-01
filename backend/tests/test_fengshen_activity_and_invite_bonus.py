import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from fengshen_activity_board import (
    TABLE_SPECS,
    merge_rider_activity_workbooks,
)
from fengshen_activity_trace import (
    append_activity_income_trace_sheet,
    build_monthly_activity_sheets,
)
from fengshen_merchant_exports import HEADERS, invitation_row


class InviteBonusAndActivityTraceTests(unittest.TestCase):
    def test_invitation_row_horizontal_stages_and_paid_totals(self):
        record = {
            "templateId": 2111932,
            "invitingParticipantId": 1125212371,
            "invitingParticipantName": "钟锰",
            "invitedParticipantId": 1154205036,
            "invitedName": "尹隆(尹隆)",
            "inviteMobile": "139****1032",
            "inviteStatus": 2,
            "inviteDate": "2026-09-24 11:37:22",
            "entryDate": "2026-09-24 13:19:33",
            "entryStatus": 1,
            "teamId": 917580878,
            "teamName": "深圳麻豆人-新沙站_新专送",
            "entryTeamId": 917580878,
            "entryTeamName": "深圳麻豆人-新沙站_新专送",
            "itemVOList": [
                {"activityId": 1, "instanceId": 10, "startDate": "2026-09-24", "endDate": "2026-10-23", "inviteStatus": 10},
                {"activityId": 2, "instanceId": 11, "startDate": "2026-09-24", "endDate": "2026-11-22", "inviteStatus": 12},
                {"activityId": 3, "instanceId": 12, "startDate": "2026-09-24", "endDate": "2026-12-22", "inviteStatus": 2},
            ],
        }
        template = {
            "templateId": 2111932,
            "rules": [
                {"grade": 1, "effectiveDays": 30, "invitingBonus": 970, "invitedBonus": 523},
                {"grade": 2, "effectiveDays": 60, "invitingBonus": 0, "invitedBonus": 523},
                {"grade": 3, "effectiveDays": 90, "invitingBonus": 0, "invitedBonus": 700},
            ],
        }
        row = invitation_row(record, city="深圳", template=template)
        self.assertEqual(len(row), len(HEADERS))
        self.assertEqual(row[5], "尹隆")
        self.assertEqual(row[12:15], ["2026-09-24至2026-10-23", "2026-09-24至2026-11-22", "2026-09-24至2026-12-22"])
        self.assertEqual(row[15:18], ["任务已打款", "任务已打款", "无效邀请"])
        self.assertEqual(row[18:24], [970, 0, 0, 523, 523, 0])
        self.assertEqual(row[24:27], [970, 1046, "第1、2期达标"])

    def test_invitation_row_missing_template_marks_paid_total_unknown(self):
        record = {
            "templateId": 999,
            "invitingParticipantId": 1,
            "invitingParticipantName": "A",
            "invitedParticipantId": 2,
            "invitedName": "B",
            "inviteStatus": 2,
            "entryStatus": 1,
            "itemVOList": [
                {"activityId": 1, "instanceId": 10, "startDate": "2026-09-24", "endDate": "2026-10-23", "inviteStatus": 10},
            ],
        }
        row = invitation_row(record, city="三亚", template=None)
        self.assertEqual(row[18:26], [0, 0, 0, 0, 0, 0, 0, 0])
        self.assertEqual(row[26], "第1期达标（第1期拉新配置缺失）")

    def test_build_monthly_activity_sheets_splits_by_type_and_omits_empty(self):
        target_rids = {"1125212371", "1154205036", "1136540181", "1101162074"}
        rider_names = {"1125212371": "钟锰", "1154205036": "尹隆", "1136540181": "潘烊烊", "1134008694": "钟项", "1101162074": "杨剑恒"}
        team_records = [
            {
                "templateId": 2411636,
                "invitingParticipantId": 1125212371,
                "invitingParticipantName": "钟锰",
                "invitedParticipantId": 1154205036,
                "invitedName": "尹隆(尹隆)",
                "inviteStatus": 2,
                "entryStatus": 1,
                "teamName": "新沙站",
                "entryTeamName": "新沙站",
                "itemVOList": [
                    {"startDate": "2026-09-24", "endDate": "2026-10-23", "inviteStatus": 10},
                ],
            }
        ]
        team_templates = {
            "2411636": {"templateId": 2411636, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1}]}
        }
        invite_board_rows = [
            {
                "邀请活动id": "2111932",
                "任务活动id": "115616236",
                "邀请人骑手id": "1134008694",
                "被邀请人骑手id": "1136540181",
                "邀请时间": "20260820",
                "邀请状态": "奖励已发放，待到账",
                "邀请人站点名称": "新沙站",
                "邀请人入职站点名称": "新沙站",
                "新人获得总奖励金额": "523",
                "老人奖励总奖励金额": "970",
            }
        ]
        short_board_rows = [
            {
                "courier_id": "1101162074",
                "team_id": "917576945",
                "bonus": "50",
                "activity_id": "510670174",
                "活动名称": "恶劣天气激励",
                "活动类型": "冲单奖",
                "start_date": "2026-10-13",
                "end_date": "2026-10-15",
                "latest_clear_date": "2026-10-17",
            },
            {
                "courier_id": "9999999",  # Not in target_rids -> filtered out
                "bonus": "50",
                "activity_id": "510670174",
                "start_date": "2026-10-13",
                "end_date": "2026-10-15",
                "latest_clear_date": "2026-10-17",
            },
        ]
        sheets = build_monthly_activity_sheets(
            city="深圳",
            month="2026-10",
            target_rids=target_rids,
            rider_names=rider_names,
            invite_board_rows=invite_board_rows,
            short_board_rows=short_board_rows,
            long_board_rows=[],
            team_invite_records=team_records,
            team_invite_templates=team_templates,
        )
        self.assertEqual(set(sheets.keys()), {"邀请记录", "短线活动明细"})
        self.assertNotIn("长线活动明细", sheets)
        inv_hdrs, inv_rows = sheets["邀请记录"]
        self.assertEqual(inv_hdrs, HEADERS)
        self.assertEqual(len(inv_rows), 2)
        short_hdrs, short_rows = sheets["短线活动明细"]
        self.assertEqual(len(short_rows), 1)
        self.assertEqual(short_rows[0][1], "1101162074")
        self.assertEqual(short_rows[0][2], "杨剑恒")

    def test_append_sheets_writes_standard_format_and_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bill.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["骑手ID", "骑手姓名", "骑手所属站点名称", "账单周期", "活动收入"])
            ws.append(["1101162074", "杨剑恒", "福永站", "2026-10", 50])
            wb.save(path)
            wb.close()

            with patch("fengshen_activity_trace.QuarkActivityBoardClient.fetch_table", side_effect=RuntimeError("看板超时")):
                res = append_activity_income_trace_sheet(
                    path, city="深圳", agency_id="31030116", month="2026-10", client=object()
                )
            self.assertEqual(res["status"], "degraded")
            wb2 = load_workbook(path)
            try:
                self.assertEqual(len(wb2.sheetnames), 1)
            finally:
                wb2.close()

    def test_merge_rider_activity_workbooks_general_numbers_and_style(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = []
            for city in ("深圳", "三亚"):
                p = root / f"{city}.xlsx"
                wb = Workbook()
                wb.remove(wb.active)
                for key in ("invite", "short", "long"):
                    ws = wb.create_sheet(TABLE_SPECS[key]["sheet"])
                    ws.append(["城市", "骑手ID", "bonus"])
                    ws.append([city, "1101162074", "50"])
                wb.save(p)
                wb.close()
                paths.append(p)
            target = root / "merged.xlsx"
            proof = merge_rider_activity_workbooks(paths, target, {"商家编号": "多个城市", "日期范围": "2026-11-01 至 2026-11-30"})
            self.assertEqual(proof["rows"], 6)
            wb_m = load_workbook(target)
            try:
                ws_s = wb_m["短线活动明细"]
                self.assertEqual(ws_s.freeze_panes, "A2")
                self.assertEqual(ws_s["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws_s["C1"].fill.fgColor.rgb, "FFFFFF00")
                self.assertTrue(ws_s["A1"].alignment.wrap_text)
                self.assertIsInstance(ws_s["B2"].value, int)
                self.assertIsInstance(ws_s["C2"].value, int)
                self.assertEqual(ws_s["B2"].number_format, "General")
            finally:
                wb_m.close()


if __name__ == "__main__":
    unittest.main()
