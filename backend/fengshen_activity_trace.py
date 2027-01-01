"""Monthly UB bill activity detail sheets builder (方案 B).

Appends up to 4 native sheets to a Fengshen monthly UB bill workbook,
strictly matching ONLY current-bill-month rewards for riders with non-zero `活动收入`
(never backfilling >4-month historical referrals, preventing cross-month duplicate conflicts):
  1. `邀请记录`         (exact 27-column standard invitation schema; only referrals with a paid stage ending in bill month)
  2. `短线活动明细`     (bonus > 0, clear/end date in bill month; includes `备注` indicating 直连 vs 计入月度账单)
  3. `长线活动明细`     (总奖励 > 0, end date in bill month; includes `备注`)
  4. `未匹配活动收入`   (only created when non-zero 活动收入 riders remain unmatched by the 3 tables above)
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
    INVITATION_NEW_HEADER_START_COL,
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
    """Read non-zero 活动收入 rider info map and full rider_id->name lookup from Sheet 1."""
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
                target_riders[kid] = {
                    "rider_id": kid,
                    "rider_name": rname,
                    "station": station,
                    "cycle": cycle,
                    "bill_amount": amt,
                }
        return target_riders, rider_names
    finally:
        wb.close()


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

    templates: dict[str, dict | None] = {}
    for rec in records:
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        tid = str(rec["templateId"])
        if tid in templates:
            continue
        try:
            resp = client.request_json(
                "GET", INVITE_TEMPLATES, params={"activityType": 26, "templateId": int(tid), "pageNum": 1, "pageSize": 20}
            )
            vals = (resp.get("data") or {}).get("value") or []
            matched = next((v for v in vals if isinstance(v, dict) and str(v.get("templateId")) == tid), None)
            if matched is None and vals and isinstance(vals[0], dict):
                matched = vals[0]
            templates[tid] = matched
        except Exception:
            templates[tid] = None
    log(f"[活动明细] 已读取拉新实时记录 {len(records)} 条、拉新配置 {len(templates)} 个")
    return records, templates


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
) -> dict[str, tuple[list[str], list[list]]]:
    """Build strictly current-month activity sheets for riders with non-zero 活动收入."""
    if not target_riders:
        return {}

    target_rids = set(target_riders.keys())
    month_start, month_end = _month_bounds(month)
    lag_start = month_start - dt.timedelta(days=5)
    month_ym = month.strip()[:7]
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

    # 1. 邀请记录 — Two-tier settlement window (S2):
    #    Tier 1: strictly paid stage (10/12) with endDate in `month_ym`
    #    Tier 2a: deficit-driven paid stage ending in [month_start-5d, month_start-1d]
    #    Tier 2b: deficit-driven review stage (1/8 「任务审核中」) ending in `month_ym` or lag window
    #    Tier 2c: deficit-driven Quark BI invite board fallback ONLY for records that rolled off live API (~90-125d)
    invite_entries: list[tuple[dict, dict | None, list[int], bool]] = []
    invite_lag_candidates: list[tuple[dict, dict | None, list[int], set[str]]] = []
    invite_review_candidates: list[tuple[dict, dict | None, list[int], bool]] = []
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
        tpl = (team_invite_templates or {}).get(tid)
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        tier1_hits: set[str] = set()
        tier1_stages: list[int] = []
        tier2_hits: set[str] = set()
        tier2_stages: list[int] = []
        review_cur_stages: list[int] = []
        review_lag_stages: list[int] = []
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
                if end_d.strftime("%Y-%m") == month_ym:
                    tier1_hits.update(stage_rids)
                    tier1_stages.append(idx)
                elif lag_start <= end_d < month_start:
                    tier2_hits.update(stage_rids)
                    tier2_stages.append(idx)
                else:
                    other_month_invite_rids.update(stage_rids)
            elif is_review:
                if end_d.strftime("%Y-%m") == month_ym:
                    review_cur_stages.append(idx)
                elif lag_start <= end_d < month_start:
                    review_lag_stages.append(idx)
        if tier1_hits:
            matched_rids.update(tier1_hits)
            invite_entries.append((rec, tpl, tier1_stages, False))
        if tier2_hits:
            invite_lag_candidates.append((rec, tpl, tier2_stages, tier2_hits))
        if review_cur_stages:
            invite_review_candidates.append((rec, tpl, review_cur_stages, False))
        if review_lag_stages:
            invite_review_candidates.append((rec, tpl, review_lag_stages, True))

    # 2. 短线活动明细 (strictly clear/end date in month_ym, bonus > 0; keep 直连 with explicit 备注)
    short_rows: list[list] = []
    other_activity_sum: dict[str, Decimal] = {}
    for row in short_board_rows:
        rid = str(row.get("courier_id") or "").strip()
        bonus_dec = _dec(row.get("bonus"))
        if rid not in target_rids or bonus_dec <= 0:
            continue
        clear_d = _parse_loose_date(row.get("latest_clear_date"))
        end_d = _parse_loose_date(row.get("end_date"))
        ref_d = clear_d if clear_d is not None else end_d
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

    # 3. 长线活动明细 (Tier 1: end date in month_ym; Tier 2: lag fallback for unmatched riders)
    long_rows: list[list] = []
    long_lag_candidates: list[tuple[str, dict[str, str]]] = []
    for row in long_board_rows:
        rid1 = str(row.get("运力线骑手id") or "").strip()
        rid2 = str(row.get("平台骑手id") or "").strip()
        matched_rid = rid1 if rid1 in target_rids else (rid2 if rid2 in target_rids else "")
        reward_dec = _dec(row.get("总奖励"))
        if not matched_rid or reward_dec <= 0:
            continue
        end_d = _parse_loose_date(row.get("活动结束日期"))
        if end_d is None:
            continue
        if end_d.strftime("%Y-%m") == month_ym:
            matched_rids.add(matched_rid)
            other_activity_sum[matched_rid] = other_activity_sum.get(matched_rid, Decimal("0")) + reward_dec
            long_rows.append([
                city, rid1, rid2, names.get(matched_rid, ""),
                str(row.get("team_id") or ""), str(row.get("父活动id") or ""),
                str(row.get("activity_id") or ""), str(row.get("第几期") or ""),
                str(row.get("活动名称") or ""), str(row.get("活动类型") or ""),
                str(row.get("活动状态") or ""), str(row.get("活动开始日期") or "")[:10],
                str(row.get("活动结束日期") or "")[:10], str(row.get("是否达标") or ""),
                row.get("active_day") or 0, row.get("total_order_count") or 0,
                row.get("总积分") or 0, row.get("总奖励") or 0, "计入月度账单",
            ])
        elif lag_start <= end_d < month_start:
            long_lag_candidates.append((matched_rid, row))

    # Compute Tier-1 per-rider totals first so Tier-2 lag stages only fill genuine positive bill deficits
    # (catches both completely-unmatched lag riders like 林领 AND same-record lag+current like 潘启禄->王达,
    #  while NEVER double-counting riders whose bill is already fully explained by Tier 1!)
    tier1_rider_sum: dict[str, Decimal] = dict(other_activity_sum)
    # Map rec_key -> index in invite_entries_with_active so same-record lag merges cleanly into the same row
    entry_by_key: dict[tuple[str, str, str], int] = {}
    invite_entries_with_active: list[dict] = []

    for rec, tpl, stages, _ in invite_entries:
        tid = str(rec.get("templateId") or "")
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        p_inv, p_ee = Decimal("0"), Decimal("0")
        missing_cfg: list[int] = []
        for s_idx in stages:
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
            tier1_rider_sum[er_id] = tier1_rider_sum.get(er_id, Decimal("0")) + p_inv
        if ee_id and p_ee > 0:
            tier1_rider_sum[ee_id] = tier1_rider_sum.get(ee_id, Decimal("0")) + p_ee
        key = (tid, er_id, ee_id)
        entry_by_key[key] = len(invite_entries_with_active)
        invite_entries_with_active.append({
            "rec": rec, "tpl": tpl, "er_id": er_id, "ee_id": ee_id,
            "t1_stages": list(stages), "t2_stages": [], "review_stages": [],
            "period_inv": p_inv, "period_ee": p_ee,
            "missing_cfg": missing_cfg,
            "lag_er": False, "lag_ee": False,
            "source": "live",
        })

    # Deficit-aware Tier-2a fallback for invite lag stages ([month_start-5d, month_start-1d])
    def _apply_deficit_live_candidate(rec, tpl, cand_stages, *, is_review: bool, is_lag: bool) -> None:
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
            er_def = (target_riders[er_id]["bill_amount"] - tier1_rider_sum.get(er_id, Decimal("0"))) if er_id in target_rids else Decimal("0")
            ee_def = (target_riders[ee_id]["bill_amount"] - tier1_rider_sum.get(ee_id, Decimal("0"))) if ee_id in target_rids else Decimal("0")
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
                    tier1_rider_sum[er_id] = tier1_rider_sum.get(er_id, Decimal("0")) + inv_b
                    matched_rids.add(er_id); hit_er = True; stage_used = True
                if ee_id in target_rids and ee_b > 0 and ee_def >= ee_b:
                    add_ee += ee_b
                    tier1_rider_sum[ee_id] = tier1_rider_sum.get(ee_id, Decimal("0")) + ee_b
                    matched_rids.add(ee_id); hit_ee = True; stage_used = True
            if stage_used:
                added_stages.append(s_idx)
        if not added_stages:
            return
        key = (tid, er_id, ee_id)
        if key in entry_by_key:
            ent = invite_entries_with_active[entry_by_key[key]]
            if is_review:
                ent["review_stages"].extend(added_stages)
            elif is_lag:
                ent["t2_stages"].extend(added_stages)
            else:
                ent["t1_stages"].extend(added_stages)
            ent["period_inv"] += add_inv
            ent["period_ee"] += add_ee
            ent["missing_cfg"].extend(missing_cfg)
            if is_lag:
                ent["lag_er"] = ent["lag_er"] or hit_er
                ent["lag_ee"] = ent["lag_ee"] or hit_ee
        else:
            entry_by_key[key] = len(invite_entries_with_active)
            invite_entries_with_active.append({
                "rec": rec, "tpl": tpl, "er_id": er_id, "ee_id": ee_id,
                "t1_stages": [],
                "t2_stages": list(added_stages) if (is_lag and not is_review) else [],
                "review_stages": list(added_stages) if is_review else [],
                "period_inv": add_inv, "period_ee": add_ee,
                "missing_cfg": missing_cfg,
                "lag_er": hit_er if is_lag else False,
                "lag_ee": hit_ee if is_lag else False,
                "source": "live",
            })

    for rec, tpl, cand_stages, _cand_rids in invite_lag_candidates:
        _apply_deficit_live_candidate(rec, tpl, cand_stages, is_review=False, is_lag=True)

    # Deficit-aware Tier-2b fallback for `inviteStatus in {1, 8}` (任务审核中已入账): current-month first, then lag
    for is_lag_pass in (False, True):
        for rec, tpl, cand_stages, rec_is_lag in invite_review_candidates:
            if rec_is_lag == is_lag_pass:
                _apply_deficit_live_candidate(rec, tpl, cand_stages, is_review=True, is_lag=rec_is_lag)

    # Deficit-aware Tier-2c fallback for Quark BI invite board records that rolled off live API (~90-125d 3rd-stage boundary)
    if invite_board_rows:
        has_deficit = any(
            (info["bill_amount"] - tier1_rider_sum.get(rid, Decimal("0"))) > Decimal("0.01")
            for rid, info in target_riders.items()
        )
        if has_deficit:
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

            window_end = month_end + dt.timedelta(days=2)
            for (tid, er_id, ee_id), group_rows in board_groups.items():
                def _task_sort_key(item: dict[str, str]) -> tuple[int, str]:
                    raw = str(item.get("任务活动id") or "").strip()
                    return (int(raw) if raw.isdigit() else 0, raw)

                ordered = sorted(group_rows, key=_task_sort_key)
                inv_d = _parse_loose_date(ordered[0].get("邀请时间"))
                if inv_d is None:
                    continue
                add_inv, add_ee = Decimal("0"), Decimal("0")
                added_stages: list[int] = []
                for s_idx, srow in enumerate(ordered[:3]):
                    status_txt = str(srow.get("邀请状态") or "").strip()
                    if not any(kw in status_txt for kw in BOARD_PAID_INVITE_STATUS_KEYWORDS):
                        continue
                    est_end = inv_d + dt.timedelta(days=30 * (s_idx + 1) - 1)
                    if not (lag_start <= est_end <= window_end):
                        continue
                    inv_b = _dec(srow.get("老人奖励总奖励金额"))
                    ee_b = _dec(srow.get("新人获得总奖励金额"))
                    er_def = (target_riders[er_id]["bill_amount"] - tier1_rider_sum.get(er_id, Decimal("0"))) if er_id in target_rids else Decimal("0")
                    ee_def = (target_riders[ee_id]["bill_amount"] - tier1_rider_sum.get(ee_id, Decimal("0"))) if ee_id in target_rids else Decimal("0")
                    stage_used = False
                    if er_id in target_rids and inv_b > 0 and er_def >= inv_b:
                        add_inv += inv_b
                        tier1_rider_sum[er_id] = tier1_rider_sum.get(er_id, Decimal("0")) + inv_b
                        matched_rids.add(er_id); stage_used = True
                    if ee_id in target_rids and ee_b > 0 and ee_def >= ee_b:
                        add_ee += ee_b
                        tier1_rider_sum[ee_id] = tier1_rider_sum.get(ee_id, Decimal("0")) + ee_b
                        matched_rids.add(ee_id); stage_used = True
                    if stage_used:
                        added_stages.append(s_idx)
                if not added_stages:
                    continue
                entry_by_key[(tid, er_id, ee_id)] = len(invite_entries_with_active)
                invite_entries_with_active.append({
                    "rec": {"tid": tid, "invite_date": inv_d, "stages": ordered[:3]},
                    "tpl": None, "er_id": er_id, "ee_id": ee_id,
                    "t1_stages": added_stages, "t2_stages": [], "review_stages": [],
                    "period_inv": add_inv, "period_ee": add_ee,
                    "missing_cfg": [],
                    "lag_er": False, "lag_ee": False,
                    "source": "board",
                })

    for matched_rid, row in long_lag_candidates:
        if matched_rid not in matched_rids:
            rid1 = str(row.get("运力线骑手id") or "").strip()
            rid2 = str(row.get("平台骑手id") or "").strip()
            reward_dec = _dec(row.get("总奖励"))
            matched_rids.add(matched_rid)
            other_activity_sum[matched_rid] = other_activity_sum.get(matched_rid, Decimal("0")) + reward_dec
            long_rows.append([
                city, rid1, rid2, names.get(matched_rid, ""),
                str(row.get("team_id") or ""), str(row.get("父活动id") or ""),
                str(row.get("activity_id") or ""), str(row.get("第几期") or ""),
                str(row.get("活动名称") or ""), str(row.get("活动类型") or ""),
                str(row.get("活动状态") or ""), str(row.get("活动开始日期") or "")[:10],
                str(row.get("活动结束日期") or "")[:10], str(row.get("是否达标") or ""),
                row.get("active_day") or 0, row.get("total_order_count") or 0,
                row.get("总积分") or 0, row.get("总奖励") or 0, "计入月度账单（上月末延迟入账）",
            ])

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
        t2_nums = "、".join(str(s + 1) for s in sorted(set(ent["t2_stages"])))
        rev_nums = "、".join(str(s + 1) for s in sorted(set(ent.get("review_stages") or [])))
        if ent.get("source") == "board":
            brec = ent["rec"]
            inv_d = brec["invite_date"]
            ordered = brec["stages"]
            first_row = ordered[0]
            stage_times = [""] * 3
            stage_statuses = [""] * 3
            for idx_s, srow in enumerate(ordered[:3]):
                est_end = inv_d + dt.timedelta(days=30 * (idx_s + 1) - 1)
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
            if t2_nums:
                role_note = "（仅新人本期入账）" if (ent["lag_ee"] and not ent["lag_er"] and not t1_nums) else (
                    "（仅老骑手本期入账）" if (ent["lag_er"] and not ent["lag_ee"] and not t1_nums) else ""
                )
                parts_p.append(f"上月末第{t2_nums}期延迟入账{role_note}")
            if rev_nums:
                parts_p.append(f"第{rev_nums}期审核中已入账")
            if t1_nums and t2_nums and not rev_nums:
                prefix = f"本期第{t1_nums}期+上月末第{t2_nums}期延迟入账"
            else:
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
    """Enrich a monthly UB bill workbook with strictly current-month activity sheets (non-blocking)."""
    workbook_path = Path(workbook_path)
    target_riders, rider_names = _read_monthly_bill_riders(workbook_path)
    if not target_riders:
        log(f"[活动明细] {city} {month} 月度账单无非零活动收入，不附加空活动子表")
        return {"riders": 0, "sheets": {}, "status": "empty"}

    month_start, month_end = _month_bounds(month)
    query_start = (month_start - dt.timedelta(days=10)).isoformat()
    query_end = month_end.isoformat()
    try:
        # Fetch live team-invite records FIRST (before Quark BI cookies/redirects touch session)
        team_records, team_templates = [], {}
        try:
            client.select_city(str(agency_id))
            team_records, team_templates = _fetch_team_invite_records(client, str(agency_id), log)
        except Exception as invite_exc:
            log(f"[活动明细] {city} 拉新实时接口读取失败（未补全历史老拉新）：{invite_exc}")

        board = QuarkActivityBoardClient(client, log=log)
        _, short_board_rows = board.fetch_table(
            "short", agency_id=str(agency_id), start_date=query_start, end_date=query_end
        )
        _, long_board_rows = board.fetch_table(
            "long", agency_id=str(agency_id), start_date=query_start, end_date=query_end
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
        )
        # Only query Quark BI invite board if unmatched riders or positive bill-vs-invite deficits remain
        need_board_invite = "未匹配活动收入" in sheets or any(
            "账单差额+" in str(r[-1]) for r in (sheets.get("邀请记录", ([], []))[1])
        )
        if need_board_invite:
            try:
                _, invite_board_rows = board.fetch_table(
                    "invite", agency_id=str(agency_id), start_date=query_start, end_date=query_end
                )
                if invite_board_rows:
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
