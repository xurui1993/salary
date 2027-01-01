import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from fengshen_activity_board import (
    TABLE_SPECS,
    merge_rider_activity_workbooks,
)
from fengshen_activity_trace import (
    ACTIVITY_TRACE_SHEET_TITLE,
    TRACE_HEADERS,
    append_activity_income_trace_sheet,
    build_activity_income_trace_rows,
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

    def test_build_activity_income_trace_rows_reconciles_all_sources(self):
        riders = [
            {"rider_id": "1125212371", "rider_name": "钟锰", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("1")},
            {"rider_id": "1154205036", "rider_name": "尹隆", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("1")},
            {"rider_id": "1136540181", "rider_name": "潘烊烊", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("523")},
            {"rider_id": "1101162074", "rider_name": "杨剑恒", "station": "福永站", "cycle": "2026-10", "bill_amount": Decimal("50")},
            {"rider_id": "999999", "rider_name": "未知骑手", "station": "福永站", "cycle": "2026-10", "bill_amount": Decimal("12")},
        ]
        rider_names = {"1125212371": "钟锰", "1154205036": "尹隆", "1136540181": "潘烊烊", "1134008694": "老骑手甲"}
        team_records = [
            {
                "templateId": 2411636,
                "invitingParticipantId": 1125212371,
                "invitingParticipantName": "钟锰",
                "invitedParticipantId": 1154205036,
                "invitedName": "尹隆",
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
                "邀请人骑手id": "1134008694",
                "被邀请人骑手id": "1136540181",
                "邀请时间": "20260820",
                "总达标期数": "1",
                "新人获得总奖励金额": "523",
                "老人奖励总奖励金额": "970",
            }
        ]
        short_board_rows = [
            {
                "courier_id": "1101162074",
                "bonus": "50",
                "activity_id": "510670174",
                "活动名称": "恶劣天气激励",
                "start_date": "2026-10-13",
                "end_date": "2026-10-15",
                "latest_clear_date": "2026-10-17",
            }
        ]
        rows = build_activity_income_trace_rows(
            city="深圳",
            month="2026-10",
            riders_with_activity=riders,
            rider_names=rider_names,
            invite_board_rows=invite_board_rows,
            short_board_rows=short_board_rows,
            long_board_rows=[],
            team_invite_records=team_records,
            team_invite_templates=team_templates,
        )
        by_rid = {r[2]: r for r in rows}
        self.assertEqual(by_rid["1125212371"][6], "拉新-老骑手")
        self.assertEqual(by_rid["1125212371"][9], "1154205036")
        self.assertEqual(by_rid["1125212371"][15], "已核对一致")
        self.assertEqual(by_rid["1154205036"][6], "拉新-新人")
        self.assertEqual(by_rid["1154205036"][9], "1125212371")
        self.assertEqual(by_rid["1154205036"][15], "已核对一致")
        self.assertEqual(by_rid["1136540181"][6], "拉新-新人")
        self.assertEqual(by_rid["1136540181"][9], "1134008694")
        self.assertEqual(by_rid["1136540181"][10], "老骑手甲")
        self.assertEqual(by_rid["1136540181"][15], "已核对一致")
        self.assertEqual(by_rid["1101162074"][6], "短线活动")
        self.assertEqual(by_rid["1101162074"][15], "已核对一致")
        self.assertEqual(by_rid["999999"][6], "未匹配")
        self.assertEqual(by_rid["999999"][15], "未匹配")

    def test_append_trace_sheet_degrades_gracefully_on_api_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bill.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["骑手ID", "骑手姓名", "骑手所属站点名称", "账单周期", "活动收入"])
            ws.append(["1001", "测试骑手", "测试站", "2026-10", 88])
            wb.save(path)
            wb.close()

            with patch("fengshen_activity_trace.QuarkActivityBoardClient.fetch_table", side_effect=RuntimeError("看板超时")):
                res = append_activity_income_trace_sheet(
                    path, city="深圳", agency_id="31030116", month="2026-10", client=object()
                )
            self.assertEqual(res["status"], "degraded")
            wb2 = load_workbook(path, read_only=True, data_only=True)
            try:
                self.assertIn(ACTIVITY_TRACE_SHEET_TITLE, wb2.sheetnames)
                self.assertEqual(wb2.active.title, wb2.sheetnames[0])
                trace_rows = list(wb2[ACTIVITY_TRACE_SHEET_TITLE].iter_rows(values_only=True))
                self.assertEqual(list(trace_rows[0]), TRACE_HEADERS)
                self.assertEqual(trace_rows[1][6], "溯源异常")
                self.assertEqual(trace_rows[1][15], "接口异常未核对")
            finally:
                wb2.close()

    def test_merge_rider_activity_workbooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = []
            for city in ("深圳", "三亚"):
                p = root / f"{city}.xlsx"
                wb = Workbook()
                wb.remove(wb.active)
                for key in ("invite", "short", "long"):
                    ws = wb.create_sheet(TABLE_SPECS[key]["sheet"])
                    ws.append(["城市", "字段A"])
                    ws.append([city, f"{key}_val"])
                wb.save(p)
                wb.close()
                paths.append(p)
            target = root / "merged.xlsx"
            proof = merge_rider_activity_workbooks(paths, target, {"商家编号": "多个城市", "日期范围": "2026-11-01 至 2026-11-30"})
            self.assertEqual(proof["rows"], 6)
            wb_m = load_workbook(target, read_only=True, data_only=True)
            try:
                self.assertEqual(list(wb_m["邀请活动明细"].iter_rows(values_only=True))[1:], [("深圳", "invite_val"), ("三亚", "invite_val")])
                self.assertEqual(list(wb_m["短线活动明细"].iter_rows(values_only=True))[1:], [("深圳", "short_val"), ("三亚", "short_val")])
            finally:
                wb_m.close()


if __name__ == "__main__":
    unittest.main()
