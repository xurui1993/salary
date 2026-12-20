"""One-click live data refresh engine for completed or locally-edited full-time payroll workbooks.

Supports 4 selectable live targets:
- ``rider_monthly``     -> ``风神骑手账单`` (+ ``MMDD`` suffix & formula rewrite)
- ``payment_binding``   -> ``骑手支付绑定`` (+ ``MMDD`` suffix & formula rewrite)
- ``rider_detail_next`` -> ``骑手详情`` (+ ``MMDD`` suffix & formula rewrite + ``是否异常`` update)
- ``lcmdr_exit_live``   -> Lanorange exit flows (``lcmdr_archive``, ``lcmdr_exit``, ``lcmdr_batch_exit``,
                           ``lcmdr_exit_report``) -> updates ``是否异常`` & ``蓝橙离职流程备注`` on ``配送所得表``

All manual sheets and manual columns (物资/住宿/薪资方案/首跑日期/自定义调整等) are 100% preserved.
"""
from __future__ import annotations

import calendar
import datetime as dt
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Callable

import openpyxl
import pandas as pd

from fulltime_abnormal_exit import compute_abnormal_and_exit_remarks
from fulltime_fast_writer import FulltimeFastSheetWriter
from fulltime_processor import (
    _clean_text,
    _coerce_source_dataframe_types,
    _load_source_frames,
    _norm_header,
    _norm_rider_id,
    _normalize_df_station_parens,
    _write_dataframe_to_sheet,
    apply_live_sheet_date_suffix,
)
from fulltime_template_spec import inspect_fulltime_template
from parttime_source import SourceError

LIVE_REFRESH_TARGETS: tuple[str, ...] = (
    "rider_monthly",
    "payment_binding",
    "rider_detail_next",
    "lcmdr_exit_live",
)

TARGET_TO_SHEET_BASE: dict[str, str] = {
    "rider_monthly": "风神骑手账单",
    "payment_binding": "骑手支付绑定",
    "rider_detail_next": "骑手详情",
}

TARGET_LABELS_CN: dict[str, str] = {
    "rider_monthly": "风神骑手账单",
    "payment_binding": "骑手支付绑定",
    "rider_detail_next": "骑手详情（次月）",
    "lcmdr_exit_live": "蓝橙离职流程",
}

LANORANGE_EXIT_DATASETS: tuple[str, ...] = (
    "lcmdr_archive",
    "lcmdr_exit",
    "lcmdr_batch_exit",
    "lcmdr_exit_report",
)


def _month_range(month: str) -> tuple[str, str]:
    parts = str(month or "").strip().split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise SourceError("结算月份格式无效，应为 YYYY-MM（例如 2026-11）")
    year, mon = int(parts[0]), int(parts[1])
    last_day = calendar.monthrange(year, mon)[1]
    return f"{year:04d}-{mon:02d}-01", f"{year:04d}-{mon:02d}-{last_day:02d}"


def _next_month_range(month: str) -> tuple[str, str]:
    year, mon = map(int, month.split("-"))
    ny, nm = (year + 1, 1) if mon == 12 else (year, mon + 1)
    start = f"{ny:04d}-{nm:02d}-01"
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    last_day = dt.date(ny, nm, calendar.monthrange(ny, nm)[1])
    end_date = min(yesterday, last_day)
    if end_date < dt.date(ny, nm, 1):
        end_date = dt.date(ny, nm, 1)
    return start, end_date.isoformat()


