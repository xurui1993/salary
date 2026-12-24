"""兼职核算完成后的「支付绑定重刷」：强制刷新商翼+实时拉取风神收薪/黑户代领（风神员工档案走24h缓存），回写工资表并生成变更明细。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

import openpyxl
import pandas as pd

from payroll_extra_sheets import (
    _clean_text,
    _norm_rider_id,
    extract_applicant_roster,
    format_target_extra_sheets,
)


def _is_bound_status(status: str) -> bool:
    text = str(status or "").strip()
    if ("已绑定" in text) or ("已签约" in text):
        return True
    if ("审批通过" in text) and ("代发" in text or "代领" in text):
        return True
    return False


def _read_binding_sheet_status(wb) -> dict[str, dict[str, str]]:
    """从工资表『骑手支付绑定』子表提取每个骑手ID的当前绑定状态快照。"""
    if "骑手支付绑定" not in wb.sheetnames:
        return {}
    ws = wb["骑手支付绑定"]
    if ws.max_row <= 1:
        return {}
    headers: dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        h = _clean_text(ws.cell(1, c).value)
        if h and h not in headers:
            headers[h] = c
    c_rid = headers.get("骑手ID") or headers.get("骑手id")
    if not c_rid:
        return {}
    c_team = headers.get("团队名称") or headers.get("站点名称")
    c_name = headers.get("骑手姓名") or headers.get("姓名")
    c_status = headers.get("绑定情况") or headers.get("绑定状态")
    snapshot: dict[str, dict[str, str]] = {}
    for r in range(2, ws.max_row + 1):
        rid = _norm_rider_id(ws.cell(r, c_rid).value)
        if not rid:
            continue
        snapshot[rid] = {
            "team": _clean_text(ws.cell(r, c_team).value) if c_team else "",
            "rider_id": rid,
            "rider_name": _clean_text(ws.cell(r, c_name).value) if c_name else "",
            "status": _clean_text(ws.cell(r, c_status).value) if c_status else "",
        }
    return snapshot


def _read_binding_detail_dataframe(binding_workbook: Path) -> pd.DataFrame:
    """从支付绑定成品工作簿中定位并读取骑手明细表（含 骑手ID 与 绑定情况 列）。"""
    xl = pd.ExcelFile(binding_workbook, engine="openpyxl")
    try:
        for sheet_name in xl.sheet_names:
            df = xl.parse(sheet_name, dtype=object)
            cols = {str(c or "").strip() for c in df.columns}
            if ("骑手ID" in cols or "骑手id" in cols) and (
                "绑定情况" in cols or "绑定状态" in cols or "风神绑定" in cols
            ):
                df.columns = [str(c or "").strip() for c in df.columns]
                return df
    finally:
        xl.close()
    raise ValueError("新生成的支付绑定文件中未找到骑手明细子表")


def _extract_applicants_info(wb) -> list[dict[str, str]]:
    if "申请名单" not in wb.sheetnames:
        return []
    ws = wb["申请名单"]
    headers: dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        h = _clean_text(ws.cell(1, c).value)
        if h and h not in headers:
            headers[h] = c
    c_rid = headers.get("骑手ID") or headers.get("骑手id")
    c_team = headers.get("团队名称") or headers.get("站点名称")
    c_name = headers.get("骑手姓名") or headers.get("姓名")
    if not c_rid:
        return []
    rows = []
    seen = set()
    for r in range(2, ws.max_row + 1):
        rid = _norm_rider_id(ws.cell(r, c_rid).value)
        if not rid or rid in seen:
            continue
        seen.add(rid)
        rows.append(
            {
                "team": _clean_text(ws.cell(r, c_team).value) if c_team else "",
                "rider_id": rid,
                "rider_name": _clean_text(ws.cell(r, c_name).value) if c_name else "",
            }
        )
    return rows


def _extract_active_delivery_riders(wb) -> list[dict[str, str]]:
    """优先从『配送所得表』（核算周期内有跑单骑手）提取核对名单，自动排除申请名单中的无跑单骑手。"""
    sheet_name = next((n for n in ("配送所得表", "配送费明细") if n in wb.sheetnames), None)
    if not sheet_name:
        return []
    ws = wb[sheet_name]
    if ws.max_row < 4:
        return []
    headers: dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        h = _clean_text(ws.cell(3, c).value)
        if h and h not in headers:
            headers[h] = c
    c_rid = headers.get("骑手ID") or headers.get("骑手id") or 3
    c_team = headers.get("团队名称") or headers.get("站点名称") or 2
    c_name = headers.get("骑手姓名") or headers.get("姓名") or 4
    rows = []
    seen = set()
    for r in range(4, ws.max_row + 1):
        rid = _norm_rider_id(ws.cell(r, c_rid).value)
        if not rid or rid in seen:
            continue
        seen.add(rid)
        rows.append(
            {
                "team": _clean_text(ws.cell(r, c_team).value) if c_team else "",
                "rider_id": rid,
                "rider_name": _clean_text(ws.cell(r, c_name).value) if c_name else "",
            }
        )
    return rows


def apply_binding_dataframe_to_workbook(
    working_copy: Path,
    binding_df: pd.DataFrame,
    log_cb: Callable[[str, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """将最新支付绑定明细按申请名单过滤后回写到工资表『骑手支付绑定』子表，并计算变更明细。"""
    wb = openpyxl.load_workbook(working_copy)
    try:
        old_snapshot = _read_binding_sheet_status(wb)
        active_riders = _extract_active_delivery_riders(wb)
        applicants = active_riders if active_riders else _extract_applicants_info(wb)
        roster = extract_applicant_roster(wb)
        rider_ids: set[str] = roster.get("rider_ids") or set()

        rid_col = next((c for c in binding_df.columns if c in ("骑手ID", "骑手id")), None)
        if not rid_col:
            raise ValueError("支付绑定明细缺少「骑手ID」列")
        team_col = next((c for c in binding_df.columns if c in ("团队名称", "站点名称")), None)
        name_col = next((c for c in binding_df.columns if c in ("骑手姓名", "姓名")), None)
        status_col = next((c for c in binding_df.columns if c in ("绑定情况", "绑定状态")), None)

        if rider_ids:
            mask = binding_df[rid_col].map(lambda v: _norm_rider_id(v) in rider_ids)
            filtered_df = binding_df.loc[mask].copy()
        else:
            filtered_df = binding_df.copy()

        # 先构建新状态快照并比对变更；若状态完全无变化且原表行数一致，跳过 openpyxl 重写（省 5-9s）
        new_snapshot: dict[str, dict[str, str]] = {}
        for rec in filtered_df.to_dict("records"):
            rid = _norm_rider_id(rec.get(rid_col))
            if not rid:
                continue
            new_snapshot[rid] = {
                "team": _clean_text(rec.get(team_col)) if team_col else "",
                "rider_id": rid,
                "rider_name": _clean_text(rec.get(name_col)) if name_col else "",
                "status": _clean_text(rec.get(status_col)) if status_col else "",
            }

        changed_bindings: list[dict[str, str]] = []
        improved = 0
        remaining_unbound_details: list[list[str]] = []

        check_list = applicants if applicants else [
            {"team": v["team"], "rider_id": k, "rider_name": v["rider_name"]}
            for k, v in new_snapshot.items()
        ]
        for app in check_list:
            rid = app["rider_id"]
            old_info = old_snapshot.get(rid) or {}
            new_info = new_snapshot.get(rid) or {}
            old_st = old_info.get("status") or "未在原表"
            new_st = new_info.get("status") or "未绑定"
            team = new_info.get("team") or old_info.get("team") or app["team"]
            rname = new_info.get("rider_name") or old_info.get("rider_name") or app["rider_name"]

            if not _is_bound_status(new_st):
                remaining_unbound_details.append([team, rid, rname, new_st])

            if old_st != new_st:
                if (not _is_bound_status(old_st)) and _is_bound_status(new_st):
                    improved += 1
                changed_bindings.append(
                    {
                        "team": team,
                        "rider_id": rid,
                        "rider_name": rname,
                        "old_status": old_st,
                        "new_status": new_st,
                    }
                )

        has_existing_sheet = "骑手支付绑定" in wb.sheetnames
        old_data_rows = max(0, wb["骑手支付绑定"].max_row - 1) if has_existing_sheet else -1
        need_write = (
            (not has_existing_sheet)
            or len(changed_bindings) > 0
            or old_data_rows != len(filtered_df)
            or set(old_snapshot.keys()) != set(new_snapshot.keys())
        )

        if need_write:
            headers = list(filtered_df.columns)
            if has_existing_sheet:
                idx = wb.sheetnames.index("骑手支付绑定")
                del wb["骑手支付绑定"]
                ws = wb.create_sheet(title="骑手支付绑定", index=idx)
            else:
                ws = wb.create_sheet(title="骑手支付绑定")

            ws.append(headers)
            for row_vals in filtered_df.values.tolist():
                out = []
                for v in row_vals:
                    if v is None or (isinstance(v, float) and pd.isna(v)):
                        out.append(None)
                    else:
                        out.append(v)
                ws.append(out)

            format_target_extra_sheets(wb)
            wb.save(working_copy)
            log_cb(
                f"支付绑定子表已更新：写入 {len(filtered_df)} 行，状态变更 {len(changed_bindings)} 人（转正/已绑 {improved} 人，剩余未绑 {len(remaining_unbound_details)} 人）",
                "SUCCESS",
            )
        else:
            log_cb(
                f"支付绑定状态无变更（共 {len(filtered_df)} 行，剩余未绑 {len(remaining_unbound_details)} 人），已跳过工作簿重复写盘",
                "SUCCESS",
            )

        return {
            "binding_rows_written": len(filtered_df),
            "binding_improved": improved,
            "binding_changed": len(changed_bindings),
            "remaining_unbound": len(remaining_unbound_details),
            "remaining_unbound_details": remaining_unbound_details,
            "changed_bindings": changed_bindings[:200],
            "changed_bindings_total": len(changed_bindings),
            "workbook_rewritten": need_write,
        }
    finally:
        wb.close()


def fetch_latest_binding_dataframe(
    plan: dict,
    work_dir: Path,
    owner: str,
    log_cb: Callable[[str, str], None] = lambda *_: None,
) -> tuple[pd.DataFrame, float]:
    """实时采集最新支付绑定（强制刷新商翼 + 复用风神员工档案24h缓存 + 实时风神收薪/蓝橙代领）。"""
    from download_service import execute_downloads, validate_request

    started = time.perf_counter()
    city = str(plan.get("city") or "").strip()
    start = str(plan.get("start") or "").strip()[:10]
    end = str(plan.get("end") or "").strip()[:10]
    if not city or not start or not end:
        raise ValueError("当前批次缺少城市或账期信息，无法重刷支付绑定")

    cfg = validate_request(
        {
            "cities": [city],
            "start": start,
            "end": end,
            "datasets": ["payment_binding"],
            "exclude_separation": True,
        }
    )
    cfg["owner"] = owner or "download_shared"
    cfg["task_kind"] = "payroll_source"
    cfg["force_refresh_binding"] = True
    cfg["refresh_binding_only"] = True
    cfg["lanorange_by_city"] = True

    run_dir = work_dir / "binding_refresh_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    cancelled = threading.Event()

    def _dl_log(msg, *_args, **_kwargs):
        text = str(msg or "").strip()
        if text:
            log_cb(text, "INFO")

    files = execute_downloads(cfg, run_dir, _dl_log, cancelled, lambda *_: None) or []
    binding_file = None
    for info in files:
        if isinstance(info, dict) and info.get("dataset") == "payment_binding" and info.get("relative_path"):
            candidate = run_dir / info["relative_path"]
            if candidate.is_file():
                binding_file = candidate
                break
    if binding_file is None:
        raise ValueError("未成功生成最新支付绑定文件，请检查风神/商翼/新蓝橙登录状态")

    df = _read_binding_detail_dataframe(binding_file)
    elapsed = round(max(0.0, time.perf_counter() - started), 2)
    return df, elapsed
