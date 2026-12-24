"""兼职核算扩展子表、蓝橙员工档案匹配、申请名单过滤与工作簿子表规范化。"""
from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

ARCHIVE_EXTRA_COLUMNS = (
    "入职日期",
    "在职状态",
    "招聘来源",
    "骑手类型",
)

ARCHIVE_REMOVED_COLUMNS = ("结算周期", "兼职价格")

ARCHIVE_COL_ALIASES: dict[str, tuple[str, ...]] = {
    "入职日期": ("入职日期", "入职时间"),
    "在职状态": ("在职状态", "人员状态", "状态"),
    "招聘来源": ("招聘来源", "入职来源"),
    "骑手类型": ("骑手类型", "用工类型", "工作性质"),
}

TARGET_ORDERED_SHEETS = (
    "风神账单",
    "骑手详情",
    "骑手支付绑定",
    "线上拉新",
    "骑手兼全职变更",
)

REMOVED_SHEETS = ("核算资料说明", "基础配送费")


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float):
        if pd.isna(val):
            return ""
        if val.is_integer():
            return str(int(val))
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none", "nat") else text


def _is_formula(val: Any) -> bool:
    return isinstance(val, str) and val.strip().startswith("=")


def _norm_id_card(val: Any) -> str:
    if _is_formula(val):
        return ""
    return re.sub(r"\s+", "", _clean_text(val)).upper()


def _norm_rider_id(val: Any) -> str:
    if _is_formula(val):
        return ""
    text = _clean_text(val)
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return re.sub(r"\s+", "", text)


def _norm_key_text(val: Any) -> str:
    if _is_formula(val):
        return ""
    return re.sub(r"\s+", "", _clean_text(val))