def _submit_and_wait_download(
    manager: Any,
    owner: str,
    label: str,
    payload: dict[str, Any],
    key_override: str | None = None,
    log_cb: Callable[[str, str], None] | None = None,
) -> dict[str, list[Path]]:
    def log(msg: str, lvl: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, lvl)

    log(f"正在实时拉取「{label}」...", "INFO")
    run = manager.create(owner, payload)
    run_id = run["id"]
    deadline = time.time() + 900
    while time.time() < deadline:
        latest = manager.get_run(owner, run_id)
        status = str(latest.get("status") or "")
        if status in ("success", "partial", "completed"):
            collected: dict[str, list[Path]] = {}
            for f in latest.get("files") or []:
                ds = key_override or str(f.get("dataset") or "")
                fid = str(f.get("id") or "")
                fpath: Path | None = None
                try:
                    resolved, _ = manager.get_file(owner, run_id, fid, verify_integrity=False)
                    fpath = Path(resolved)
                except Exception:
                    cand = manager.deliveries.location(run_id, fid)
                    if cand and Path(cand).is_file():
                        fpath = Path(cand)
                if fpath and fpath.is_file():
                    collected.setdefault(ds, []).append(fpath)
            total_files = sum(len(v) for v in collected.values())
            log(f"「{label}」实时拉取完成（{total_files} 个文件）", "INFO")
            return collected
        if status in ("error", "failed", "cancelled"):
            msg = str(latest.get("error") or latest.get("message") or f"{label}拉取失败")
            raise SourceError(f"「{label}」实时拉取失败：{msg}")
        time.sleep(0.3)
    raise SourceError(f"「{label}」实时拉取超时")


def _download_live_targets(
    *,
    owner: str,
    city: str,
    month: str,
    targets: list[str],
    exclude_separation: bool = True,
    log_cb: Callable[[str, str], None] | None = None,
) -> dict[str, list[Path]]:
    from download_jobs import get_manager

    manager = get_manager()
    start, end = _month_range(month)
    collected: dict[str, list[Path]] = {}
    collect_lock = threading.Lock()
    errors: list[Exception] = []

    def _merge(part: dict[str, list[Path]]) -> None:
        with collect_lock:
            for k, paths in part.items():
                collected.setdefault(k, []).extend(paths)

    # 蓝橙离职流程独立通道并行执行
    lo_thread: threading.Thread | None = None
    if "lcmdr_exit_live" in targets:
        def _run_lo() -> None:
            try:
                part = _submit_and_wait_download(
                    manager,
                    owner,
                    "蓝橙离职流程",
                    {
                        "cities": [city],
                        "datasets": list(LANORANGE_EXIT_DATASETS),
                        "start": start,
                        "end": end,
                        "months": [month],
                        "_payroll_child_internal": True,
                    },
                    log_cb=log_cb,
                )
                _merge(part)
            except Exception as exc:
                errors.append(exc)

        lo_thread = threading.Thread(target=_run_lo, name="ft-live-lo", daemon=True)
        lo_thread.start()

    if "rider_monthly" in targets:
        _merge(
            _submit_and_wait_download(
                manager,
                owner,
                "风神骑手账单",
                {
                    "cities": [city],
                    "datasets": ["rider_monthly"],
                    "start": start,
                    "end": end,
                    "months": [month],
                    "exclude_separation": bool(exclude_separation),
                    "_payroll_child_internal": True,
                },
                log_cb=log_cb,
            )
        )

    if "payment_binding" in targets:
        _merge(
            _submit_and_wait_download(
                manager,
                owner,
                "骑手支付绑定",
                {
                    "cities": [city],
                    "datasets": ["payment_binding"],
                    "task_kind": "generate",
                    "generation_target": "payment_binding",
                    "start": start,
                    "end": end,
                    "months": [month],
                    "_payroll_child_internal": True,
                },
                key_override="payment_binding",
                log_cb=log_cb,
            )
        )

    if "rider_detail_next" in targets:
        n_start, n_end = _next_month_range(month)
        _merge(
            _submit_and_wait_download(
                manager,
                owner,
                "风神次月骑手详情",
                {
                    "cities": [city],
                    "datasets": ["rider_detail"],
                    "start": n_start,
                    "end": n_end,
                    "months": [n_start[:7]],
                    "exclude_separation": bool(exclude_separation),
                    "_payroll_child_internal": True,
                },
                key_override="rider_detail_next",
                log_cb=log_cb,
            )
        )

    if lo_thread is not None:
        lo_thread.join(timeout=600)
    if errors:
        raise errors[0]

    return collected


def _worksheet_to_dataframe(ws, header_row: int = 1, data_start_row: int = 2) -> pd.DataFrame:
    """Read an openpyxl worksheet into a DataFrame (values only, skipping formula cells)."""
    max_col = ws.max_column or 0
    max_row = ws.max_row or 0
    if max_col == 0 or max_row < data_start_row:
        return pd.DataFrame()
    headers = [_clean_text(ws.cell(row=header_row, column=c).value) or f"col_{c}" for c in range(1, max_col + 1)]
    rows: list[list[Any]] = []
    for r in range(data_start_row, max_row + 1):
        vals = [ws.cell(row=r, column=c).value for c in range(1, max_col + 1)]
        if any(v is not None and str(v).strip() != "" for v in vals):
            rows.append(vals)
    if not rows:
        return pd.DataFrame(columns=headers)
    return pd.DataFrame(rows, columns=headers)


