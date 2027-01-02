"""Monthly UB bill activity detail sheets builder (Universal T+2 1:1 Reconciliation + Fast Single-Pass Engine).

Appends up to 5 native sheets to a Fengshen monthly UB bill workbook,
reconciling `活动收入` 1:1 with online activity details across all months & cities:
  1. `邀请记录`         (30-col unified schema: A-R light orange + S-V yellow + W-AD light blue ID/Lanorange)
  2. `风神线上拉线`     (12-col streamlined UB bill rows for riders matched in 邀请记录)
  3. `短线活动明细`     (18-col streamlined schema with 发放月份 YYMM & 直连/计入月度账单 remark)
  4. `长线活动明细`     (20-col streamlined schema with 发放月份 YYMM & T+2 settlement)
  5. `未匹配活动收入`   (only created when non-zero 活动收入 riders remain unmatched by the 3 tables above)
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import sys
import threading
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook

from fengshen_excel_fast import (
    StyledWorkbookWriter,
    fast_read_xlsx_sheet,
    format_yymm,
)
from fengshen_invite_enrichment import (
    INVITATION_ENRICH_FILLS,
    enrich_invitation_rows_30,
)
from fengshen_merchant_exports import (
    HEADERS as INVITATION_HEADERS,
    INVITATION_HIGHLIGHT_COLS,
    PAID_GIFT_STATUSES,
    _bonus_number,
    _match_rule_for_gift,
    _numeric_cell_value,
    _ordered_rules,
    _parallel_invite_get_json,
    clean_invited_name,
    date_value,
    fetch_templates_concurrent,
    invitation_row,
    merchant_teams,
    number,
)
from fengshen_bill import MONTHLY_QUERY_URL, atomic_json
from fengshen_merchant_protocol import INVITE_AUTH, INVITE_QUERY, INVITE_TEAMS

ONLINE_PUSH_SHEET_TITLE = "风神线上拉线"
ONLINE_PUSH_HEADERS = [
    "城市", "账单ID", "骑手ID", "骑手姓名", "骑手所属站点ID", "骑手所属站点名称",
    "账单周期", "推送出账时间", "在职时间", "总单量", "活动收入", "账单状态",
]
ONLINE_PUSH_HIGHLIGHT_COLS = frozenset({11})  # K: 活动收入 (#FFFF00)

UB_CANONICAL_HEADERS = [
    "账单ID", "骑手ID", "骑手姓名", "代理商ID", "骑手所属站点ID", "骑手所属站点名称",
    "账单周期", "推送出账时间", "在职时间", "总单量", "活动收入", "账单状态",
]
UB_JSON_CACHE_TTL_SECONDS = 15 * 60
UB_JSON_CLOSED_CACHE_TTL_SECONDS = 24 * 60 * 60
UB_JSON_CACHE_VERSION = 1
UB_JSON_PAGE_SIZE = 200
UB_BILL_STATUS_LABELS = {
    0: "待出账",
    1: "出账中",
    2: "已出账",
    3: "进行中",
    4: "无需推送",
    5: "已关账",
}

MONTHLY_ACTIVITY_SHEETS = (
    "邀请记录",
    ONLINE_PUSH_SHEET_TITLE,
    "短线活动明细",
    "长线活动明细",
    "未匹配活动收入",
)
REVIEW_GIFT_STATUSES = frozenset({1, 8})  # 「任务审核中」：仅在账单存在正差额时兜底核销
BOARD_PAID_INVITE_STATUS_KEYWORDS = ("奖励已发放", "已打款", "已完成")
SETTLEMENT_LAG_DAYS = 2  # 风神拉新/长线标准 T+2 结算周期（endDate + 2d = 结算入账日）
BOARD_MAX_ENTRY_DELAY_DAYS = 18  # 邀请日→入职日最大延迟（含3天结算缓冲）

# 统一 22 列邀请记录：A-R(浅橙) + S(发放月份)、T(达标期数)、U(老骑手奖励金额)、V(新骑手奖励金额)(黄色 #FFFF00)
MONTHLY_INVITATION_HEADERS = list(INVITATION_HEADERS)
BILL_AMOUNT_HEADER_FILL = "FFFF00"  # 黄色：发放月份(S)、达标期数(T)、老骑手奖励金额(U)、新骑手奖励金额(V)
BILL_AMOUNT_COL_INDICES = tuple(sorted(INVITATION_HIGHLIGHT_COLS))  # (19, 20, 21, 22)

SHORT_ACTIVITY_HEADERS = [
    "城市", "骑手ID", "骑手姓名", "站点ID", "活动ID", "活动名称", "活动类型",
    "是否直连活动", "活动状态", "开始日期", "结束日期", "结算日期",
    "完单量", "发放月份", "奖金", "预估达成档位", "预估奖金", "备注",
]
SHORT_HIGHLIGHT_COLS = frozenset({14, 15, 17, 18})  # 发放月份, 奖金, 预估奖金, 备注

LONG_ACTIVITY_HEADERS = [
    "城市", "运力线骑手ID", "平台骑手ID", "骑手姓名", "站点ID", "父活动ID", "活动ID",
    "第几期", "活动名称", "活动类型", "活动状态", "活动开始日期", "活动结束日期",
    "是否达标", "有效出勤天数", "总完单量", "总积分", "发放月份", "总奖励", "备注",
]
LONG_HIGHLIGHT_COLS = frozenset({18, 19, 20})  # 发放月份, 总奖励, 备注

UNMATCHED_ACTIVITY_HEADERS = [
    "城市", "站点名称", "骑手ID", "骑手姓名", "账单周期", "账单活动收入", "说明",
]
UNMATCHED_HIGHLIGHT_COLS = frozenset({6, 7})


class ActivityTraceCache:
    """Task-scoped shared cache across cities to eliminate redundant Quark BI auth, short queries, and template fetches."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.board_client = None
        self.templates: dict[str, dict | None] = {}
        self.short_cache: dict[tuple[str, str], list[dict[str, str]]] = {}
        self.long_cache: dict[tuple[str, str], list[dict[str, str]]] = {}
        self.invite_board_cache: dict[str, list[dict[str, str]]] = {}
        self.visible_invite_teams: dict[str, list[str]] = {}
        self.invite_authed: bool = False
        self.ub_raw_cache: dict[tuple[str, str], tuple[list[str], list[list]]] = {}
        self.daily_metrics_cache: dict[tuple[str, str], dict[str, tuple[int, float, str]]] = {}
        self.enrichment_ctx = None

    def get_board_client(self, client, log):
        from fengshen_activity_board import QuarkActivityBoardClient

        if self.board_client is None or self.board_client.client is not client:
            self.board_client = QuarkActivityBoardClient(client, log=log)
        else:
            self.board_client.log = log
        return self.board_client

    def fetch_short(self, client, agency_id: str, start_date: str, end_date: str, log) -> list[dict[str, str]]:
        key = (start_date, end_date)
        with self._lock:
            cached = self.short_cache.get(key)
        if cached is not None:
            return cached
        board = self.get_board_client(client, log)
        _, rows = board.fetch_table("short", agency_id=str(agency_id), start_date=start_date, end_date=end_date)
        with self._lock:
            self.short_cache[key] = rows
        return rows

    def fetch_long(self, client, agency_id: str, start_date: str, end_date: str, log) -> list[dict[str, str]]:
        # Quark BI long-activity widget ignores agency_id filter and returns all agencies; share by date window!
        key = (start_date, end_date)
        with self._lock:
            cached = self.long_cache.get(key)
        if cached is not None:
            return cached
        board = self.get_board_client(client, log)
        _, rows = board.fetch_table("long", agency_id=str(agency_id), start_date=start_date, end_date=end_date)
        with self._lock:
            self.long_cache[key] = rows
        return rows

    def fetch_invite_board(self, client, agency_id: str, log) -> list[dict[str, str]]:
        ag = str(agency_id)
        with self._lock:
            cached = self.invite_board_cache.get(ag)
        if cached is not None:
            return cached
        board = self.get_board_client(client, log)
        _, rows = board.fetch_table("invite", agency_id=ag)
        with self._lock:
            self.invite_board_cache[ag] = rows
        return rows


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