def _find_exact_col(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    col_map: dict[str, str] = {}
    for c in columns:
        key = re.sub(r"\s+", "", str(c or "")).lower()
        if key and key not in col_map:
            col_map[key] = c
    for cand in candidates:
        key = re.sub(r"\s+", "", cand).lower()
        if key in col_map:
            return col_map[key]
    return None


def _read_table_file(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        for enc in ("utf-8-sig", "gb18030", "utf-8"):
            try:
                return pd.read_csv(path, dtype=object, encoding=enc)
            except UnicodeError:
                continue
        return pd.read_csv(path, dtype=object)
    try:
        return pd.read_excel(path, dtype=object, engine="calamine")
    except Exception:
        return pd.read_excel(path, dtype=object, engine="openpyxl")


def _find_source_files(source_folder: str | Path, keywords: tuple[str, ...]) -> list[Path]:
    root = Path(source_folder)
    if not root.is_dir():
        return []
    matched: list[Path] = []
    for dirpath, _, filenames in os.walk(root):
        for fname in sorted(filenames):
            if fname.startswith("~$"):
                continue
            low = fname.lower()
            if not low.endswith((".xlsx", ".xls", ".xlsm", ".csv")):
                continue
            if any(kw in fname for kw in keywords):
                matched.append(Path(dirpath) / fname)
    return matched


def _extract_year_month(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    if isinstance(val, (dt.datetime, dt.date)):
        return f"{val.year:04d}-{val.month:02d}"
    text = _clean_text(val).replace("/", "-").replace(".", "-")
    m = re.search(r"(\d{4})-(\d{1,2})", text)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
    m_compact = re.fullmatch(r"(\d{4})(\d{2})\d{2}", text)
    if m_compact:
        year, month = int(m_compact.group(1)), int(m_compact.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
    return ""


def _format_cell_date(val: Any) -> Any:
    if isinstance(val, dt.datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, dt.date):
        return val.strftime("%Y-%m-%d")
    text = _clean_text(val)
    if not text:
        return ""
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+00:00:00)?$", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def extract_applicant_roster(wb) -> dict[str, Any]:
    """从申请名单与骑手支付绑定表提取本次申请骑手键集合及身份证反查映射。"""
    rider_ids: set[str] = set()
    id_cards: set[str] = set()
    names: set[str] = set()
    idcard_by_rid: dict[str, str] = {}
    idcard_by_team_name: dict[tuple[str, str], str] = {}

    if "申请名单" in wb.sheetnames:
        ws_app = wb["申请名单"]
        headers: dict[str, int] = {}
        for c in range(1, ws_app.max_column + 1):
            h = _clean_text(ws_app.cell(1, c).value)
            if h and h not in headers:
                headers[h] = c
        c_rid = headers.get("骑手ID") or headers.get("骑手id") or headers.get("人员ID")
        c_name = headers.get("骑手姓名") or headers.get("姓名")
        c_team = headers.get("团队名称") or headers.get("站点名称") or headers.get("站点")
        c_idcard = headers.get("身份证号") or headers.get("身份证号码") or headers.get("骑手身份证")
        for r in range(2, ws_app.max_row + 1):
            rid = _norm_rider_id(ws_app.cell(r, c_rid).value) if c_rid else ""
            rname = _norm_key_text(ws_app.cell(r, c_name).value) if c_name else ""
            team = _norm_key_text(ws_app.cell(r, c_team).value) if c_team else ""
            idc = _norm_id_card(ws_app.cell(r, c_idcard).value) if c_idcard else ""
            if rid:
                rider_ids.add(rid)
            if rname:
                names.add(rname)
            if idc:
                id_cards.add(idc)
                if rid and rid not in idcard_by_rid:
                    idcard_by_rid[rid] = idc
                if team and rname and (team, rname) not in idcard_by_team_name:
                    idcard_by_team_name[(team, rname)] = idc

    if "骑手支付绑定" in wb.sheetnames:
        ws_bind = wb["骑手支付绑定"]
        b_headers: dict[str, int] = {}
        for c in range(1, ws_bind.max_column + 1):
            h = _clean_text(ws_bind.cell(1, c).value)
            if h and h not in b_headers:
                b_headers[h] = c
        c_rid = b_headers.get("骑手ID") or b_headers.get("骑手id")
        c_name = b_headers.get("骑手姓名") or b_headers.get("姓名")
        c_team = b_headers.get("团队名称") or b_headers.get("站点名称") or b_headers.get("站点")
        c_idcard = b_headers.get("骑手身份证") or b_headers.get("身份证号") or b_headers.get("身份证号码")
        if c_idcard:
            for r in range(2, ws_bind.max_row + 1):
                idc = _norm_id_card(ws_bind.cell(r, c_idcard).value)
                if not idc:
                    continue
                rid = _norm_rider_id(ws_bind.cell(r, c_rid).value) if c_rid else ""
                rname = _norm_key_text(ws_bind.cell(r, c_name).value) if c_name else ""
                team = _norm_key_text(ws_bind.cell(r, c_team).value) if c_team else ""
                if rid and rid not in idcard_by_rid:
                    idcard_by_rid[rid] = idc
                if team and rname and (team, rname) not in idcard_by_team_name:
                    idcard_by_team_name[(team, rname)] = idc
                if rid and rid in rider_ids:
                    id_cards.add(idc)

    return {
        "rider_ids": rider_ids,
        "id_cards": id_cards,
        "names": names,
        "idcard_by_rid": idcard_by_rid,
        "idcard_by_team_name": idcard_by_team_name,
    }


def _resolve_sheet_font(ws, header_row: int = 3) -> tuple[str, float]:
    """读取配送所得表既有表头字体名与字号，默认微软雅黑 10 号。"""
    for c in range(1, min(ws.max_column, 60) + 1):
        cell = ws.cell(row=header_row, column=c)
        if _clean_text(cell.value) in ("实发费用（税后）", "实发费用(税后)", "团队名称"):
            if cell.font and cell.font.name:
                return str(cell.font.name), float(cell.font.size or 10)
    return "微软雅黑", 10.0


def ensure_archive_columns_on_sheet(ws, header_row: int = 3) -> dict[str, int]:
    """确保配送所得表表头行包含 4 个蓝橙员工档案列、移除冗余 2 列，并统一字体样式。"""
    # 若表头末尾存在需移除的冗余列（结算周期、兼职价格），从右往左删除
    anchor_col_pre = None
    for c in range(1, ws.max_column + 1):
        v = _clean_text(ws.cell(row=header_row, column=c).value)
        if v in ("实发费用（税后）", "实发费用(税后)"):
            anchor_col_pre = c
            break
    if anchor_col_pre is not None:
        for c in range(ws.max_column, anchor_col_pre, -1):
            v = _clean_text(ws.cell(row=header_row, column=c).value)
            if v in ARCHIVE_REMOVED_COLUMNS:
                ws.delete_cols(c, 1)

    font_name, font_size = _resolve_sheet_font(ws, header_row=header_row)
    fill = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
    header_font = Font(name=font_name, size=font_size, bold=True)
    align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    col_widths = {
        "入职日期": 13,
        "在职状态": 11,
        "招聘来源": 14,
        "骑手类型": 11,
    }

    headers: dict[str, int] = {}
    anchor_col = None
    for col_idx in range(1, ws.max_column + 1):
        val = _clean_text(ws.cell(row=header_row, column=col_idx).value)
        if val:
            if val not in headers:
                headers[val] = col_idx
            if val in ("实发费用（税后）", "实发费用(税后)"):
                anchor_col = col_idx

    missing = [name for name in ARCHIVE_EXTRA_COLUMNS if name not in headers]
    from openpyxl.utils import get_column_letter
    if missing:
        start_col = (anchor_col + 1) if anchor_col is not None else (ws.max_column + 1)
        if start_col <= ws.max_column and any(
            _clean_text(ws.cell(row=header_row, column=c).value)
            for c in range(start_col, ws.max_column + 1)
        ):
            start_col = ws.max_column + 1

        for offset, col_name in enumerate(missing):
            c_idx = start_col + offset
            ws.cell(row=header_row, column=c_idx, value=col_name)
            headers[col_name] = c_idx

    # 统一 4 个表头单元格字体、底色、边框与列宽
    for col_name in ARCHIVE_EXTRA_COLUMNS:
        c_idx = headers.get(col_name)
        if c_idx is None:
            continue
        cell = ws.cell(row=header_row, column=c_idx)
        cell.fill = fill
        cell.font = header_font
        cell.alignment = align
        cell.border = border
        ws.column_dimensions[get_column_letter(c_idx)].width = col_widths.get(col_name, 12)

    return {name: headers[name] for name in ARCHIVE_EXTRA_COLUMNS if name in headers}


def enrich_delivery_sheet_with_archive(
    ws,
    source_folder: str | Path,
    log: Callable[[str, str], None],
    header_row: int = 3,
    data_start_row: int = 4,
    roster: dict[str, Any] | None = None,
) -> int:
    """用蓝橙员工档案填充配送所得表新增 4 列：优先身份证号，其次骑手ID，再次站点名称+骑手姓名。"""
    target_cols = ensure_archive_columns_on_sheet(ws, header_row=header_row)
    archive_files = _find_source_files(source_folder, ("蓝橙员工档案", "员工档案"))
    if not archive_files:
        archive_files = _find_source_files(source_folder, ("骑手档案",))
    if not archive_files:
        log("未找到蓝橙员工档案源文件，配送所得表新增 4 列保持空白", "INFO")
        return 0

    frames = []
    for path in archive_files:
        try:
            df = _read_table_file(path)
            if df is not None and not df.empty:
                frames.append(df)
        except Exception as exc:
            log(f"读取蓝橙员工档案 [{path.name}] 失败: {exc}", "WARN")
    if not frames:
        return 0

    arc = pd.concat(frames, ignore_index=True)
    cols = [str(c or "").strip() for c in arc.columns]
    arc.columns = cols

    col_idcard = _find_exact_col(cols, ("身份证号", "身份证号码", "骑手身份证", "身份证"))
    col_rid = _find_exact_col(cols, ("骑手ID", "骑手id", "人员ID", "配送员ID"))
    col_station = _find_exact_col(cols, ("站点名称", "站点", "团队名称"))
    col_name = _find_exact_col(cols, ("姓名", "骑手姓名", "真实姓名"))

    src_col_map: dict[str, str | None] = {
        field: _find_exact_col(cols, aliases)
        for field, aliases in ARCHIVE_COL_ALIASES.items()
    }

    by_idcard: dict[str, dict[str, Any]] = {}
    by_rid: dict[str, dict[str, Any]] = {}
    by_station_name: dict[tuple[str, str], dict[str, Any]] = {}

    for row in arc.to_dict("records"):
        record: dict[str, Any] = {}
        for field, src_col in src_col_map.items():
            if not src_col:
                record[field] = ""
                continue
            raw_v = row.get(src_col)
            record[field] = _format_cell_date(raw_v) if field == "入职日期" else _clean_text(raw_v)

        id_card = _norm_id_card(row.get(col_idcard)) if col_idcard else ""
        rid = _norm_rider_id(row.get(col_rid)) if col_rid else ""
        station = _norm_key_text(row.get(col_station)) if col_station else ""
        rname = _norm_key_text(row.get(col_name)) if col_name else ""

        if id_card and id_card not in by_idcard:
            by_idcard[id_card] = record
        if rid and rid not in by_rid:
            by_rid[rid] = record
        if station and rname and (station, rname) not in by_station_name:
            by_station_name[(station, rname)] = record

    # 定位配送所得表匹配键列：同名列保留首次出现（C/D 静态值列），避免被 AO/AP 公式列覆盖
    sheet_headers: dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        h = _clean_text(ws.cell(row=header_row, column=c).value)
        if h and h not in sheet_headers:
            sheet_headers[h] = c

    ws_idcard_col = (
        sheet_headers.get("收款人身份证号码")
        or sheet_headers.get("收款人身份证")
        or sheet_headers.get("骑手身份证")
        or sheet_headers.get("身份证号")
        or sheet_headers.get("身份证号码")
    )
    ws_rid_col = sheet_headers.get("骑手ID") or 3
    ws_team_col = sheet_headers.get("团队名称") or 2
    ws_name_col = sheet_headers.get("骑手姓名") or 4

    idcard_by_rid = (roster or {}).get("idcard_by_rid") or {}
    idcard_by_team_name = (roster or {}).get("idcard_by_team_name") or {}

    font_name, font_size = _resolve_sheet_font(ws, header_row=header_row)
    thin = Side(style="thin", color="000000")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    cell_align = Alignment(horizontal="center", vertical="center")
    cell_font = Font(name=font_name, size=font_size, bold=False)

    matched_rows = 0
    total_rows = 0
    for r_idx in range(data_start_row, ws.max_row + 1):
        rid_val = _norm_rider_id(ws.cell(row=r_idx, column=ws_rid_col).value)
        team_val = _norm_key_text(ws.cell(row=r_idx, column=ws_team_col).value)
        name_val = _norm_key_text(ws.cell(row=r_idx, column=ws_name_col).value)
        if not rid_val and not name_val:
            continue
        total_rows += 1
        idcard_val = _norm_id_card(ws.cell(row=r_idx, column=ws_idcard_col).value) if ws_idcard_col else ""
        if not idcard_val and rid_val:
            idcard_val = idcard_by_rid.get(rid_val, "")
        if not idcard_val and team_val and name_val:
            idcard_val = idcard_by_team_name.get((team_val, name_val), "")

        hit = None
        if idcard_val and idcard_val in by_idcard:
            hit = by_idcard[idcard_val]
        elif rid_val and rid_val in by_rid:
            hit = by_rid[rid_val]
        elif team_val and name_val and (team_val, name_val) in by_station_name:
            hit = by_station_name[(team_val, name_val)]

        if hit is not None:
            matched_rows += 1
        for field, c_idx in target_cols.items():
            val = hit.get(field, "") if hit is not None else ""
            cell = ws.cell(row=r_idx, column=c_idx, value=val if val != "" else None)
            cell.border = cell_border
            cell.alignment = cell_align
            cell.font = cell_font

    log(f"-> 蓝橙员工档案已匹配填充配送所得表新增 4 列，命中 {matched_rows}/{total_rows} 行", "INFO")
    return matched_rows


def _row_matches_roster(
    row_dict: dict[str, Any],
    roster: dict[str, Any],
    id_col: str | None,
    idcard_col: str | None,
    name_col: str | None,
) -> bool:
    rider_ids: set[str] = roster.get("rider_ids") or set()
    id_cards: set[str] = roster.get("id_cards") or set()
    names: set[str] = roster.get("names") or set()

    if id_col:
        rid = _norm_rider_id(row_dict.get(id_col))
        if rid and rid in rider_ids:
            return True
        # 有 ID 列且申请名单有骑手 ID 时严格按 ID 匹配，不做宽松姓名回退
        if rider_ids:
            return False
    if idcard_col and id_cards:
        idc = _norm_id_card(row_dict.get(idcard_col))
        if idc and idc in id_cards:
            return True
        return False
    if name_col and names:
        nm = _norm_key_text(row_dict.get(name_col))
        return bool(nm and nm in names)
    return False


def filter_worksheet_by_roster(
    wb,
    sheet_name: str,
    roster: dict[str, Any] | None,
    id_col_candidates: tuple[str, ...],
    log: Callable[[str, str], None],
) -> tuple[int, int]:
    """按申请名单过滤已写入工作簿的子表（第 1 行为表头），返回 (原行数, 过滤后行数)。"""
    if not roster or sheet_name not in wb.sheetnames:
        return 0, 0
    if not (roster.get("rider_ids") or roster.get("id_cards") or roster.get("names")):
        return 0, 0

    ws = wb[sheet_name]
    if ws.max_row <= 1:
        return 0, 0

    max_col = ws.max_column
    headers = [_clean_text(ws.cell(1, c).value) for c in range(1, max_col + 1)]
    if not any(headers):
        return 0, 0

    id_col = _find_exact_col(headers, id_col_candidates)
    idcard_col = _find_exact_col(headers, ("骑手身份证", "身份证号", "身份证号码", "身份证"))
    name_col = _find_exact_col(headers, ("骑手姓名", "新人姓名", "姓名"))
    if not (id_col or idcard_col or name_col):
        return ws.max_row - 1, ws.max_row - 1

    id_idx = headers.index(id_col) if id_col else None
    idcard_idx = headers.index(idcard_col) if idcard_col else None
    name_idx = headers.index(name_col) if name_col else None

    rider_ids: set[str] = roster.get("rider_ids") or set()
    id_cards: set[str] = roster.get("id_cards") or set()
    names: set[str] = roster.get("names") or set()

    kept_rows: list[list[Any]] = []
    total_before = 0
    for row_vals in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=max_col, values_only=True):
        if not any(v is not None and str(v).strip() != "" for v in row_vals):
            continue
        total_before += 1
        matched = False
        if id_idx is not None and rider_ids:
            rid = _norm_rider_id(row_vals[id_idx])
            matched = bool(rid and rid in rider_ids)
        elif idcard_idx is not None and id_cards:
            idc = _norm_id_card(row_vals[idcard_idx])
            matched = bool(idc and idc in id_cards)
        elif name_idx is not None and names:
            nm = _norm_key_text(row_vals[name_idx])
            matched = bool(nm and nm in names)
        if matched:
            kept_rows.append(list(row_vals))

    # 删除第 2 行及之后旧数据并回写过滤后的行，保留第 1 行表头及样式
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row - 1)
    for row_vals in kept_rows:
        ws.append(row_vals)

    log(f"-> 子表【{sheet_name}】已按申请名单过滤：{total_before} → {len(kept_rows)} 行", "INFO")
    return total_before, len(kept_rows)


def write_filtered_extra_sheet(
    wb,
    sheet_name: str,
    source_folder: str | Path,
    filename_keywords: tuple[str, ...],
    target_month: str,
    date_col_candidates: tuple[str, ...],
    log: Callable[[str, str], None],
    roster: dict[str, Any] | None = None,
    id_col_candidates: tuple[str, ...] = ("骑手ID", "骑手id", "人员ID"),
) -> int:
    """读取源文件并筛选『核算月份及之后 + 申请名单』的数据，写入独立子表（第 1 行直接写表头，无空白行）。"""
    files = _find_source_files(source_folder, filename_keywords)
    if not files:
        return 0

    frames = []
    for path in files:
        try:
            df = _read_table_file(path)
            if df is not None and not df.empty:
                frames.append(df)
        except Exception as exc:
            log(f"读取【{sheet_name}】源文件 [{path.name}] 失败: {exc}", "WARN")
    if not frames:
        return 0

    merged = pd.concat(frames, ignore_index=True)
    headers = [str(c or "").strip() for c in merged.columns]
    merged.columns = headers

    target_ym = str(target_month or "").strip()[:7]
    date_col = _find_exact_col(headers, date_col_candidates)
    total_before = len(merged)
    if target_ym and re.fullmatch(r"\d{4}-\d{2}", target_ym) and date_col:
        mask = merged[date_col].map(lambda v: (_extract_year_month(v) >= target_ym) if _extract_year_month(v) else False)
        merged = merged.loc[mask].copy()

    after_month = len(merged)
    if roster and (roster.get("rider_ids") or roster.get("id_cards") or roster.get("names")):
        id_col = _find_exact_col(headers, id_col_candidates)
        idcard_col = _find_exact_col(headers, ("身份证号", "身份证号码", "骑手身份证", "身份证"))
        name_col = _find_exact_col(headers, ("新人姓名", "骑手姓名", "姓名"))
        if id_col or idcard_col or name_col:
            records = merged.to_dict("records")
            keep_flags = [_row_matches_roster(rec, roster, id_col, idcard_col, name_col) for rec in records]
            merged = merged.loc[keep_flags].copy()

    if sheet_name in wb.sheetnames:
        del wb[sheet_name]
    ws = wb.create_sheet(title=sheet_name)
    ws.append(headers)

    written = 0
    for row_vals in merged.values.tolist():
        out = []
        for v in row_vals:
            if v is None or (isinstance(v, float) and pd.isna(v)):
                out.append(None)
            elif isinstance(v, dt.datetime):
                out.append(v.strftime("%Y-%m-%d %H:%M:%S"))
            elif isinstance(v, dt.date):
                out.append(v.strftime("%Y-%m-%d"))
            else:
                out.append(v)
        ws.append(out)
        written += 1

    notes = []
    if target_ym and date_col:
        notes.append(f"{target_ym}及之后 {after_month}/{total_before} 行")
    if roster:
        notes.append(f"申请名单过滤后 {written} 行")
    suffix = f"（{'，'.join(notes)}）" if notes else ""
    log(f"-> 已写入【{sheet_name}】子表：共 {written} 行{suffix}", "SUCCESS")
    return written


def build_base_delivery_fee_matrix(df_pivot: pd.DataFrame) -> dict[str, Any]:
    """将基础配送费透视表转为 JSON 结构供批次详情子页展示。"""
    columns = [str(c) for c in df_pivot.columns]
    rows = []
    for row_vals in df_pivot.values.tolist():
        formatted = []
        for idx, v in enumerate(row_vals):
            if v is None or (isinstance(v, float) and pd.isna(v)):
                formatted.append(None)
            elif idx == 0:
                formatted.append(str(v).strip())
            elif isinstance(v, (int, float)):
                formatted.append(round(float(v), 2))
            else:
                formatted.append(str(v).strip())
        rows.append(formatted)
    return {"columns": columns, "rows": rows}


def format_target_extra_sheets(wb) -> None:
    """统一 5 个目标子表（风神账单、骑手详情、骑手支付绑定、线上拉新、骑手兼全职变更）的字体、居中排版、边框、行高与列宽。"""
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill(start_color="F8CBAD", end_color="F8CBAD", fill_type="solid")
    header_font = Font(name="微软雅黑", size=10, bold=True, color="000000")
    data_font = Font(name="微软雅黑", size=10, bold=False, color="000000")
    center_align = Alignment(horizontal="center", vertical="center")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin = Side(style="thin", color="D9D9D9")
    header_thin = Side(style="thin", color="BFBFBF")
    data_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_border = Border(left=header_thin, right=header_thin, top=header_thin, bottom=header_thin)

    for name in TARGET_ORDERED_SHEETS:
        if name not in wb.sheetnames:
            continue
        ws = wb[name]
        max_row = ws.max_row
        max_col = ws.max_column
        if max_row < 1 or max_col < 1:
            continue

        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 24
        for r_idx in range(2, max_row + 1):
            ws.row_dimensions[r_idx].height = 20

        col_max_lens = [0.0] * max_col
        scan_limit = min(max_row, 500)

        for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col), start=1):
            is_header = r_idx == 1
            for c_idx, cell in enumerate(row):
                cell.font = header_font if is_header else data_font
                cell.alignment = header_align if is_header else center_align
                cell.border = header_border if is_header else data_border
                if is_header:
                    cell.fill = header_fill
                val = cell.value
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 1e10:
                    cell.number_format = "0"
                if r_idx <= scan_limit and val is not None:
                    text = str(val)
                    for line in text.split("\n"):
                        length = sum(2.15 if ord(ch) > 255 else 1.1 for ch in line)
                        if length > col_max_lens[c_idx]:
                            col_max_lens[c_idx] = length

        for c_idx, max_len in enumerate(col_max_lens, start=1):
            width = min(max(max_len + 3.0, 10.0), 48.0)
            ws.column_dimensions[get_column_letter(c_idx)].width = round(width, 1)