def _extract_delivery_income_roster(ws, header_row: int, data_start_row: int) -> tuple[
    list[dict[str, str]],
    list[tuple[int, str, str]],
    dict[str, int],
]:
    """Extract (roster_for_abn, [(row_idx, rid, existing_remark)], col_map) from 配送所得表."""
    max_col = ws.max_column or 0
    headers = [_clean_text(ws.cell(row=header_row, column=c).value) for c in range(1, max_col + 1)]
    norm_h = [_norm_header(h) for h in headers]

    def _find(pred) -> int | None:
        return next((i for i, (h, nh) in enumerate(zip(headers, norm_h), 1) if pred(h, nh)), None)

    team_c = (
        _find(lambda h, nh: any(k in nh for k in ("团队名称", "站点名称", "所属站点")) and "id" not in nh)
        or _find(lambda h, nh: nh in ("站点", "团队") or ("站点" in nh and "id" not in nh))
    )
    rid_c = _find(lambda h, nh: ("骑手" in nh or "人员" in nh) and "id" in nh) or _find(lambda h, nh: nh == "id")
    name_c = _find(lambda h, nh: any(k in nh for k in ("骑手姓名", "骑手名称", "姓名"))) or _find(lambda h, nh: nh == "骑手")
    abn_c = _find(lambda h, nh: nh == "是否异常")
    rem_c = _find(lambda h, nh: nh == "蓝橙离职流程备注")

    roster: list[dict[str, str]] = []
    row_refs: list[tuple[int, str, str]] = []
    seen: set[tuple[str, str]] = set()

    for r in range(data_start_row, (ws.max_row or 0) + 1):
        rid = _norm_rider_id(ws.cell(row=r, column=rid_c).value) if rid_c else ""
        if not rid:
            continue
        team = _clean_text(ws.cell(row=r, column=team_c).value) if team_c else ""
        name = _clean_text(ws.cell(row=r, column=name_c).value) if name_c else ""
        old_rem = _clean_text(ws.cell(row=r, column=rem_c).value) if rem_c else ""
        row_refs.append((r, rid, old_rem))
        if (team, rid) not in seen:
            seen.add((team, rid))
            roster.append({"team": team, "rider_id": rid, "rider_name": name})

    col_map: dict[str, int] = {}
    if abn_c:
        col_map["abnormal"] = abn_c
    if rem_c:
        col_map["remark"] = rem_c
    return roster, row_refs, col_map


