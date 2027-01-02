import datetime as dt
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
    MONTHLY_INVITATION_HEADERS,
    _compute_remaining_deficits,
    _read_monthly_bill_riders,
    _write_activity_sheets_into_workbook,
    append_activity_income_trace_sheet,
    build_monthly_activity_sheets,
    format_and_enrich_rider_monthly_fast,
)
from fengshen_merchant_exports import HEADERS, invitation_row, invitation_rows_for_record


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
        rows = invitation_rows_for_record(record, city="深圳", template=template)
        self.assertEqual(len(HEADERS), 30)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]), 30)
        self.assertEqual(rows[0][5], "尹隆")
        self.assertEqual(rows[0][12:15], ["2026-09-24至2026-10-23", "2026-09-24至2026-11-22", "2026-09-24至2026-12-22"])
        self.assertEqual(rows[0][15:18], ["任务已打款", "任务已打款", "无效邀请"])
        self.assertEqual(rows[0][18:22], [2610, "第1期", 970, 523])
        self.assertEqual(rows[1][18:22], [2611, "第2期", 0, 523])
        # Single-month filter
        filtered = invitation_rows_for_record(record, city="深圳", template=template, target_months={"2026-11"})
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0][18:22], [2611, "第2期", 0, 523])
        # Unmatched month leaves S-V blank
        unmatched = invitation_rows_for_record(record, city="深圳", template=template, target_months={"2026-12"})
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0][18:22], ["", "", "", ""])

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
        self.assertEqual(row[18:22], [2610, "第1期（第1期配置缺失）", 0, 0])

    def test_build_monthly_activity_sheets_splits_by_type_and_omits_empty(self):
        from decimal import Decimal
        target_riders = {
            "1125212371": {"rider_id": "1125212371", "rider_name": "钟锰", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("1")},
            "1154205036": {"rider_id": "1154205036", "rider_name": "尹隆", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("1")},
            "1136540181": {"rider_id": "1136540181", "rider_name": "潘烊烊", "station": "新沙站", "cycle": "2026-10", "bill_amount": Decimal("523")},
            "1101162074": {"rider_id": "1101162074", "rider_name": "杨剑恒", "station": "福永站", "cycle": "2026-10", "bill_amount": Decimal("50")},
        }
        rider_names = {"1125212371": "钟锰", "1154205036": "尹隆", "1136540181": "潘烊烊", "1101162074": "杨剑恒"}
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
            },
            {
                # Different month (2026-11) -> MUST NOT enter 2026-10 sheet!
                "templateId": 2411636,
                "invitingParticipantId": 1125212371,
                "invitingParticipantName": "钟锰",
                "invitedParticipantId": 88888888,
                "invitedName": "跨月新人",
                "inviteStatus": 2,
                "entryStatus": 1,
                "teamName": "新沙站",
                "entryTeamName": "新沙站",
                "itemVOList": [
                    {"startDate": "2026-10-24", "endDate": "2026-11-22", "inviteStatus": 10},
                ],
            },
        ]
        team_templates = {
            "2411636": {"templateId": 2411636, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1}]}
        }
        short_board_rows = [
            {
                "courier_id": "1101162074",
                "team_id": "917576945",
                "bonus": "50",
                "activity_id": "510670174",
                "活动名称": "恶劣天气激励",
                "活动类型": "冲单奖",
                "是否直连活动": "非直连",
                "start_date": "2026-10-13",
                "end_date": "2026-10-15",
                "latest_clear_date": "2026-10-17",
            },
            {
                "courier_id": "9999999",
                "bonus": "50",
                "activity_id": "510670174",
                "是否直连活动": "非直连",
                "start_date": "2026-10-13",
                "end_date": "2026-10-15",
                "latest_clear_date": "2026-10-17",
            },
        ]
        sheets = build_monthly_activity_sheets(
            city="深圳",
            month="2026-10",
            target_riders=target_riders,
            rider_names=rider_names,
            short_board_rows=short_board_rows,
            long_board_rows=[],
            team_invite_records=team_records,
            team_invite_templates=team_templates,
        )
        self.assertEqual(set(sheets.keys()), {"邀请记录", "短线活动明细", "未匹配活动收入"})
        self.assertNotIn("长线活动明细", sheets)
        inv_hdrs, inv_rows = sheets["邀请记录"]
        self.assertEqual(inv_hdrs, MONTHLY_INVITATION_HEADERS)
        self.assertEqual(len(inv_hdrs), 30)
        self.assertEqual(len(inv_rows), 1)  # Only 2026-10 paid referral, NOT 2026-11!
        self.assertEqual(len(inv_rows[0]), 30)
        self.assertEqual(inv_rows[0][5], "尹隆")
        self.assertEqual(inv_rows[0][18:22], [2610, "第1期", 1, 1])  # S(发放月份), T(达标期数, 无"本期"/"账单一致"), U(老), V(新)
        short_hdrs, short_rows = sheets["短线活动明细"]
        self.assertEqual(len(short_hdrs), 18)
        self.assertEqual(len(short_rows), 1)
        self.assertEqual(short_rows[0][13], 2610)
        self.assertEqual(short_rows[0][-1], "计入月度账单")
        _, unmatched_rows = sheets["未匹配活动收入"]
        self.assertEqual(len(unmatched_rows), 1)
        self.assertEqual(unmatched_rows[0][2], "1136540181")
        self.assertIn("历史拉新", unmatched_rows[0][6])

    def test_s2_two_tier_lag_catches_unmatched_without_duplicating_matched(self):
        from decimal import Decimal
        target_riders = {
            "100": {"rider_id": "100", "rider_name": "已命中老骑手", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "200": {"rider_id": "200", "rider_name": "月末延迟新人", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("1")},
        }
        team_records = [
            {
                "templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "已命中老骑手",
                "invitedParticipantId": 101, "invitedName": "当月新人", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-11-15", "endDate": "2026-12-14", "inviteStatus": 10}],
            },
            {
                # Same inviter 100, ended 11-28: MUST NOT be added because 100 already matched in Tier 1!
                "templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "已命中老骑手",
                "invitedParticipantId": 102, "invitedName": "上月已结算新人", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-10-30", "endDate": "2026-11-28", "inviteStatus": 10}],
            },
            {
                # Rider 200 NOT matched in Tier 1, ended 11-29: MUST be caught by Tier 2 lag fallback!
                "templateId": 1, "invitingParticipantId": 999, "invitingParticipantName": "他人",
                "invitedParticipantId": 200, "invitedName": "月末延迟新人", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-10-31", "endDate": "2026-11-29", "inviteStatus": 10}],
            },
        ]
        tpls = {"1": {"templateId": 1, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1}]}}
        sheets = build_monthly_activity_sheets(
            city="三亚", month="2026-12", target_riders=target_riders, rider_names={},
            short_board_rows=[], long_board_rows=[], team_invite_records=team_records, team_invite_templates=tpls,
        )
        self.assertEqual(set(sheets.keys()), {"邀请记录"})
        inv_rows = sheets["邀请记录"][1]
        self.assertEqual(len(inv_rows), 2)
        self.assertEqual([r[5] for r in inv_rows], ["当月新人", "月末延迟新人"])
        self.assertEqual(inv_rows[1][18:22], [2612, "第1期", 0, 1])  # S(2612), T(第1期, 无冗余后缀), U(0), V(1)
        # Verify S1:V1 yellow header fill (#FFFFFF00) and native numeric/row heights when written to workbook
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ub.xlsx"
            wb = Workbook()
            ws0 = wb.active
            ws0.append(["账单ID", "骑手ID"])
            ws0.append(["bill_1", "100"])
            wb.save(p); wb.close()
            _write_activity_sheets_into_workbook(p, sheets)
            wb2 = load_workbook(p)
            try:
                ws = wb2["邀请记录"]
                self.assertEqual(ws["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws["R1"].fill.fgColor.rgb, "FFFCE6D5")
                for col_coord in ("S1", "T1", "U1", "V1"):
                    self.assertEqual(ws[col_coord].fill.fgColor.rgb, "FFFFFF00")
                for col_coord in ("W1", "X1", "Y1", "Z1", "AA1", "AB1", "AC1", "AD1"):
                    self.assertEqual(ws[col_coord].fill.fgColor.rgb, "FFDDEBF7")
                self.assertEqual(ws["S2"].value, 2612)
                self.assertIsInstance(ws["S2"].value, int)
                self.assertEqual(ws.row_dimensions[1].height, 30)
                self.assertEqual(ws.row_dimensions[2].height, 20)
            finally:
                wb2.close()

    def test_deficit_driven_review_status_and_quark_board_invite_fallback(self):
        from decimal import Decimal
        target_riders = {
            "534406911": {"rider_id": "534406911", "rider_name": "倪胜龙", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "247172140": {"rider_id": "247172140", "rider_name": "蒋霖", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("2")},
            "546252348": {"rider_id": "546252348", "rider_name": "祝煜皓", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "280445148": {"rider_id": "280445148", "rider_name": "赵得凯", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "118839265": {"rider_id": "118839265", "rider_name": "李栋", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "999000111": {"rider_id": "999000111", "rider_name": "历史老拉新骑手", "station": "金盏站", "cycle": "2026-12", "bill_amount": Decimal("1")},
        }
        team_records = [
            {
                # Tier-1 paid: 蒋霖 -> 祝煜皓 (1元 each)
                "templateId": 2409916, "invitingParticipantId": 247172140, "invitingParticipantName": "蒋霖",
                "invitedParticipantId": 546252348, "invitedName": "祝煜皓", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-09-07", "endDate": "2026-12-05", "inviteStatus": 10}],
            },
            {
                # Tier-2b review (status=1) in current month: 倪胜龙 -> 蒋霖 (fills 倪胜龙 1元 + 蒋霖 deficit 1元)
                "templateId": 2409916, "invitingParticipantId": 534406911, "invitingParticipantName": "倪胜龙",
                "invitedParticipantId": 247172140, "invitedName": "蒋霖", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [
                    {"startDate": "2026-09-07", "endDate": "2026-10-06", "inviteStatus": 1},
                    {"startDate": "2026-09-07", "endDate": "2026-11-05", "inviteStatus": 10},
                    {"startDate": "2026-09-07", "endDate": "2026-12-05", "inviteStatus": 1},
                ],
            },
            {
                # Review status=1 for already-balanced rider 546252348 -> MUST NOT be added (deficit == 0)!
                "templateId": 2409916, "invitingParticipantId": 546252348, "invitingParticipantName": "祝煜皓",
                "invitedParticipantId": 77777777, "invitedName": "无关新人", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-11-10", "endDate": "2026-12-09", "inviteStatus": 1}],
            },
        ]
        tpls = {
            "2409916": {
                "templateId": 2409916,
                "rules": [
                    {"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1},
                    {"grade": 2, "effectiveDays": 60, "invitingBonus": 1, "invitedBonus": 1},
                    {"grade": 3, "effectiveDays": 90, "invitingBonus": 1, "invitedBonus": 1},
                ],
            }
        }
        invite_board_rows = [
            # Rolled off live API (~90d): 2026-09-02 stage 3 ends 2026-11-30 (in lag window) -> MUST match!
            {"邀请活动id": "2409916", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260902", "任务活动id": "118073052",
             "邀请人骑手id": "280445148", "被邀请人骑手id": "118839265", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
            {"邀请活动id": "2409916", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260902", "任务活动id": "118073054",
             "邀请人骑手id": "280445148", "被邀请人骑手id": "118839265", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
            {"邀请活动id": "2409916", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260902", "任务活动id": "118073056",
             "邀请人骑手id": "280445148", "被邀请人骑手id": "118839265", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
            # Stale >4-month referral (2026-07-01): stage 3 ended 2026-09-28 -> MUST NOT match!
            {"邀请活动id": "1000001", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260701", "任务活动id": "10001",
             "邀请人骑手id": "999000111", "被邀请人骑手id": "999000222", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
            {"邀请活动id": "1000001", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260701", "任务活动id": "10002",
             "邀请人骑手id": "999000111", "被邀请人骑手id": "999000222", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
            {"邀请活动id": "1000001", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260701", "任务活动id": "10003",
             "邀请人骑手id": "999000111", "被邀请人骑手id": "999000222", "邀请人站点名称": "金盏站", "邀请人入职站点名称": "金盏站",
             "老人奖励总奖励金额": "1", "新人获得总奖励金额": "1"},
        ]
        sheets = build_monthly_activity_sheets(
            city="北京", month="2026-12", target_riders=target_riders,
            rider_names={"280445148": "赵得凯", "118839265": "李栋"},
            short_board_rows=[], long_board_rows=[],
            team_invite_records=team_records, team_invite_templates=tpls,
            invite_board_rows=invite_board_rows,
        )
        inv_rows = sheets["邀请记录"][1]
        self.assertEqual(len(inv_rows), 3)
        self.assertEqual(sum(r[20] + r[21] for r in inv_rows), 6)
        self.assertEqual(inv_rows[0][18:20], [2612, "第1期"])
        self.assertEqual(inv_rows[1][18:20], [2612, "第3期"])
        self.assertEqual(inv_rows[2][18:20], [2612, "第3期"])
        # No row should ever contain "本期" or "账单一致"
        for row in inv_rows:
            self.assertNotIn("本期", str(row[19]))
            self.assertNotIn("账单一致", str(row[19]))
        # Only the stale >4-month rider 999000111 remains in 未匹配活动收入
        unm_rows = sheets["未匹配活动收入"][1]
        self.assertEqual(len(unm_rows), 1)
        self.assertEqual(unm_rows[0][2], "999000111")

    def test_universal_t2_excludes_next_month_and_handles_midnight_boundary_and_long(self):
        from decimal import Decimal
        # Month 2026-12:
        # - end=2026-11-29 (+2d=12-01) -> Dec Tier-1
        # - end=2026-12-29 (+2d=12-31) -> Midnight boundary (deficit-driven: only ee=200 has deficit 1, er=100 already 0)
        # - end=2026-12-30 (+2d=01-01) & end=2026-12-31 (+2d=01-02) -> MUST NOT enter Dec!
        # - Long activity ending 2026-11-29 (+2d=12-01) -> Dec!
        target_riders = {
            "100": {"rider_id": "100", "rider_name": "李金鹏", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("1")},
            "200": {"rider_id": "200", "rider_name": "张壮壮", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("2")},
            "300": {"rider_id": "300", "rider_name": "长线骑手", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("120")},
        }
        team_records = [
            {
                "templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "李金鹏",
                "invitedParticipantId": 200, "invitedName": "张壮壮", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [
                    {"startDate": "2026-10-31", "endDate": "2026-11-29", "inviteStatus": 10},
                    {"startDate": "2026-10-31", "endDate": "2026-12-29", "inviteStatus": 10},
                ],
            },
            {
                # Ends 2026-12-31 -> settles 2027-01-02 -> MUST NOT enter Dec!
                "templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "李金鹏",
                "invitedParticipantId": 999, "invitedName": "跨年新人", "inviteStatus": 2, "entryStatus": 1,
                "itemVOList": [{"startDate": "2026-12-02", "endDate": "2026-12-31", "inviteStatus": 10}],
            },
        ]
        tpls = {"1": {"templateId": 1, "rules": [
            {"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1},
            {"grade": 2, "effectiveDays": 60, "invitingBonus": 1, "invitedBonus": 1},
        ]}}
        long_rows = [
            {
                "运力线骑手id": "300", "平台骑手id": "300", "代理商id": "31029692",
                "活动名称": "11月末长线", "活动开始日期": "2026-11-01", "活动结束日期": "2026-11-29",
                "是否达标": "是", "总奖励": "120",
            },
            {
                # Other agency_id -> MUST be filtered out!
                "运力线骑手id": "300", "平台骑手id": "300", "代理商id": "99999999",
                "活动名称": "外城长线", "活动开始日期": "2026-11-01", "活动结束日期": "2026-11-29",
                "是否达标": "是", "总奖励": "500",
            },
        ]
        sheets = build_monthly_activity_sheets(
            city="北京", month="2026-12", target_riders=target_riders, rider_names={},
            short_board_rows=[], long_board_rows=long_rows,
            team_invite_records=team_records, team_invite_templates=tpls, agency_id="31029692",
        )
        self.assertEqual(set(sheets.keys()), {"邀请记录", "长线活动明细"})
        inv_rows = sheets["邀请记录"][1]
        self.assertEqual(len(inv_rows), 1)
        self.assertEqual(inv_rows[0][18:22], [2612, "第1、2期", 1, 2])
        self.assertEqual(len(sheets["长线活动明细"][1]), 1)
        self.assertEqual(sheets["长线活动明细"][1][0][17], 2612)
        self.assertEqual(_compute_remaining_deficits(target_riders, sheets), {})

    def test_discrepancy_suffix_only_added_on_mismatch(self):
        from decimal import Decimal
        target_riders = {
            "100": {"rider_id": "100", "rider_name": "老骑手", "station": "S1", "cycle": "2026-12", "bill_amount": Decimal("5")},
        }
        team_records = [{
            "templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "老骑手",
            "invitedParticipantId": 200, "invitedName": "新人", "inviteStatus": 2, "entryStatus": 1,
            "itemVOList": [{"startDate": "2026-11-15", "endDate": "2026-12-14", "inviteStatus": 10}],
        }]
        tpls = {"1": {"templateId": 1, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 0}]}}
        sheets = build_monthly_activity_sheets(
            city="北京", month="2026-12", target_riders=target_riders, rider_names={},
            short_board_rows=[], long_board_rows=[], team_invite_records=team_records, team_invite_templates=tpls,
        )
        inv_rows = sheets["邀请记录"][1]
        self.assertEqual(inv_rows[0][19], "第1期｜老骑手账单差额+4")

    def test_single_pass_format_and_enrich_filters_separation_and_converts_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw.xlsx"
            out = Path(tmp) / "out.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "骑手薪资文件"
            ws.append(["前置说明行"])
            ws.append(["账单ID", "代理商ID", "骑手所属站点ID", "骑手所属站点名称", "骑手ID", "骑手姓名", "账单周期", "创建日期", "活动收入"])
            ws.append(["BILL001", "31029692", "917580878", "普通站", "1001", "张三", "2026-12", "2026-12-01", "0.00"])
            ws.append(["BILL002", "31029692", "917580879", "某站-取分离", "1002", "李四", "2026-12", "2026-12-01", "0.00"])
            wb.save(raw); wb.close()
            res = format_and_enrich_rider_monthly_fast(
                raw, out, city="北京", include_separation=False,
            )
            self.assertEqual(res["separation"], {"column": "骑手所属站点名称", "rows_before": 2, "rows_after": 1})
            wb2 = load_workbook(out)
            try:
                ws2 = wb2["骑手薪资文件"]
                self.assertEqual(ws2.max_row, 2)
                self.assertEqual(ws2["B2"].value, 31029692)
                self.assertIsInstance(ws2["B2"].value, int)
                self.assertEqual(ws2["C2"].value, 917580878)
                self.assertIsInstance(ws2["C2"].value, int)
                self.assertEqual(ws2["G2"].value, "2026-12")
                self.assertIsInstance(ws2["H2"].value, (dt.date, dt.datetime))
                self.assertEqual(ws2["I2"].value, 0)
            finally:
                wb2.close()

    def test_board_exact_effective_days_and_short_plus_invite_deficit_trigger(self):
        from decimal import Decimal
        # Simulates Shanghai 60-day single-stage + Shenzhen short(38) + invite(700) = 738 + multi-station bill sum
        target_riders = {
            "1083800407": {"rider_id": "1083800407", "rider_name": "王美丽", "station": "万镇路", "cycle": "2026-11", "bill_amount": Decimal("940")},
            "1146110074": {"rider_id": "1146110074", "rider_name": "朱世玉", "station": "万镇路", "cycle": "2026-11", "bill_amount": Decimal("2820")},
            "1136540181": {"rider_id": "1136540181", "rider_name": "潘烊烊", "station": "新沙站", "cycle": "2026-11", "bill_amount": Decimal("738")},
        }
        short_rows = [{
            "courier_id": "1136540181", "代理商id": "31030116", "bonus": "38", "是否直连活动": "非直连",
            "start_date": "2026-11-08", "end_date": "2026-11-08", "latest_clear_date": "2026-11-10",
        }]
        # Step 1 without invite_board_rows: _compute_remaining_deficits MUST detect 潘烊烊's +700 deficit even though he matched short!
        s1 = build_monthly_activity_sheets(
            city="上海", month="2026-11", target_riders=target_riders, rider_names={},
            short_board_rows=short_rows, long_board_rows=[], agency_id="31030116",
        )
        defs = _compute_remaining_deficits(target_riders, s1)
        self.assertEqual(defs, {"1083800407": Decimal("940"), "1146110074": Decimal("2820"), "1136540181": Decimal("700")})

        # Step 2 with invite_board_rows + exact template effectiveDays=60 and 30/60/90
        tpls = {
            "2039372": {"templateId": 2039372, "rules": [{"grade": 1, "effectiveDays": 60, "invitingBonus": 940, "invitedBonus": 2820}]},
            "2111932": {"templateId": 2111932, "rules": [
                {"grade": 1, "effectiveDays": 30, "invitingBonus": 970, "invitedBonus": 523},
                {"grade": 2, "effectiveDays": 60, "invitingBonus": 0, "invitedBonus": 523},
                {"grade": 3, "effectiveDays": 90, "invitingBonus": 0, "invitedBonus": 700},
            ]},
        }
        invite_board_rows = [
            {"邀请活动id": "2039372", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260826", "任务活动id": "115242361",
             "邀请人骑手id": "1083800407", "被邀请人骑手id": "1146110074", "老人奖励总奖励金额": "940", "新人获得总奖励金额": "2820"},
            {"邀请活动id": "2111932", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260820", "任务活动id": "115616236",
             "邀请人骑手id": "1134008694", "被邀请人骑手id": "1136540181", "老人奖励总奖励金额": "970", "新人获得总奖励金额": "523"},
            {"邀请活动id": "2111932", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260820", "任务活动id": "115616237",
             "邀请人骑手id": "1134008694", "被邀请人骑手id": "1136540181", "老人奖励总奖励金额": "0", "新人获得总奖励金额": "523"},
            {"邀请活动id": "2111932", "邀请状态": "奖励已发放，待到账", "邀请时间": "20260820", "任务活动id": "115616238",
             "邀请人骑手id": "1134008694", "被邀请人骑手id": "1136540181", "老人奖励总奖励金额": "0", "新人获得总奖励金额": "700"},
        ]
        s2 = build_monthly_activity_sheets(
            city="上海", month="2026-11", target_riders=target_riders, rider_names={},
            short_board_rows=short_rows, long_board_rows=[],
            team_invite_templates=tpls, invite_board_rows=invite_board_rows, agency_id="31030116",
        )
        self.assertEqual(_compute_remaining_deficits(target_riders, s2), {})
        self.assertNotIn("未匹配活动收入", s2)
        self.assertEqual(len(s2["邀请记录"][1]), 2)

    def test_read_monthly_bill_riders_accumulates_cross_station_rows(self):
        from decimal import Decimal
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "multi_station.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["骑手ID", "骑手姓名", "骑手所属站点名称", "账单周期", "活动收入"])
            ws.append(["1001", "跨站骑手", "A站", "2026-11", 10])
            ws.append(["1001", "跨站骑手", "B站", "2026-11", 25])
            wb.save(p); wb.close()
            riders, _ = _read_monthly_bill_riders(p)
            self.assertEqual(riders["1001"]["bill_amount"], Decimal("35"))
            self.assertEqual(riders["1001"]["station"], "A站 / B站")

    def test_append_sheets_writes_standard_format_and_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bill.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["骑手ID", "骑手姓名", "骑手所属站点名称", "账单周期", "活动收入"])
            ws.append(["1101162074", "杨剑恒", "福永站", "2026-10", 50])
            wb.save(path)
            wb.close()

            with patch("fengshen_activity_board.QuarkActivityBoardClient.fetch_table", side_effect=RuntimeError("看板超时")):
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
                self.assertEqual(wb_m.sheetnames, ["邀请活动明细", "短线活动明细", "长线活动明细"])
                self.assertNotIn("采集记录", wb_m.sheetnames)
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

    def test_enrichment_dedupe_priority_unmatched_rules_and_excel_types(self):
        from fengshen_invite_enrichment import (
            ENRICH_HEADERS,
            LANORANGE_UNJOINED,
            build_lanorange_index_from_rows,
            enrich_invitation_rows_30,
            load_lanorange_index_cache,
            save_lanorange_index_cache,
        )
        from fengshen_merchant_exports import write_invitation_workbook

        # 1. Duplicate priority: 在职 beats 离职; same status -> latest 入职日期 wins
        lo_headers = ["身份证号", "在职状态", "骑手类型", "招聘来源", "是否寒暑假工", "入职日期", "推荐人/招聘人"]
        lo_rows = [
            ["440301199001011234", "离职", "兼职", "旧渠道", "是", "2026-12-20", "旧推荐人"],
            ["440301199001011234", "在职", "全职", "直招", "否", "2026-10-01", "王站长"],
            ["440301199001011234", "在职", "全职", "内推", "否", "2026-11-15", "李推荐"],
            ["44030119950505123X", "离职", "兼职", "三方", "是", "2026-09-01", "张旧"],
            ["44030119950505123x", "离职", "兼职", "校园", "是", "2026-11-01", "赵新"],
        ]
        lo_idx = build_lanorange_index_from_rows(lo_headers, lo_rows)
        self.assertEqual(lo_idx["440301199001011234"], ["在职", "全职", "内推", "否", "2026-11-15", "李推荐"])
        self.assertEqual(lo_idx["44030119950505123X"], ["离职", "兼职", "校园", "是", "2026-11-01", "赵新"])

        # 2. Enrich 3 rows: matched, unmatched-in-lanorange, missing-idcard
        base_rows = [
            ["三亚", 1, "1001", "老A", "2001", "新A", "S1", "S1", "有效邀请", "", "", "已入职", "-", "-", "-", "-", "-", "-", 2612, "第1期", 1, 1],
            ["三亚", 1, "1001", "老A", "2002", "新B", "S1", "S1", "有效邀请", "", "", "已入职", "-", "-", "-", "-", "-", "-", 2612, "第1期", 1, 1],
            ["三亚", 1, "1001", "老A", "2003", "新C", "S1", "S1", "进行中", "", "", "未入职", "-", "-", "-", "-", "-", "-", "", "", "", ""],
        ]
        id_map = {
            "1001": "110101198801010011",
            "2001": "440301199001011234",
            "2002": "440301199909098888",
        }
        enriched = enrich_invitation_rows_30(base_rows, id_map=id_map, lanorange_index=lo_idx, lanorange_available=True)
        self.assertEqual(len(enriched[0]), 30)
        self.assertEqual(enriched[0][22:30], ["110101198801010011", "440301199001011234", "在职", "全职", "内推", "否", "2026-11-15", "李推荐"])
        # Unmatched new rider: only 在职状态 = 蓝橙未入职, remaining 5 blank
        self.assertEqual(enriched[1][22:30], ["110101198801010011", "440301199909098888", LANORANGE_UNJOINED, "", "", "", "", ""])
        # Missing new rider ID card: all 6 Lanorange cols blank
        self.assertEqual(enriched[2][22:30], ["110101198801010011", "", "", "", "", "", "", ""])

        # 3. Degraded mode (lanorange_available=False): keeps IDs, NEVER writes 蓝橙未入职
        degraded = enrich_invitation_rows_30(base_rows, id_map=id_map, lanorange_index={}, lanorange_available=False)
        self.assertEqual(degraded[1][22:30], ["110101198801010011", "440301199909098888", "", "", "", "", "", ""])

        # 4. Write workbook & verify 18-digit ID cards stay text, 入职日期 is native date, W1:AD1 light blue
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inv30.xlsx"
            write_invitation_workbook(p, enriched)
            wb = load_workbook(p)
            try:
                ws = wb["邀请记录"]
                self.assertEqual([ws.cell(1, c).value for c in range(23, 31)], list(ENRICH_HEADERS))
                self.assertEqual(ws["W1"].fill.fgColor.rgb, "FFDDEBF7")
                self.assertEqual(ws["AD1"].fill.fgColor.rgb, "FFDDEBF7")
                self.assertEqual(ws["W2"].value, "110101198801010011")
                self.assertEqual(ws["W2"].data_type, "s")
                self.assertEqual(ws["X2"].value, "440301199001011234")
                self.assertEqual(ws["X2"].data_type, "s")
                self.assertGreaterEqual(ws.column_dimensions["W"].width, 22)
                self.assertIsInstance(ws["AC2"].value, (dt.date, dt.datetime))
                self.assertEqual(ws["Y3"].value, LANORANGE_UNJOINED)
                self.assertIsNone(ws["Z3"].value)
            finally:
                wb.close()

            # 5. Cache round-trip
            cdir = Path(tmp) / "lo_cache"
            save_lanorange_index_cache(lo_idx, raw_rows=5, offline_referrals=[["深圳", "站A", "2026-12-01", "1001", "新A", "推A", "110101198801010011", "440301199001011234", "在职", "全职", "否", "内推"]], cache_dir=cdir)
            loaded = load_lanorange_index_cache(cache_dir=cdir)
            self.assertEqual(loaded, lo_idx)

    def test_offline_referrals_filters_types_month_sync_and_summary_merge(self):
        from fengshen_invite_enrichment import (
            OFFLINE_REFERRAL_HEADERS,
            OFFLINE_REFERRAL_SHEET_TITLE,
            extract_offline_referrals_from_rows,
            filter_offline_referrals,
            load_lanorange_bundle_cache,
            save_lanorange_index_cache,
        )
        from fengshen_merchant_exports import HEADERS, write_invitation_workbook
        from invitation_summary import merge_invitation_workbooks

        raw_hdrs = [
            "项目", "城市", "站点", "入职日期", "骑手ID", "姓名",
            "推荐人/招聘人", "推荐人身份证号", "身份证号", "在职状态", "骑手类型", "是否寒暑假工", "招聘来源",
        ]
        raw_rows = [
            # Keep: 深圳, 淘闪专送, 全职, 骑手内推, Dec 2026
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-15", "110001", "张三", "老王", "440301198801011234", "440301199901015678", "在职", "全职", "否", "骑手内推"],
            # Keep: 深圳, 淘宝闪购, 全职, 自荐(内推) half-width, Nov 2026, 离职 (still kept!)
            ["淘宝闪购", "深圳市", "深圳-新沙站", "2026-11-20", "110002", "李四", "老赵", "44030119850101123x", "44030119980101567X", "离职", "全职", "是", "自荐(内推)"],
            # Keep: 宁波, 淘闪专送, 全职, 兼职转全职, Dec 2026
            ["淘闪专送", "宁波市", "宁波-海曙站", "2026-12-20", "220001", "王五", "老周", "330201198601011111", "330201199701012222", "在职", "全职", "否", "兼职转全职"],
            # Drop: 小象超市 (wrong project)
            ["小象超市", "深圳市", "深圳小象", "2026-12-10", "110003", "小象人", "老王", "440301198801011234", "440301199901010001", "在职", "全职", "否", "内推"],
            # Drop: 兼职 (wrong rider type)
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-10", "110004", "兼职人", "老王", "440301198801011234", "440301199901010002", "在职", "兼职", "否", "内推"],
            # Drop: 站点自招 (wrong source)
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-10", "110005", "自招人", "老王", "440301198801011234", "440301199901010003", "在职", "全职", "否", "站点自招"],
            # Drop: missing 骑手ID
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-10", "", "无ID", "老王", "440301198801011234", "440301199901010004", "在职", "全职", "否", "管理内推"],
            # Drop: missing 推荐人/招聘人
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-10", "110006", "无推名", "", "440301198801011234", "440301199901010005", "在职", "全职", "否", "兼转全"],
            # Drop: missing 推荐人身份证号
            ["淘闪专送", "深圳市", "深圳-福永站", "2026-12-10", "110007", "无推证", "老王", "", "440301199901010006", "在职", "全职", "否", "骑手自荐"],
        ]
        extracted = extract_offline_referrals_from_rows(raw_hdrs, raw_rows)
        self.assertEqual(len(extracted), 3)
        # Sorted by 入职日期 descending: 2026-12-20 (宁波), 2026-12-15 (深圳), 2026-11-20 (深圳)
        self.assertEqual([r[0] for r in extracted], ["宁波", "深圳", "深圳"])
        self.assertEqual([r[2] for r in extracted], ["2026-12-20", "2026-12-15", "2026-11-20"])
        self.assertEqual(extracted[2][6], "44030119850101123X")  # uppercased X

        # Filter by city & month
        sz_all = filter_offline_referrals(extracted, city="深圳", target_months=None)
        self.assertEqual(len(sz_all), 2)
        sz_dec = filter_offline_referrals(extracted, city="深圳", target_months={"2026-12"})
        self.assertEqual(len(sz_dec), 1)
        self.assertEqual(sz_dec[0][3], "110001")
        nb_all = filter_offline_referrals(extracted, city="宁波", target_months=None)
        self.assertEqual(len(nb_all), 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Bundle v2 cache round-trip
            save_lanorange_index_cache({}, raw_rows=9, offline_referrals=extracted, cache_dir=root / "c")
            bundle = load_lanorange_bundle_cache(cache_dir=root / "c")
            self.assertIsNotNone(bundle)
            self.assertEqual(bundle[1], extracted)

            # Write two city workbooks with 线下内推 and merge into multi-city summary
            inv_row_sz = ["深圳", 1, "1001", "老A", "2001", "新A"] + [""] * (len(HEADERS) - 6)
            inv_row_nb = ["宁波", 2, "1002", "老B", "2002", "新B"] + [""] * (len(HEADERS) - 6)
            p_sz = root / "sz.xlsx"
            p_nb = root / "nb.xlsx"
            write_invitation_workbook(p_sz, [inv_row_sz], offline_rows=sz_all)
            write_invitation_workbook(p_nb, [inv_row_nb], offline_rows=nb_all)

            p_sum = root / "summary.xlsx"
            proof = merge_invitation_workbooks([p_sz, p_nb], p_sum, {"商家编号": "多个城市"})
            self.assertEqual(proof["rows"], 2)
            self.assertEqual(proof["offline_rows"], 3)

            wb = load_workbook(p_sum)
            try:
                self.assertEqual(wb.sheetnames, ["邀请记录汇总", OFFLINE_REFERRAL_SHEET_TITLE])
                ws = wb[OFFLINE_REFERRAL_SHEET_TITLE]
                self.assertEqual([ws.cell(1, c).value for c in range(1, 13)], OFFLINE_REFERRAL_HEADERS)
                self.assertEqual(ws.freeze_panes, "A2")
                self.assertEqual(ws.row_dimensions[1].height, 30)
                self.assertEqual(ws.row_dimensions[2].height, 20)
                self.assertEqual(ws["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws["L1"].fill.fgColor.rgb, "FFFCE6D5")
                # Row 2 is 2026-12-20 宁波 (sorted desc!)
                self.assertEqual(ws["A2"].value, "宁波")
                self.assertIsInstance(ws["C2"].value, (dt.date, dt.datetime))
                self.assertEqual(ws["D2"].value, 220001)
                self.assertIsInstance(ws["D2"].value, int)
                self.assertEqual(ws["D2"].number_format, "General")
                self.assertEqual(ws["G2"].value, "330201198601011111")
                self.assertEqual(ws["G2"].data_type, "s")
                self.assertEqual(ws["H2"].value, "330201199701012222")
                self.assertEqual(ws["H2"].data_type, "s")
                self.assertGreaterEqual(ws.column_dimensions["G"].width, 22)
                self.assertGreaterEqual(ws.column_dimensions["H"].width, 22)
            finally:
                wb.close()


if __name__ == "__main__":
    unittest.main()
