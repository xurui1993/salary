"""Persistence, parsing, and in-place workbook backfill for imported full-time salary plans & first-run dates."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

import openpyxl
import pandas as pd

from fulltime_fast_writer import FulltimeFastSheetWriter
from fulltime_processor import (
    _clean_text,
    _find_col,
    _norm_header,
    _norm_rider_id,
    _norm_station_key,
    _parse_excel_date,
    _read_tabular_file,
)
from fulltime_template_spec import inspect_fulltime_template


def _default_db_path(root: Path) -> Path:
    p = root / "backend/.local_downloads/fulltime_queue.sqlite3"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS fulltime_salary_plans(
            wid TEXT NOT NULL,
            city TEXT NOT NULL,
            month TEXT NOT NULL,
            filename TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            total_rows INTEGER NOT NULL,
            filled_plan_rows INTEGER NOT NULL,
            filled_date_rows INTEGER NOT NULL,
            records_json TEXT NOT NULL,
            PRIMARY KEY (wid, city, month)
        )"""
    )


def parse_salary_plan_file(path: Path) -> dict[str, Any]:
    """Parse an uploaded Excel/CSV containing 骑手ID, 当月薪资方案, 首跑日期 (optional 站点名称/薪资方案备注)."""
    df = pd.DataFrame()
    if path.suffix.lower() in (".xlsx", ".xls"):
        try:
            import fastexcel
            ex = fastexcel.read_excel(str(path))
            target_sheet = next(
                (s for s in ex.sheet_names if any(k in s for k in ("发薪名单", "薪资方案", "基本提成", "名单"))),
                ex.sheet_names[0],
            )
            df = ex.load_sheet(target_sheet, dtypes="string").to_polars().to_pandas(use_pyarrow_extension_array=False)
        except Exception:
            df = _read_tabular_file(path)
    else:
        df = _read_tabular_file(path)

    if df is None or df.empty:
        raise ValueError("上传的薪资方案文件为空")

    cols = [str(c) for c in df.columns]
    rid_c = _find_col(cols, ("骑手ID", "骑手id", "配送员ID", "人员ID"), ("骑手id", "配送员id"))
    team_c = _find_col(cols, ("站点名称", "团队名称", "所属站点", "站点", "团队"), ("站点", "团队"))
    plan_c = _find_col(
        cols,
        ("当月薪资方案", "11月薪资方案", "薪资方案"),
        ("月薪资方案", "薪资方案"),
    )
    first_c = _find_col(cols, ("首跑日期", "首跑时间", "入职首跑日期"), ("首跑",))
    note_c = _find_col(cols, ("薪资方案备注", "方案备注"), ("方案备注",))

    if not rid_c:
        raise ValueError("未在文件中识别到「骑手ID」列，请使用系统导出的发薪名单模板填写后上传")
    if not plan_c and not first_c:
        raise ValueError("未在文件中识别到「当月薪资方案」或「首跑日期」列")

    records: dict[str, dict[str, str]] = {}
    total_rows = 0
    filled_plan = 0
    filled_date = 0

    for _, row in df.iterrows():
        rid = _norm_rider_id(row.get(rid_c))
        if not rid:
            continue
        total_rows += 1
        team = _clean_text(row.get(team_c)) if team_c else ""
        plan = _clean_text(row.get(plan_c)) if plan_c else ""
        raw_fr = row.get(first_c) if first_c else None
        parsed_fr = _parse_excel_date(raw_fr, keep_time=False) if raw_fr is not None else None
        fr_str = parsed_fr.isoformat() if isinstance(parsed_fr, dt.date) else _clean_text(raw_fr)
        note = _clean_text(row.get(note_c)) if note_c else ""

        if plan:
            filled_plan += 1
        if fr_str:
            filled_date += 1
        if not (plan or fr_str or note):
            continue

        rec = {"salary_plan": plan, "first_run_date": fr_str, "plan_note": note, "team": team}
        if team:
            records[f"{rid}|{team}"] = rec
            records[f"{rid}|{_norm_station_key(team)}"] = rec
        records.setdefault(rid, rec)

    return {
        "total_rows": total_rows,
        "filled_plan_rows": filled_plan,
        "filled_date_rows": filled_date,
        "records": records,
    }


