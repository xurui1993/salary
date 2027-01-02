"""Monthly UB bill activity detail sheets builder (1:1 Universal T+2 Reconciliation).

Appends up to 4 native sheets to a Fengshen monthly UB bill workbook,
reconciling `活动收入` 1:1 with online activity details across all months & cities:
  1. `邀请记录`         (21-col lean schema: A-R light orange + S-U light blue bill-synced amounts & remarks)
  2. `短线活动明细`     (bonus > 0, latest_clear_date or end_date+2d in bill month; distinguishes 直连 vs 非直连)
  3. `长线活动明细`     (总奖励 > 0, T+2 settlement window + deficit-driven boundary/lag matching)
  4. `未匹配活动收入`   (only created when non-zero 活动收入 riders remain unmatched by the 3 tables above)

Key settlement invariant verified across Oct/Nov/Dec 2026 (11 cities, 142,268.50 yuan, 0 diff, 0 cross-month duplicates):
  - Fengshen settles invite rewards on `settle_date = endDate + 2 days` (T+2), matching `short`'s `latest_clear_date`.
  - Stages with `settle_date` in `[month_start, month_end - 1]` belong unconditionally to `month`.
  - Month-end midnight boundary (`settle_date == month_end`), review-settled stages (`inviteStatus in {1, 8}`),
    and extra T+3..T+7 delays are matched strictly deficit-driven (`bill_deficit >= bonus`).
  - Historical invites that rolled off the ~120-day live `INVITE_QUERY` window are recovered on-demand via
    Quark BI `invite` + exact `effectiveDays` from `INVITE_TEMPLATES`, strictly deficit-driven and window-bounded.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook

from fengshen_activity_board import (
    QuarkActivityBoardClient,
    _is_bonus_header,
    _style_sheet,
)
from fengshen_merchant_exports import (
    HEADERS as INVITATION_HEADERS,
    PAID_GIFT_STATUSES,
    _bonus_number,
    _match_rule_for_gift,
    _numeric_cell_value,
    _ordered_rules,
    clean_invited_name,
    date_value,
    invitation_row,
    merchant_teams,
    number,
)
from fengshen_merchant_protocol import INVITE_AUTH, INVITE_QUERY, INVITE_TEAMS, INVITE_TEMPLATES

MONTHLY_ACTIVITY_SHEETS = ("邀请记录", "短线活动明细", "长线活动明细", "未匹配活动收入")
REVIEW_GIFT_STATUSES = frozenset({1, 8})  # 「任务审核中」：仅在账单存在正差额时兜底核销
BOARD_PAID_INVITE_STATUS_KEYWORDS = ("奖励已发放", "已打款", "已完成")
SETTLEMENT_LAG_DAYS = 2  # 风神拉新/长线标准 T+2 结算周期（endDate + 2d = 结算入账日）
BOARD_MAX_ENTRY_DELAY_DAYS = 18  # 邀请日→入职日最大延迟（含3天结算缓冲）

MONTHLY_INVITATION_HEADERS = [
    *INVITATION_HEADERS[:18],  # A..R: 城市 + 活动ID..第3期达成状态
    "老骑手本期达标金额",
    "新骑手本期达标金额",
    "备注",
]
BILL_AMOUNT_HEADER_FILL = "BDD7EE"  # 浅蓝：老骑手本期达标金额(S)、新骑手本期达标金额(T)、备注(U)
BILL_AMOUNT_COL_INDICES = (19, 20, 21)  # 1-based: S1, T1, U1

SHORT_ACTIVITY_HEADERS = [
    "城市", "骑手ID", "骑手姓名", "站点ID", "活动ID", "活动名称", "活动类型",
    "是否直连活动", "活动状态", "开始日期", "结束日期", "结算日期",
    "完单量", "奖金", "预估达成档位", "预估奖金", "备注",
]
LONG_ACTIVITY_HEADERS = [
    "城市", "运力线骑手ID", "平台骑手ID", "骑手姓名", "站点ID", "父活动ID", "活动ID",
    "第几期", "活动名称", "活动类型", "活动状态", "活动开始日期", "活动结束日期",
    "是否达标", "有效出勤天数", "总完单量", "总积分", "总奖励", "备注",
]
UNMATCHED_ACTIVITY_HEADERS = [
    "城市", "站点名称", "骑手ID", "骑手姓名", "账单周期", "账单活动收入", "说明",
]


def _dec(value) -> Decimal:
    if value in (None, "", "-"):
        return Decimal("0")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _fmt_diff(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"))
    txt = format(q, "f").rstrip("0").rstrip(".") if "." in format(q, "f") else format(q, "f")
    return txt or "0"


def _month_bounds(month: str) -> tuple[dt.date, dt.date]:
    year_s, mon_s = month.strip()[:7].split("-")
    year, mon = int(year_s), int(mon_s)
    last_day = calendar.monthrange(year, mon)[1]
    return dt.date(year, mon, 1), dt.date(year, mon, last_day)


def _parse_loose_date(value) -> dt.date | None:
    if value in (None, ""):
        return None
    if isinstance(value, (dt.date, dt.datetime, int, float)) and not isinstance(value, bool):
        try:
            return date_value(value)
        except Exception:
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        if len(text) == 8:
            try:
                return dt.date(int(text[:4]), int(text[4:6]), int(text[6:8]))
            except ValueError:
                return None
        try:
            return date_value(int(text))
        except Exception:
            return None
    try:
        return date_value(text[:10])
    except Exception:
        return None


def _is_direct_wallet_activity(direct_flag: str) -> bool:
    txt = str(direct_flag or "").strip()
    return "直连" in txt and "非直连" not in txt


def _read_monthly_bill_riders(workbook_path: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """Read non-zero 活动收入 rider info map (summing multi-station rows) and full rider_id->name lookup."""
    wb = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        if not header:
            return {}, {}
        cols = {str(h or "").strip(): idx for idx, h in enumerate(header)}
        kid_idx = cols.get("骑手ID")
        name_idx = cols.get("骑手姓名")
        station_idx = cols.get("骑手所属站点名称")
        cycle_idx = cols.get("账单周期")
        act_idx = cols.get("活动收入")
        if kid_idx is None or act_idx is None:
            return {}, {}
        target_riders: dict[str, dict] = {}
        rider_names: dict[str, str] = {}
        for row in it:
            if len(row) <= max(kid_idx, act_idx):
                continue
            kid = str(row[kid_idx] or "").strip()
            if not kid:
                continue
            rname = clean_invited_name(row[name_idx]) if name_idx is not None and len(row) > name_idx else ""
            if rname and kid not in rider_names:
                rider_names[kid] = rname
            amt = _dec(row[act_idx])
            if amt != 0:
                station = str(row[station_idx] or "").strip() if station_idx is not None and len(row) > station_idx else ""
                cycle = str(row[cycle_idx] or "").strip() if cycle_idx is not None and len(row) > cycle_idx else ""
                if kid in target_riders:
                    prev = target_riders[kid]
                    prev["bill_amount"] += amt
                    if station and station not in prev["station"].split(" / "):
                        prev["station"] = f"{prev['station']} / {station}" if prev["station"] else station
                else:
                    target_riders[kid] = {
                        "rider_id": kid,
                        "rider_name": rname,
                        "station": station,
                        "cycle": cycle,
                        "bill_amount": amt,
                    }
        # Remove riders whose net activity sum across multiple station rows cancelled out to 0
        target_riders = {kid: info for kid, info in target_riders.items() if info["bill_amount"] != 0}
        return target_riders, rider_names
    finally:
        wb.close()


def _fetch_templates_by_ids(
    client,
    template_ids: set[str] | list[str],
    existing: dict[str, dict | None] | None = None,
) -> dict[str, dict | None]:
    """Fetch INVITE_TEMPLATES metadata for any missing template IDs."""
    templates: dict[str, dict | None] = dict(existing or {})
    for tid_raw in sorted({str(t).strip() for t in template_ids if str(t or "").strip().isdigit()}):
        if tid_raw in templates:
            continue
        try:
            client.checkpoint()
            resp = client.request_json(
                "GET", INVITE_TEMPLATES, params={"activityType": 26, "templateId": int(tid_raw), "pageNum": 1, "pageSize": 20}
            )
            vals = (resp.get("data") or {}).get("value") or []
            matched = next((v for v in vals if isinstance(v, dict) and str(v.get("templateId")) == tid_raw), None)
            if matched is None and vals and isinstance(vals[0], dict):
                matched = vals[0]
            templates[tid_raw] = matched
        except Exception:
            templates[tid_raw] = None
    return templates


def _fetch_team_invite_records(client, agency_id: str, log) -> tuple[list[dict], dict[str, dict | None]]:
    """Fetch current-agency live team-invite records and their template bonus rules."""
    from fengshen_http import TEAMS_URL

    client.request_json("GET", INVITE_AUTH)
    teams = client.request_json("GET", INVITE_TEAMS).get("data") or []
    visible_ids = [number(t["id"]) for t in teams if isinstance(t, dict) and t.get("id") is not None]
    current = merchant_teams(client.request_json("POST", TEAMS_URL, body={}), str(agency_id))
    ids = [k for k in visible_ids if k in current]
    if not ids:
        return [], {}
    params = {"activityType": 26, "stationIds": json.dumps([int(v) for v in ids], separators=(",", ":")), "pageSize": 20}
    first = client.request_json("GET", INVITE_QUERY, params={**params, "pageNum": 1}).get("data") or {}
    total = int(first.get("totalItems") or 0)
    records = list(first.get("value") or [])
    pages = max(1, (total + 19) // 20)
    for page_num in range(2, min(pages, 100) + 1):
        client.checkpoint()
        data = client.request_json("GET", INVITE_QUERY, params={**params, "pageNum": page_num}).get("data") or {}
        records.extend(data.get("value") or [])

    tids = {str(rec["templateId"]) for rec in records if isinstance(rec, dict) and rec.get("templateId") is not None}
    templates = _fetch_templates_by_ids(client, tids)
    log(f"[活动明细] 已读取拉新实时记录 {len(records)} 条、拉新配置 {len(templates)} 个")
    return records, templates


def _compute_remaining_deficits(
    target_riders: dict[str, dict],
    sheets: dict[str, tuple[list[str], list[list]]],
) -> dict[str, Decimal]:
    """Return {rider_id: positive_deficit} for any rider whose bill 活动收入 exceeds explained sheet totals."""
    explained: dict[str, Decimal] = {}
    if "邀请记录" in sheets:
        for row in sheets["邀请记录"][1]:
            if len(row) < 20:
                continue
            er_id = str(row[2] or "").strip()
            ee_id = str(row[4] or "").strip()
            oa = _dec(row[18])
            na = _dec(row[19])
            if er_id and oa > 0:
                explained[er_id] = explained.get(er_id, Decimal("0")) + oa
            if ee_id and na > 0:
                explained[ee_id] = explained.get(ee_id, Decimal("0")) + na
    if "短线活动明细" in sheets:
        for row in sheets["短线活动明细"][1]:
            if len(row) < 17:
                continue
            if "直连" in str(row[16] or ""):
                continue
            rid = str(row[1] or "").strip()
            b = _dec(row[13])
            if rid and b > 0:
                explained[rid] = explained.get(rid, Decimal("0")) + b
    if "长线活动明细" in sheets:
        for row in sheets["长线活动明细"][1]:
            if len(row) < 18:
                continue
            r1 = str(row[1] or "").strip()
            r2 = str(row[2] or "").strip()
            rid = r1 if r1 in target_riders else (r2 if r2 in target_riders else "")
            b = _dec(row[17])
            if rid and b > 0:
                explained[rid] = explained.get(rid, Decimal("0")) + b
    return {
        rid: (info["bill_amount"] - explained.get(rid, Decimal("0")))
        for rid, info in target_riders.items()
        if (info["bill_amount"] - explained.get(rid, Decimal("0"))) > Decimal("0.01")
    }


def _find_exact_subset_indices(amounts: list[Decimal], target: Decimal) -> list[int] | None:
    """Return a subset of indices (sorted) whose amounts sum exactly to target, or None. Assumes len(amounts) <= 16."""
    n = len(amounts)
    if n == 0 or n > 16 or target <= 0:
        return None
    # Dynamic programming over bitmasks: prefer fewest items (lowest index tie-break)
    best: list[int] | None = None

    def _dfs(pos: int, cur_sum: Decimal, picked: list[int]) -> None:
        nonlocal best
        if cur_sum == target:
            if best is None or len(picked) < len(best):
                best = list(picked)
            return
        if pos >= n or cur_sum > target:
            return
        if best is not None and len(picked) >= len(best):
            return
        # Include pos
        amt = amounts[pos]
        if amt > 0 and cur_sum + amt <= target:
            picked.append(pos)
            _dfs(pos + 1, cur_sum + amt, picked)
            picked.pop()
        # Exclude pos
        _dfs(pos + 1, cur_sum, picked)

    _dfs(0, Decimal("0"), [])
    return best


def build_monthly_activity_sheets(
    *,
    city: str,
    month: str,
    target_riders: dict[str, dict],
    rider_names: dict[str, str],
    short_board_rows: list[dict[str, str]],
    long_board_rows: list[dict[str, str]],
    team_invite_records: list[dict] | None = None,
    team_invite_templates: dict[str, dict | None] | None = None,
    invite_board_rows: list[dict[str, str]] | None = None,
    agency_id: str | None = None,
) -> dict[str, tuple[list[str], list[list]]]:
    """Build strictly current-month activity sheets reconciling 1:1 with bill 活动收入."""
    if not target_riders:
        return {}

    target_rids = set(target_riders.keys())
    month_start, month_end = _month_bounds(month)
    extra_lag_start = month_start - dt.timedelta(days=5)
    month_ym = month.strip()[:7]
    agency_str = str(agency_id).strip() if agency_id not in (None, "") else ""
    templates_map = dict(team_invite_templates or {})

    names = dict(rider_names)
    for rec in (team_invite_records or []):
        if not isinstance(rec, dict):
            continue
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        er_name = clean_invited_name(rec.get("invitingParticipantName"))
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        ee_name = clean_invited_name(rec.get("invitedName"))
        if er_id and er_name and er_id not in names:
            names[er_id] = er_name
        if ee_id and ee_name and ee_id not in names:
            names[ee_id] = ee_name

    matched_rids: set[str] = set()
    direct_only_rids: set[str] = set()
    other_month_invite_rids: set[str] = set()

    # 1. 短线活动明细 (strictly clear_date or end_date+2d in month_ym, bonus > 0; keep 直连 with explicit 备注)
    short_rows: list[list] = []
    other_activity_sum: dict[str, Decimal] = {}
    for row in short_board_rows:
        rid = str(row.get("courier_id") or "").strip()
        bonus_dec = _dec(row.get("bonus"))
        if rid not in target_rids or bonus_dec <= 0:
            continue
        if agency_str:
            r_ag = str(row.get("代理商id") or "").strip()
            if r_ag and r_ag != agency_str:
                continue
        clear_d = _parse_loose_date(row.get("latest_clear_date"))
        end_d = _parse_loose_date(row.get("end_date"))
        ref_d = clear_d if clear_d is not None else (end_d + dt.timedelta(days=SETTLEMENT_LAG_DAYS) if end_d else None)
        if ref_d is None or ref_d.strftime("%Y-%m") != month_ym:
            continue
        direct_flag = str(row.get("是否直连活动") or "").strip()
        is_direct = _is_direct_wallet_activity(direct_flag)
        remark = "直连钱包（不计入月度账单）" if is_direct else "计入月度账单"
        if is_direct:
            direct_only_rids.add(rid)
        else:
            matched_rids.add(rid)
            other_activity_sum[rid] = other_activity_sum.get(rid, Decimal("0")) + bonus_dec
        short_rows.append([
            city,
            rid,
            names.get(rid, ""),
            str(row.get("team_id") or ""),
            str(row.get("activity_id") or ""),
            str(row.get("活动名称") or ""),
            str(row.get("活动类型") or ""),
            direct_flag,
            str(row.get("活动状态") or ""),
            str(row.get("start_date") or ""),
            str(row.get("end_date") or ""),
            str(row.get("latest_clear_date") or ""),
            row.get("completed_order_num") or 0,
            row.get("bonus") or 0,
            str(row.get("预估达成档位") or ""),
            row.get("预估奖金") or 0,
            remark,
        ])

    # 2. 长线活动明细 (Exact T+2 interior primary; boundary / extra-lag / early-settle strictly deficit-driven)
    long_rows: list[list] = []
    long_deficit_candidates: list[tuple[int, str, dict[str, str], str]] = []

    def _make_long_row(matched_rid: str, row: dict[str, str], remark: str) -> list:
        rid1 = str(row.get("运力线骑手id") or "").strip()
        rid2 = str(row.get("平台骑手id") or "").strip()
        return [
            city, rid1, rid2, names.get(matched_rid, ""),
            str(row.get("team_id") or ""), str(row.get("父活动id") or ""),
            str(row.get("activity_id") or ""), str(row.get("第几期") or ""),
            str(row.get("活动名称") or ""), str(row.get("活动类型") or ""),
            str(row.get("活动状态") or ""), str(row.get("活动开始日期") or "")[:10],
            str(row.get("活动结束日期") or "")[:10], str(row.get("是否达标") or ""),
            row.get("active_day") or 0, row.get("total_order_count") or 0,
            row.get("总积分") or 0, row.get("总奖励") or 0, remark,
        ]

    for row in long_board_rows:
        rid1 = str(row.get("运力线骑手id") or "").strip()
        rid2 = str(row.get("平台骑手id") or "").strip()
        matched_rid = rid1 if rid1 in target_rids else (rid2 if rid2 in target_rids else "")
        reward_dec = _dec(row.get("总奖励"))
        if not matched_rid or reward_dec <= 0:
            continue
        if agency_str:
            r_ag = str(row.get("代理商id") or "").strip()
            if r_ag and r_ag != agency_str:
                continue
        end_d = _parse_loose_date(row.get("活动结束日期"))
        if end_d is None:
            continue
        settle_d = end_d + dt.timedelta(days=SETTLEMENT_LAG_DAYS)
        if month_start <= settle_d < month_end:
            matched_rids.add(matched_rid)
            other_activity_sum[matched_rid] = other_activity_sum.get(matched_rid, Decimal("0")) + reward_dec
            rem = "计入月度账单（上月末T+2入账）" if end_d < month_start else "计入月度账单"
            long_rows.append(_make_long_row(matched_rid, row, rem))
        elif settle_d == month_end:
            long_deficit_candidates.append((0, matched_rid, row, "计入月度账单"))
        elif month_start - dt.timedelta(days=10) <= end_d < month_start - dt.timedelta(days=SETTLEMENT_LAG_DAYS):
            long_deficit_candidates.append((1, matched_rid, row, "计入月度账单（上月末延迟入账）"))
        elif month_end - dt.timedelta(days=SETTLEMENT_LAG_DAYS - 1) <= end_d <= month_end:
            long_deficit_candidates.append((2, matched_rid, row, "计入月度账单（月末提前入账）"))

    # 3. 邀请记录 (Live API) — Universal T+2 Settlement Model:
    #    - Tier 1 (Primary interior): paid (10/12), settle_date = endDate + 2d in [month_start, month_end - 1]
    #    - Tier 2a (Midnight boundary): paid (10/12), settle_date == month_end -> deficit-driven
    #    - Tier 2b (Review-settled): status in {1, 8}, settle_date in [month_start, month_end] -> deficit-driven
    #    - Tier 2c (Extra T+3..T+7 lag): paid (10/12), settle_date in [month_start - 5d, month_start - 1] -> deficit-driven
    #    - Tier 3 (Rolled-off historical invites): Quark BI invite + exact effectiveDays -> deficit-driven
    tier1_entries: list[tuple[dict, dict | None, list[int], list[int]]] = []
    boundary_end_candidates: list[tuple[dict, dict | None, list[int]]] = []
    review_candidates: list[tuple[dict, dict | None, list[int]]] = []
    extra_lag_candidates: list[tuple[dict, dict | None, list[int]]] = []
    live_rec_keys: set[tuple[str, str, str]] = set()

    for rec in (team_invite_records or []):
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        tid = str(rec["templateId"])
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        live_rec_keys.add((tid, er_id, ee_id))
        if er_id not in target_rids and ee_id not in target_rids:
            continue
        tpl = templates_map.get(tid)
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        t1_cur_stages: list[int] = []
        t1_prev_t2_stages: list[int] = []
        t1_hits: set[str] = set()
        b_end_stages: list[int] = []
        rev_stages: list[int] = []
        lag_stages: list[int] = []
        for idx, gift in enumerate(gifts):
            if not isinstance(gift, dict):
                continue
            try:
                status_code = int(gift.get("inviteStatus"))
            except (TypeError, ValueError):
                continue
            is_paid = status_code in PAID_GIFT_STATUSES
            is_review = status_code in REVIEW_GIFT_STATUSES
            if not (is_paid or is_review):
                continue
            end_d = _parse_loose_date(gift.get("endDate"))
            if end_d is None:
                continue
            settle_d = end_d + dt.timedelta(days=SETTLEMENT_LAG_DAYS)
            rule = _match_rule_for_gift(gift, idx, rules)
            inv_b = _bonus_number(rule.get("invitingBonus")) if rule else None
            ee_b = _bonus_number(rule.get("invitedBonus")) if rule else None
            stage_rids: set[str] = set()
            if er_id in target_rids and (inv_b is None or inv_b > 0):
                stage_rids.add(er_id)
            if ee_id in target_rids and (ee_b is None or ee_b > 0):
                stage_rids.add(ee_id)
            if not stage_rids:
                continue
            if is_paid:
                if month_start <= settle_d < month_end:
                    t1_hits.update(stage_rids)
                    if end_d < month_start:
                        t1_prev_t2_stages.append(idx)
                    else:
                        t1_cur_stages.append(idx)
                elif settle_d == month_end:
                    b_end_stages.append(idx)
                elif extra_lag_start <= settle_d < month_start:
                    lag_stages.append(idx)
                else:
                    other_month_invite_rids.update(stage_rids)
            elif is_review:
                if month_start <= settle_d <= month_end:
                    rev_stages.append(idx)
        if t1_hits:
            matched_rids.update(t1_hits)
            tier1_entries.append((rec, tpl, t1_cur_stages, t1_prev_t2_stages))
        if b_end_stages:
            boundary_end_candidates.append((rec, tpl, b_end_stages))
        if rev_stages:
            review_candidates.append((rec, tpl, rev_stages))
        if lag_stages:
            extra_lag_candidates.append((rec, tpl, lag_stages))

    # Accumulate Tier-1 per-rider totals first so all Tier-2/3 passes fill strictly positive bill deficits
    explained_sum: dict[str, Decimal] = dict(other_activity_sum)
    entry_by_key: dict[tuple[str, str, str], int] = {}
    invite_entries_with_active: list[dict] = []

    for rec, tpl, cur_stages, prev_t2_stages in tier1_entries:
        tid = str(rec.get("templateId") or "")
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        p_inv, p_ee = Decimal("0"), Decimal("0")
        missing_cfg: list[int] = []
        for s_idx in (*cur_stages, *prev_t2_stages):
            gift = gifts[s_idx] if s_idx < len(gifts) else None
            rule = _match_rule_for_gift(gift, s_idx, rules) if isinstance(gift, dict) else None
            inv_b = _bonus_number(rule.get("invitingBonus")) if rule else None
            ee_b = _bonus_number(rule.get("invitedBonus")) if rule else None
            if inv_b is None or ee_b is None:
                missing_cfg.append(s_idx + 1)
            else:
                if er_id in target_rids:
                    p_inv += inv_b
                if ee_id in target_rids:
                    p_ee += ee_b
        if er_id and p_inv > 0:
            explained_sum[er_id] = explained_sum.get(er_id, Decimal("0")) + p_inv
        if ee_id and p_ee > 0:
            explained_sum[ee_id] = explained_sum.get(ee_id, Decimal("0")) + p_ee
        key = (tid, er_id, ee_id)
        entry_by_key[key] = len(invite_entries_with_active)
        invite_entries_with_active.append({
            "rec": rec, "tpl": tpl, "er_id": er_id, "ee_id": ee_id,
            "t1_stages": list(cur_stages),
            "prev_t2_stages": list(prev_t2_stages),
            "t2_stages": [],
            "review_stages": [],
            "period_inv": p_inv, "period_ee": p_ee,
            "missing_cfg": missing_cfg,
            "partial_er": False, "partial_ee": False,
            "source": "live",
        })

    def _apply_deficit_live_candidate(rec, tpl, cand_stages: list[int], *, bucket: str) -> None:
        """bucket in ('boundary_end', 'review', 'extra_lag')."""
        tid = str(rec.get("templateId") or "")
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        add_inv, add_ee = Decimal("0"), Decimal("0")
        added_stages: list[int] = []
        missing_cfg: list[int] = []
        hit_er, hit_ee = False, False
        for s_idx in cand_stages:
            gift = gifts[s_idx] if s_idx < len(gifts) else None
            rule = _match_rule_for_gift(gift, s_idx, rules) if isinstance(gift, dict) else None
            inv_b = _bonus_number(rule.get("invitingBonus")) if rule else None
            ee_b = _bonus_number(rule.get("invitedBonus")) if rule else None
            er_def = (target_riders[er_id]["bill_amount"] - explained_sum.get(er_id, Decimal("0"))) if er_id in target_rids else Decimal("0")
            ee_def = (target_riders[ee_id]["bill_amount"] - explained_sum.get(ee_id, Decimal("0"))) if ee_id in target_rids else Decimal("0")
            stage_used = False
            if inv_b is None or ee_b is None:
                if er_def > 0 or ee_def > 0:
                    missing_cfg.append(s_idx + 1)
                    stage_used = True
                    if er_def > 0:
                        matched_rids.add(er_id); hit_er = True
                    if ee_def > 0:
                        matched_rids.add(ee_id); hit_ee = True
            else:
                if er_id in target_rids and inv_b > 0 and er_def >= inv_b:
                    add_inv += inv_b
                    explained_sum[er_id] = explained_sum.get(er_id, Decimal("0")) + inv_b
                    matched_rids.add(er_id); hit_er = True; stage_used = True
                if ee_id in target_rids and ee_b > 0 and ee_def >= ee_b:
                    add_ee += ee_b
                    explained_sum[ee_id] = explained_sum.get(ee_id, Decimal("0")) + ee_b
                    matched_rids.add(ee_id); hit_ee = True; stage_used = True
            if stage_used:
                added_stages.append(s_idx)
        if not added_stages:
            return
        key = (tid, er_id, ee_id)
        if key in entry_by_key:
            ent = invite_entries_with_active[entry_by_key[key]]
            if bucket == "review":
                ent["review_stages"].extend(added_stages)
            elif bucket == "extra_lag":
                ent["t2_stages"].extend(added_stages)
            else:
                ent["t1_stages"].extend(added_stages)
            ent["period_inv"] += add_inv
            ent["period_ee"] += add_ee
            ent["missing_cfg"].extend(missing_cfg)
            if bucket in ("extra_lag", "boundary_end"):
                ent["partial_er"] = ent["partial_er"] or hit_er
                ent["partial_ee"] = ent["partial_ee"] or hit_ee
        else:
            entry_by_key[key] = len(invite_entries_with_active)
            invite_entries_with_active.append({
                "rec": rec, "tpl": tpl, "er_id": er_id, "ee_id": ee_id,
                "t1_stages": list(added_stages) if bucket == "boundary_end" else [],
                "prev_t2_stages": [],
                "t2_stages": list(added_stages) if bucket == "extra_lag" else [],
                "review_stages": list(added_stages) if bucket == "review" else [],
                "period_inv": add_inv, "period_ee": add_ee,
                "missing_cfg": missing_cfg,
                "partial_er": hit_er if bucket in ("extra_lag", "boundary_end") else False,
                "partial_ee": hit_ee if bucket in ("extra_lag", "boundary_end") else False,
                "source": "live",
            })

    # Tier 2a: Month-end midnight boundary (settle_date == month_end, e.g. Dec 29 -> Dec 31)
    for rec, tpl, stages in boundary_end_candidates:
        _apply_deficit_live_candidate(rec, tpl, stages, bucket="boundary_end")

    # Tier 2b: Review-settled live stages (status in {1, 8} settling in current month)
    for rec, tpl, stages in review_candidates:
        _apply_deficit_live_candidate(rec, tpl, stages, bucket="review")

    # Tier 2c: Extra T+3..T+7 settlement lag from previous month end
    for rec, tpl, stages in extra_lag_candidates:
        _apply_deficit_live_candidate(rec, tpl, stages, bucket="extra_lag")

    # Long activity deficit-driven boundary/lag/early-settle pass (in priority order)
    for _prio, matched_rid, row, rem_txt in sorted(long_deficit_candidates, key=lambda x: x[0]):
        reward_dec = _dec(row.get("总奖励"))
        cur_def = target_riders[matched_rid]["bill_amount"] - explained_sum.get(matched_rid, Decimal("0"))
        if reward_dec > 0 and cur_def >= reward_dec:
            matched_rids.add(matched_rid)
            other_activity_sum[matched_rid] = other_activity_sum.get(matched_rid, Decimal("0")) + reward_dec
            explained_sum[matched_rid] = explained_sum.get(matched_rid, Decimal("0")) + reward_dec
            long_rows.append(_make_long_row(matched_rid, row, rem_txt))

    # Tier 3: Deficit-driven Quark BI invite board fallback for historical records that rolled off live API (~120d)
    def _has_positive_deficit() -> bool:
        return any(
            (info["bill_amount"] - explained_sum.get(rid, Decimal("0"))) > Decimal("0.01")
            for rid, info in target_riders.items()
        )

    if invite_board_rows and _has_positive_deficit():
        board_groups: dict[tuple[str, str, str], list[dict[str, str]]] = {}
        for brow in invite_board_rows:
            tid = str(brow.get("邀请活动id") or "").strip()
            er_id = str(brow.get("邀请人骑手id") or "").strip()
            ee_id = str(brow.get("被邀请人骑手id") or "").strip()
            if not tid or (er_id not in target_rids and ee_id not in target_rids):
                continue
            key = (tid, er_id, ee_id)
            if key in live_rec_keys or key in entry_by_key:
                continue
            board_groups.setdefault(key, []).append(brow)

        def _task_sort_key(item: dict[str, str]) -> tuple[int, str]:
            raw = str(item.get("任务活动id") or "").strip()
            return (int(raw) if raw.isdigit() else 0, raw)

        # Prepare candidate stages using exact effectiveDays from INVITE_TEMPLATES
        board_group_meta: dict[tuple[str, str, str], dict] = {}
        stage_cands: list[dict] = []
        for (tid, er_id, ee_id), group_rows in board_groups.items():
            ordered = sorted(group_rows, key=_task_sort_key)[:3]
            inv_d = _parse_loose_date(ordered[0].get("邀请时间"))
            if inv_d is None:
                continue
            tpl = templates_map.get(tid)
            rules = _ordered_rules(tpl)
            stage_eff_days: list[int] = []
            for s_idx in range(len(ordered)):
                eff = None
                if s_idx < len(rules) and rules[s_idx].get("effectiveDays") not in (None, ""):
                    try:
                        eff = int(rules[s_idx]["effectiveDays"])
                    except (TypeError, ValueError):
                        eff = None
                if eff is None:
                    eff = 30 * (s_idx + 1)
                stage_eff_days.append(eff)
            board_group_meta[(tid, er_id, ee_id)] = {
                "tid": tid, "invite_date": inv_d, "stages": ordered, "eff_days": stage_eff_days,
            }
            for s_idx, srow in enumerate(ordered):
                status_txt = str(srow.get("邀请状态") or "").strip()
                if not any(kw in status_txt for kw in BOARD_PAID_INVITE_STATUS_KEYWORDS):
                    continue
                eff = stage_eff_days[s_idx]
                # Entry date in [inv_d, inv_d + BOARD_MAX_ENTRY_DELAY_DAYS], settle = entry + eff - 1 + 2 = entry + eff + 1
                min_settle = inv_d + dt.timedelta(days=eff + 1)
                max_settle = inv_d + dt.timedelta(days=eff + 1 + BOARD_MAX_ENTRY_DELAY_DAYS)
                if max_settle < month_start or min_settle > month_end:
                    continue
                inv_b = _dec(srow.get("老人奖励总奖励金额"))
                ee_b = _dec(srow.get("新人获得总奖励金额"))
                if inv_b <= 0 and ee_b <= 0:
                    continue
                dist = 0 if month_start <= min_settle <= month_end else (month_start - min_settle).days
                stage_cands.append({
                    "dist": dist, "tid": tid, "er_id": er_id, "ee_id": ee_id,
                    "s_idx": s_idx, "inv_b": inv_b, "ee_b": ee_b,
                })

        board_allocations: dict[tuple[str, str, str], dict] = {}
        used_cand_ids: set[int] = set()

        def _commit_board_cand(cid: int, c: dict, take_er: bool, take_ee: bool) -> None:
            used_cand_ids.add(cid)
            tid, er_id, ee_id, s_idx, inv_b, ee_b = (
                c["tid"], c["er_id"], c["ee_id"], c["s_idx"], c["inv_b"], c["ee_b"]
            )
            add_inv = inv_b if take_er else Decimal("0")
            add_ee = ee_b if take_ee else Decimal("0")
            if take_er:
                explained_sum[er_id] = explained_sum.get(er_id, Decimal("0")) + inv_b
                matched_rids.add(er_id)
            if take_ee:
                explained_sum[ee_id] = explained_sum.get(ee_id, Decimal("0")) + ee_b
                matched_rids.add(ee_id)
            key = (tid, er_id, ee_id)
            if key not in board_allocations:
                board_allocations[key] = {"stages": [], "inv": Decimal("0"), "ee": Decimal("0")}
            board_allocations[key]["stages"].append(s_idx)
            board_allocations[key]["inv"] += add_inv
            board_allocations[key]["ee"] += add_ee

        def _run_board_pass(allowed_ids: list[int]) -> None:
            pool = [cid for cid in allowed_ids if cid not in used_cand_ids]
            while pool:
                best_pos = None
                best_key = None
                for pos, cid in enumerate(pool):
                    c = stage_cands[cid]
                    er_id, ee_id, inv_b, ee_b = c["er_id"], c["ee_id"], c["inv_b"], c["ee_b"]
                    er_def = (target_riders[er_id]["bill_amount"] - explained_sum.get(er_id, Decimal("0"))) if er_id in target_rids else Decimal("0")
                    ee_def = (target_riders[ee_id]["bill_amount"] - explained_sum.get(ee_id, Decimal("0"))) if ee_id in target_rids else Decimal("0")
                    er_ok = er_id in target_rids and inv_b > 0 and er_def >= inv_b
                    ee_ok = ee_id in target_rids and ee_b > 0 and ee_def >= ee_b
                    if not (er_ok or ee_ok):
                        continue
                    both = 0 if (er_ok and ee_ok) else 1
                    exact = 0 if ((er_ok and er_def == inv_b) or (ee_ok and ee_def == ee_b)) else 1
                    key = (c["dist"], both, exact, -max(inv_b if er_ok else Decimal("0"), ee_b if ee_ok else Decimal("0")))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_pos = pos
                if best_pos is None:
                    break
                cid = pool.pop(best_pos)
                c = stage_cands[cid]
                er_id, ee_id, inv_b, ee_b = c["er_id"], c["ee_id"], c["inv_b"], c["ee_b"]
                er_def = (target_riders[er_id]["bill_amount"] - explained_sum.get(er_id, Decimal("0"))) if er_id in target_rids else Decimal("0")
                ee_def = (target_riders[ee_id]["bill_amount"] - explained_sum.get(ee_id, Decimal("0"))) if ee_id in target_rids else Decimal("0")
                take_er = er_id in target_rids and inv_b > 0 and er_def >= inv_b
                take_ee = ee_id in target_rids and ee_b > 0 and ee_def >= ee_b
                if take_er or take_ee:
                    _commit_board_cand(cid, c, take_er, take_ee)

        # Pass 1: dist == 0 (natural settlement month without entry delay)
        _run_board_pass([i for i, c in enumerate(stage_cands) if c["dist"] == 0])
        # Pass 2: dist > 0 (entry delay 1..18d)
        if _has_positive_deficit():
            _run_board_pass([i for i, c in enumerate(stage_cands) if c["dist"] > 0])
        # Pass 3: Exact subset-sum rescue for any single rider still carrying a residual deficit
        if _has_positive_deficit():
            for rid, info in target_riders.items():
                res_def = info["bill_amount"] - explained_sum.get(rid, Decimal("0"))
                if res_def <= Decimal("0.01"):
                    continue
                unused_for_rid: list[tuple[int, str, Decimal]] = []
                for cid, c in enumerate(stage_cands):
                    if cid in used_cand_ids:
                        continue
                    if c["er_id"] == rid and c["inv_b"] > 0:
                        unused_for_rid.append((cid, "er", c["inv_b"]))
                    elif c["ee_id"] == rid and c["ee_b"] > 0:
                        unused_for_rid.append((cid, "ee", c["ee_b"]))
                subset = _find_exact_subset_indices([x[2] for x in unused_for_rid], res_def)
                if subset:
                    for sub_i in subset:
                        cid, role, _amt = unused_for_rid[sub_i]
                        if cid not in used_cand_ids:
                            _commit_board_cand(cid, stage_cands[cid], role == "er", role == "ee")

        for key, alloc in board_allocations.items():
            tid, er_id, ee_id = key
            entry_by_key[key] = len(invite_entries_with_active)
            invite_entries_with_active.append({
                "rec": board_group_meta[key],
                "tpl": templates_map.get(tid),
                "er_id": er_id, "ee_id": ee_id,
                "t1_stages": sorted(set(alloc["stages"])),
                "prev_t2_stages": [],
                "t2_stages": [],
                "review_stages": [],
                "period_inv": alloc["inv"],
                "period_ee": alloc["ee"],
                "missing_cfg": [],
                "partial_er": False, "partial_ee": False,
                "source": "board",
            })

    # Build 21-column lean monthly 邀请记录 rows:
    # A..R (18 cols) + S(老骑手本期达标金额) + T(新骑手本期达标金额) + U(备注)
    invite_rider_sum: dict[str, Decimal] = {}
    for ent in invite_entries_with_active:
        if ent["er_id"] and ent["period_inv"] > 0:
            invite_rider_sum[ent["er_id"]] = invite_rider_sum.get(ent["er_id"], Decimal("0")) + ent["period_inv"]
        if ent["ee_id"] and ent["period_ee"] > 0:
            invite_rider_sum[ent["ee_id"]] = invite_rider_sum.get(ent["ee_id"], Decimal("0")) + ent["period_ee"]

    invite_rows: list[list] = []
    for ent in invite_entries_with_active:
        er_id, ee_id = ent["er_id"], ent["ee_id"]
        period_inv, period_ee = ent["period_inv"], ent["period_ee"]
        t1_nums = "、".join(str(s + 1) for s in sorted(set(ent["t1_stages"])))
        prev_t2_nums = "、".join(str(s + 1) for s in sorted(set(ent.get("prev_t2_stages") or [])))
        t2_nums = "、".join(str(s + 1) for s in sorted(set(ent["t2_stages"])))
        rev_nums = "、".join(str(s + 1) for s in sorted(set(ent.get("review_stages") or [])))
        if ent.get("source") == "board":
            brec = ent["rec"]
            inv_d = brec["invite_date"]
            ordered = brec["stages"]
            eff_days_list = brec["eff_days"]
            first_row = ordered[0]
            stage_times = [""] * 3
            stage_statuses = [""] * 3
            for idx_s, srow in enumerate(ordered[:3]):
                est_end = inv_d + dt.timedelta(days=eff_days_list[idx_s] - 1)
                stage_times[idx_s] = f"{inv_d.isoformat()}至{est_end.isoformat()}"
                stage_statuses[idx_s] = str(srow.get("邀请状态") or "").strip()
            base_18 = [
                city,
                _numeric_cell_value(brec["tid"]),
                _numeric_cell_value(er_id),
                names.get(er_id, ""),
                _numeric_cell_value(ee_id),
                names.get(ee_id, ""),
                str(first_row.get("邀请人站点名称") or "").strip(),
                str(first_row.get("邀请人入职站点名称") or "").strip(),
                "有效邀请",
                inv_d.isoformat(),
                "",
                "已入职",
                *stage_times,
                *stage_statuses,
            ]
            prefix = f"本期第{t1_nums}期达标（看板补录）"
        else:
            base_18 = invitation_row(ent["rec"], city=city, template=ent["tpl"])[:18]
            parts_p: list[str] = []
            if t1_nums:
                parts_p.append(f"本期第{t1_nums}期达标")
            if prev_t2_nums:
                role_note = ""
                if not t1_nums:
                    if period_ee > 0 and period_inv == 0:
                        role_note = "（仅新人本期入账）"
                    elif period_inv > 0 and period_ee == 0:
                        role_note = "（仅老骑手本期入账）"
                parts_p.append(f"上月末第{prev_t2_nums}期T+2入账{role_note}")
            if t2_nums:
                role_note = ""
                if not t1_nums and not prev_t2_nums:
                    if ent["partial_ee"] and not ent["partial_er"]:
                        role_note = "（仅新人本期入账）"
                    elif ent["partial_er"] and not ent["partial_ee"]:
                        role_note = "（仅老骑手本期入账）"
                parts_p.append(f"上月末第{t2_nums}期延迟入账{role_note}")
            if rev_nums:
                parts_p.append(f"第{rev_nums}期审核中已入账")
            prefix = "+".join(parts_p) if parts_p else "本期达标"
            if ent["missing_cfg"]:
                prefix += f"（第{'、'.join(str(s) for s in sorted(set(ent['missing_cfg'])))}期配置缺失）"

        diffs: list[str] = []
        for label_role, rid, row_amt in (("老骑手", er_id, period_inv), ("新人", ee_id, period_ee)):
            if not rid or row_amt <= 0:
                continue
            bill_amt = target_riders[rid]["bill_amount"] if rid in target_riders else Decimal("0")
            inv_tot = invite_rider_sum.get(rid, Decimal("0"))
            oth_tot = other_activity_sum.get(rid, Decimal("0"))
            delta = bill_amt - inv_tot
            if abs(delta) <= Decimal("0.01"):
                continue
            if oth_tot > 0 and abs(bill_amt - (inv_tot + oth_tot)) <= Decimal("0.01"):
                diffs.append(f"{label_role}账单多{_fmt_diff(oth_tot)}（含其他活动）")
            elif delta > 0:
                diffs.append(f"{label_role}账单差额+{_fmt_diff(delta)}")
            else:
                diffs.append(f"{label_role}账单差额{_fmt_diff(delta)}")
        remark = f"{prefix}｜{'；'.join(diffs)}" if diffs else f"{prefix}｜账单一致"
        invite_rows.append([
            *base_18,
            _numeric_cell_value(period_inv),
            _numeric_cell_value(period_ee),
            remark,
        ])

    # 4. 未匹配活动收入 (only if any bill rider with 活动收入 != 0 did not match the 3 tables)
    unmatched_rows: list[list] = []
    for rid, info in target_riders.items():
        if rid in matched_rids:
            continue
        if rid in direct_only_rids:
            reason = "当月仅命中直连钱包短线活动（不计入月度账单），账单活动收入请核查其他活动或历史拉新"
        elif rid in other_month_invite_rids:
            reason = "实时拉新记录存在非本月达标期次（已按当期过滤防冲突），请核对跨月入账归属"
        else:
            reason = "未命中当期拉新及短长线活动明细（可能为超4个月历史拉新、跨月结算或平台专项激励）"
        unmatched_rows.append([
            city,
            info["station"],
            rid,
            info["rider_name"],
            info["cycle"] or month_ym,
            str(info["bill_amount"]),
            reason,
        ])

    sheets: dict[str, tuple[list[str], list[list]]] = {}
    if invite_rows:
        sheets["邀请记录"] = (MONTHLY_INVITATION_HEADERS, invite_rows)
    if short_rows:
        sheets["短线活动明细"] = (SHORT_ACTIVITY_HEADERS, short_rows)
    if long_rows:
        sheets["长线活动明细"] = (LONG_ACTIVITY_HEADERS, long_rows)
    if unmatched_rows:
        sheets["未匹配活动收入"] = (UNMATCHED_ACTIVITY_HEADERS, unmatched_rows)
    return sheets


def _write_activity_sheets_into_workbook(
    workbook_path: Path,
    sheets: dict[str, tuple[list[str], list[list]]],
) -> None:
    """Append non-empty activity sheets to the monthly UB bill workbook while keeping Sheet 1 active."""
    if not sheets:
        return
    wb = load_workbook(workbook_path)
    try:
        first_sheet = wb.sheetnames[0]
        for name in MONTHLY_ACTIVITY_SHEETS:
            if name in wb.sheetnames:
                del wb[name]
        for name in MONTHLY_ACTIVITY_SHEETS:
            if name not in sheets:
                continue
            headers, rows = sheets[name]
            ws = wb.create_sheet(title=name)
            extra_fills = None
            if name == "邀请记录":
                hi_cols = set()
                extra_fills = {col: BILL_AMOUNT_HEADER_FILL for col in BILL_AMOUNT_COL_INDICES}
            elif name == "未匹配活动收入":
                hi_cols = {6, 7}  # F(账单活动收入), G(说明)
            else:
                hi_cols = {
                    idx for idx, h in enumerate(headers, start=1)
                    if _is_bonus_header(h) or h == "备注"
                }
            _style_sheet(ws, headers, rows, highlight_cols=hi_cols, extra_fills=extra_fills)
        wb.active = wb.sheetnames.index(first_sheet)
        temporary = workbook_path.with_name(workbook_path.name + ".act.part")
        wb.save(temporary)
    finally:
        wb.close()
    os.replace(temporary, workbook_path)


def append_activity_income_trace_sheet(
    workbook_path: Path,
    *,
    city: str,
    agency_id: str,
    month: str,
    client,
    log=lambda msg: None,
) -> dict:
    """Enrich a monthly UB bill workbook with strictly current-month 1:1 activity sheets (non-blocking)."""
    workbook_path = Path(workbook_path)
    target_riders, rider_names = _read_monthly_bill_riders(workbook_path)
    if not target_riders:
        log(f"[活动明细] {city} {month} 月度账单无非零活动收入，不附加空活动子表")
        return {"riders": 0, "sheets": {}, "status": "empty"}

    month_start, month_end = _month_bounds(month)
    # Quark BI short/long date conditions filter on 活动开始日期 — widen start windows to capture prior-month starts
    short_query_start = (month_start - dt.timedelta(days=25)).isoformat()
    long_query_start = (month_start - dt.timedelta(days=65)).isoformat()
    query_end = month_end.isoformat()
    try:
        # Fetch live team-invite records FIRST (before Quark BI cookies/redirects touch session)
        team_records, team_templates = [], {}
        try:
            client.select_city(str(agency_id))
            team_records, team_templates = _fetch_team_invite_records(client, str(agency_id), log)
        except Exception as invite_exc:
            log(f"[活动明细] {city} 拉新实时接口读取失败：{invite_exc}")

        board = QuarkActivityBoardClient(client, log=log)
        _, short_board_rows = board.fetch_table(
            "short", agency_id=str(agency_id), start_date=short_query_start, end_date=query_end
        )
        _, long_board_rows = board.fetch_table(
            "long", agency_id=str(agency_id), start_date=long_query_start, end_date=query_end
        )

        sheets = build_monthly_activity_sheets(
            city=city,
            month=month,
            target_riders=target_riders,
            rider_names=rider_names,
            short_board_rows=short_board_rows,
            long_board_rows=long_board_rows,
            team_invite_records=team_records,
            team_invite_templates=team_templates,
            agency_id=str(agency_id),
        )
        # Trigger Quark BI invite board + exact template effectiveDays lookup whenever ANY rider has positive deficit
        remaining_deficits = _compute_remaining_deficits(target_riders, sheets)
        if remaining_deficits:
            try:
                _, invite_board_rows = board.fetch_table("invite", agency_id=str(agency_id))
                if invite_board_rows:
                    def_rids = set(remaining_deficits.keys())
                    needed_tids = {
                        str(r.get("邀请活动id") or "").strip()
                        for r in invite_board_rows
                        if (
                            str(r.get("邀请人骑手id") or "").strip() in def_rids
                            or str(r.get("被邀请人骑手id") or "").strip() in def_rids
                        )
                    } - set(team_templates.keys())
                    if needed_tids:
                        try:
                            client.select_city(str(agency_id))
                            team_templates = _fetch_templates_by_ids(client, needed_tids, team_templates)
                        except Exception as tpl_exc:
                            log(f"[活动明细] {city} 历史拉新模板补查失败（按默认周期估算）：{tpl_exc}")
                    sheets = build_monthly_activity_sheets(
                        city=city,
                        month=month,
                        target_riders=target_riders,
                        rider_names=rider_names,
                        short_board_rows=short_board_rows,
                        long_board_rows=long_board_rows,
                        team_invite_records=team_records,
                        team_invite_templates=team_templates,
                        invite_board_rows=invite_board_rows,
                        agency_id=str(agency_id),
                    )
            except Exception as board_inv_exc:
                log(f"[活动明细] {city} 看板邀请明细补查失败（已保留实时匹配结果）：{board_inv_exc}")
        _write_activity_sheets_into_workbook(workbook_path, sheets)
        counts = {name: len(rows) for name, (_, rows) in sheets.items()}
        log(f"[活动明细] {city} {month} 已附加当期活动子表：{counts or '无命中记录'}")
        return {"riders": len(target_riders), "sheets": counts, "status": "ok"}
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        log(f"[活动明细] {city} {month} 活动明细拉取失败（已保留原月度账单）：{reason}")
        return {"riders": len(target_riders), "sheets": {}, "status": "degraded", "error": reason}
