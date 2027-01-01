"""Monthly UB bill activity detail sheets builder (方案 B).

Appends up to 3 native activity detail sheets to a Fengshen monthly UB bill workbook,
filtered strictly to riders with non-zero `活动收入` in that month's bill, omitting any
empty sheet so the workbook stays clean:
  1. `邀请记录`       (exact 27-column standard invitation schema + styling)
  2. `短线活动明细`   (short-term activity rows with bonus > 0)
  3. `长线活动明细`   (long-term sub-activity rows with 总奖励 > 0)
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
    _safe_cell,
    _style_sheet,
)
from fengshen_merchant_exports import (
    HEADERS as INVITATION_HEADERS,
    INVITATION_NEW_HEADER_START_COL,
    MAX_INVITE_STAGES,
    _numeric_cell_value,
    clean_invited_name,
    date_value,
    invitation_row,
    merchant_teams,
    number,
)
from fengshen_merchant_protocol import INVITE_AUTH, INVITE_QUERY, INVITE_TEAMS, INVITE_TEMPLATES

MONTHLY_ACTIVITY_SHEETS = ("邀请记录", "短线活动明细", "长线活动明细")

SHORT_ACTIVITY_HEADERS = [
    "城市", "骑手ID", "骑手姓名", "站点ID", "活动ID", "活动名称", "活动类型",
    "是否直连活动", "活动状态", "开始日期", "结束日期", "结算日期",
    "完单量", "奖金", "预估达成档位", "预估奖金",
]
LONG_ACTIVITY_HEADERS = [
    "城市", "运力线骑手ID", "平台骑手ID", "骑手姓名", "站点ID", "父活动ID", "活动ID",
    "第几期", "活动名称", "活动类型", "活动状态", "活动开始日期", "活动结束日期",
    "是否达标", "有效出勤天数", "总完单量", "总积分", "总奖励",
]


def _dec(value) -> Decimal:
    if value in (None, "", "-"):
        return Decimal("0")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")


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


def _read_monthly_bill_riders(workbook_path: Path) -> tuple[set[str], dict[str, str]]:
    """Read set of rider_ids with non-zero 活动收入 and full rider_id->name lookup from Sheet 1."""
    wb = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        if not header:
            return set(), {}
        cols = {str(h or "").strip(): idx for idx, h in enumerate(header)}
        kid_idx = cols.get("骑手ID")
        name_idx = cols.get("骑手姓名")
        act_idx = cols.get("活动收入")
        if kid_idx is None or act_idx is None:
            return set(), {}
        target_rids: set[str] = set()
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
            if _dec(row[act_idx]) != 0:
                target_rids.add(kid)
        return target_rids, rider_names
    finally:
        wb.close()


def _fetch_team_invite_records(client, agency_id: str, log) -> tuple[list[dict], dict[str, dict | None]]:
    """Best-effort fetch of current-agency team-invite records and their template bonus rules."""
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


def _board_group_to_invitation_row(city: str, tid: str, er_id: str, ee_id: str, grp: list[dict[str, str]], names: dict[str, str]) -> list:
    """Convert Quark BI 邀请活动明细 stage rows into the exact 27-column standard 邀请记录 row."""
    grp = sorted(grp, key=lambda r: (int(r["任务活动id"]) if str(r.get("任务活动id") or "").isdigit() else 0))
    first = grp[0]
    inv_date = _parse_loose_date(first.get("邀请时间"))
    inv_date_txt = inv_date.isoformat() if inv_date else str(first.get("邀请时间") or "")
    times, statuses, inv_amts, ee_amts, paid_stages = [], [], [], [], []
    inv_total, ee_total = Decimal("0"), Decimal("0")
    for idx in range(MAX_INVITE_STAGES):
        if idx < len(grp):
            r = grp[idx]
            st_txt = str(r.get("邀请状态") or "").strip() or "-"
            er_a = _dec(r.get("老人奖励总奖励金额"))
            ee_a = _dec(r.get("新人获得总奖励金额"))
            if inv_date is not None:
                est_end = inv_date + dt.timedelta(days=30 * (idx + 1) - 1)
                t_txt = f"{inv_date.isoformat()}至{est_end.isoformat()}"
            else:
                s_d = _parse_loose_date(r.get("活动开始日期"))
                e_d = _parse_loose_date(r.get("活动结束日期"))
                t_txt = f"{s_d.isoformat()}至{e_d.isoformat()}" if s_d and e_d else "-"
            is_paid = er_a > 0 or ee_a > 0 or "发放" in st_txt or "打款" in st_txt
            if is_paid:
                paid_stages.append(idx + 1)
                inv_total += er_a
                ee_total += ee_a
                inv_amts.append(_numeric_cell_value(er_a))
                ee_amts.append(_numeric_cell_value(ee_a))
            else:
                inv_amts.append(0)
                ee_amts.append(0)
            times.append(t_txt)
            statuses.append("任务已打款" if is_paid else st_txt)
        else:
            times.append("-")
            statuses.append("-")
            inv_amts.append(0)
            ee_amts.append(0)
    remark = f"第{'、'.join(str(s) for s in paid_stages)}期达标" if paid_stages else "无达标"
    return [
        city,
        tid,
        er_id,
        names.get(er_id, ""),
        ee_id,
        names.get(ee_id, ""),
        str(first.get("邀请人站点名称") or ""),
        str(first.get("邀请人入职站点名称") or "-"),
        "有效邀请" if paid_stages else str(first.get("邀请状态") or ""),
        inv_date_txt,
        "",
        "已入职" if ee_id and ee_id != "0" else "未入职",
        *times,
        *statuses,
        *inv_amts,
        *ee_amts,
        _numeric_cell_value(inv_total),
        _numeric_cell_value(ee_total),
        remark,
    ]


def build_monthly_activity_sheets(
    *,
    city: str,
    month: str,
    target_rids: set[str],
    rider_names: dict[str, str],
    invite_board_rows: list[dict[str, str]],
    short_board_rows: list[dict[str, str]],
    long_board_rows: list[dict[str, str]],
    team_invite_records: list[dict] | None = None,
    team_invite_templates: dict[str, dict | None] | None = None,
) -> dict[str, tuple[list[str], list[list]]]:
    """Build filtered data for the 3 native activity sheets (only riders with 活动收入 != 0)."""
    if not target_rids:
        return {}

    month_start, month_end = _month_bounds(month)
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

    # 1. 邀请记录 (27 columns)
    invite_rows: list[list] = []
    covered_keys: set[tuple[str, str, str]] = set()
    for rec in (team_invite_records or []):
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        tid = str(rec["templateId"])
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        if er_id not in target_rids and ee_id not in target_rids:
            continue
        tpl = (team_invite_templates or {}).get(tid)
        invite_rows.append(invitation_row(rec, city=city, template=tpl))
        covered_keys.add((tid, er_id, ee_id))

    inv_groups: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for row in invite_board_rows:
        tid = str(row.get("邀请活动id") or "").strip()
        er_id = str(row.get("邀请人骑手id") or "").strip()
        ee_id = str(row.get("被邀请人骑手id") or "").strip()
        if er_id not in target_rids and ee_id not in target_rids:
            continue
        if (tid, er_id, ee_id) in covered_keys:
            continue
        inv_date = _parse_loose_date(row.get("邀请时间"))
        if inv_date is not None and not (month_start - dt.timedelta(days=120) <= inv_date <= month_end):
            continue
        inv_groups.setdefault((tid, er_id, ee_id), []).append(row)
    for (tid, er_id, ee_id), grp in inv_groups.items():
        if any(_dec(r.get("老人奖励总奖励金额")) > 0 or _dec(r.get("新人获得总奖励金额")) > 0 for r in grp):
            invite_rows.append(_board_group_to_invitation_row(city, tid, er_id, ee_id, grp, names))

    # 2. 短线活动明细
    short_rows: list[list] = []
    for row in short_board_rows:
        rid = str(row.get("courier_id") or "").strip()
        if rid not in target_rids or _dec(row.get("bonus")) <= 0:
            continue
        clear_d = _parse_loose_date(row.get("latest_clear_date"))
        end_d = _parse_loose_date(row.get("end_date"))
        start_d = _parse_loose_date(row.get("start_date"))
        in_month = (
            (clear_d is not None and clear_d.strftime("%Y-%m") == month_ym)
            or (end_d is not None and end_d.strftime("%Y-%m") == month_ym)
            or (clear_d is None and end_d is None and start_d is not None and start_d.strftime("%Y-%m") == month_ym)
        )
        if not in_month:
            continue
        short_rows.append([
            city,
            rid,
            names.get(rid, ""),
            str(row.get("team_id") or ""),
            str(row.get("activity_id") or ""),
            str(row.get("活动名称") or ""),
            str(row.get("活动类型") or ""),
            str(row.get("是否直连活动") or ""),
            str(row.get("活动状态") or ""),
            str(row.get("start_date") or ""),
            str(row.get("end_date") or ""),
            str(row.get("latest_clear_date") or ""),
            row.get("completed_order_num") or 0,
            row.get("bonus") or 0,
            str(row.get("预估达成档位") or ""),
            row.get("预估奖金") or 0,
        ])

    # 3. 长线活动明细
    long_rows: list[list] = []
    for row in long_board_rows:
        rid1 = str(row.get("运力线骑手id") or "").strip()
        rid2 = str(row.get("平台骑手id") or "").strip()
        matched_rid = rid1 if rid1 in target_rids else (rid2 if rid2 in target_rids else "")
        if not matched_rid or _dec(row.get("总奖励")) <= 0:
            continue
        end_d = _parse_loose_date(row.get("活动结束日期"))
        start_d = _parse_loose_date(row.get("活动开始日期"))
        if end_d and end_d.strftime("%Y-%m") != month_ym and (not start_d or start_d.strftime("%Y-%m") != month_ym):
            continue
        long_rows.append([
            city,
            rid1,
            rid2,
            names.get(matched_rid, ""),
            str(row.get("team_id") or ""),
            str(row.get("父活动id") or ""),
            str(row.get("activity_id") or ""),
            str(row.get("第几期") or ""),
            str(row.get("活动名称") or ""),
            str(row.get("活动类型") or ""),
            str(row.get("活动状态") or ""),
            str(row.get("活动开始日期") or "")[:10],
            str(row.get("活动结束日期") or "")[:10],
            str(row.get("是否达标") or ""),
            row.get("active_day") or 0,
            row.get("total_order_count") or 0,
            row.get("总积分") or 0,
            row.get("总奖励") or 0,
        ])

    sheets: dict[str, tuple[list[str], list[list]]] = {}
    if invite_rows:
        sheets["邀请记录"] = (INVITATION_HEADERS, invite_rows)
    if short_rows:
        sheets["短线活动明细"] = (SHORT_ACTIVITY_HEADERS, short_rows)
    if long_rows:
        sheets["长线活动明细"] = (LONG_ACTIVITY_HEADERS, long_rows)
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
            if name == "邀请记录":
                hi_cols = set(range(INVITATION_NEW_HEADER_START_COL, len(headers) + 1))
            else:
                hi_cols = {idx for idx, h in enumerate(headers, start=1) if _is_bonus_header(h)}
            _style_sheet(ws, headers, rows, highlight_cols=hi_cols)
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
    """Enrich a monthly UB bill workbook with non-empty native activity sheets (non-blocking on error)."""
    workbook_path = Path(workbook_path)
    target_rids, rider_names = _read_monthly_bill_riders(workbook_path)
    if not target_rids:
        log(f"[活动明细] {city} {month} 月度账单无非零活动收入，不附加空活动子表")
        return {"riders": 0, "sheets": {}, "status": "empty"}

    month_start, month_end = _month_bounds(month)
    query_start = (month_start - dt.timedelta(days=10)).isoformat()
    query_end = month_end.isoformat()
    try:
        board = QuarkActivityBoardClient(client, log=log)
        _, invite_board_rows = board.fetch_table("invite", agency_id=str(agency_id))
        _, short_board_rows = board.fetch_table(
            "short", agency_id=str(agency_id), start_date=query_start, end_date=query_end
        )
        _, long_board_rows = board.fetch_table(
            "long", agency_id=str(agency_id), start_date=query_start, end_date=query_end
        )
        team_records, team_templates = [], {}
        try:
            team_records, team_templates = _fetch_team_invite_records(client, str(agency_id), log)
        except Exception as invite_exc:
            log(f"[活动明细] {city} 拉新实时接口读取失败（已降级使用看板全量数据）：{invite_exc}")

        sheets = build_monthly_activity_sheets(
            city=city,
            month=month,
            target_rids=target_rids,
            rider_names=rider_names,
            invite_board_rows=invite_board_rows,
            short_board_rows=short_board_rows,
            long_board_rows=long_board_rows,
            team_invite_records=team_records,
            team_invite_templates=team_templates,
        )
        _write_activity_sheets_into_workbook(workbook_path, sheets)
        counts = {name: len(rows) for name, (_, rows) in sheets.items()}
        log(f"[活动明细] {city} {month} 已附加活动子表：{counts or '无命中记录'}")
        return {"riders": len(target_rids), "sheets": counts, "status": "ok"}
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        log(f"[活动明细] {city} {month} 活动明细拉取失败（已保留原月度账单）：{reason}")
        return {"riders": len(target_rids), "sheets": {}, "status": "degraded", "error": reason}
