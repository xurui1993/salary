"""Export 5-Sheet full-time payroll roster & salary-plan decision workbook.

Sheets:
1. 发薪名单       — Full-staff roster with pre-joined Lanorange / Fengshen / prev-month / price hints
                    and highlighted editable columns (`当月薪资方案`, `首跑日期`, `薪资方案备注`).
2. 上月骑手详情   — Previous month `rider_detail` (for distinguishing new vs existing full-time riders).
3. 蓝橙价格档案   — Current month `lanorange_price_archive` (for part-time / fixed unit-price reference).
4. 蓝橙员工档案   — `lcmdr_archive` (employment type, onboarding date, work status).
5. 风神骑手账单   — Current month `rider_monthly` (online bound salary plan & order counts).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pandas as pd

from fulltime_processor import (
    _clean_text,
    _compute_fengshen_bill_orders,
    _find_col,
    _norm_rider_id,
    _norm_station_key,
    _to_float,
)


def _index_prev_month_activity(prev_df: pd.DataFrame | None) -> dict[str, int]:
    """Return {rider_id: active_days_in_prev_month}."""
    if prev_df is None or prev_df.empty:
        return {}
    cols = [str(c) for c in prev_df.columns]
    rid_c = _find_col(cols, ("骑手ID", "骑手id", "配送员ID"), ("骑手id",))
    date_c = _find_col(cols, ("日期", "统计日期", "账单日期", "考核日期"), ("日期",))
    ord_c = _find_col(cols, ("有效完成单", "完成单量", "总单量", "完成单", "单量"), ("完成单", "单量"))
    if not rid_c:
        return {}
    days_by_rid: dict[str, set[str]] = {}
    rids = prev_df[rid_c].tolist()
    dates = prev_df[date_c].tolist() if date_c else [""] * len(prev_df)
    ords = prev_df[ord_c].tolist() if ord_c else [1] * len(prev_df)
    for r_v, d_v, o_v in zip(rids, dates, ords):
        rid = _norm_rider_id(r_v)
        if not rid:
            continue
        if ord_c and _to_float(o_v) <= 0:
            continue
        d_s = _clean_text(d_v)[:10] or "1"
        days_by_rid.setdefault(rid, set()).add(d_s)
    return {k: len(v) for k, v in days_by_rid.items()}


def _index_fengshen_online_plan(bill_df: pd.DataFrame | None) -> dict[str, str]:
    if bill_df is None or bill_df.empty:
        return {}
    cols = [str(c) for c in bill_df.columns]
    rid_c = _find_col(cols, ("骑手ID", "骑手id"), ("骑手id",))
    plan_c = _find_col(
        cols,
        ("基础薪资方案名称ID", "基础薪资方案名称", "薪资方案名称ID", "薪资方案名称", "线上绑定薪资方案"),
        ("薪资方案", "方案名称"),
    )
    if not (rid_c and plan_c):
        return {}
    out: dict[str, str] = {}
    for r_v, p_v in zip(bill_df[rid_c].tolist(), bill_df[plan_c].tolist()):
        rid = _norm_rider_id(r_v)
        p_txt = _clean_text(p_v)
        if rid and p_txt and rid not in out:
            out[rid] = p_txt
    return out


def _index_price_archive(price_df: pd.DataFrame | None) -> dict[str, str]:
    if price_df is None or price_df.empty:
        return {}
    cols = [str(c) for c in price_df.columns]
    rid_c = _find_col(cols, ("骑手ID", "骑手id", "人员ID"), ("骑手id",))
    price_c = _find_col(cols, ("单价", "兼职价格", "价格", "方案单价", "固定单价", "薪资标准"), ("单价", "价格", "方案"))
    if not (rid_c and price_c):
        return {}
    out: dict[str, str] = {}
    for r_v, p_v in zip(price_df[rid_c].tolist(), price_df[price_c].tolist()):
        rid = _norm_rider_id(r_v)
        p_txt = _clean_text(p_v)
        if rid and p_txt and rid not in out:
            out[rid] = p_txt
    return out


def _write_df_sheet(wb, name: str, df: pd.DataFrame | None, hdr_fmt, cell_fmt) -> None:
    ws = wb.add_worksheet(name[:31])
    if df is None or df.empty:
        ws.write(0, 0, "暂无数据", hdr_fmt)
        return
    headers = [str(c) for c in df.columns]
    ws.write_row(0, 0, headers, hdr_fmt)
    ws.freeze_panes(1, 0)
    for ci, h in enumerate(headers):
        w = 24 if any(k in h for k in ("站点", "团队", "方案", "日期", "时间", "身份证")) else 14
        ws.set_column(ci, ci, w, cell_fmt)
    cols_data = [df[c].where(pd.notna(df[c]), None).tolist() for c in df.columns]
    for r_idx, row_vals in enumerate(zip(*cols_data), 1):
        ws.write_row(r_idx, 0, row_vals, cell_fmt)


def export_fulltime_roster_workbook(
    *,
    city: str,
    month: str,
    roster: list[dict[str, str]],
    frames: dict[str, pd.DataFrame],
    abnormal_info: dict[str, Any] | None,
    out_path: Path,
    existing_plan_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate the 5-Sheet roster & salary-plan decision workbook."""
    import xlsxwriter

    bill_df = frames.get("rider_monthly", pd.DataFrame())
    prev_df = frames.get("rider_detail_prev", pd.DataFrame())
    price_df = frames.get("lcmdr_part_price", pd.DataFrame())
    if price_df is None or price_df.empty:
        price_df = frames.get("lanorange_price_archive", pd.DataFrame())
    arc_df = frames.get("lcmdr_archive", pd.DataFrame())
    if arc_df is None or arc_df.empty:
        arc_df = frames.get("lcmdr_rider_archive", pd.DataFrame())

    bill_totals, bill_team_totals = _compute_fengshen_bill_orders(bill_df)
    prev_days_map = _index_prev_month_activity(prev_df)
    online_plan_map = _index_fengshen_online_plan(bill_df)
    price_map = _index_price_archive(price_df)
    abn_by_rid = (abnormal_info or {}).get("by_rid", {})

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.part")
    try:
        wb = xlsxwriter.Workbook(
            str(tmp_path),
            {
                "constant_memory": True,
                "strings_to_numbers": False,
                "strings_to_urls": False,
                "strings_to_formulas": False,
                "nan_inf_to_errors": True,
            },
        )
        try:
            hdr_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "bold": True,
                "bg_color": "#FCE4D3", "align": "center", "valign": "vcenter", "border": 1,
            })
            edit_hdr_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "bold": True,
                "bg_color": "#FFF2CC", "font_color": "#9C6500",
                "align": "center", "valign": "vcenter", "border": 1,
            })
            cell_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "align": "center", "valign": "vcenter",
                "border": 1, "border_color": "#E5E7EB",
            })
            edit_cell_fmt = wb.add_format({
                "font_name": "微软雅黑", "font_size": 10, "bg_color": "#FFFDF0",
                "align": "center", "valign": "vcenter",
                "border": 1, "border_color": "#E5E7EB",
            })

            ws = wb.add_worksheet("发薪名单")
            headers = [
                "城市", "站点名称", "骑手ID", "骑手姓名", "风神总单量",
                "蓝橙用工类型", "蓝橙在职状态", "当月兼全职变更", "蓝橙离职请假",
                "风神线上薪资方案", "蓝橙价格档案参考单价", "上月是否有单", "上月跑单天数",
                "是否异常", "蓝橙离职流程备注",
                "当月薪资方案", "首跑日期", "薪资方案备注",
            ]
            edit_start_idx = 15
            for ci, h in enumerate(headers):
                ws.write(0, ci, h, edit_hdr_fmt if ci >= edit_start_idx else hdr_fmt)
            ws.freeze_panes(1, 4)
            widths = [10, 28, 16, 12, 12, 14, 12, 16, 16, 24, 18, 12, 12, 22, 38, 18, 14, 22]
            for ci, w in enumerate(widths):
                ws.set_column(ci, ci, w, edit_cell_fmt if ci >= edit_start_idx else cell_fmt)

            for r_idx, person in enumerate(roster, 1):
                rid = person["rider_id"]
                team = person["team"]
                bill_ord = bill_team_totals.get((team, rid))
                if bill_ord is None:
                    bill_ord = bill_totals.get(rid, 0.0)
                prev_days = prev_days_map.get(rid, 0)
                abn_rec = abn_by_rid.get(rid, {})
                plan_rec = None
                if existing_plan_map:
                    plan_rec = (
                        existing_plan_map.get(f"{rid}|{team}")
                        or existing_plan_map.get(f"{rid}|{_norm_station_key(team)}")
                        or existing_plan_map.get(rid)
                    )
                rid_val: Any = int(rid) if rid.isdigit() else rid
                row_vals = [
                    city,
                    team,
                    rid_val,
                    person.get("rider_name", ""),
                    round(bill_ord, 2),
                    person.get("employment_type", ""),
                    person.get("work_status", ""),
                    person.get("change_info", ""),
                    person.get("leave_info", ""),
                    online_plan_map.get(rid, ""),
                    price_map.get(rid, ""),
                    "是" if prev_days > 0 else "否",
                    prev_days,
                    abn_rec.get("abnormal_status", ""),
                    abn_rec.get("exit_remark", ""),
                    (plan_rec or {}).get("salary_plan", ""),
                    (plan_rec or {}).get("first_run_date", ""),
                    (plan_rec or {}).get("plan_note", ""),
                ]
                for ci, val in enumerate(row_vals):
                    ws.write(r_idx, ci, val, edit_cell_fmt if ci >= edit_start_idx else cell_fmt)

            # 4 auxiliary decision sheets (unified 微软雅黑 10pt formatting)
            _write_df_sheet(wb, "上月骑手详情", prev_df, hdr_fmt, cell_fmt)
            _write_df_sheet(wb, "蓝橙价格档案", price_df, hdr_fmt, cell_fmt)
            _write_df_sheet(wb, "蓝橙员工档案", arc_df, hdr_fmt, cell_fmt)
            _write_df_sheet(wb, "风神骑手账单", bill_df, hdr_fmt, cell_fmt)
        finally:
            wb.close()
        os.replace(tmp_path, out_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "filename": out_path.name,
        "path": str(out_path),
        "roster_rows": len(roster),
        "prev_detail_rows": len(prev_df) if prev_df is not None else 0,
        "price_rows": len(price_df) if price_df is not None else 0,
        "archive_rows": len(arc_df) if arc_df is not None else 0,
        "bill_rows": len(bill_df) if bill_df is not None else 0,
    }
