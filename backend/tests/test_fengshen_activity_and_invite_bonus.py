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
        self.assertEqual(len(inv_hdrs), 21)
        self.assertEqual(len(inv_rows), 1)  # Only 2026-10 paid referral, NOT 2026-11!
        self.assertEqual(inv_rows[0][5], "尹隆")
        self.assertEqual(inv_rows[0][18:20], [1, 1])  # S(老骑手本期达标金额), T(新骑手本期达标金额)
        self.assertEqual(inv_rows[0][20], "本期第1期达标｜账单一致")
        short_hdrs, short_rows = sheets["短线活动明细"]
        self.assertEqual(len(short_rows), 1)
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
        self.assertEqual(inv_rows[1][18:20], [0, 1])  # 老骑手999不在本月账单(0), 新人200在本月账单(1) -> sum == 账单总额!
        self.assertEqual(inv_rows[1][20], "上月末第1期T+2入账（仅新人本期入账）｜账单一致")
        # Verify S1:U1 light blue header fill (#FFBDD7EE) when written to workbook
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ub.xlsx"
            wb = Workbook(); wb.save(p); wb.close()
            _write_activity_sheets_into_workbook(p, sheets)
            wb2 = load_workbook(p)
            try:
                ws = wb2["邀请记录"]
                self.assertEqual(ws["A1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws["R1"].fill.fgColor.rgb, "FFFCE6D5")
                self.assertEqual(ws["S1"].fill.fgColor.rgb, "FFBDD7EE")
                self.assertEqual(ws["T1"].fill.fgColor.rgb, "FFBDD7EE")
                self.assertEqual(ws["U1"].fill.fgColor.rgb, "FFBDD7EE")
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
        self.assertEqual(sum(r[18] + r[19] for r in inv_rows), 6)
        self.assertEqual(inv_rows[0][20], "本期第1期达标｜账单一致")
        self.assertEqual(inv_rows[1][20], "第3期审核中已入账｜账单一致")
        self.assertEqual(inv_rows[2][20], "本期第3期达标（看板补录）｜账单一致")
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
        self.assertEqual(inv_rows[0][18:20], [1, 2])
        self.assertIn("账单一致", inv_rows[0][20])
        self.assertEqual(len(sheets["长线活动明细"][1]), 1)
        self.assertEqual(_compute_remaining_deficits(target_riders, sheets), {})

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