def refresh_fulltime_live_sheets(
    *,
    owner: str,
    city: str,
    month: str,
    workbook_path: str | Path,
    targets: list[str] | tuple[str, ...] | None = None,
    output_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
    exclude_separation: bool = True,
    date_suffix: str | None = None,
    source_files_override: dict[str, list[Path]] | None = None,
    log_cb: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Refresh selected live datasets in-place on a full-time payroll workbook.

    Preserves all manual sheets, manual columns, and formulas, updates ``MMDD`` suffixes on
    refreshed live source sheets, rewrites cross-sheet formulas, and refreshes ``是否异常``
    and ``蓝橙离职流程备注`` on ``配送所得表``.
    """
    def log(msg: str, lvl: str = "INFO") -> None:
        if log_cb:
            log_cb(msg, lvl)

    wb_path = Path(workbook_path).resolve()
    if not wb_path.is_file():
        raise SourceError(f"未找到目标工资表文件：{wb_path.name}")

    req_targets = [t for t in (targets or LIVE_REFRESH_TARGETS) if t in LIVE_REFRESH_TARGETS]
    if not req_targets:
        raise SourceError("请至少勾选 1 项需要刷新的实时数据")

    out_target = Path(output_path).resolve() if output_path else wb_path
    backup_path: Path | None = None
    if out_target == wb_path:
        b_dir = Path(backup_dir) if backup_dir else (wb_path.parent / "_refresh_backups")
        b_dir.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = b_dir / f"{wb_path.stem}_pre_refresh_{ts}{wb_path.suffix}"
        shutil.copy2(wb_path, backup_path)

    # 1. 拉取（或使用测试注入的）最新实时数据
    if source_files_override is not None:
        source_files = source_files_override
    else:
        source_files = _download_live_targets(
            owner=owner,
            city=city,
            month=month,
            targets=req_targets,
            exclude_separation=exclude_separation,
            log_cb=log_cb,
        )

    frames = _load_source_frames(source_files)
    for k_norm in ("rider_monthly", "rider_detail_next"):
        if k_norm in frames and not frames[k_norm].empty:
            frames[k_norm] = _normalize_df_station_parens(frames[k_norm])

    # 2. 解析当前工作簿结构并打开（保留全部手工表与公式）
    spec = inspect_fulltime_template(wb_path, city=city)
    wb = openpyxl.load_workbook(wb_path)
    stamp = date_suffix or dt.datetime.now().strftime("%m%d")

    refreshed_sheets: dict[str, int] = {}
    bases_to_rename: list[str] = []
    fast_writer = FulltimeFastSheetWriter(scratch_root=out_target.parent / ".fast_ws_refresh_tmp")
    abnormal_summary: dict[str, Any] | None = None

    try:
        # 2a. 原位替换勾选的 3 张实时底表
        for role_key in ("rider_monthly", "payment_binding", "rider_detail_next"):
            if role_key not in req_targets:
                continue
            s_spec = next((s for s in spec.source_sheets if s.role == role_key and s.name in wb.sheetnames), None)
            if s_spec is None:
                log(f"当前工作簿不含「{TARGET_LABELS_CN[role_key]}」对应底表，已跳过", "WARN")
                continue
            raw_df = frames.get(role_key, pd.DataFrame())
            if raw_df is None or raw_df.empty:
                log(f"「{TARGET_LABELS_CN[role_key]}」未获取到有效数据（0 行），保留原表内容未覆盖", "WARN")
                continue
            coerced_df = _coerce_source_dataframe_types(role_key, raw_df)
            cnt = _write_dataframe_to_sheet(wb[s_spec.name], s_spec, coerced_df, fast_writer=fast_writer)
            refreshed_sheets[s_spec.name] = cnt
            base_name = TARGET_TO_SHEET_BASE[role_key]
            if base_name not in bases_to_rename:
                bases_to_rename.append(base_name)
            log(f"已刷新底表「{s_spec.name}」：{cnt} 行", "INFO")

        # 2b. 更新被刷新底表的 MMDD 后缀并同步重写全工作簿跨表公式引用
        renamed_live: dict[str, str] = {}
        if bases_to_rename:
            renamed_live = apply_live_sheet_date_suffix(wb, stamp, target_bases=tuple(bases_to_rename))
            for old_n, new_n in renamed_live.items():
                if old_n in fast_writer._staged:
                    fast_writer._staged[new_n] = fast_writer._staged.pop(old_n)
            if renamed_live:
                log(
                    f"实时底表已更新日期后缀 {stamp}："
                    + ", ".join(f"{k}→{v}" for k, v in renamed_live.items()),
                    "INFO",
                )

        # 2c. 刷新 配送所得表 的「是否异常」与「蓝橙离职流程备注」
        need_abn_refresh = ("rider_detail_next" in req_targets) or ("lcmdr_exit_live" in req_targets)
        if need_abn_refresh:
            income_spec = next((s for s in spec.summary_sheets if s.role == "delivery_income" and s.name in wb.sheetnames), None)
            if income_spec is not None:
                inc_ws = wb[income_spec.name]
                roster, row_refs, col_map = _extract_delivery_income_roster(
                    inc_ws, income_spec.header_row, income_spec.data_start_row
                )
                if roster:
                    frames_for_abn: dict[str, pd.DataFrame] = {}
                    # 当月有效出勤天（从当前工作簿读取，确保 N 日期口径完整）
                    curr_spec = next((s for s in spec.source_sheets if s.role == "rider_detail_curr" and s.name in wb.sheetnames), None)
                    if curr_spec is not None:
                        frames_for_abn["rider_detail"] = _worksheet_to_dataframe(
                            wb[curr_spec.name], curr_spec.header_row, curr_spec.data_start_row
                        )
                    # 次月骑手详情：优先使用本次刚刷新的 DataFrame，否则读取工作簿现有表
                    if "rider_detail_next" in frames and not frames["rider_detail_next"].empty:
                        frames_for_abn["rider_detail_next"] = frames["rider_detail_next"]
                    else:
                        next_spec = next((s for s in spec.source_sheets if s.role == "rider_detail_next"), None)
                        next_sheet_name = renamed_live.get(next_spec.name, next_spec.name) if next_spec else None
                        if next_sheet_name and next_sheet_name in wb.sheetnames and next_spec is not None:
                            frames_for_abn["rider_detail_next"] = _worksheet_to_dataframe(
                                wb[next_sheet_name], next_spec.header_row, next_spec.data_start_row
                            )

                    has_fresh_exit = "lcmdr_exit_live" in req_targets
                    if has_fresh_exit:
                        for lo_k in LANORANGE_EXIT_DATASETS:
                            if lo_k in frames and not frames[lo_k].empty:
                                frames_for_abn[lo_k] = frames[lo_k]
                        if "lcmdr_exit_batch" in frames and not frames["lcmdr_exit_batch"].empty:
                            frames_for_abn["lcmdr_exit_batch"] = frames["lcmdr_exit_batch"]

                    abn_info = compute_abnormal_and_exit_remarks(roster, frames_for_abn, month=month)
                    by_rid = abn_info["by_rid"]

                    # 若旧表尚未包含这两列，自动追加到表头末尾
                    abn_col = col_map.get("abnormal")
                    rem_col = col_map.get("remark")
                    if not abn_col:
                        abn_col = (inc_ws.max_column or 0) + 1
                        inc_ws.cell(row=income_spec.header_row, column=abn_col, value="是否异常")
                    if not rem_col:
                        rem_col = (inc_ws.max_column or 0) + 1
                        inc_ws.cell(row=income_spec.header_row, column=rem_col, value="蓝橙离职流程备注")

                    updated_rows = 0
                    for r_idx, rid, old_rem in row_refs:
                        rec = by_rid.get(rid)
                        if not rec:
                            continue
                        if has_fresh_exit:
                            inc_ws.cell(row=r_idx, column=abn_col, value=rec["abnormal_status"])
                            inc_ws.cell(row=r_idx, column=rem_col, value=rec["exit_remark"])
                        else:
                            # 仅刷新次月骑手详情而未刷新蓝橙离职流程时：保留已有蓝橙离职流程备注，
                            # 若骑手变为异常且原备注非空则标为「异常-有离职流程」
                            status_val = rec["abnormal_status"]
                            if status_val.startswith("异常") and old_rem:
                                status_val = "异常-有离职流程"
                            inc_ws.cell(row=r_idx, column=abn_col, value=status_val)
                        updated_rows += 1

                    abnormal_summary = {
                        "latest_date_n": abn_info["latest_date_n"],
                        "counts": abn_info["counts"],
                        "updated_rows": updated_rows,
                        "exit_refreshed": has_fresh_exit,
                    }
                    log(
                        f"已刷新「{income_spec.name}」异常与离职备注（最新有单日 N={abn_info['latest_date_n'] or '无'}，"
                        f"更新 {updated_rows} 行，重点预警 {abn_info['counts']['abnormal_no_exit']} 人）",
                        "INFO",
                    )

        # 清理残留 selection，防止 Excel 报损坏修复
        for s_name in wb.sheetnames:
            sv = wb[s_name].sheet_view
            if sv is not None:
                sv.selection = []

        fast_writer.save_workbook(wb, out_target)
        wb.close()
    finally:
        fast_writer.cleanup()

    refreshed_labels = [TARGET_LABELS_CN.get(t, t) for t in req_targets]
    summary_text = f"已刷新 {', '.join(refreshed_labels)}（日期后缀 {stamp}）"
    return {
        "success": True,
        "output_file": str(out_target),
        "filename": out_target.name,
        "backup_file": str(backup_path) if backup_path else "",
        "date_suffix": stamp,
        "targets": req_targets,
        "refreshed_sheets": refreshed_sheets,
        "renamed_sheets": renamed_live,
        "abnormal_summary": abnormal_summary,
        "summary": summary_text,
    }
