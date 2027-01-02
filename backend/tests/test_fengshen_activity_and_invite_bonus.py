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
        # Single-month filter: Nov 2026 paid stage 2
        filtered = invitation_rows_for_record(record, city="深圳", template=template, target_months={"2026-11"})
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0][18:22], [2611, "第2期", 0, 523])
        # Dec 2026 has unpaid stage 3 (endDate=2026-12-22 -> T+2=2026-12-24 -> 2612) -> 未达标 row
        unq_dec = invitation_rows_for_record(record, city="深圳", template=template, target_months={"2026-12"})
        self.assertEqual(len(unq_dec), 1)
        self.assertEqual(unq_dec[0][18:22], [2612, "未达标", 0, 0])
        # Other month (Jan 2027) has neither paid nor unpaid stage -> strictly dropped!
        dropped = invitation_rows_for_record(record, city="深圳", template=template, target_months={"2027-01"})
        self.assertEqual(dropped, [])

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
                for key in ("short", "long"):
                    ws = wb.create_sheet(TABLE_SPECS[key]["sheet"])
                    ws.append(["城市", "骑手ID", "bonus"])
                    ws.append([city, "1101162074", "50"])
                wb.save(p)
                wb.close()
                paths.append(p)
            target = root / "merged.xlsx"
            proof = merge_rider_activity_workbooks(paths, target, {"商家编号": "多个城市", "日期范围": "2026-11-01 至 2026-11-30"})
            self.assertEqual(proof["rows"], 4)
            wb_m = load_workbook(target)
            try:
                self.assertEqual(wb_m.sheetnames, ["短线活动明细", "长线活动明细"])
                self.assertNotIn("邀请活动明细", wb_m.sheetnames)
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

    def test_unqualified_rows_fill_yymm_and_strict_month_filter_drops_other_months(self):
        # 1. Completely unqualified record with 2 stages (stage1 T+2 = 2026-12, stage2 T+2 = 2027-01)
        rec_with_stages = {
            "templateId": 2751612,
            "invitingParticipantId": 1001, "invitingParticipantName": "老A",
            "invitedParticipantId": 2001, "invitedName": "新A",
            "inviteStatus": 1, "entryStatus": 1,
            "inviteDate": "2026-11-28 10:00:00", "entryDate": "2026-11-29 10:00:00",
            "itemVOList": [
                {"startDate": "2026-11-29", "endDate": "2026-12-28", "inviteStatus": 0},
                {"startDate": "2026-11-29", "endDate": "2027-01-27", "inviteStatus": 0},
            ],
        }
        # 2. Invalid invite with NO stages (items=[]) invited on 2026-12-14 -> fallback inviteDate month 2612
        rec_no_stages = {
            "templateId": 2751612,
            "invitingParticipantId": 1001, "invitingParticipantName": "老A",
            "invitedParticipantId": 2002, "invitedName": "新B",
            "inviteStatus": 3, "entryStatus": 0,
            "inviteDate": "2026-12-14 09:00:00", "entryDate": "",
            "itemVOList": [],
        }
        # All months mode: 1 row each, S-V filled (NOT blank)
        all_1 = invitation_rows_for_record(rec_with_stages, city="三亚", template=None, target_months=None)
        self.assertEqual(len(all_1), 1)
        self.assertEqual(all_1[0][18:22], [2612, "未达标", 0, 0])
        all_2 = invitation_rows_for_record(rec_no_stages, city="三亚", template=None, target_months=None)
        self.assertEqual(len(all_2), 1)
        self.assertEqual(all_2[0][18:22], [2612, "未达标", 0, 0])

        # Month filter 2026-12: both kept with 2612 / 未达标 / 0 / 0
        dec_1 = invitation_rows_for_record(rec_with_stages, city="三亚", template=None, target_months={"2026-12"})
        dec_2 = invitation_rows_for_record(rec_no_stages, city="三亚", template=None, target_months={"2026-12"})
        self.assertEqual(dec_1[0][18:22], [2612, "未达标", 0, 0])
        self.assertEqual(dec_2[0][18:22], [2612, "未达标", 0, 0])

        # Month filter 2026-11: strictly dropped!
        self.assertEqual(invitation_rows_for_record(rec_with_stages, city="三亚", template=None, target_months={"2026-11"}), [])
        self.assertEqual(invitation_rows_for_record(rec_no_stages, city="三亚", template=None, target_months={"2026-11"}), [])

        # Month filter 2027-01: stage 2 falls in 2027-01 -> kept; no-stage Dec invite -> dropped
        jan_1 = invitation_rows_for_record(rec_with_stages, city="三亚", template=None, target_months={"2027-01"})
        self.assertEqual(jan_1[0][18:22], [2701, "未达标", 0, 0])
        self.assertEqual(invitation_rows_for_record(rec_no_stages, city="三亚", template=None, target_months={"2027-01"}), [])

    def test_online_push_13col_multi_station_and_ub_1to1_reconciliation(self):
        from fengshen_activity_trace import (
            ONLINE_PUSH_HEADERS,
            ONLINE_PUSH_SHEET_TITLE,
            UB_CANONICAL_HEADERS,
            ActivityTraceCache,
            build_online_push_rows,
            reconcile_month_invites_with_ub,
        )
        from fengshen_bill import MONTHLY_QUERY_URL
        from fengshen_merchant_exports import write_invitation_workbook

        # 1. Verify build_online_push_rows preserves multi-station rows without double-counting 线上拉新金额
        ub_rows = [
            ["B1", "1001", "老王", "310", "901", "A站", "2026-12", "2026-12-25", "2026-12-01 00:00:00 至 2026-12-31 23:59:59", 500, 5, "已出账"],
            ["B2", "1001", "老王", "310", "902", "B站", "2026-12", "2026-12-25", "2026-12-01 00:00:00 至 2026-12-31 23:59:59", 100, 0, "已出账"],
            ["B3", "2001", "新李", "310", "901", "A站", "2026-12", "", "2026-12-01 00:00:00 至 2026-12-31 23:59:59", 300, 2, "进行中"],
            ["B4", "9999", "无关人", "310", "901", "A站", "2026-12", "", "2026-12-01 00:00:00 至 2026-12-31 23:59:59", 200, 0, "无需推送"],
        ]
        inv_rows = [
            ["三亚", 1, "1001", "老王", "2001", "新李"] + [""] * 12 + [2612, "第1期", 5, 2] + [""] * 8,
            ["三亚", 1, "1001", "老王", "2002", "未达标人"] + [""] * 12 + [2612, "未达标", 0, 0] + [""] * 8,
        ]
        push = build_online_push_rows("三亚", UB_CANONICAL_HEADERS, ub_rows, inv_rows, month="2026-12")
        self.assertEqual(len(ONLINE_PUSH_HEADERS), 12)
        self.assertNotIn("骑手有效出勤天", ONLINE_PUSH_HEADERS)
        self.assertNotIn("线上拉新金额", ONLINE_PUSH_HEADERS)
        self.assertEqual(ONLINE_PUSH_HEADERS[10:], ["活动收入", "账单状态"])
        self.assertEqual(len(push), 3)  # B1, B2 (both stations of 1001) + B3 (2001); excludes 9999
        self.assertEqual([r[1] for r in push], ["B1", "B2", "B3"])
        self.assertEqual([r[10] for r in push], [5, 0, 2])
        self.assertEqual([r[11] for r in push], ["已出账", "已出账", "进行中"])

        # 2. Verify reconcile_month_invites_with_ub reproduces Sanya 1:1 (60==60) & caches UB JSON for 15 min
        class FakeUBClient:
            def __init__(self, items):
                self.items = items
                self.ub_calls = 0
                self.current_agency = None

            def select_city(self, ag):
                self.current_agency = str(ag)

            def request_json(self, method, url, params=None, body=None, **kwargs):
                if url == MONTHLY_QUERY_URL:
                    self.ub_calls += 1
                    return {"result": {"total": len(self.items), "data": list(self.items)}}
                raise AssertionError(url)

        # Simulate Sanya Dec 2026:
        # - Rec A: inviter 100 (missing from UB!) -> invitee 200 (UB 活动收入=1) => reconciled 0+1=1 (not 1+1=2!)
        # - Rec B: inviter 300 (UB 活动收入=1) -> invitee 400 (UB 活动收入=0!) => reconciled 1+0=1 (not 1+1=2!)
        # - Rec C: Dec unqualified stage -> 2612 / 未达标 / 0 / 0
        # - Rec D: Jan 2027 unqualified stage -> strictly dropped!
        ub_items = [
            {"settleNum": "S1", "knightId": 200, "knightName": "王兴浩", "agencyId": 31030156, "teamId": 1, "teamName": "普通站", "billCycle": "2026-12-01至2026-12-31", "pushAt": "2026-12-25T00:03:26", "billPeriodList": [{"periodStart": "2026-12-01 00:00:00", "periodEnd": "2026-12-31 23:59:59"}], "totalOrderCount": 800, "activityBonus": 1, "billStatus": 2},
            {"settleNum": "S2", "knightId": 300, "knightName": "蒙亚滨", "agencyId": 31030156, "teamId": 1, "teamName": "普通站", "billCycle": "2026-12-01至2026-12-31", "pushAt": None, "billPeriodList": [{"periodStart": "2026-12-01 00:00:00", "periodEnd": "2026-12-31 23:59:59"}], "totalOrderCount": 900, "activityBonus": 1, "billStatus": 3},
            {"settleNum": "S3", "knightId": 400, "knightName": "曾维宣", "agencyId": 31030156, "teamId": 2, "teamName": "大润发站", "billCycle": "2026-12-01至2026-12-31", "pushAt": None, "billPeriodList": [{"periodStart": "2026-12-21 00:00:00", "periodEnd": "2026-12-31 23:59:59"}], "totalOrderCount": 120, "activityBonus": None, "billStatus": 4},
        ]
        live_recs = [
            {"templateId": 2751612, "invitingParticipantId": 100, "invitingParticipantName": "罗元达", "invitedParticipantId": 200, "invitedName": "王兴浩", "inviteStatus": 2, "entryStatus": 1, "itemVOList": [{"startDate": "2026-11-10", "endDate": "2026-12-09", "inviteStatus": 10}]},
            {"templateId": 3133452, "invitingParticipantId": 300, "invitingParticipantName": "蒙亚滨", "invitedParticipantId": 400, "invitedName": "曾维宣", "inviteStatus": 2, "entryStatus": 1, "itemVOList": [{"startDate": "2026-11-25", "endDate": "2026-12-24", "inviteStatus": 10}]},
            {"templateId": 3133452, "invitingParticipantId": 500, "invitingParticipantName": "老C", "invitedParticipantId": 600, "invitedName": "未达标Dec", "inviteStatus": 1, "entryStatus": 1, "itemVOList": [{"startDate": "2026-11-26", "endDate": "2026-12-25", "inviteStatus": 0}]},
            {"templateId": 3133452, "invitingParticipantId": 500, "invitingParticipantName": "老C", "invitedParticipantId": 700, "invitedName": "他月Jan", "inviteStatus": 1, "entryStatus": 1, "itemVOList": [{"startDate": "2026-12-26", "endDate": "2027-01-24", "inviteStatus": 0}]},
        ]
        tpls = {
            "2751612": {"templateId": 2751612, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1}]},
            "3133452": {"templateId": 3133452, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 1}]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "ub_cache"
            fake_client = FakeUBClient(ub_items)
            with patch("fengshen_activity_board.QuarkActivityBoardClient.fetch_table", return_value=([], [])) as mock_board:
                inv_out, push_out, reconciled = reconcile_month_invites_with_ub(
                    city="三亚", agency_id="31030156", month="2026-12",
                    client=fake_client, live_recs=live_recs, tpl_map=tpls,
                    include_separation=False, cache=ActivityTraceCache(), cache_dir=cdir,
                )
            # Live invites alone explain 100% of UB riders -> 0 Quark BI short/long calls!
            mock_board.assert_not_called()
            self.assertTrue(reconciled)
            self.assertEqual(fake_client.ub_calls, 1)
            self.assertEqual(len(inv_out), 3)  # Rec A, Rec B, Rec C (Rec D dropped!)
            self.assertEqual(sum(r[20] + r[21] for r in inv_out), 2)  # 1:1 with UB bill (2 == 2, not 4!)
            self.assertEqual(inv_out[2][18:22], [2612, "未达标", 0, 0])
            self.assertEqual(len(push_out), 2)  # Riders 200 & 300 (400 had 0 award)
            self.assertEqual(sum(r[10] for r in push_out), 2)
            self.assertEqual(push_out[0][6], "2026-12")
            self.assertEqual(push_out[0][7], "2026-12-25")
            self.assertEqual(push_out[0][11], "已出账")

            # Second call hits 15-min disk cache (0 additional UB API calls!)
            with patch("fengshen_activity_board.QuarkActivityBoardClient.fetch_table", return_value=([], [])):
                inv_out2, push_out2, reconciled2 = reconcile_month_invites_with_ub(
                    city="三亚", agency_id="31030156", month="2026-12",
                    client=fake_client, live_recs=live_recs, tpl_map=tpls,
                    include_separation=False, cache=ActivityTraceCache(), cache_dir=cdir,
                )
            self.assertTrue(reconciled2)
            self.assertEqual(fake_client.ub_calls, 1)  # disk cache hit!
            self.assertEqual(len(push_out2), 2)

            # Write workbook with 风神线上拉线 (12 cols: K=活动收入 yellow, L=账单状态 light orange)
            out_xlsx = Path(tmp) / "with_push.xlsx"
            write_invitation_workbook(out_xlsx, inv_out, online_push_rows=push_out)
            wb = load_workbook(out_xlsx)
            try:
                self.assertEqual(wb.sheetnames, ["邀请记录", ONLINE_PUSH_SHEET_TITLE])
                ws_p = wb[ONLINE_PUSH_SHEET_TITLE]
                self.assertEqual([ws_p.cell(1, c).value for c in range(1, 13)], ONLINE_PUSH_HEADERS)
                self.assertEqual(ws_p["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws_p["K1"].fill.fgColor.rgb, "FFFFFF00")
                self.assertEqual(ws_p["L1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertIsInstance(ws_p["H2"].value, (dt.date, dt.datetime))
                self.assertEqual(ws_p["J2"].value, 800)
                self.assertIsInstance(ws_p["J2"].value, int)
            finally:
                wb.close()

            # Unbilled current month (total=0) degrades safely to platform-paid + 未达标 without 风神线上拉线
            empty_client = FakeUBClient([])
            inv_fb, push_fb, rec_fb = reconcile_month_invites_with_ub(
                city="三亚", agency_id="31030156", month="2026-12",
                client=empty_client, live_recs=live_recs, tpl_map=tpls,
                include_separation=False, cache=ActivityTraceCache(), cache_dir=Path(tmp) / "empty_cache",
            )
            self.assertFalse(rec_fb)
            self.assertEqual(push_fb, [])
            self.assertEqual(len(inv_fb), 3)
            self.assertEqual(sum(r[20] + r[21] for r in inv_fb), 4)

    def test_activity_board_top_level_imports_and_short_long_only_merge(self):
        import fengshen_activity_board as board_mod
        from fengshen_activity_trace import ActivityTraceCache

        # Verify Issue #2 hardening: fengshen_bill symbols are imported at module top level
        self.assertTrue(hasattr(board_mod, "AuthenticationRequired"))
        self.assertTrue(hasattr(board_mod, "login_rejection"))
        self.assertTrue(hasattr(board_mod, "transient_payload_error"))

        # Verify C13787 fix: long_cache shares across agencies by (start_date, end_date)
        cache = ActivityTraceCache()
        calls = []

        class FakeBoard:
            def fetch_table(self, key, **kwargs):
                calls.append((key, kwargs.get("agency_id")))
                return [], [{"代理商id": "1"}, {"代理商id": "2"}]

        cache.board_client = FakeBoard()
        cache.board_client.client = object()
        c_obj = cache.board_client.client
        cache.fetch_long(c_obj, "1", "2026-07-01", "2027-01-02", lambda _: None)
        cache.fetch_long(c_obj, "2", "2026-07-01", "2027-01-02", lambda _: None)
        self.assertEqual(len(calls), 1)  # 1 query shared across cities!

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = []
            for city in ("深圳", "三亚"):
                p = root / f"{city}.xlsx"
                wb = Workbook()
                wb.remove(wb.active)
                for key in ("short", "long"):
                    ws = wb.create_sheet(TABLE_SPECS[key]["sheet"])
                    ws.append(board_mod.DEFAULT_HEADERS[key])
                    ws.append([city] + [""] * (len(board_mod.DEFAULT_HEADERS[key]) - 1))
                wb.save(p); wb.close()
                paths.append(p)
            target = root / "merged_act.xlsx"
            proof = merge_rider_activity_workbooks(paths, target, {"商家编号": "多个城市", "日期范围": "2026-12-01 至 2026-12-31"})
            self.assertEqual(proof["rows"], 4)
            wb_m = load_workbook(target)
            try:
                self.assertEqual(wb_m.sheetnames, ["短线活动明细", "长线活动明细"])
                self.assertNotIn("邀请活动明细", wb_m.sheetnames)
                self.assertNotIn("线下内推", wb_m.sheetnames)
                self.assertNotIn("采集记录", wb_m.sheetnames)
            finally:
                wb_m.close()

    def test_evaluate_invitation_progress_standalone_sheet_daily_details_cache_and_merge(self):
        from fengshen_activity_trace import ONLINE_PUSH_HEADERS, ONLINE_PUSH_SHEET_TITLE
        from fengshen_http import DETAIL_QUERY
        from fengshen_invite_progress import (
            INVITE_PROGRESS_HEADERS,
            INVITE_PROGRESS_SHEET_TITLE,
            RIDER_DETAIL_HEADERS,
            RIDER_DETAIL_SHEET_TITLE,
            evaluate_invitation_progress,
            parse_detail_hours,
        )
        from fengshen_merchant_exports import HEADERS, write_invitation_workbook
        from invitation_summary import merge_invitation_workbooks

        self.assertAlmostEqual(parse_detail_hours("12:0'1''"), 12.0 + 1 / 3600, places=4)
        self.assertAlmostEqual(parse_detail_hours("48'40''"), 48 / 60 + 40 / 3600, places=4)
        self.assertAlmostEqual(parse_detail_hours("1d2:30'0''"), 26.5, places=4)
        self.assertEqual(parse_detail_hours("——"), 0.0)
        self.assertEqual(len(INVITE_PROGRESS_HEADERS), 25)

        # Fake DETAIL_QUERY client for 4 days (2026-12-01 .. 2026-12-04), today = 2026-12-05:
        # Rider 2001 (2 stages: Stage 1 12-01..12-03 passed 45/30 & 3/2 -> 已达标; Stage 2 12-10..12-19 future -> 待开始):
        #   Also duplicated across 2 rows in inv_30 -> must deduplicate strictly to 1 row per stage!
        # Rider 2002 (ended 4-day stage 12-01..12-04 covering ALL 4 mutually-exclusive failure modes):
        #   12-01: 12 ord, 5h -> 缺时长(单量够)
        #   12-02: 8 ord, 7h  -> 缺单(时长够)
        #   12-03: 4 ord, 2h  -> 双项不足
        #   12-04: absent     -> 未出勤
        #   Sum = 0 + 1 + 1 + 1 + 1 == 4 elapsed days!
        # Rider 2003 (in-progress 12-03..12-06, rem=2d < need_d=3d -> 冲单预警)
        # Rider 2004 (itemVOList=[] -> 无效邀请 -> skipped from 拉新考核进度)
        # Rider 2005 (board-only historical row not in live_recs -> skipped from 拉新考核进度)
        day_payloads = {
            "2026-12-01": [
                {"knightId": "2001", "stationName": "海棠站", "validCompleteCount": 15, "carrierDriverValidOnlineTime": "7:0'0''"},
                {"knightId": "2002", "stationName": "海棠站", "validCompleteCount": 12, "carrierDriverValidOnlineTime": "5:0'0''"},
            ],
            "2026-12-02": [
                {"knightId": "2001", "stationName": "海棠站", "validCompleteCount": 20, "carrierDriverValidOnlineTime": "8:0'0''"},
                {"knightId": "2002", "stationName": "海棠站", "validCompleteCount": 8, "carrierDriverValidOnlineTime": "7:0'0''"},
            ],
            "2026-12-03": [
                {"knightId": "2001", "stationName": "海棠站", "validCompleteCount": 10, "carrierDriverValidOnlineTime": "6:0'0''"},
                {"knightId": "2002", "stationName": "海棠站", "validCompleteCount": 4, "carrierDriverValidOnlineTime": "2:0'0''"},
                {"knightId": "2003", "stationName": "海棠站", "validCompleteCount": 5, "carrierDriverValidOnlineTime": "3:0'0''"},
            ],
            "2026-12-04": [],
        }

        class FakeDetailClient:
            def __init__(self):
                self.calls = 0

            def select_city(self, ag):
                pass

            def request_json(self, method, url, params=None, body=None, **kwargs):
                assert url == DETAIL_QUERY
                self.calls += 1
                day = body["params"]["param"]["startAt"]
                lst = day_payloads.get(day, [])
                return {"result": {"data": {"totalCount": len(lst), "list": lst}}}

        tpl_map = {
            "100": {
                "templateId": 100,
                "rules": [
                    {"grade": 1, "effectiveDays": 3, "orderCount": 30, "completeDays": 2, "orderCountPerDay": 10, "onlineTimePerDay": 6.0, "invitingBonus": 1, "invitedBonus": 1},
                    {"grade": 2, "effectiveDays": 10, "orderCount": 100, "completeDays": 6, "orderCountPerDay": 12, "onlineTimePerDay": 6.0, "invitingBonus": 2, "invitedBonus": 2},
                ],
            },
            "101": {
                "templateId": 101,
                "rules": [
                    {"grade": 1, "effectiveDays": 4, "orderCount": 40, "completeDays": 3, "orderCountPerDay": 10, "onlineTimePerDay": 6.0, "invitingBonus": 1, "invitedBonus": 1},
                ],
            },
        }
        live_recs = [
            {
                "templateId": 100,
                "invitingParticipantId": 1001,
                "invitedParticipantId": 2001,
                "invitedName": "新人A",
                "itemVOList": [
                    {"startDate": "2026-12-01", "endDate": "2026-12-03", "inviteStatus": 10},
                    {"startDate": "2026-12-10", "endDate": "2026-12-19", "inviteStatus": 0},
                ],
            },
            {
                "templateId": 101,
                "invitingParticipantId": 1001,
                "invitedParticipantId": 2002,
                "invitedName": "新人B",
                "itemVOList": [{"startDate": "2026-12-01", "endDate": "2026-12-04", "inviteStatus": 2}],
            },
            {
                "templateId": 101,
                "invitingParticipantId": 1001,
                "invitedParticipantId": 2003,
                "invitedName": "新人C",
                "itemVOList": [{"startDate": "2026-12-03", "endDate": "2026-12-06", "inviteStatus": 0}],
            },
            {
                "templateId": 100,
                "invitingParticipantId": 1001,
                "invitedParticipantId": 2004,
                "invitedName": "新人D",
                "itemVOList": [],
            },
        ]
        inv_30 = [
            # Duplicate invitee 2001 across 2 monthly rows -> 拉新考核进度 must deduplicate to 2 stage rows (第1期 + 第2期)
            ["三亚", 100, "1001", "老A", "2001", "新人A", "海棠站", "海棠站", "有效邀请", "", "", "已入职", "2026-12-01至2026-12-03", "2026-12-10至2026-12-19", "-", "任务已打款", "任务冲单中", "-", 2612, "第1期", 1, 1] + [""] * 8,
            ["三亚", 100, "1001", "老A", "2001", "新人A", "海棠站", "海棠站", "有效邀请", "", "", "已入职", "2026-12-01至2026-12-03", "2026-12-10至2026-12-19", "-", "任务已打款", "任务冲单中", "-", 2612, "第1期", 1, 1] + [""] * 8,
            ["三亚", 101, "1001", "老A", "2002", "新人B", "海棠站", "海棠站", "有效邀请", "", "", "已入职", "2026-12-01至2026-12-04", "-", "-", "无效邀请", "-", "-", 2612, "未达标", 0, 0] + [""] * 8,
            ["三亚", 101, "1001", "老A", "2003", "新人C", "海棠站", "海棠站", "进行中", "", "", "已入职", "2026-12-03至2026-12-06", "-", "-", "任务冲单中", "-", "-", 2612, "未达标", 0, 0] + [""] * 8,
            ["三亚", 100, "1001", "老A", "2004", "新人D", "海棠站", "-", "无效邀请", "", "", "未入职", "-", "-", "-", "-", "-", "-", 2612, "未达标", 0, 0] + [""] * 8,
            ["三亚", 999, "1001", "老A", "2005", "历史新人E", "海棠站", "海棠站", "有效邀请", "", "", "已入职", "-", "-", "-", "-", "-", "-", 2611, "第1期", 1, 1] + [""] * 8,
        ]

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "daily_cache"
            fcl = FakeDetailClient()
            prog_rows, det_rows = evaluate_invitation_progress(
                city="三亚", agency_id="31030156", invite_rows=inv_30, live_recs=live_recs,
                tpl_map=tpl_map, client=fcl, cache_dir=cdir, today=dt.date(2026, 12, 5),
            )
            self.assertEqual(fcl.calls, 4)  # 4 unique days
            # 2001(2 stages) + 2002(1 stage) + 2003(1 stage) = 4 rows (2004 无考核期 & 2005 历史看板补录 skipped!)
            self.assertEqual(len(prog_rows), 4)
            self.assertEqual(len(prog_rows[0]), 25)
            # Rider 2001 Stage 1: 已达标, 未达标具体原因 blank
            r_2001_s1 = prog_rows[0]
            self.assertEqual(r_2001_s1[4], "2001")
            self.assertEqual(r_2001_s1[7:12], ["第1期", "2026-12-01", "2026-12-03", 2612, "任务已打款"])
            self.assertEqual(r_2001_s1[12:21], ["≥10单且≥6h", 30, 45, 2, 3, 0, 0, 0, 0])
            self.assertEqual(r_2001_s1[21:25], ["2026-12-03", 0, "已达标", ""])
            # Rider 2001 Stage 2: 待开始 (10-day future stage -> rem_days=10, 统计截至="待开始", reason="")
            r_2001_s2 = prog_rows[1]
            self.assertEqual(r_2001_s2[4], "2001")
            self.assertEqual(r_2001_s2[7:11], ["第2期", "2026-12-10", "2026-12-19", 2612])
            self.assertEqual(r_2001_s2[21:25], ["待开始", 10, "待开始", ""])
            # Rider 2002: 4 mutually-exclusive failure days -> sum(ok + 4 miss) == 4 elapsed days!
            r_2002 = prog_rows[2]
            self.assertEqual(r_2002[4], "2002")
            self.assertEqual(r_2002[13:21], [40, 24, 3, 0, 1, 1, 1, 1])
            self.assertEqual(sum(r_2002[16:21]), 4)
            self.assertEqual(r_2002[23], "未达标")
            self.assertIn("缺累计单量（差16单）", r_2002[24])
            self.assertIn("缺单(时长够)1天", r_2002[24])
            self.assertIn("缺时长(单量够)1天", r_2002[24])
            self.assertIn("双项不足1天", r_2002[24])
            self.assertIn("未出勤1天", r_2002[24])
            # Rider 2003: 冲单预警 (剩2天 < 缺口3天)
            r_2003 = prog_rows[3]
            self.assertEqual(r_2003[4], "2003")
            self.assertEqual(r_2003[21:24], ["2026-12-04", 2, "冲单预警"])
            self.assertIn("剩2天＜缺口3天", r_2003[24])
            # Daily details: 2001_s1 (3d) + 2002 (4d) + 2003 (2d) = 9 rows (2001_s2 future = 0d)
            self.assertEqual(len(det_rows), 9)

            # Second run hits permanent disk cache -> 0 extra API calls!
            prog_rows_2, _ = evaluate_invitation_progress(
                city="三亚", agency_id="31030156", invite_rows=inv_30, live_recs=live_recs,
                tpl_map=tpl_map, client=fcl, cache_dir=cdir, today=dt.date(2026, 12, 5),
            )
            self.assertEqual(fcl.calls, 4)
            self.assertEqual(prog_rows_2, prog_rows)

            # Write 2 city workbooks (30-col 邀请记录 -> 25-col 拉新考核进度 -> 12-col 风神线上拉线 -> 13-col 骑手详情明细) & merge
            push_1 = [["三亚", 2612, "B1", "2026-12", "1001", "老A", "", "海棠站", "正常", "", 1, "已核对"]]
            push_2 = [["广州", 2612, "B2", "2026-12", "1001", "老A", "", "海棠站", "正常", "", 1, "已核对"]]
            p1 = Path(tmp) / "c1.xlsx"
            p2 = Path(tmp) / "c2.xlsx"
            write_invitation_workbook(p1, inv_30, progress_rows=prog_rows, online_push_rows=push_1, rider_detail_rows=det_rows)
            inv_30_b = [["广州", *r[1:]] for r in inv_30]
            prog_rows_b = [["广州", *r[1:]] for r in prog_rows]
            det_rows_b = [["广州", *r[1:]] for r in det_rows]
            write_invitation_workbook(p2, inv_30_b, progress_rows=prog_rows_b, online_push_rows=push_2, rider_detail_rows=det_rows_b)
            pm = Path(tmp) / "merged30.xlsx"
            proof = merge_invitation_workbooks([p1, p2], pm, {"商家编号": "多个城市"})
            self.assertEqual(proof["rows"], 12)
            self.assertEqual(proof["progress_rows"], 8)
            self.assertEqual(proof["online_push_rows"], 2)
            self.assertEqual(proof["rider_detail_rows"], 18)
            wb = load_workbook(pm)
            try:
                self.assertEqual(
                    wb.sheetnames,
                    ["邀请记录汇总", INVITE_PROGRESS_SHEET_TITLE, ONLINE_PUSH_SHEET_TITLE, RIDER_DETAIL_SHEET_TITLE],
                )
                ws_i = wb["邀请记录汇总"]
                self.assertEqual(ws_i.max_column, 30)
                self.assertEqual([ws_i.cell(1, c).value for c in range(1, 31)], HEADERS)
                ws_p = wb[INVITE_PROGRESS_SHEET_TITLE]
                self.assertEqual([ws_p.cell(1, c).value for c in range(1, 26)], INVITE_PROGRESS_HEADERS)
                self.assertEqual(ws_p["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws_p["L1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws_p["M1"].fill.fgColor.rgb, "FFE2EFDA")
                self.assertEqual(ws_p["Y1"].fill.fgColor.rgb, "FFE2EFDA")
                self.assertIsInstance(ws_p["I2"].value, (dt.date, dt.datetime))
                self.assertIsInstance(ws_p["J2"].value, (dt.date, dt.datetime))
                self.assertIsInstance(ws_p["K2"].value, int)
                self.assertIsInstance(ws_p["N2"].value, int)
                ws_u = wb[ONLINE_PUSH_SHEET_TITLE]
                self.assertEqual([ws_u.cell(1, c).value for c in range(1, 13)], ONLINE_PUSH_HEADERS)
                ws_d = wb[RIDER_DETAIL_SHEET_TITLE]
                self.assertEqual([ws_d.cell(1, c).value for c in range(1, 14)], RIDER_DETAIL_HEADERS)
                self.assertEqual(ws_d["L1"].fill.fgColor.rgb, "FFE2EFDA")
                self.assertEqual(ws_d["M1"].fill.fgColor.rgb, "FFE2EFDA")
                self.assertIsInstance(ws_d["D2"].value, (dt.date, dt.datetime))
            finally:
                wb.close()

    def test_reconcile_all_months_ub_and_offline_referrals_independent_download(self):
        import threading
        import auth_preflight
        import download_service
        from fengshen_activity_trace import ActivityTraceCache, reconcile_all_months_invites_with_ub
        from fengshen_bill import MONTHLY_QUERY_URL
        from fengshen_invite_enrichment import OFFLINE_REFERRAL_HEADERS, OFFLINE_REFERRAL_SHEET_TITLE

        # 1. Verify offline_referrals only requires lanorange_mdr auth (no Fengshen login)
        self.assertEqual(auth_preflight.platforms_for_datasets(["offline_referrals"]), {"lanorange_mdr"})

        # 2. Verify all-months UB reconciliation produces multi-month 风神线上拉线 + guards active zero-bonus month
        ub_by_month = {
            "2026-11": [{"settleNum": "B11", "knightId": 100, "knightName": "老A", "agencyId": 1, "teamId": 1, "teamName": "S1", "billCycle": "2026-11", "pushAt": "2026-12-25T00:00:00", "billPeriodList": [], "totalOrderCount": 500, "activityBonus": 1, "billStatus": 2}],
            "2026-12": [{"settleNum": "B12", "knightId": 100, "knightName": "老A", "agencyId": 1, "teamId": 1, "teamName": "S1", "billCycle": "2026-12", "pushAt": None, "billPeriodList": [], "totalOrderCount": 600, "activityBonus": 1, "billStatus": 3}],
            "2027-01": [{"settleNum": "B01", "knightId": 100, "knightName": "老A", "agencyId": 1, "teamId": 1, "teamName": "S1", "billCycle": "2027-01", "pushAt": None, "billPeriodList": [], "totalOrderCount": 20, "activityBonus": None, "billStatus": 3}],
        }

        class FakeMultiUBClient:
            def select_city(self, ag):
                pass

            def request_json(self, method, url, params=None, body=None, **kwargs):
                assert url == MONTHLY_QUERY_URL
                ym = body["params"]["request"]["billCycle"]
                items = ub_by_month.get(ym, [])
                return {"result": {"total": len(items), "data": list(items)}}

        live_recs = [
            {"templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "老A", "invitedParticipantId": 201, "invitedName": "新11", "inviteStatus": 2, "entryStatus": 1, "itemVOList": [{"startDate": "2026-10-15", "endDate": "2026-11-14", "inviteStatus": 10}]},
            {"templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "老A", "invitedParticipantId": 202, "invitedName": "新12", "inviteStatus": 2, "entryStatus": 1, "itemVOList": [{"startDate": "2026-11-15", "endDate": "2026-12-14", "inviteStatus": 10}]},
            {"templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "老A", "invitedParticipantId": 203, "invitedName": "新01", "inviteStatus": 2, "entryStatus": 1, "itemVOList": [{"startDate": "2026-12-02", "endDate": "2026-12-31", "inviteStatus": 10}]},
            {"templateId": 1, "invitingParticipantId": 100, "invitingParticipantName": "老A", "invitedParticipantId": 204, "invitedName": "未达标", "inviteStatus": 1, "entryStatus": 1, "itemVOList": [{"startDate": "2026-12-10", "endDate": "2027-01-08", "inviteStatus": 0}]},
        ]
        tpls = {"1": {"templateId": 1, "rules": [{"grade": 1, "effectiveDays": 30, "invitingBonus": 1, "invitedBonus": 0}]}}

        with tempfile.TemporaryDirectory() as tmp:
            with patch("fengshen_activity_board.QuarkActivityBoardClient.fetch_table", return_value=([], [])) as mock_board:
                inv_all, push_all = reconcile_all_months_invites_with_ub(
                    city="三亚", agency_id="1", client=FakeMultiUBClient(),
                    live_recs=live_recs, tpl_map=tpls, include_separation=False,
                    cache=ActivityTraceCache(), cache_dir=Path(tmp) / "ub",
                )
            # Zero Quark BI fetches needed when live invites already match UB 1:1
            mock_board.assert_not_called()
            # Plan A: 2611 (1元) + 2612 (1元) + 2701 unbooked active month (0元, 第1期（UB未入账）) + 2701 未达标 (0元)
            self.assertEqual(len(inv_all), 4)
            self.assertEqual([r[18] for r in inv_all], [2611, 2612, 2701, 2701])
            self.assertEqual(inv_all[2][19:22], ["第1期（UB未入账）", 0, 0])
            self.assertEqual(inv_all[3][19:22], ["未达标", 0, 0])
            # Strict 1:1 total alignment: sum(邀请记录 U+V) == 2 == sum(风神线上拉线 活动收入)
            self.assertEqual(sum(r[20] + r[21] for r in inv_all), 2)
            self.assertEqual(len(push_all), 2)
            self.assertEqual([r[6] for r in push_all], ["2026-11", "2026-12"])
            self.assertEqual(sum(r[10] for r in push_all), 2)

            # 3. Verify standalone offline_referrals download produces city files + multi-city summary without Fengshen login
            sample_offline = [
                ["深圳", "福永站", "2026-12-15", "110001", "张三", "老王", "440301198801011234", "440301199901015678", "在职", "全职", "否", "骑手内推"],
                ["三亚", "海棠站", "2026-12-20", "220001", "李四", "老赵", "460201198801011234", "460201199901015678", "在职", "全职", "否", "管理内推"],
            ]
            with patch("download_service.city_catalog.selectable_cities", return_value=["深圳", "三亚"]), \
                 patch("download_service.cities", return_value={"深圳": "1", "三亚": "2"}), \
                 patch("fengshen_invite_enrichment.load_or_fetch_offline_referrals", return_value=sample_offline):
                cfg = download_service.validate_request(
                    {"cities": ["深圳", "三亚"], "datasets": ["offline_referrals"], "start": "2026-12-01", "end": "2026-12-31", "invitation_all_months": False},
                    today=dt.date(2027, 1, 2),
                )
                out_files = download_service.execute_downloads(
                    cfg, Path(tmp) / "off_run", lambda _: None, threading.Event(), lambda _: None
                )
            self.assertEqual(len(out_files), 3)  # 深圳 + 三亚 + 多城市汇总
            sum_entry = next(f for f in out_files if f.get("artifact_role") == "summary")
            wb_off = load_workbook(Path(tmp) / "off_run" / sum_entry["relative_path"])
            try:
                self.assertEqual(wb_off.sheetnames, [OFFLINE_REFERRAL_SHEET_TITLE])
                ws_o = wb_off[OFFLINE_REFERRAL_SHEET_TITLE]
                self.assertEqual([ws_o.cell(1, c).value for c in range(1, 13)], OFFLINE_REFERRAL_HEADERS)
                self.assertEqual([ws_o["A2"].value, ws_o["A3"].value], ["三亚", "深圳"])
            finally:
                wb_off.close()


if __name__ == "__main__":
    unittest.main()