def save_salary_plan(root: Path, *, wid: str, city: str, month: str, filename: str, parsed: dict[str, Any]) -> dict[str, Any]:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    db_path = _default_db_path(root)
    with contextlib.closing(sqlite3.connect(db_path, timeout=20)) as conn:
        _ensure_table(conn)
        conn.execute(
            """INSERT OR REPLACE INTO fulltime_salary_plans
            (wid, city, month, filename, updated_at, total_rows, filled_plan_rows, filled_date_rows, records_json)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                wid, city, month, filename, now_iso,
                int(parsed["total_rows"]),
                int(parsed["filled_plan_rows"]),
                int(parsed["filled_date_rows"]),
                json.dumps(parsed["records"], ensure_ascii=False),
            ),
        )
        conn.commit()
    return {
        "city": city,
        "month": month,
        "filename": filename,
        "updated_at": now_iso,
        "total_rows": parsed["total_rows"],
        "filled_plan_rows": parsed["filled_plan_rows"],
        "filled_date_rows": parsed["filled_date_rows"],
    }


def load_salary_plan(root: Path, *, wid: str, city: str, month: str) -> dict[str, dict[str, Any]] | None:
    db_path = _default_db_path(root)
    if not db_path.is_file():
        return None
    with contextlib.closing(sqlite3.connect(db_path, timeout=20)) as conn:
        _ensure_table(conn)
        row = conn.execute(
            "SELECT records_json FROM fulltime_salary_plans WHERE wid=? AND city=? AND month=?",
            (wid, city, month),
        ).fetchone()
    if not row:
        return None
    return json.loads(row[0])


def list_salary_plans(root: Path, *, wid: str, month: str | None = None) -> list[dict[str, Any]]:
    db_path = _default_db_path(root)
    if not db_path.is_file():
        return []
    with contextlib.closing(sqlite3.connect(db_path, timeout=20)) as conn:
        _ensure_table(conn)
        conn.row_factory = sqlite3.Row
        if month:
            rows = conn.execute(
                "SELECT city, month, filename, updated_at, total_rows, filled_plan_rows, filled_date_rows "
                "FROM fulltime_salary_plans WHERE wid=? AND month=? ORDER BY city ASC",
                (wid, month),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT city, month, filename, updated_at, total_rows, filled_plan_rows, filled_date_rows "
                "FROM fulltime_salary_plans WHERE wid=? ORDER BY updated_at DESC",
                (wid,),
            ).fetchall()
    return [dict(r) for r in rows]


def apply_salary_plan_inplace(
    workbook_path: Path,
    *,
    city: str,
    plan_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Backfill `当月薪资方案` / `首跑日期` / `薪资方案备注` directly into an existing payroll workbook
    without re-downloading any platform data or touching manual edits.
    """
    from openpyxl.worksheet.formula import ArrayFormula

    spec = inspect_fulltime_template(workbook_path, city=city)
    wb = openpyxl.load_workbook(workbook_path)
    updated_sheets: list[str] = []
    matched_plan = 0
    matched_date = 0
    total_target_rows = 0

    try:
        for s_spec in spec.summary_sheets:
            if s_spec.name not in wb.sheetnames:
                continue
            ws = wb[s_spec.name]
            hr, dr = s_spec.header_row, s_spec.data_start_row
            max_col = max(ws.max_column, len(s_spec.headers))
            headers = [str(ws.cell(hr, c).value or "").strip() for c in range(1, max_col + 1)]
            norms = [_norm_header(h) for h in headers]

            def _is_formula_col(col_1idx: int) -> bool:
                v = ws.cell(dr, col_1idx).value
                return isinstance(v, ArrayFormula) or (isinstance(v, str) and v.strip().startswith("="))

            def _find_non_formula(pred) -> int | None:
                return next(
                    (i for i, (h, nh) in enumerate(zip(headers, norms), 1) if not _is_formula_col(i) and pred(h, nh)),
                    None,
                )

            plan_col = _find_non_formula(
                lambda h, nh: "薪资方案" in nh and not any(x in nh for x in ("线上", "名称id", "备注", "绑定"))
            )
            first_col = _find_non_formula(lambda h, nh: "首跑" in nh)
            note_col = _find_non_formula(lambda h, nh: "薪资方案备注" in nh or "方案备注" in nh)
            if not (plan_col or first_col or note_col):
                continue

            rid_col = next(
                (i for i, nh in enumerate(norms, 1) if (("骑手" in nh or "人员" in nh) and "id" in nh) or nh == "id"),
                None,
            )
            team_col = next(
                (i for i, nh in enumerate(norms, 1) if any(k in nh for k in ("团队名称", "站点名称", "所属站点")) and "id" not in nh),
                None,
            )
            if not rid_col:
                continue

            sheet_hits = 0
            for r_idx in range(dr, ws.max_row + 1):
                rid = _norm_rider_id(ws.cell(r_idx, rid_col).value)
                if not rid:
                    continue
                if s_spec.role == "basic_commission":
                    total_target_rows += 1
                team = _clean_text(ws.cell(r_idx, team_col).value) if team_col else ""
                rec = (
                    plan_map.get(f"{rid}|{team}")
                    or plan_map.get(f"{rid}|{_norm_station_key(team)}")
                    or plan_map.get(rid)
                )
                if not rec:
                    continue
                if plan_col and rec.get("salary_plan"):
                    ws.cell(r_idx, plan_col, value=rec["salary_plan"])
                    matched_plan += 1
                    sheet_hits += 1
                if first_col and rec.get("first_run_date"):
                    fr_val = _parse_excel_date(rec["first_run_date"], keep_time=False)
                    cell_fr = ws.cell(r_idx, first_col, value=fr_val)
                    if isinstance(fr_val, dt.date) and cell_fr.number_format in (None, "", "General"):
                        cell_fr.number_format = "yyyy-mm-dd"
                    matched_date += 1
                    sheet_hits += 1
                if note_col and rec.get("plan_note"):
                    ws.cell(r_idx, note_col, value=rec["plan_note"])
                    sheet_hits += 1
            if sheet_hits > 0:
                updated_sheets.append(s_spec.name)

        writer = FulltimeFastSheetWriter(scratch_root=workbook_path.parent / ".plan_tmp")
        try:
            writer.save_workbook(wb, workbook_path)
        finally:
            writer.cleanup()
    finally:
        wb.close()

    return {
        "updated_sheets": updated_sheets,
        "total_target_rows": total_target_rows,
        "matched_plan_cells": matched_plan,
        "matched_date_cells": matched_date,
    }