def _extract_monthly_bill_riders_from_rows(
    headers: list[str],
    data_rows: list[list],
) -> tuple[dict[str, dict], dict[str, str]]:
    """Extract non-zero 活动收入 riders (summing multi-station rows) & rider_id->name lookup in memory."""
    cols = {str(h or "").strip(): idx for idx, h in enumerate(headers)}
    kid_idx = cols.get("骑手ID")
    name_idx = cols.get("骑手姓名")
    station_idx = cols.get("骑手所属站点名称")
    cycle_idx = cols.get("账单周期")
    act_idx = cols.get("活动收入")
    if kid_idx is None or act_idx is None:
        return {}, {}
    target_riders: dict[str, dict] = {}
    rider_names: dict[str, str] = {}
    for row in data_rows:
        if len(row) <= max(kid_idx, act_idx):
            continue
        raw_kid = row[kid_idx]
        if raw_kid is None or raw_kid == "":
            continue
        kid = str(int(raw_kid)) if isinstance(raw_kid, float) and raw_kid.is_integer() else str(raw_kid).strip()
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
    target_riders = {kid: info for kid, info in target_riders.items() if info["bill_amount"] != 0}
    return target_riders, rider_names


def _read_monthly_bill_riders(workbook_path: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """Read non-zero 活动收入 rider info map (summing multi-station rows) and full rider_id->name lookup."""
    _, rows = fast_read_xlsx_sheet(Path(workbook_path), sheet_index=0)
    if not rows:
        return {}, {}
    headers = [str(h or "").strip() for h in rows[0]]
    return _extract_monthly_bill_riders_from_rows(headers, rows[1:])


def _fetch_templates_by_ids(
    client,
    template_ids: set[str] | list[str],
    existing: dict[str, dict | None] | None = None,
) -> dict[str, dict | None]:
    """Fetch INVITE_TEMPLATES metadata concurrently (up to 10 workers) for missing template IDs."""
    cache = existing if existing is not None else {}
    return fetch_templates_concurrent(client, template_ids, shared_cache=cache, max_workers=10)


def _fetch_team_invite_records(
    client,
    agency_id: str,
    log,
    *,
    cache: ActivityTraceCache | None = None,
    filter_rider_ids: set[str] | None = None,
) -> tuple[list[dict], dict[str, dict | None]]:
    """Fetch current-agency live team-invite records & templates with 10-thread concurrency and shared cache.

    When `filter_rider_ids` is supplied (e.g. monthly UB bill reconciliation), only fetches INVITE_TEMPLATES
    for records touching those riders, eliminating 80-90% of unnecessary template API calls.
    """
    from fengshen_http import TEAMS_URL

    ag_key = str(agency_id)
    if cache is not None and ag_key in cache.visible_invite_teams:
        visible_ids = cache.visible_invite_teams[ag_key]
    else:
        if cache is None or not cache.invite_authed:
            client.request_json("GET", INVITE_AUTH)
            if cache is not None:
                cache.invite_authed = True
        teams = client.request_json("GET", INVITE_TEAMS).get("data") or []
        visible_ids = [number(t["id"]) for t in teams if isinstance(t, dict) and t.get("id") is not None]
        if cache is not None:
            cache.visible_invite_teams[ag_key] = visible_ids

    current = merchant_teams(client.request_json("POST", TEAMS_URL, body={}), ag_key)
    ids = [k for k in visible_ids if k in current]
    if not ids:
        return [], (cache.templates if cache is not None else {})

    params = {"activityType": 26, "stationIds": json.dumps([int(v) for v in ids], separators=(",", ":")), "pageSize": 20}
    first = client.request_json("GET", INVITE_QUERY, params={**params, "pageNum": 1}).get("data") or {}
    total = int(first.get("totalItems") or 0)
    records = list(first.get("value") or [])
    pages = min(max(1, (total + 19) // 20), 100)
    if pages > 1:
        rest_params = [{**params, "pageNum": p} for p in range(2, pages + 1)]
        rest_resps = _parallel_invite_get_json(client, INVITE_QUERY, rest_params, max_workers=10)
        for resp in rest_resps:
            data = (resp.get("data") or {}) if isinstance(resp, dict) else {}
            records.extend(data.get("value") or [])

    if filter_rider_ids is not None:
        tids = {
            str(rec["templateId"])
            for rec in records
            if isinstance(rec, dict)
            and rec.get("templateId") is not None
            and (
                str(rec.get("invitingParticipantId") or "").strip() in filter_rider_ids
                or str(rec.get("invitedParticipantId") or "").strip() in filter_rider_ids
            )
        }
    else:
        tids = {str(rec["templateId"]) for rec in records if isinstance(rec, dict) and rec.get("templateId") is not None}
    tpl_cache = cache.templates if cache is not None else {}
    fetch_templates_concurrent(client, tids, shared_cache=tpl_cache, max_workers=10)
    log(f"[活动明细] 已读取拉新实时记录 {len(records)} 条、拉新配置 {len(tids)} 个")
    return records, tpl_cache


def _compute_remaining_deficits(
    target_riders: dict[str, dict],
    sheets: dict[str, tuple[list[str], list[list]]],
) -> dict[str, Decimal]:
    """Return {rider_id: positive_deficit} for any rider whose bill 活动收入 exceeds explained sheet totals."""
    explained: dict[str, Decimal] = {}
    if "邀请记录" in sheets:
        for row in sheets["邀请记录"][1]:
            if len(row) < 22:
                continue
            er_id = str(row[2] or "").strip()
            ee_id = str(row[4] or "").strip()
            oa = _dec(row[20])  # U: 老骑手奖励金额
            na = _dec(row[21])  # V: 新骑手奖励金额
            if er_id and oa > 0:
                explained[er_id] = explained.get(er_id, Decimal("0")) + oa
            if ee_id and na > 0:
                explained[ee_id] = explained.get(ee_id, Decimal("0")) + na
    if "短线活动明细" in sheets:
        for row in sheets["短线活动明细"][1]:
            if len(row) < 18:
                continue
            if "直连" in str(row[17] or ""):
                continue
            rid = str(row[1] or "").strip()
            b = _dec(row[14])  # 奖金
            if rid and b > 0:
                explained[rid] = explained.get(rid, Decimal("0")) + b
    if "长线活动明细" in sheets:
        for row in sheets["长线活动明细"][1]:
            if len(row) < 19:
                continue
            r1 = str(row[1] or "").strip()
            r2 = str(row[2] or "").strip()
            rid = r1 if r1 in target_riders else (r2 if r2 in target_riders else "")
            b = _dec(row[18])  # 总奖励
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
        amt = amounts[pos]
        if amt > 0 and cur_sum + amt <= target:
            picked.append(pos)
            _dfs(pos + 1, cur_sum + amt, picked)
            picked.pop()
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
    month_yymm = format_yymm(month_ym)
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

    # 1. 短线活动明细 (18 cols, clear_date or end_date+2d in month_ym, bonus > 0)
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
            format_yymm(ref_d),
            row.get("bonus") or 0,
            str(row.get("预估达成档位") or ""),
            row.get("预估奖金") or 0,
            remark,
        ])

    # 2. 长线活动明细 (20 cols, exact T+2 interior primary; boundary / lag / early deficit-driven)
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
            row.get("总积分") or 0, month_yymm, row.get("总奖励") or 0, remark,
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
            long_rows.append(_make_long_row(matched_rid, row, "计入月度账单"))
        elif settle_d == month_end:
            long_deficit_candidates.append((0, matched_rid, row, "计入月度账单"))
        elif month_start - dt.timedelta(days=10) <= end_d < month_start - dt.timedelta(days=SETTLEMENT_LAG_DAYS):
            long_deficit_candidates.append((1, matched_rid, row, "计入月度账单"))
        elif month_end - dt.timedelta(days=SETTLEMENT_LAG_DAYS - 1) <= end_d <= month_end:
            long_deficit_candidates.append((2, matched_rid, row, "计入月度账单"))

    # 3. 邀请记录 (Live API) — Universal T+2 Settlement Model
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
            "stages": list(cur_stages) + list(prev_t2_stages),
            "period_inv": p_inv, "period_ee": p_ee,
            "missing_cfg": missing_cfg,
            "source": "live",
        })

    def _apply_deficit_live_candidate(rec, tpl, cand_stages: list[int]) -> None:
        tid = str(rec.get("templateId") or "")
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        add_inv, add_ee = Decimal("0"), Decimal("0")
        added_stages: list[int] = []
        missing_cfg: list[int] = []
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
                        matched_rids.add(er_id)
                    if ee_def > 0:
                        matched_rids.add(ee_id)
            else:
                if er_id in target_rids and inv_b > 0 and er_def >= inv_b:
                    add_inv += inv_b
                    explained_sum[er_id] = explained_sum.get(er_id, Decimal("0")) + inv_b
                    matched_rids.add(er_id); stage_used = True
                if ee_id in target_rids and ee_b > 0 and ee_def >= ee_b:
                    add_ee += ee_b
                    explained_sum[ee_id] = explained_sum.get(ee_id, Decimal("0")) + ee_b
                    matched_rids.add(ee_id); stage_used = True
            if stage_used:
                added_stages.append(s_idx)
        if not added_stages:
            return
        key = (tid, er_id, ee_id)
        if key in entry_by_key:
            ent = invite_entries_with_active[entry_by_key[key]]
            ent["stages"].extend(added_stages)
            ent["period_inv"] += add_inv
            ent["period_ee"] += add_ee
            ent["missing_cfg"].extend(missing_cfg)
        else:
            entry_by_key[key] = len(invite_entries_with_active)
            invite_entries_with_active.append({
                "rec": rec, "tpl": tpl, "er_id": er_id, "ee_id": ee_id,
                "stages": list(added_stages),
                "period_inv": add_inv, "period_ee": add_ee,
                "missing_cfg": missing_cfg,
                "source": "live",
            })

    for cand_list in (boundary_end_candidates, review_candidates, extra_lag_candidates):
        for rec, tpl, stages in cand_list:
            _apply_deficit_live_candidate(rec, tpl, stages)

    # Long activity deficit-driven pass
    for _prio, matched_rid, row, rem_txt in sorted(long_deficit_candidates, key=lambda x: x[0]):
        reward_dec = _dec(row.get("总奖励"))
        cur_def = target_riders[matched_rid]["bill_amount"] - explained_sum.get(matched_rid, Decimal("0"))
        if reward_dec > 0 and cur_def >= reward_dec:
            matched_rids.add(matched_rid)
            other_activity_sum[matched_rid] = other_activity_sum.get(matched_rid, Decimal("0")) + reward_dec
            explained_sum[matched_rid] = explained_sum.get(matched_rid, Decimal("0")) + reward_dec
            long_rows.append(_make_long_row(matched_rid, row, rem_txt))

    # Tier 3: Deficit-driven Quark BI invite board fallback for rolled-off historical invites (~120d)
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

        _run_board_pass([i for i, c in enumerate(stage_cands) if c["dist"] == 0])
        if _has_positive_deficit():
            _run_board_pass([i for i, c in enumerate(stage_cands) if c["dist"] > 0])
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
                "stages": sorted(set(alloc["stages"])),
                "period_inv": alloc["inv"],
                "period_ee": alloc["ee"],
                "missing_cfg": [],
                "source": "board",
            })

    # Build unified 22-column monthly 邀请记录 rows:
    # A..R (18 cols) + S(发放月份 YYMM) + T(达标期数，无「本期」/「｜账单一致」，仅不一致才提示) + U(老骑手奖励金额) + V(新骑手奖励金额)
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
        stage_nums = "、".join(str(s + 1) for s in sorted(set(ent["stages"])))
        stage_label = f"第{stage_nums}期" if stage_nums else ""
        if ent["missing_cfg"]:
            stage_label += f"（第{'、'.join(str(s) for s in sorted(set(ent['missing_cfg'])))}期配置缺失）"

        if ent.get("source") == "board":
            brec = ent["rec"]
            inv_d = brec["invite_date"]
            ordered = brec["stages"]
            eff_days_list = brec["eff_days"]
            first_row = ordered[0]
            stage_times = ["-"] * 3
            stage_statuses = ["-"] * 3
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
        else:
            base_18 = invitation_row(ent["rec"], city=city, template=ent["tpl"])[:18]

        # Only append discrepancy text if rider's net total (invite + short + long) does NOT match bill!
        diffs: list[str] = []
        for label_role, rid, row_amt in (("老骑手", er_id, period_inv), ("新人", ee_id, period_ee)):
            if not rid or row_amt <= 0:
                continue
            bill_amt = target_riders[rid]["bill_amount"] if rid in target_riders else Decimal("0")
            inv_tot = invite_rider_sum.get(rid, Decimal("0"))
            oth_tot = other_activity_sum.get(rid, Decimal("0"))
            delta = bill_amt - (inv_tot + oth_tot)
            if abs(delta) <= Decimal("0.01"):
                continue
            if delta > 0:
                diffs.append(f"{label_role}账单差额+{_fmt_diff(delta)}")
            else:
                diffs.append(f"{label_role}账单差额{_fmt_diff(delta)}")
        stage_cell = f"{stage_label}｜{'；'.join(diffs)}" if diffs else stage_label
        invite_rows.append([
            *base_18,
            month_yymm,
            stage_cell,
            _numeric_cell_value(period_inv),
            _numeric_cell_value(period_ee),
            "", "", "", "", "", "", "", "",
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


def _activity_sheet_highlight_cols(sheet_name: str, headers: list[str]) -> set[int]:
    if sheet_name == "邀请记录":
        return set(INVITATION_HIGHLIGHT_COLS)
    if sheet_name == ONLINE_PUSH_SHEET_TITLE:
        return set(ONLINE_PUSH_HIGHLIGHT_COLS)
    if sheet_name == "短线活动明细":
        return set(SHORT_HIGHLIGHT_COLS)
    if sheet_name == "长线活动明细":
        return set(LONG_HIGHLIGHT_COLS)
    if sheet_name == "未匹配活动收入":
        return set(UNMATCHED_HIGHLIGHT_COLS)
    return set()


def _activity_sheet_extra_fills(sheet_name: str, headers: list[str] | None = None) -> dict[int, str]:
    if sheet_name == "邀请记录":
        if headers is None or len(headers) >= 30:
            return dict(INVITATION_ENRICH_FILLS)
    return {}


def _write_activity_sheets_into_workbook(
    workbook_path: Path,
    sheets: dict[str, tuple[list[str], list[list]]],
) -> None:
    """Rewrite monthly UB bill + non-empty activity sheets in one fast streaming OOXML pass."""
    if not sheets:
        return
    workbook_path = Path(workbook_path)
    first_title, first_rows = fast_read_xlsx_sheet(workbook_path, sheet_index=0)
    if not first_rows:
        return
    bill_headers = [str(v).strip() if v is not None else "" for v in first_rows[0]]
    while bill_headers and bill_headers[-1] == "":
        bill_headers.pop()
    bill_data = first_rows[1:]
    with StyledWorkbookWriter(workbook_path) as writer:
        writer.write_sheet(first_title, bill_headers, bill_data, parse_dates=True, autofilter=True)
        for name in MONTHLY_ACTIVITY_SHEETS:
            if name not in sheets:
                continue
            headers, rows = sheets[name]
            writer.write_sheet(
                name,
                headers,
                rows,
                highlight_cols=_activity_sheet_highlight_cols(name, headers),
                extra_fills=_activity_sheet_extra_fills(name, headers),
                parse_dates=True,
                autofilter=True,
            )


def _norm_rid_str(value) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value).strip()
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _normalize_bill_cycle(value, fallback_month: str = "") -> str:
    text = str(value or "").strip()
    if len(text) >= 7 and text[4:5] == "-" and text[:4].isdigit() and text[5:7].isdigit():
        return text[:7]
    return text or fallback_month


def _normalize_push_date(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return ""
    if len(text) >= 10 and text[4:5] in ("-", "/") and text[7:8] in ("-", "/"):
        return text[:10].replace("/", "-")
    return text


def _format_bill_periods(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                ps = str(item.get("periodStart") or "").strip()
                pe = str(item.get("periodEnd") or "").strip()
                if ps and pe:
                    parts.append(f"{ps} 至 {pe}")
                elif ps or pe:
                    parts.append(ps or pe)
            elif item not in (None, ""):
                parts.append(str(item).strip())
        return "；".join(parts)
    return str(value).strip()


def _format_bill_status(status, desc=None) -> str:
    if desc not in (None, ""):
        text = str(desc).strip()
        if text:
            return text
    if status in (None, ""):
        return ""
    if isinstance(status, (int, float)) and not isinstance(status, bool):
        return UB_BILL_STATUS_LABELS.get(int(status), str(int(status)))
    text = str(status).strip()
    if text.isdigit():
        return UB_BILL_STATUS_LABELS.get(int(text), text)
    return text


def _json_safe_cell(val):
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    if isinstance(val, dt.datetime):
        return val.date().isoformat()
    if isinstance(val, dt.date):
        return val.isoformat()
    if isinstance(val, Decimal):
        return int(val) if val == val.to_integral_value() else float(val)
    return str(val)


def _ub_cache_dir(cache_dir: Path | None = None) -> Path | None:
    if cache_dir is not None:
        return Path(cache_dir)
    if "unittest" in sys.modules:
        return None
    from binding_sources_http import SHARED_CACHE_ROOT

    return SHARED_CACHE_ROOT / "fengshen_monthly_ub_json"


def load_monthly_ub_cache(
    agency_id: str,
    month: str,
    *,
    cache_dir: Path | None = None,
    ttl_seconds: float | None = None,
) -> tuple[list[str], list[list]] | None:
    root = _ub_cache_dir(cache_dir)
    if root is None:
        return None
    path = root / f"{agency_id}_{month}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != UB_JSON_CACHE_VERSION:
            return None
        if str(payload.get("agency_id")) != str(agency_id) or payload.get("month") != month:
            return None
        cached_at = float(payload.get("cached_at") or 0)
        eff_ttl = ttl_seconds
        if eff_ttl is None:
            eff_ttl = UB_JSON_CLOSED_CACHE_TTL_SECONDS if payload.get("closed") is True else UB_JSON_CACHE_TTL_SECONDS
        if eff_ttl >= 0 and (time.time() - cached_at) > eff_ttl:
            return None
        headers = payload.get("headers")
        rows = payload.get("rows")
        if isinstance(headers, list) and isinstance(rows, list):
            return [str(h) for h in headers], rows
    except (OSError, ValueError, TypeError):
        return None
    return None


def save_monthly_ub_cache(
    agency_id: str,
    month: str,
    headers: list[str],
    rows: list[list],
    *,
    cache_dir: Path | None = None,
) -> None:
    root = _ub_cache_dir(cache_dir)
    if root is None or not agency_id or not month:
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{agency_id}_{month}.json"
        safe_rows = [[_json_safe_cell(v) for v in r] for r in rows]
        is_closed = bool(safe_rows) and all(
            str(r[11] or "").strip() not in ("", "进行中", "待出账", "出账中")
            for r in safe_rows
            if len(r) >= 12
        )
        atomic_json(
            path,
            {
                "version": UB_JSON_CACHE_VERSION,
                "agency_id": str(agency_id),
                "month": month,
                "closed": is_closed,
                "cached_at": time.time(),
                "count": len(safe_rows),
                "headers": list(headers),
                "rows": safe_rows,
            },
        )
    except OSError:
        pass


def _extract_canonical_ub_rows(
    headers: list[str],
    raw_rows: list[list],
    *,
    agency_id: str = "",
    month: str = "",
) -> list[list]:
    """Project full UB bill rows down to the 12 canonical columns used for 15-min shared cache."""
    cols = {str(h or "").strip(): idx for idx, h in enumerate(headers)}
    indices = [cols.get(h) for h in UB_CANONICAL_HEADERS]
    if indices[1] is None or indices[10] is None:
        return []
    out: list[list] = []
    for r in raw_rows:
        if not any(v not in (None, "") for v in r):
            continue
        vals = [r[i] if (i is not None and i < len(r)) else "" for i in indices]
        vals[0] = str(vals[0] or "").strip()
        vals[1] = _norm_rid_str(vals[1])
        vals[2] = clean_invited_name(vals[2])
        vals[3] = str(vals[3] or agency_id).strip()
        vals[4] = _norm_rid_str(vals[4])
        vals[5] = str(vals[5] or "").strip()
        vals[6] = _normalize_bill_cycle(vals[6], month)
        vals[7] = _normalize_push_date(vals[7])
        vals[8] = _format_bill_periods(vals[8])
        vals[9] = _numeric_cell_value(vals[9]) if vals[9] not in (None, "") else 0
        vals[10] = _numeric_cell_value(vals[10]) if vals[10] not in (None, "") else 0
        vals[11] = _format_bill_status(vals[11])
        out.append(vals)
    return out


def _ub_json_item_to_row(item: dict, *, agency_id: str, month: str) -> list:
    return [
        str(item.get("settleNum") or "").strip(),
        _norm_rid_str(item.get("knightId")),
        clean_invited_name(item.get("knightName")),
        str(item.get("agencyId") or agency_id).strip(),
        _norm_rid_str(item.get("teamId")),
        str(item.get("teamName") or "").strip(),
        _normalize_bill_cycle(item.get("billCycle"), month),
        _normalize_push_date(item.get("pushAt")),
        _format_bill_periods(item.get("billPeriodList")),
        _numeric_cell_value(item.get("totalOrderCount")) if item.get("totalOrderCount") is not None else 0,
        _numeric_cell_value(item.get("activityBonus")) if item.get("activityBonus") is not None else 0,
        _format_bill_status(item.get("billStatus"), item.get("billStatusDesc")),
    ]


def fetch_monthly_ub_json_fast(
    client,
    city: str,
    agency_id: str,
    month: str,
    *,
    include_separation: bool | None = False,
    cache: ActivityTraceCache | None = None,
    cache_dir: Path | None = None,
    log=lambda msg: None,
) -> tuple[list[str], list[list]]:
    """Fetch a city-month's UB bill via concurrent MONTHLY_QUERY_URL JSON + 15-min shared cache."""
    from separation_filter import kept as separation_kept

    ag = str(agency_id)
    key = (ag, month)
    raw_headers: list[str] | None = None
    raw_rows: list[list] | None = None

    if cache is not None:
        with cache._lock:
            hit = cache.ub_raw_cache.get(key)
        if hit is not None:
            raw_headers, raw_rows = hit

    if raw_rows is None:
        disk_hit = load_monthly_ub_cache(ag, month, cache_dir=cache_dir)
        if disk_hit is not None:
            raw_headers, raw_rows = disk_hit
            if cache is not None:
                with cache._lock:
                    cache.ub_raw_cache[key] = (raw_headers, raw_rows)
            log(f"[按月核销] {city} {month} 命中月度 UB 账单 15 分钟共享缓存（{len(raw_rows)} 行）")

    if raw_rows is None:
        t0 = time.perf_counter()
        client.select_city(ag)

        def _req_body(page_num: int) -> dict:
            return {
                "params": {
                    "request": {
                        "bizType": 3,
                        "billCycle": month,
                        "teamIds": None,
                        "settleStatusList": [],
                        "pageNum": page_num,
                        "pageSize": UB_JSON_PAGE_SIZE,
                    }
                }
            }

        first_resp = client.request_json("POST", MONTHLY_QUERY_URL, body=_req_body(1))
        res = first_resp.get("result") if isinstance(first_resp, dict) else {}
        if not isinstance(res, dict):
            res = {}
        total = int(res.get("total") or 0)
        page1_items = res.get("data") or []
        if not isinstance(page1_items, list) or total <= 0 or not page1_items:
            raw_headers = list(UB_CANONICAL_HEADERS)
            raw_rows = []
        else:
            all_items = list(page1_items)
            total_pages = min(max(1, (total + UB_JSON_PAGE_SIZE - 1) // UB_JSON_PAGE_SIZE), 150)
            if total_pages > 1:
                page_nums = list(range(2, total_pages + 1))
                try:
                    import requests as _requests
                    can_par = (
                        isinstance(getattr(client, "session", None), _requests.Session)
                        and callable(getattr(client, "clone_read_only_client", None))
                    )
                except Exception:
                    can_par = False
                if can_par:
                    from concurrent.futures import ThreadPoolExecutor

                    tls = threading.local()
                    clones: list = []
                    cl_lock = threading.Lock()

                    def _fetch_page(pnum: int) -> list:
                        cl = getattr(tls, "client", None)
                        if cl is None:
                            cl = client.clone_read_only_client()
                            tls.client = cl
                            with cl_lock:
                                clones.append(cl)
                        resp = cl.request_json("POST", MONTHLY_QUERY_URL, body=_req_body(pnum))
                        r_obj = resp.get("result") if isinstance(resp, dict) else {}
                        return list((r_obj or {}).get("data") or [])

                    try:
                        workers = min(6, len(page_nums))
                        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fs-ub-json") as pool:
                            for batch in pool.map(_fetch_page, page_nums):
                                all_items.extend(batch)
                    finally:
                        for cl in clones:
                            try:
                                cl.close()
                            except Exception:
                                pass
                else:
                    for pnum in page_nums:
                        resp = client.request_json("POST", MONTHLY_QUERY_URL, body=_req_body(pnum))
                        r_obj = resp.get("result") if isinstance(resp, dict) else {}
                        all_items.extend((r_obj or {}).get("data") or [])
            raw_headers = list(UB_CANONICAL_HEADERS)
            raw_rows = [
                _ub_json_item_to_row(it, agency_id=ag, month=month)
                for it in all_items
                if isinstance(it, dict)
            ]
            if cache is not None:
                with cache._lock:
                    cache.ub_raw_cache[key] = (raw_headers, raw_rows)
            if raw_rows:
                save_monthly_ub_cache(ag, month, raw_headers, raw_rows, cache_dir=cache_dir)
            log(f"[按月核销] {city} {month} 并发读取月度 UB 账单 {len(raw_rows)} 行（{time.perf_counter() - t0:.2f}s）")

    assert raw_headers is not None and raw_rows is not None
    if include_separation is None:
        return list(raw_headers), list(raw_rows)
    st_idx = next((i for i, h in enumerate(raw_headers) if str(h).strip() == "骑手所属站点名称"), None)
    if st_idx is None:
        return list(raw_headers), list(raw_rows)
    filtered = [
        r for r in raw_rows
        if separation_kept(r[st_idx] if st_idx < len(r) else "", include_separation)
    ]
    return list(raw_headers), filtered


def build_online_push_rows(
    city: str,
    ub_headers: list[str],
    ub_data_rows: list[list],
    invite_rows: list[list],
    *,
    month: str = "",
) -> list[list]:
    """Build 12-col `风神线上拉线` rows: UB bill rows of matched online-invite riders (preserving all stations)."""
    if not ub_data_rows or not invite_rows:
        return []
    matched_rider_ids: set[str] = set()
    for row in invite_rows:
        if len(row) < 22:
            continue
        er_id = _norm_rid_str(row[2])
        ee_id = _norm_rid_str(row[4])
        oa = _dec(row[20])
        na = _dec(row[21])
        if er_id and oa > 0:
            matched_rider_ids.add(er_id)
        if ee_id and na > 0:
            matched_rider_ids.add(ee_id)
    if not matched_rider_ids:
        return []

    cols = {str(h or "").strip(): idx for idx, h in enumerate(ub_headers)}
    kid_idx = cols.get("骑手ID")
    if kid_idx is None:
        return []

    def _cell(row: list, col_name: str):
        idx = cols.get(col_name)
        if idx is None or idx >= len(row):
            return ""
        return row[idx]

    out_rows: list[list] = []
    for row in ub_data_rows:
        if len(row) <= kid_idx:
            continue
        rid = _norm_rid_str(row[kid_idx])
        if not rid or rid not in matched_rider_ids:
            continue
        act_amt = _dec(_cell(row, "活动收入"))
        tot_orders = _cell(row, "总单量")
        out_rows.append([
            city,
            str(_cell(row, "账单ID") or "").strip(),
            rid,
            clean_invited_name(_cell(row, "骑手姓名")),
            _norm_rid_str(_cell(row, "骑手所属站点ID")),
            str(_cell(row, "骑手所属站点名称") or "").strip(),
            _normalize_bill_cycle(_cell(row, "账单周期"), month),
            _normalize_push_date(_cell(row, "推送出账时间")),
            _format_bill_periods(_cell(row, "在职时间")),
            _numeric_cell_value(tot_orders) if tot_orders not in (None, "") else 0,
            _numeric_cell_value(act_amt),
            _format_bill_status(_cell(row, "账单状态")),
        ])
    return out_rows


def _trace_sheets_for_riders(
    *,
    city: str,
    agency_id: str,
    month: str,
    target_riders: dict[str, dict],
    rider_names: dict[str, str],
    client,
    cache: ActivityTraceCache | None = None,
    log=lambda msg: None,
    prefetched_invites: tuple[list[dict], dict[str, dict | None]] | None = None,
    enrich: bool = True,
    invites_only: bool = False,
) -> tuple[dict[str, tuple[list[str], list[list]]], dict]:
    """Fetch online activity details (with shared cache & concurrency) and build 1:1 activity sheets.

    When `invites_only=True` (standalone 线上拉新), runs an invite-first pass and skips unnecessary
    short/long Quark BI fetches unless riders with remaining deficits actually need them.
    """
    if not target_riders:
        log(f"[活动明细] {city} {month} 月度账单无非零活动收入，不附加空活动子表")
        return {}, {"riders": 0, "sheets": {}, "status": "empty"}

    month_start, month_end = _month_bounds(month)
    short_query_start = (month_start - dt.timedelta(days=25)).isoformat()
    long_query_start = (month_start - dt.timedelta(days=65)).isoformat()
    query_end = month_end.isoformat()
    try:
        # Fetch live team-invite records FIRST (before Quark BI cookies/redirects touch session)
        if prefetched_invites is not None:
            team_records, team_templates = prefetched_invites
        else:
            team_records, team_templates = [], (cache.templates if cache is not None else {})
            try:
                client.select_city(str(agency_id))
                team_records, team_templates = _fetch_team_invite_records(
                    client, str(agency_id), log, cache=cache, filter_rider_ids=set(target_riders.keys())
                )
            except Exception as invite_exc:
                log(f"[活动明细] {city} 拉新实时接口读取失败：{invite_exc}")

        def _fetch_short_only() -> list[dict[str, str]]:
            if cache is not None:
                return cache.fetch_short(client, str(agency_id), short_query_start, query_end, log)
            from fengshen_activity_board import QuarkActivityBoardClient
            _, rows = QuarkActivityBoardClient(client, log=log).fetch_table(
                "short", agency_id=str(agency_id), start_date=short_query_start, end_date=query_end
            )
            return rows

        def _fetch_long_only() -> list[dict[str, str]]:
            if cache is not None:
                return cache.fetch_long(client, str(agency_id), long_query_start, query_end, log)
            from fengshen_activity_board import QuarkActivityBoardClient
            _, rows = QuarkActivityBoardClient(client, log=log).fetch_table(
                "long", agency_id=str(agency_id), start_date=long_query_start, end_date=query_end
            )
            return rows

        short_board_rows: list[dict[str, str]] = []
        long_board_rows: list[dict[str, str]] = []

        if invites_only:
            # Invite-first fast path: skip Quark BI entirely if live invites already explain all UB riders
            sheets = build_monthly_activity_sheets(
                city=city,
                month=month,
                target_riders=target_riders,
                rider_names=rider_names,
                short_board_rows=[],
                long_board_rows=[],
                team_invite_records=team_records,
                team_invite_templates=team_templates,
                agency_id=str(agency_id),
            )
            remaining_deficits = _compute_remaining_deficits(target_riders, sheets)
            if remaining_deficits:
                short_board_rows = _fetch_short_only()
                long_key = (long_query_start, query_end)
                if cache is not None and long_key in cache.long_cache:
                    long_board_rows = cache.long_cache[long_key]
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
                remaining_deficits = _compute_remaining_deficits(target_riders, sheets)
        else:
            if cache is not None:
                import requests as _requests
                from concurrent.futures import ThreadPoolExecutor

                short_key = (short_query_start, query_end)
                long_key = (long_query_start, query_end)
                both_cold = (
                    short_key not in cache.short_cache
                    and long_key not in cache.long_cache
                    and isinstance(getattr(client, "session", None), _requests.Session)
                    and callable(getattr(client, "clone_read_only_client", None))
                )
                if both_cold:
                    board = cache.get_board_client(client, log)
                    ctx = board._ensure_context()
                    from fengshen_activity_board import QuarkActivityBoardClient

                    def _fetch_board_cloned(table_key: str, s_date: str, e_date: str):
                        cloned = client.clone_read_only_client()
                        try:
                            b = QuarkActivityBoardClient(cloned, log=log)
                            b._ctx = ctx
                            _, rows = b.fetch_table(
                                table_key, agency_id=str(agency_id), start_date=s_date, end_date=e_date
                            )
                            return rows
                        finally:
                            cloned.close()

                    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="fs-act-board") as pool:
                        f_short = pool.submit(_fetch_board_cloned, "short", short_query_start, query_end)
                        f_long = pool.submit(_fetch_board_cloned, "long", long_query_start, query_end)
                        short_board_rows = f_short.result()
                        long_board_rows = f_long.result()
                    with cache._lock:
                        cache.short_cache[short_key] = short_board_rows
                        cache.long_cache[long_key] = long_board_rows
                else:
                    short_board_rows = cache.fetch_short(client, str(agency_id), short_query_start, query_end, log)
                    long_board_rows = cache.fetch_long(client, str(agency_id), long_query_start, query_end, log)
            else:
                short_board_rows = _fetch_short_only()
                long_board_rows = _fetch_long_only()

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
            remaining_deficits = _compute_remaining_deficits(target_riders, sheets)

        if remaining_deficits:
            try:
                if cache is not None:
                    invite_board_rows = cache.fetch_invite_board(client, str(agency_id), log)
                else:
                    from fengshen_activity_board import QuarkActivityBoardClient

                    board = QuarkActivityBoardClient(client, log=log)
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
                    # Only fetch long board in invites_only mode if an invite_board rider STILL has an unexplained deficit
                    if invites_only and not long_board_rows:
                        post_deficits = _compute_remaining_deficits(target_riders, sheets)
                        inv_matched_rids = {
                            _norm_rid_str(r[2]) for r in sheets.get("邀请记录", ([], []))[1] if len(r) >= 22
                        } | {
                            _norm_rid_str(r[4]) for r in sheets.get("邀请记录", ([], []))[1] if len(r) >= 22
                        }
                        if post_deficits and (set(post_deficits.keys()) & inv_matched_rids):
                            long_board_rows = _fetch_long_only()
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
        if enrich and "邀请记录" in sheets and cache is not None and cache.enrichment_ctx is not None:
            inv_hdrs, inv_rows = sheets["邀请记录"]
            if inv_rows:
                sheets["邀请记录"] = (
                    inv_hdrs,
                    cache.enrichment_ctx.enrich_rows(inv_rows, city=city, agency_id=str(agency_id)),
                )
        counts = {name: len(rows) for name, (_, rows) in sheets.items()}
        if invites_only:
            inv_cnt = len(sheets.get("邀请记录", ([], []))[1])
            log(f"[按月核销] {city} {month} 核销命中邀请记录：{inv_cnt} 条")
        else:
            log(f"[活动明细] {city} {month} 已附加当期活动子表：{counts or '无命中记录'}")
        return sheets, {"riders": len(target_riders), "sheets": counts, "status": "ok"}
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        log(f"[活动明细] {city} {month} 活动明细拉取失败（已保留原月度账单）：{reason}")
        return {}, {"riders": len(target_riders), "sheets": {}, "status": "degraded", "error": reason}


def reconcile_month_invites_with_ub(
    *,
    city: str,
    agency_id: str,
    month: str,
    client,
    live_recs: list[dict],
    tpl_map: dict[str, dict | None],
    include_separation: bool | None = False,
    include_unqualified: bool = True,
    cache: ActivityTraceCache | None = None,
    cache_dir: Path | None = None,
    log=lambda msg: None,
) -> tuple[list[list], list[list], bool]:
    """Reconcile a single month's online invites 1:1 against the Fengshen UB bill + optional month 未达标 rows.

    Returns `(invite_rows_30, online_push_rows_13, ub_reconciled)`.
    Gracefully degrades to strict month-filtered platform-paid (+ optional 未达标) rows if the target month
    has no UB bill yet or is an active brand-new month with zero booked activity income.
    """
    from fengshen_merchant_exports import invitation_rows_for_record, unqualified_invitation_row_for_month

    def _fallback_platform_rows() -> list[list]:
        out: list[list] = []
        for rec in live_recs:
            if not isinstance(rec, dict) or rec.get("templateId") is None:
                continue
            tid = str(rec["templateId"])
            rows = invitation_rows_for_record(rec, city=city, template=tpl_map.get(tid), target_months={month})
            if not include_unqualified:
                rows = [r for r in rows if str(r[19] or "").strip() != "未达标"]
            out.extend(rows)
        return out

    ub_headers: list[str] = []
    ub_rows: list[list] = []
    try:
        ub_headers, ub_rows = fetch_monthly_ub_json_fast(
            client,
            city,
            str(agency_id),
            month,
            include_separation=include_separation,
            cache=cache,
            cache_dir=cache_dir,
            log=log,
        )
    except Exception as exc:
        log(f"[按月核销] {city} {month} 月度 UB 账单读取失败，已降级按平台打款口径严格筛月：{exc}")
        return _fallback_platform_rows(), [], False

    if not ub_rows:
        log(f"[按月核销] {city} {month} 平台尚未生成月度 UB 账单，已按平台打款口径严格筛月")
        return _fallback_platform_rows(), [], False

    target_riders, rider_names = _extract_monthly_bill_riders_from_rows(ub_headers, ub_rows)
    paid_rows: list[list] = []
    if not target_riders:
        # Plan A (strict UB booked alignment): when UB rows exist for the month with 0 booked 活动收入,
        # keep any platform-paid rows visible for tracking but zero out reward columns with 「（UB未入账）」
        # so 邀请记录 and 风神线上拉线 stay strictly 1:1 (0 diff).
        fb_rows = _fallback_platform_rows()
        unbooked_rows: list[list] = []
        for r in fb_rows:
            stage_txt = str(r[19] or "").strip()
            if stage_txt and stage_txt != "未达标":
                zeroed = list(r)
                zeroed[19] = f"{stage_txt}（UB未入账）" if "UB未入账" not in stage_txt else stage_txt
                zeroed[20] = 0
                zeroed[21] = 0
                unbooked_rows.append(zeroed)
        if unbooked_rows:
            log(f"[按月核销] {city} {month} UB 账单尚未入账活动收入，{len(unbooked_rows)} 条已打款记录暂记 0（UB未入账）")
        paid_rows = unbooked_rows
    else:
        sheets, trace_info = _trace_sheets_for_riders(
            city=city,
            agency_id=str(agency_id),
            month=month,
            target_riders=target_riders,
            rider_names=rider_names,
            client=client,
            cache=cache,
            log=log,
            prefetched_invites=(live_recs, tpl_map),
            enrich=False,
            invites_only=True,
        )
        if trace_info.get("status") == "degraded":
            log(f"[按月核销] {city} {month} UB 活动核销异常，已降级按平台打款口径严格筛月")
            return _fallback_platform_rows(), [], False
        paid_rows = list(sheets.get("邀请记录", ([], []))[1])

    online_push_rows = build_online_push_rows(city, ub_headers, ub_rows, paid_rows, month=month)

    if not include_unqualified:
        return paid_rows, online_push_rows, True

    paid_keys = {
        (_norm_rid_str(r[1]), _norm_rid_str(r[2]), _norm_rid_str(r[4]))
        for r in paid_rows
        if len(r) >= 22
    }
    unq_rows: list[list] = []
    for rec in live_recs:
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        key = (
            _norm_rid_str(rec.get("templateId")),
            _norm_rid_str(rec.get("invitingParticipantId")),
            _norm_rid_str(rec.get("invitedParticipantId")),
        )
        if key in paid_keys:
            continue
        unq = unqualified_invitation_row_for_month(rec, city=city, month_ym=month)
        if unq is not None:
            unq_rows.append(unq)

    return paid_rows + unq_rows, online_push_rows, True


def reconcile_all_months_invites_with_ub(
    *,
    city: str,
    agency_id: str,
    client,
    live_recs: list[dict],
    tpl_map: dict[str, dict | None],
    include_separation: bool | None = False,
    cache: ActivityTraceCache | None = None,
    cache_dir: Path | None = None,
    log=lambda msg: None,
) -> tuple[list[list], list[list]]:
    """All-months mode 1:1 UB reconciliation across all settlement months touched by live invites,
    plus 1 `未达标` row for each completely unqualified live record.
    """
    from fengshen_merchant_exports import invitation_rows_for_record

    involved_months: set[str] = set()
    for rec in live_recs:
        if not isinstance(rec, dict):
            continue
        for g in (rec.get("itemVOList") or []):
            if not isinstance(g, dict):
                continue
            try:
                st = int(g.get("inviteStatus"))
            except (TypeError, ValueError):
                continue
            if st not in PAID_GIFT_STATUSES and st not in REVIEW_GIFT_STATUSES:
                continue
            ed = _parse_loose_date(g.get("endDate"))
            if ed is None:
                continue
            settle_ym = (ed + dt.timedelta(days=SETTLEMENT_LAG_DAYS)).strftime("%Y-%m")
            involved_months.add(settle_ym)

    all_paid_rows: list[list] = []
    all_push_rows: list[list] = []
    paid_keys: set[tuple[str, str, str]] = set()

    for ym in sorted(involved_months):
        m_paid, m_push, _ = reconcile_month_invites_with_ub(
            city=city,
            agency_id=str(agency_id),
            month=ym,
            client=client,
            live_recs=live_recs,
            tpl_map=tpl_map,
            include_separation=include_separation,
            include_unqualified=False,
            cache=cache,
            cache_dir=cache_dir,
            log=log,
        )
        all_paid_rows.extend(m_paid)
        all_push_rows.extend(m_push)
        for r in m_paid:
            if len(r) >= 22:
                paid_keys.add((_norm_rid_str(r[1]), _norm_rid_str(r[2]), _norm_rid_str(r[4])))

    # Emit 1 row (`[YYMM, '未达标', 0, 0]`) for each completely unqualified live record
    unq_rows: list[list] = []
    for rec in live_recs:
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        key = (
            _norm_rid_str(rec.get("templateId")),
            _norm_rid_str(rec.get("invitingParticipantId")),
            _norm_rid_str(rec.get("invitedParticipantId")),
        )
        if key in paid_keys:
            continue
        tid = str(rec["templateId"])
        rows = invitation_rows_for_record(rec, city=city, template=tpl_map.get(tid), target_months=None)
        # Only emit unqualified rows here (skip platform-paid rows already intentionally excluded by UB/separation)
        for r in rows:
            if str(r[19] or "").strip() == "未达标":
                unq_rows.append(r)

    return all_paid_rows + unq_rows, all_push_rows


def format_and_enrich_rider_monthly_fast(
    raw_source: Path,
    target: Path,
    *,
    city: str,
    agency_id: str | None = None,
    month: str | None = None,
    client=None,
    include_separation: bool | None = None,
    cache: ActivityTraceCache | None = None,
    log=lambda msg: None,
) -> dict:
    """Single-pass fast monthly UB bill pipeline:
    calamine read ONCE -> in-memory separation filter -> in-memory activity trace -> single xlsxwriter write!
    Eliminates 4-5 redundant openpyxl load/save cycles (~60-75s saved across 11 cities).
    """
    from separation_filter import kept as separation_kept

    sheet_title, all_rows = fast_read_xlsx_sheet(Path(raw_source), sheet_index=0)
    if not all_rows:
        raise ValueError("月度 UB 账单文件为空")

    # Locate UB header row (contains both 账单ID and 骑手ID)
    header_idx = None
    for idx, row in enumerate(all_rows[:12]):
        cleaned = [str(v or "").strip() for v in row]
        if "账单ID" in cleaned and "骑手ID" in cleaned:
            header_idx = idx
            break
    if header_idx is None:
        header_idx = 0

    raw_hdr = list(all_rows[header_idx])
    while raw_hdr and (raw_hdr[-1] is None or str(raw_hdr[-1]).strip() == ""):
        raw_hdr.pop()
    headers = [str(v).strip() if isinstance(v, str) else str(v or "") for v in raw_hdr]
    n_cols = len(headers)

    # Filter blank rows & optional separation stations in memory
    station_idx = next((i for i, h in enumerate(headers) if h == "骑手所属站点名称"), None)
    unfiltered_rows: list[list] = []
    data_rows: list[list] = []
    rows_before = 0
    for r in all_rows[header_idx + 1:]:
        row_slice = list(r[:n_cols])
        if not any(v not in (None, "") for v in row_slice):
            continue
        rows_before += 1
        unfiltered_rows.append(row_slice)
        if include_separation is not None and station_idx is not None:
            st_val = row_slice[station_idx] if station_idx < len(row_slice) else ""
            if not separation_kept(st_val, include_separation):
                continue
        data_rows.append(row_slice)

    # Warm the 15-min shared unfiltered UB cache so subsequent 骑士活动明细 runs hit <0.05s
    if agency_id and month and unfiltered_rows:
        canonical_rows = _extract_canonical_ub_rows(headers, unfiltered_rows, agency_id=str(agency_id), month=month)
        if canonical_rows:
            if cache is not None:
                with cache._lock:
                    cache.ub_raw_cache[(str(agency_id), month)] = (list(UB_CANONICAL_HEADERS), canonical_rows)
            save_monthly_ub_cache(str(agency_id), month, UB_CANONICAL_HEADERS, canonical_rows)

    separation_stats = None
    if include_separation is not None and station_idx is not None:
        separation_stats = {
            "column": "骑手所属站点名称",
            "rows_before": rows_before,
            "rows_after": len(data_rows),
        }

    # In-memory activity trace (only if client provided)
    activity_sheets: dict[str, tuple[list[str], list[list]]] = {}
    trace_info: dict = {"riders": 0, "sheets": {}, "status": "skipped"}
    if client is not None and agency_id and month:
        target_riders, rider_names = _extract_monthly_bill_riders_from_rows(headers, data_rows)
        activity_sheets, trace_info = _trace_sheets_for_riders(
            city=city,
            agency_id=str(agency_id),
            month=month,
            target_riders=target_riders,
            rider_names=rider_names,
            client=client,
            cache=cache,
            log=log,
        )
        if "邀请记录" in activity_sheets and activity_sheets["邀请记录"][1]:
            push_rows = build_online_push_rows(
                city, headers, data_rows, activity_sheets["邀请记录"][1], month=month
            )
            if push_rows:
                activity_sheets[ONLINE_PUSH_SHEET_TITLE] = (ONLINE_PUSH_HEADERS, push_rows)
                if isinstance(trace_info.get("sheets"), dict):
                    trace_info["sheets"][ONLINE_PUSH_SHEET_TITLE] = len(push_rows)

    # Single-pass xlsxwriter output (Sheet 1 + non-empty activity sheets)
    with StyledWorkbookWriter(Path(target)) as writer:
        writer.write_sheet(sheet_title or "骑手薪资文件", headers, data_rows, parse_dates=True, autofilter=True)
        for name in MONTHLY_ACTIVITY_SHEETS:
            if name not in activity_sheets:
                continue
            s_hdrs, s_rows = activity_sheets[name]
            writer.write_sheet(
                name,
                s_hdrs,
                s_rows,
                highlight_cols=_activity_sheet_highlight_cols(name, s_hdrs),
                extra_fills=_activity_sheet_extra_fills(name, s_hdrs),
                parse_dates=True,
                autofilter=True,
            )

    return {
        "path": Path(target),
        "headers": headers,
        "rows": data_rows,
        "activity_sheets": activity_sheets,
        "separation": separation_stats,
        "trace": trace_info,
    }


def append_activity_income_trace_sheet(
    workbook_path: Path,
    *,
    city: str,
    agency_id: str,
    month: str,
    client,
    cache: ActivityTraceCache | None = None,
    log=lambda msg: None,
) -> dict:
    """Enrich an existing monthly UB bill workbook with 1:1 current-month activity sheets (non-blocking)."""
    workbook_path = Path(workbook_path)
    _, all_rows = fast_read_xlsx_sheet(workbook_path, sheet_index=0)
    if not all_rows:
        return {"riders": 0, "sheets": {}, "status": "empty"}
    headers = [str(h or "").strip() for h in all_rows[0]]
    data_rows = all_rows[1:]
    target_riders, rider_names = _extract_monthly_bill_riders_from_rows(headers, data_rows)
    sheets, info = _trace_sheets_for_riders(
        city=city,
        agency_id=agency_id,
        month=month,
        target_riders=target_riders,
        rider_names=rider_names,
        client=client,
        cache=cache,
        log=log,
    )
    if "邀请记录" in sheets and sheets["邀请记录"][1]:
        push_rows = build_online_push_rows(
            city, headers, data_rows, sheets["邀请记录"][1], month=month
        )
        if push_rows:
            sheets[ONLINE_PUSH_SHEET_TITLE] = (ONLINE_PUSH_HEADERS, push_rows)
            if isinstance(info.get("sheets"), dict):
                info["sheets"][ONLINE_PUSH_SHEET_TITLE] = len(push_rows)
    if sheets:
        _write_activity_sheets_into_workbook(workbook_path, sheets)
    return info