def reorder_payroll_sheets(wb) -> None:
    """移除核算资料说明/基础配送费子表，将 5 个目标子表按约定顺序统一排列并统一排版。"""
    for name in REMOVED_SHEETS:
        if name in wb.sheetnames:
            del wb[name]

    present_ordered = [name for name in TARGET_ORDERED_SHEETS if name in wb.sheetnames]
    if present_ordered:
        tail_markers = {"剔除源头", "物资扣款"}
        sheets = wb._sheets
        front = [ws for ws in sheets if ws.title not in present_ordered and ws.title not in tail_markers]
        ordered = [wb[name] for name in present_ordered]
        tail = [ws for ws in sheets if ws.title in tail_markers and ws.title not in present_ordered]
        wb._sheets = front + ordered + tail

    format_target_extra_sheets(wb)


def build_roster_check_details(wb, extra_detail_index: dict[tuple[str, str], set[str]] | None = None) -> list[list[str]]:
    """核对申请名单与配送所得表差异（缺失人员：骑手ID错误 vs 周期内无单量）。

    必须在『骑手详情』按申请名单过滤之前调用（或传入预构建的 extra_detail_index），
    以便用全量骑手数据按「团队名称 + 骑手姓名」精确反查正确骑手ID。
    返回 5 列：[团队名称, 申请骑手ID, 骑手姓名, 正确骑手ID, 核对结果]
    """
    if "申请名单" not in wb.sheetnames:
        return []
    delivery_sheet_name = next((n for n in ("配送所得表", "配送费明细") if n in wb.sheetnames), None)
    if not delivery_sheet_name:
        return []

    # 1. 提取申请名单（去重保留首次顺序）
    ws_app = wb["申请名单"]
    app_headers: dict[str, int] = {}
    for c in range(1, ws_app.max_column + 1):
        h = _clean_text(ws_app.cell(1, c).value)
        if h and h not in app_headers:
            app_headers[h] = c
    c_app_rid = next((app_headers[k] for k in ("骑手ID", "骑手id", "人员ID", "配送员ID") if k in app_headers), None)
    if not c_app_rid:
        return []
    c_app_team = next((app_headers[k] for k in ("团队名称", "站点名称", "团队") if k in app_headers), None)
    c_app_name = next((app_headers[k] for k in ("骑手姓名", "姓名") if k in app_headers), None)

    applicants: list[tuple[str, str, str]] = []
    seen_app: set[tuple[str, str, str]] = set()
    for r in range(2, ws_app.max_row + 1):
        rid = _norm_rider_id(ws_app.cell(r, c_app_rid).value)
        team = _clean_text(ws_app.cell(r, c_app_team).value) if c_app_team else ""
        name = _clean_text(ws_app.cell(r, c_app_name).value) if c_app_name else ""
        if not rid and not name:
            continue
        key = (team, rid, name)
        if key in seen_app:
            continue
        seen_app.add(key)
        applicants.append(key)

    # 2. 提取配送所得表中核算周期内实际有单骑手ID集合
    ws_del = wb[delivery_sheet_name]
    del_headers: dict[str, int] = {}
    for c in range(1, ws_del.max_column + 1):
        h = _clean_text(ws_del.cell(3, c).value)
        if h and h not in del_headers:
            del_headers[h] = c
    c_del_rid = del_headers.get("骑手ID") or del_headers.get("骑手id") or 3
    active_ids: set[str] = set()
    for r in range(4, ws_del.max_row + 1):
        rid = _norm_rider_id(ws_del.cell(r, c_del_rid).value)
        if rid:
            active_ids.add(rid)

    # 3. 从未过滤的『骑手详情 / 骑手档案 / 日维度单量』及预构建索引按「团队名称 + 骑手姓名」建立精确 ID 索引
    detail_index: dict[tuple[str, str], set[str]] = {}
    if extra_detail_index:
        for _k, _ids in extra_detail_index.items():
            detail_index.setdefault(_k, set()).update(_ids)
    for det_sheet_name in ("骑手详情", "骑手档案", "日维度单量"):
        if det_sheet_name not in wb.sheetnames:
            continue
        ws_det = wb[det_sheet_name]
        det_headers: dict[str, int] = {}
        for c in range(1, ws_det.max_column + 1):
            h = _clean_text(ws_det.cell(1, c).value)
            if h and h not in det_headers:
                det_headers[h] = c
        c_det_team = next((det_headers[k] for k in ("团队名称", "站点名称", "骑手所属站点名称", "配送站名称", "团队") if k in det_headers), None)
        c_det_name = next((det_headers[k] for k in ("骑手姓名", "姓名", "配送员姓名") if k in det_headers), None)
        c_det_rid = next((det_headers[k] for k in ("骑手ID", "骑手id", "人员ID", "配送员ID") if k in det_headers), None)
        if c_det_team and c_det_name and c_det_rid:
            max_col = max(c_det_team, c_det_name, c_det_rid)
            for row in ws_det.iter_rows(min_row=2, max_col=max_col, values_only=True):
                d_team = _clean_text(row[c_det_team - 1])
                d_name = _clean_text(row[c_det_name - 1])
                d_rid = _norm_rider_id(row[c_det_rid - 1])
                if d_team and d_name and d_rid:
                    detail_index.setdefault((d_team, d_name), set()).add(d_rid)

    # 4. 逐人比对缺失原因
    results: list[list[str]] = []
    for team, rid, name in applicants:
        if rid and rid in active_ids:
            continue
        matched_ids = detail_index.get((team, name), set()) if (team and name) else set()
        other_ids = sorted(x for x in matched_ids if x != rid)
        if other_ids and (not rid or rid not in matched_ids):
            results.append([team, rid or "—", name, "、".join(other_ids), "骑手ID错误"])
        else:
            results.append([team, rid or "—", name, "—", "周期内无单量"])
    return results
