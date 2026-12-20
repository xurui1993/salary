"""One-time Phase 2 standardization for all 11 full-time payroll templates.

1. Backs up all original templates to `system_templates/fulltime/_backup_pre_phase2/`.
2. Standardizes sheet names across all 11 cities (no hardcoded dates, no trailing spaces):
   - rider_monthly     -> 风神骑手账单
   - payment_binding   -> 骑手支付绑定
   - rider_detail_next -> 骑手详情
   - rider_detail_curr -> 有效出勤天
   - problem           -> 问题单
   - penalty           -> 违规索赔
   - invitation_records-> 线上内推
   - material_rental   -> 物资
   - bill_adjustment   -> 骑手账单调整明细
   - delivery_income   -> 配送所得表
   - basic_commission  -> 基本提成
   - all_subsidies     -> 所有补贴
   - all_deductions    -> 所有扣款
   - safety_fund       -> 安全基金 (台州 retains 安全基金&非蜂卡)
3. Rewrites ALL cross-sheet formula references across every sheet in each workbook to match new names.
4. Decouples Tianjin's 740k-row `配送单` sheet from the template (formulas already replaced by backend metrics).
5. Fixes Sanya `配送所得表!出勤天` formula to reference `有效出勤天` instead of 5,745-row `全城送订单`.
6. Adds standardized `是否异常` and `蓝橙离职流程备注` columns to `配送所得表` on all 11 templates.
7. Sanitizes openpyxl broken comments/VML, stale sheetView selections, and single-cell CSE array tags.
"""
from __future__ import annotations

from copy import copy
from pathlib import Path
import re
import shutil
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.formula import ArrayFormula

from fulltime_fast_writer import _is_broken_comment_member, _sanitize_xml_member
from fulltime_template_spec import inspect_fulltime_template

TPL_DIR = ROOT / "system_templates" / "fulltime"
BACKUP_DIR = TPL_DIR / "_backup_pre_phase2"

CANONICAL_SOURCE_NAMES = {
    "rider_monthly": "风神骑手账单",
    "payment_binding": "骑手支付绑定",
    "rider_detail_next": "骑手详情",
    "rider_detail_curr": "有效出勤天",
    "problem": "问题单",
    "penalty": "违规索赔",
    "invitation_records": "线上内推",
    "material_rental": "物资",
    "attendance_detail": "骑手考勤",
    "all_city_send_orders": "全城送订单",
}

CANONICAL_SUMMARY_NAMES = {
    "bill_adjustment": "骑手账单调整明细",
    "delivery_income": "配送所得表",
    "basic_commission": "基本提成",
    "all_subsidies": "所有补贴",
    "all_deductions": "所有扣款",
    "safety_fund": "安全基金",
}


def rewrite_formula_sheet_refs(formula: str, rename_map: dict[str, str]) -> str:
    """Safely rewrite sheet references in an Excel formula according to `rename_map`."""
    if not formula or not rename_map:
        return formula
    out = formula
    # Sort longest old names first to avoid partial prefix replacements
    for old_name in sorted(rename_map.keys(), key=len, reverse=True):
        new_name = rename_map[old_name]
        if old_name == new_name:
            continue
        esc_old = re.escape(old_name)
        # 1) Quoted reference: 'old_name'! -> new_name! (or 'new_name'! if special chars)
        need_quote = bool(re.search(r"[\s\-\+\&\(\)（）\.]", new_name))
        new_ref = f"'{new_name}'!" if need_quote else f"{new_name}!"
        out = re.sub(rf"'{esc_old}'!", new_ref, out)
        # 2) Unquoted reference preceded by non-word / start / operator
        out = re.sub(rf"(?<![\w\u4e00-\u9fff']){esc_old}!", new_ref, out)
    return out


