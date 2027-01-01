"""Monthly UB bill activity income reconciliation & trace sheet builder (方案 B).

Appends an `活动收入溯源明细` sheet to a Fengshen monthly UB bill workbook,
explaining each rider's non-zero `活动收入` by cross-matching:
  1. Team-invite referral records + template bonus configs (per-stage exact payout)
  2. Quark BI 商对骑活动看板 (reportId=1834532):
     - 邀请活动明细 (full history, including >4-month referrals)
     - 短线活动明细 (bonus > 0)
     - 长线活动明细 (总奖励 > 0)
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from fengshen_activity_board import HEADER_FILL_HEX, QuarkActivityBoardClient, _display_width, _safe_cell
from fengshen_merchant_exports import (
    PAID_GIFT_STATUSES,
    _bonus_number,
    _match_rule_for_gift,
    _ordered_rules,
    date_value,
    merchant_teams,
    number,
)
from fengshen_merchant_protocol import INVITE_AUTH, INVITE_QUERY, INVITE_TEAMS, INVITE_TEMPLATES

ACTIVITY_TRACE_SHEET_TITLE = "活动收入溯源明细"
TRACE_HEADERS = [
    "城市",
    "站点名称",
    "骑手ID",
    "骑手姓名",
    "账单周期",
    "账单活动收入",
    "来源类型",
    "活动ID",
    "活动名称",
    "关联骑手ID",
    "关联骑手姓名",
    "活动时间/结算日",
    "明细金额",
    "明细合计",
    "差额",
    "核对状态",
]


def _dec(value) -> Decimal:
    if value in (None, "", "-"):
        return Decimal("0")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _fmt_amt(value: Decimal) -> str:
    q = value.quantize(Decimal("0.01"))
    text = format(q, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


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


def _read_monthly_bill_riders(workbook_path: Path) -> tuple[list[dict], dict[str, str]]:
    """Read non-zero 活动收入 riders and full rider_id->name lookup from Sheet 1."""
    wb = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = next(it, None)
        if not header:
            return [], {}
        cols = {str(h or "").strip(): idx for idx, h in enumerate(header)}
        kid_idx = cols.get("骑手ID")
        name_idx = cols.get("骑手姓名")
        station_idx = cols.get("骑手所属站点名称")
        cycle_idx = cols.get("账单周期")
        act_idx = cols.get("活动收入")
        if kid_idx is None or act_idx is None:
            return [], {}
        riders_with_activity: list[dict] = []
        rider_names: dict[str, str] = {}
        for row in it:
            if len(row) <= max(kid_idx, act_idx):
                continue
            kid = str(row[kid_idx] or "").strip()
            if not kid:
                continue
            rname = str(row[name_idx] or "").strip() if name_idx is not None and len(row) > name_idx else ""
            if rname and kid not in rider_names:
                rider_names[kid] = rname
            amt = _dec(row[act_idx])
            if amt != 0:
                station = str(row[station_idx] or "").strip() if station_idx is not None and len(row) > station_idx else ""
                cycle = str(row[cycle_idx] or "").strip() if cycle_idx is not None and len(row) > cycle_idx else ""
                riders_with_activity.append({
                    "rider_id": kid,
                    "rider_name": rname,
                    "station": station,
                    "cycle": cycle,
                    "bill_amount": amt,
                })
        return riders_with_activity, rider_names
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
    log(f"[溯源] 已读取拉新实时记录 {len(records)} 条、拉新配置 {len(templates)} 个")
    return records, templates


def build_activity_income_trace_rows(
    *,
    city: str,
    month: str,
    riders_with_activity: list[dict],
    rider_names: dict[str, str],
    invite_board_rows: list[dict[str, str]],
    short_board_rows: list[dict[str, str]],
    long_board_rows: list[dict[str, str]],
    team_invite_records: list[dict] | None = None,
    team_invite_templates: dict[str, dict | None] | None = None,
) -> list[list[str]]:
    """Pure reconciliation function matching monthly UB bill 活动收入 against all activity sources."""
    if not riders_with_activity:
        return []

    month_start, month_end = _month_bounds(month)
    month_ym = month.strip()[:7]
    # Expand rider_names from team-invite records too
    names = dict(rider_names)
    for rec in (team_invite_records or []):
        if not isinstance(rec, dict):
            continue
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        er_name = str(rec.get("invitingParticipantName") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        ee_name = str(rec.get("invitedName") or "").strip()
        if er_id and er_name and er_id not in names:
            names[er_id] = er_name
        if ee_id and ee_name and ee_id not in names:
            names[ee_id] = ee_name

    # Index items by rider_id
    rider_items: dict[str, list[dict]] = {}
    covered_invite_keys: set[tuple[str, str, str]] = set()

    # 1. Exact per-stage payouts from team-invite + template bonus configs
    stage_win_start = month_start - dt.timedelta(days=5)
    stage_win_end = month_end + dt.timedelta(days=5)
    for rec in (team_invite_records or []):
        if not isinstance(rec, dict) or rec.get("templateId") is None:
            continue
        tid = str(rec["templateId"])
        er_id = str(rec.get("invitingParticipantId") or "").strip()
        ee_id = str(rec.get("invitedParticipantId") or "").strip()
        tpl = (team_invite_templates or {}).get(tid)
        rules = _ordered_rules(tpl)
        gifts = rec.get("itemVOList") or []
        for idx, gift in enumerate(gifts):
            if not isinstance(gift, dict):
                continue
            try:
                status_code = int(gift.get("inviteStatus"))
            except (TypeError, ValueError):
                continue
            if status_code not in PAID_GIFT_STATUSES:
                continue
            end_d = _parse_loose_date(gift.get("endDate"))
            if end_d is None or not (stage_win_start <= end_d <= stage_win_end):
                continue
            start_d = _parse_loose_date(gift.get("startDate"))
            period_txt = f"{start_d.isoformat()}至{end_d.isoformat()}" if start_d else end_d.isoformat()
            rule = _match_rule_for_gift(gift, idx, rules)
            inv_amt = _bonus_number(rule.get("invitingBonus")) if rule else None
            ee_amt = _bonus_number(rule.get("invitedBonus")) if rule else None
            covered_invite_keys.add((tid, er_id, ee_id))
            if er_id and inv_amt is not None and inv_amt > 0:
                rider_items.setdefault(er_id, []).append({
                    "source": "拉新-老骑手",
                    "activity_id": tid,
                    "activity_name": f"邀请拉新第{idx + 1}期（老骑手奖励）",
                    "peer_id": ee_id or "-",
                    "peer_name": names.get(ee_id, "-"),
                    "period": period_txt,
                    "amount": inv_amt,
                })
            if ee_id and ee_amt is not None and ee_amt > 0:
                rider_items.setdefault(ee_id, []).append({
                    "source": "拉新-新人",
                    "activity_id": tid,
                    "activity_name": f"邀请拉新第{idx + 1}期（新人奖励）",
                    "peer_id": er_id or "-",
                    "peer_name": names.get(er_id, "-"),
                    "period": period_txt,
                    "amount": ee_amt,
                })

    # 2. Historical / full-history referral rows from Quark BI 邀请活动明细
    # Quark BI returns 1 row per 任务活动id (stage); group by (邀请活动id, 邀请人, 被邀请人)
    # and sort by 任务活动id to align Stage 1/2/3 (~30/60/90 days from 邀请时间) to the bill month.
    inv_groups: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for row in invite_board_rows:
        tid = str(row.get("邀请活动id") or "").strip()
        er_id = str(row.get("邀请人骑手id") or "").strip()
        ee_id = str(row.get("被邀请人骑手id") or "").strip()
        if (tid, er_id, ee_id) in covered_invite_keys:
            continue
        inv_groups.setdefault((tid, er_id, ee_id), []).append(row)

    for (tid, er_id, ee_id), grp in inv_groups.items():
        grp.sort(key=lambda r: (int(r["任务活动id"]) if str(r.get("任务活动id") or "").isdigit() else 0))
        multi_stage = len(grp) > 1
        for stage_idx, row in enumerate(grp):
            inv_date = _parse_loose_date(row.get("邀请时间"))
            if inv_date is not None:
                if multi_stage:
                    est_end = inv_date + dt.timedelta(days=30 * (stage_idx + 1))
                    if not (stage_win_start <= est_end <= stage_win_end):
                        continue
                else:
                    if not (month_start - dt.timedelta(days=120) <= inv_date <= month_end):
                        continue
            er_amt = _dec(row.get("老人奖励总奖励金额"))
            ee_amt = _dec(row.get("新人获得总奖励金额"))
            stage_label = f"第{stage_idx + 1}期" if multi_stage else ""
            date_txt = inv_date.isoformat() if inv_date else str(row.get("邀请时间") or "-")
            if er_id and er_amt > 0:
                rider_items.setdefault(er_id, []).append({
                    "source": "拉新-老骑手",
                    "activity_id": tid or "-",
                    "activity_name": f"邀请拉新{stage_label}（老骑手奖励）",
                    "peer_id": ee_id or "-",
                    "peer_name": names.get(ee_id, "-"),
                    "period": f"邀请日 {date_txt}",
                    "amount": er_amt,
                })
            if ee_id and ee_amt > 0:
                rider_items.setdefault(ee_id, []).append({
                    "source": "拉新-新人",
                    "activity_id": tid or "-",
                    "activity_name": f"邀请拉新{stage_label}（新人奖励）",
                    "peer_id": er_id or "-",
                    "peer_name": names.get(er_id, "-"),
                    "period": f"邀请日 {date_txt}",
                    "amount": ee_amt,
                })

    # 3. Short-term activities from Quark BI 短线活动明细
    for row in short_board_rows:
        rid = str(row.get("courier_id") or "").strip()
        bonus = _dec(row.get("bonus"))
        if not rid or bonus <= 0:
            continue
        clear_d = _parse_loose_date(row.get("latest_clear_date"))
        end_d = _parse_loose_date(row.get("end_date"))
        start_d = _parse_loose_date(row.get("start_date"))
        # Include if clear_date in target month, or end_date in target month
        in_month = False
        if clear_d and clear_d.strftime("%Y-%m") == month_ym:
            in_month = True
        elif end_d and end_d.strftime("%Y-%m") == month_ym:
            in_month = True
        elif clear_d is None and end_d is None and start_d and start_d.strftime("%Y-%m") == month_ym:
            in_month = True
        if not in_month:
            continue
        period_txt = f"{row.get('start_date', '')}至{row.get('end_date', '')}"
        if row.get("latest_clear_date"):
            period_txt += f"（结算 {row.get('latest_clear_date')}）"
        act_name = str(row.get("活动名称") or row.get("活动类型") or "短线活动").strip()
        rider_items.setdefault(rid, []).append({
            "source": "短线活动",
            "activity_id": str(row.get("activity_id") or "-").strip(),
            "activity_name": act_name,
            "peer_id": "-",
            "peer_name": "-",
            "period": period_txt,
            "amount": bonus,
        })

    # 4. Long-term sub-activities from Quark BI 长线活动明细
    for row in long_board_rows:
        rid = str(row.get("运力线骑手id") or row.get("平台骑手id") or "").strip()
        reward = _dec(row.get("总奖励"))
        if not rid or reward <= 0:
            continue
        end_d = _parse_loose_date(row.get("活动结束日期"))
        start_d = _parse_loose_date(row.get("活动开始日期"))
        if end_d and end_d.strftime("%Y-%m") != month_ym and (not start_d or start_d.strftime("%Y-%m") != month_ym):
            continue
        period_txt = f"{str(row.get('活动开始日期') or '')[:10]}至{str(row.get('活动结束日期') or '')[:10]}"
        rider_items.setdefault(rid, []).append({
            "source": "长线活动",
            "activity_id": str(row.get("activity_id") or "-").strip(),
            "activity_name": str(row.get("活动名称") or row.get("活动类型") or "长线活动").strip(),
            "peer_id": "-",
            "peer_name": "-",
            "period": period_txt,
            "amount": reward,
        })

    # Assemble output rows for every rider with non-zero 活动收入
    out_rows: list[list[str]] = []
    for rider in riders_with_activity:
        rid = rider["rider_id"]
        bill_amt: Decimal = rider["bill_amount"]
        items = rider_items.get(rid) or []
        detail_sum = sum((it["amount"] for it in items), Decimal("0"))
        diff = bill_amt - detail_sum
        if not items:
            status = "未匹配"
            out_rows.append([
                city, rider["station"], rid, rider["rider_name"], rider["cycle"] or month_ym,
                _fmt_amt(bill_amt), "未匹配", "-", "未在拉新及商对骑活动看板查到对应明细",
                "-", "-", "-", "0", "0", _fmt_amt(bill_amt), status,
            ])
        else:
            status = "已核对一致" if abs(diff) <= Decimal("0.01") else "部分匹配（有差额）"
            for idx, it in enumerate(items):
                out_rows.append([
                    city,
                    rider["station"],
                    rid,
                    rider["rider_name"],
                    rider["cycle"] or month_ym,
                    _fmt_amt(bill_amt) if idx == 0 else "",
                    it["source"],
                    it["activity_id"],
                    it["activity_name"],
                    it["peer_id"],
                    it["peer_name"],
                    it["period"],
                    _fmt_amt(it["amount"]),
                    _fmt_amt(detail_sum) if idx == 0 else "",
                    _fmt_amt(diff) if idx == 0 else "",
                    status if idx == 0 else "",
                ])
    return out_rows


def _write_trace_sheet_into_workbook(workbook_path: Path, rows: list[list[str]]) -> None:
    """Append or replace `活动收入溯源明细` as the 2nd sheet while preserving Sheet 1."""
    wb = load_workbook(workbook_path)
    try:
        first_sheet = wb.sheetnames[0]
        if ACTIVITY_TRACE_SHEET_TITLE in wb.sheetnames:
            del wb[ACTIVITY_TRACE_SHEET_TITLE]
        ws = wb.create_sheet(title=ACTIVITY_TRACE_SHEET_TITLE)
        font = Font(name="微软雅黑", size=10, bold=False)
        align = Alignment(horizontal="center", vertical="center", wrap_text=False)
        fill = PatternFill(start_color=HEADER_FILL_HEX, end_color=HEADER_FILL_HEX, fill_type="solid")
        ws.append(TRACE_HEADERS)
        for col_idx in range(1, len(TRACE_HEADERS) + 1):
            c = ws.cell(1, col_idx)
            c.font = font
            c.alignment = align
            c.fill = fill
        widths = [_display_width(h) for h in TRACE_HEADERS]
        for row_idx, row in enumerate(rows, start=2):
            safe = [_safe_cell(v) for v in row]
            ws.append(safe)
            for col_idx, val in enumerate(safe, start=1):
                c = ws.cell(row_idx, col_idx)
                c.font = font
                c.alignment = align
                if row_idx <= 502 and col_idx <= len(widths):
                    widths[col_idx - 1] = max(widths[col_idx - 1], _display_width(val))
        ws.freeze_panes = "A2"
        for col_idx, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = min(48, max(10, w + 2))
        wb.active = wb.sheetnames.index(first_sheet)
        temporary = workbook_path.with_name(workbook_path.name + ".trace.part")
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
    """Enrich a monthly UB bill workbook with `活动收入溯源明细` Sheet (non-blocking on error)."""
    workbook_path = Path(workbook_path)
    riders, rider_names = _read_monthly_bill_riders(workbook_path)
    if not riders:
        _write_trace_sheet_into_workbook(workbook_path, [])
        log(f"[溯源] {city} {month} 月度账单无非零活动收入，已附加空溯源明细 Sheet")
        return {"riders": 0, "rows": 0, "status": "empty"}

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
            log(f"[溯源] {city} 拉新实时接口读取失败（已降级使用看板全量数据）：{invite_exc}")

        rows = build_activity_income_trace_rows(
            city=city,
            month=month,
            riders_with_activity=riders,
            rider_names=rider_names,
            invite_board_rows=invite_board_rows,
            short_board_rows=short_board_rows,
            long_board_rows=long_board_rows,
            team_invite_records=team_records,
            team_invite_templates=team_templates,
        )
        _write_trace_sheet_into_workbook(workbook_path, rows)
        matched = sum(1 for r in rows if r[15] == "已核对一致")
        log(f"[溯源] {city} {month} 活动收入溯源完成：{len(riders)} 位骑手，{len(rows)} 行明细（已核对一致 {matched} 位）")
        return {"riders": len(riders), "rows": len(rows), "matched": matched, "status": "ok"}
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        fallback_rows = [
            [
                city, r["station"], r["rider_id"], r["rider_name"], r["cycle"] or month,
                _fmt_amt(r["bill_amount"]), "溯源异常", "-", f"活动明细接口临时异常：{reason[:120]}",
                "-", "-", "-", "", "", _fmt_amt(r["bill_amount"]), "接口异常未核对",
            ]
            for r in riders
        ]
        _write_trace_sheet_into_workbook(workbook_path, fallback_rows)
        log(f"[溯源] {city} {month} 活动收入溯源失败（已保留原月度账单并在溯源Sheet注明原因）：{reason}")
        return {"riders": len(riders), "rows": len(fallback_rows), "status": "degraded", "error": reason}