def _sanitize_saved_xlsx(path: Path) -> None:
    tmp = path.with_suffix(".clean.xlsx")
    with zipfile.ZipFile(path, "r") as zin, zipfile.ZipFile(
        tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as zout:
        for info in zin.infolist():
            if _is_broken_comment_member(info.filename):
                continue
            data = zin.read(info.filename)
            if info.filename == "[Content_Types].xml" or info.filename.startswith("xl/worksheets/"):
                data = _sanitize_xml_member(info.filename, data)
            zout.writestr(info, data)
    tmp.replace(path)


def _ensure_delivery_income_abnormal_columns(ws, header_row: int, data_start_row: int) -> list[str]:
    """Ensure `是否异常` and `蓝橙离职流程备注` exist on `配送所得表`."""
    existing = [str(ws.cell(header_row, c).value or "").strip() for c in range(1, ws.max_column + 1)]
    added: list[str] = []
    # Find last non-empty header column
    last_col = 1
    for idx, h in enumerate(existing, 1):
        if h:
            last_col = idx
    ref_hdr_cell = ws.cell(header_row, last_col)
    ref_data_cell = ws.cell(data_start_row, last_col)

    for col_title, width in (("是否异常", 22.0), ("蓝橙离职流程备注", 42.0)):
        if any(h == col_title for h in existing):
            continue
        last_col += 1
        h_cell = ws.cell(header_row, last_col, value=col_title)
        h_cell._style = copy(ref_hdr_cell._style)
        d_cell = ws.cell(data_start_row, last_col, value=None)
        d_cell._style = copy(ref_data_cell._style)
        ws.column_dimensions[get_column_letter(last_col)].width = width
        existing.append(col_title)
        added.append(col_title)
    return added


def standardize_one_template(tpl_path: Path) -> None:
    city = tpl_path.name.replace("-全职template.xlsx", "").strip()
    spec = inspect_fulltime_template(tpl_path, city=city)

    # Backup original once
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup_path = BACKUP_DIR / tpl_path.name
    if not backup_path.exists():
        shutil.copy2(tpl_path, backup_path)

    wb = openpyxl.load_workbook(tpl_path)
    rename_map: dict[str, str] = {}

    # 1. Build rename map for source & summary sheets
    for s in spec.source_sheets:
        if s.name not in wb.sheetnames:
            continue
        if s.role == "delivery_fee":
            # 韶关 keeps 考核配送明细 (distance subset); 天津 will decouple 配送单 below
            target = "考核配送明细" if city == "韶关" else s.name
        else:
            target = CANONICAL_SOURCE_NAMES.get(s.role, s.name)
        if target != s.name and target not in wb.sheetnames:
            rename_map[s.name] = target

    for s in spec.summary_sheets:
        if s.name not in wb.sheetnames:
            continue
        if s.role == "safety_fund" and city == "台州":
            continue
        target = CANONICAL_SUMMARY_NAMES.get(s.role, s.name)
        if target != s.name and target not in wb.sheetnames:
            rename_map[s.name] = target

    # 2. Apply sheet renames
    for old_name, new_name in rename_map.items():
        wb[old_name].title = new_name

    # 3. Decouple 天津 740k-row `配送单` sheet if no summary formula strictly depends on it
    removed_sheets: list[str] = []
    if city == "天津" and "配送单" in wb.sheetnames:
        # Check if any non-配送单 sheet references 配送单!
        refs_deliv = 0
        for sn in wb.sheetnames:
            if sn == "配送单":
                continue
            ws_chk = wb[sn]
            for row in ws_chk.iter_rows(values_only=True):
                for val in row:
                    txt = val.text if isinstance(val, ArrayFormula) else (val if isinstance(val, str) else "")
                    if txt.startswith("=") and "配送单!" in txt:
                        refs_deliv += 1
        if refs_deliv == 0:
            del wb["配送单"]
            removed_sheets.append("配送单")

    # 4. Rewrite all cross-sheet formula references across every sheet + fix Sanya 出勤天 formula
    rewritten_cells = 0
    for sn in wb.sheetnames:
        ws = wb[sn]
        if ws.sheet_view is not None:
            ws.sheet_view.selection = []
        for row in ws.iter_rows():
            for cell in row:
                val = cell.value
                if isinstance(val, ArrayFormula):
                    new_t = rewrite_formula_sheet_refs(val.text, rename_map)
                    if city == "三亚" and sn == "配送所得表" and "全城送订单!A:A" in new_t and "UNIQUE" in new_t:
                        new_t = f'=COUNTIFS(有效出勤天!$B:$B,$C{cell.row},有效出勤天!$E:$E,">0")'
                    # Convert single-cell ArrayFormula to standard formula string to prevent 1M-row CSE scans
                    if ":" not in str(val.ref or ""):
                        cell.value = new_t
                        rewritten_cells += 1
                    elif new_t != val.text:
                        cell.value = ArrayFormula(val.ref, new_t)
                        rewritten_cells += 1
                elif isinstance(val, str) and val.startswith("="):
                    new_t = rewrite_formula_sheet_refs(val, rename_map)
                    if city == "三亚" and sn == "配送所得表" and "全城送订单!A:A" in new_t and "UNIQUE" in new_t:
                        new_t = f'=COUNTIFS(有效出勤天!$B:$B,$C{cell.row},有效出勤天!$E:$E,">0")'
                    if new_t != val:
                        cell.value = new_t
                        rewritten_cells += 1

    # 5. Add `是否异常` and `蓝橙离职流程备注` to `配送所得表`
    added_cols: list[str] = []
    deliv_inc_spec = next((s for s in spec.summary_sheets if s.role == "delivery_income"), None)
    if deliv_inc_spec is not None:
        target_sn = rename_map.get(deliv_inc_spec.name, deliv_inc_spec.name)
        if target_sn in wb.sheetnames:
            added_cols = _ensure_delivery_income_abnormal_columns(
                wb[target_sn], deliv_inc_spec.header_row, deliv_inc_spec.data_start_row
            )

    wb.save(tpl_path)
    wb.close()
    _sanitize_saved_xlsx(tpl_path)
    print(
        f"[{city}] renamed={rename_map} removed={removed_sheets} "
        f"rewritten_formulas={rewritten_cells} added_cols={added_cols}",
        flush=True,
    )


def main() -> None:
    for tpl in sorted(TPL_DIR.glob("*-全职template.xlsx")):
        standardize_one_template(tpl)
    print("ALL_11_TEMPLATES_STANDARDIZED", flush=True)


if __name__ == "__main__":
    main()
