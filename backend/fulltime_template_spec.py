"""Full-time payroll Excel template inspector & sheet-role matcher.

Detects which sheets in a city's full-time payroll template are:
1) Source data sheets (filled from Fengshen / Lanorange downloads)
2) Formula summary sheets (filled with full-staff skeleton + translated formulas)
3) Manual offline helper sheets (preserved intact)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import threading
from typing import Any
import warnings

import openpyxl
from openpyxl.worksheet.formula import ArrayFormula

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

_SPEC_MEM_CACHE: dict[tuple[str, int, int], "FulltimeTemplateSpec"] = {}
_SPEC_CACHE_LOCK = threading.Lock()
_SPEC_DISK_CACHE = Path(__file__).resolve().parent / ".local_downloads" / "fulltime_template_spec_cache.json"


# 底表语义角色 -> 所需后台平台数据源 key 列表
ROLE_TO_DATASETS: dict[str, list[str]] = {
    "rider_monthly": ["rider_monthly"],
    "delivery_fee": ["delivery_fee", "fraud"],
    "all_city_send_orders": ["delivery_fee", "fraud", "delivery_waybill"],
    "walmart_subsidy": ["delivery_fee", "fraud"],
    "dapeng_merchant_subsidy": ["delivery_fee", "fraud"],
    "dongguan_rtmart_reward": ["delivery_fee", "fraud"],
    "tianjin_distance_subsidy": ["delivery_fee", "fraud"],
    "separation_price_diff": ["delivery_fee"],
    "penalty": ["penalty"],
    "problem": ["problem"],
    "rider_detail_curr": ["rider_detail"],
    "rtmart_attendance": ["rider_detail"],
    "newcomer_rider_detail": ["rider_detail"],
    "dongguan_rider_stats": ["rider_detail"],
    "rider_detail_next": ["rider_detail_next"],
    "attendance_detail": ["attendance_detail"],
    "payment_binding": ["payment_binding"],
    "invitation_records": ["invitation_records"],
    "parttime_paid": [],
    "material_rental": [],
}

ROLE_LABELS: dict[str, str] = {
    "rider_monthly": "风神账单（月度UB）",
    "delivery_fee": "配送费 + 欺诈单",
    "all_city_send_orders": "全城送订单（配送费筛选 + 运单距离）",
    "walmart_subsidy": "沃尔玛补贴（配送单筛选）",
    "dapeng_merchant_subsidy": "大鹏较场尾南澳商家补贴（大鹏站全量待筛）",
    "dongguan_rtmart_reward": "大润发奖励（大润发站配送单 + 运单距离）",
    "tianjin_distance_subsidy": "距离补贴（线下）（≥5km 非大润发订单）",
    "separation_price_diff": "取送分离差价（配送单基础配送费聚合）",
    "penalty": "违规扣款",
    "problem": "问题单",
    "rider_detail_curr": "当月骑手详情 / 有效出勤天",
    "rtmart_attendance": "大润发有效出勤（当月骑手详情筛选）",
    "newcomer_rider_detail": "新人奖骑手详情（当月骑手详情自动填充）",
    "dongguan_rider_stats": "骑手详情统计（当月骑手明细区间汇总）",
    "rider_detail_next": "次月骑手详情",
    "attendance_detail": "骑手出勤",
    "payment_binding": "支付绑定",
    "invitation_records": "线上拉新",
    "parttime_paid": "兼职已发（自动联动本系统兼职成品表）",
    "material_rental": "物资租用登记",
}

SUMMARY_ROLES = (
    ("basic_commission", ("基本提成",)),
    ("all_subsidies", ("所有补贴",)),
    ("all_deductions", ("所有扣款",)),
    ("safety_fund", ("安全基金",)),
    ("delivery_income", ("配送所得",)),
    ("bill_adjustment", ("调账明细", "账单调整", "调整明细")),
    ("external_order_reward", ("外单奖励明细",)),
)

TWO_ROW_HEADER_KEYWORDS = ("配送所得", "所有扣款", "账单调整", "调账明细", "调整明细")
RULE_SHEET_KEYWORDS = ("阶梯", "签字版", "分摊表", "分析")

_MONTH_PREFIX_RE = re.compile(r"^(\d{1,2})月")


@dataclass
class SheetSpec:
    name: str
    kind: str  # 'source' | 'summary' | 'rule' | 'manual'
    role: str  # e.g. 'rider_monthly', 'basic_commission', ''
    header_row: int = 1
    data_start_row: int = 2
    headers: list[str] = field(default_factory=list)
    formula_cols: dict[int, str] = field(default_factory=dict)  # 1-based col -> formula str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "role": self.role,
            "role_label": ROLE_LABELS.get(self.role, self.role),
            "header_row": self.header_row,
            "data_start_row": self.data_start_row,
            "headers_count": len([h for h in self.headers if h]),
            "formula_col_count": len(self.formula_cols),
        }


@dataclass
class FulltimeTemplateSpec:
    path: str
    city: str
    sheet_count: int
    source_sheets: list[SheetSpec]
    summary_sheets: list[SheetSpec]
    manual_sheets: list[str]
    required_datasets: list[str]
    uses_all_city_send: bool

    def source_by_role(self, role: str) -> SheetSpec | None:
        for s in self.source_sheets:
            if s.role == role:
                return s
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "city": self.city,
            "sheet_count": self.sheet_count,
            "uses_all_city_send": self.uses_all_city_send,
            "required_datasets": self.required_datasets,
            "source_sheets": [s.to_dict() for s in self.source_sheets],
            "summary_sheets": [s.to_dict() for s in self.summary_sheets],
            "manual_sheets": self.manual_sheets,
        }


def _classify_source_role(sheet_name: str, all_names: list[str]) -> str:
    clean = sheet_name.strip()
    if clean == "风神骑手账单" or re.fullmatch(r"风神骑手账单\d{4}", clean) or "风神账单" in clean or "风神骑手账单" in clean or "骑手风神账单" in clean:
        return "rider_monthly"
    if clean == "全城送订单" or "全城送订单" in clean:
        return "all_city_send_orders"
    if clean in ("配送单", "考核配送明细"):
        return "delivery_fee"
    if clean == "沃尔玛补贴":
        return "walmart_subsidy"
    if clean == "大鹏较场尾南澳商家补贴":
        return "dapeng_merchant_subsidy"
    if clean == "大润发奖励":
        return "dongguan_rtmart_reward"
    if clean in ("距离补贴（线下）", "距离补贴(线下)"):
        return "tianjin_distance_subsidy"
    if clean == "取送分离差价":
        return "separation_price_diff"
    if clean.startswith("违规索赔"):
        return "penalty"
    if clean == "问题单":
        return "problem"
    if clean == "有效出勤天":
        return "rider_detail_curr"
    if clean == "大润发有效出勤":
        return "rtmart_attendance"
    if clean == "新人奖骑手详情":
        return "newcomer_rider_detail"
    if clean == "骑手详情统计":
        return "dongguan_rider_stats"
    if "兼职已发" in clean:
        return "parttime_paid"
    if (
        clean in ("骑手详情", "次月骑手详情", "最新跑单详情", "最新出勤", "最新跑单")
        or re.fullmatch(r"骑手详情\d{4}", clean)
    ):
        return "rider_detail_next"
    if "骑手详情" in clean:
        # 区分当月骑手详情 vs 次月骑手详情（例如 11月骑手详情 vs 12月骑手详情 / 次月骑手详情）
        if "鞋都" in clean or "新人奖" in clean or "统计" in clean:
            return ""
        has_explicit_next = any(
            n.strip() in ("次月骑手详情", "最新跑单详情", "最新出勤", "最新跑单")
            for n in all_names
        )
        detail_sheets = [
            n.strip() for n in all_names
            if "骑手详情" in n
            and n.strip() != "次月骑手详情"
            and not any(k in n for k in ("鞋都", "新人奖", "统计"))
        ]
        if has_explicit_next and len(detail_sheets) == 1:
            return "rider_detail_curr"
        has_valid_att = any(n.strip() == "有效出勤天" for n in all_names)
        if has_valid_att:
            return "rider_detail_next"
        if len(detail_sheets) >= 2:
            def _month_num(s: str) -> int:
                m = _MONTH_PREFIX_RE.match(s)
                return int(m.group(1)) if m else 0
            months = sorted((_month_num(n), n) for n in detail_sheets)
            # 处理跨年 12月 与 1月：12月为结算月，1月为次月
            nums = [m for m, _ in months]
            if 12 in nums and 1 in nums:
                next_name = next(n for m, n in months if m == 1)
            else:
                next_name = months[-1][1]
            return "rider_detail_next" if clean == next_name else "rider_detail_curr"
        return "rider_detail_curr"
    if clean in ("骑手出勤", "骑手考勤"):
        return "attendance_detail"
    if "支付绑定" in clean or "骑手绑定" in clean:
        return "payment_binding"
    if ("线上拉新" in clean or "线上内推" in clean or "线上活动收入" in clean) and "扣回" not in clean:
        return "invitation_records"
    if clean == "物资":
        return "material_rental"
    return ""


def _classify_summary_role(sheet_name: str) -> str:
    clean = sheet_name.strip()
    for role, keywords in SUMMARY_ROLES:
        if any(kw in clean for kw in keywords):
            if role == "safety_fund" and "账单" in clean:
                continue
            return role
    return ""


def _spec_from_dict(data: dict[str, Any]) -> FulltimeTemplateSpec:
    def _to_sheet(d: dict[str, Any]) -> SheetSpec:
        return SheetSpec(
            name=str(d["name"]),
            kind=str(d["kind"]),
            role=str(d["role"]),
            header_row=int(d.get("header_row", 1)),
            data_start_row=int(d.get("data_start_row", 2)),
            headers=list(d.get("headers") or []),
            formula_cols={int(k): str(v) for k, v in (d.get("formula_cols") or {}).items()},
        )
    return FulltimeTemplateSpec(
        path=str(data["path"]),
        city=str(data["city"]),
        sheet_count=int(data["sheet_count"]),
        source_sheets=[_to_sheet(s) for s in data.get("source_sheets") or []],
        summary_sheets=[_to_sheet(s) for s in data.get("summary_sheets") or []],
        manual_sheets=list(data.get("manual_sheets") or []),
        required_datasets=[d for d in (data.get("required_datasets") or []) if d != "material_rental"],
        uses_all_city_send=bool(data.get("uses_all_city_send")),
    )


def _spec_to_cache_dict(spec: FulltimeTemplateSpec) -> dict[str, Any]:
    def _s_dict(s: SheetSpec) -> dict[str, Any]:
        return {
            "name": s.name,
            "kind": s.kind,
            "role": s.role,
            "header_row": s.header_row,
            "data_start_row": s.data_start_row,
            "headers": s.headers,
            "formula_cols": {str(k): v for k, v in s.formula_cols.items()},
        }
    return {
        "path": spec.path,
        "city": spec.city,
        "sheet_count": spec.sheet_count,
        "source_sheets": [_s_dict(s) for s in spec.source_sheets],
        "summary_sheets": [_s_dict(s) for s in spec.summary_sheets],
        "manual_sheets": spec.manual_sheets,
        "required_datasets": spec.required_datasets,
        "uses_all_city_send": spec.uses_all_city_send,
    }


def inspect_fulltime_template(path: str | Path, city: str = "") -> FulltimeTemplateSpec:
    p = Path(path).resolve()
    if not city:
        city = p.name.replace("-全职template.xlsx", "").replace("-template.xlsx", "").replace(".xlsx", "").strip()
    stat = p.stat()
    cache_key = (str(p), stat.st_size, stat.st_mtime_ns)
    disk_key = f"{p}|{stat.st_size}|{stat.st_mtime_ns}|v20"

    with _SPEC_CACHE_LOCK:
        cached = _SPEC_MEM_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if _SPEC_DISK_CACHE.is_file():
            try:
                disk_data = json.loads(_SPEC_DISK_CACHE.read_text(encoding="utf-8"))
                if isinstance(disk_data, dict) and disk_key in disk_data:
                    spec = _spec_from_dict(disk_data[disk_key])
                    _SPEC_MEM_CACHE[cache_key] = spec
                    return spec
            except Exception:
                pass

    wb = openpyxl.load_workbook(p, read_only=True, data_only=False)
    try:
        all_names = list(wb.sheetnames)
        source_sheets: list[SheetSpec] = []
        summary_sheets: list[SheetSpec] = []
        manual_sheets: list[str] = []

        for sname in all_names:
            ws = wb[sname]
            if ws.sheet_state != "visible":
                manual_sheets.append(sname)
                continue
            if any(kw in sname for kw in RULE_SHEET_KEYWORDS):
                manual_sheets.append(sname)
                continue

            src_role = _classify_source_role(sname, all_names)
            sum_role = "" if src_role else _classify_summary_role(sname)

            if not src_role and not sum_role:
                manual_sheets.append(sname)
                continue

            is_two_row = any(kw in sname for kw in TWO_ROW_HEADER_KEYWORDS)
            rows_preview: list[tuple[Any, ...]] = []
            for idx, row in enumerate(ws.iter_rows(max_row=7, max_col=90, values_only=True), 1):
                rows_preview.append(row)
                if idx >= 7:
                    break

            # 自动检测首行「重要提示」公告栏（兼容 2/3/4 行多层表头，如北京/天津/深圳风神账单）
            first_cell_txt = str((rows_preview[0][0] if rows_preview and rows_preview[0] else "") or "").strip()
            if first_cell_txt.startswith("重要提示") or first_cell_txt.startswith("提示："):
                detected_hr = 2
                for r_i in range(2, min(len(rows_preview), 6) + 1):
                    vals = [str(v or "").strip() for v in rows_preview[r_i - 1][:30]]
                    if any("骑手ID" in v or "骑手id" in v or "账单ID" in v for v in vals):
                        detected_hr = r_i
                        break
                header_row = detected_hr
                data_start_row = detected_hr + 1
            else:
                header_row = 2 if is_two_row else 1
                data_start_row = 3 if is_two_row else 2

            raw_header = rows_preview[header_row - 1] if len(rows_preview) >= header_row else ()
            headers = [str(v or "").strip() for v in raw_header]
            while headers and headers[-1] == "":
                headers.pop()

            formula_cols: dict[int, str] = {}
            if len(rows_preview) >= data_start_row:
                sample_row = rows_preview[data_start_row - 1]
                for c_idx, val in enumerate(sample_row, 1):
                    if isinstance(val, ArrayFormula) and val.text and val.text.startswith("="):
                        formula_cols[c_idx] = val.text
                    elif isinstance(val, str) and val.startswith("="):
                        formula_cols[c_idx] = val

            spec = SheetSpec(
                name=sname,
                kind="source" if src_role else "summary",
                role=src_role or sum_role,
                header_row=header_row,
                data_start_row=data_start_row,
                headers=headers,
                formula_cols=formula_cols,
            )
            if src_role:
                source_sheets.append(spec)
            else:
                summary_sheets.append(spec)
    finally:
        wb.close()

    required: list[str] = []
    seen: set[str] = set()
    # 所有城市均默认必选：风神账单、配送费、欺诈单（基本提成剔除欺诈单必需）、当月骑手详情/有效出勤、以及新蓝橙（MDR）四项人员状态
    for ds in (
        "rider_monthly",
        "delivery_fee",
        "fraud",
        "rider_detail",
        "lcmdr_archive",
        "lcmdr_exit",
        "lcmdr_leave",
        "lcmdr_type_change",
    ):
        if ds not in seen:
            seen.add(ds)
            required.append(ds)
    for s in source_sheets:
        for ds in ROLE_TO_DATASETS.get(s.role, []):
            if ds not in seen:
                seen.add(ds)
                required.append(ds)

    uses_all_city_send = any(s.role == "all_city_send_orders" for s in source_sheets)
    spec = FulltimeTemplateSpec(
        path=str(p),
        city=city,
        sheet_count=len(all_names),
        source_sheets=source_sheets,
        summary_sheets=summary_sheets,
        manual_sheets=manual_sheets,
        required_datasets=required,
        uses_all_city_send=uses_all_city_send,
    )
    with _SPEC_CACHE_LOCK:
        _SPEC_MEM_CACHE[cache_key] = spec
        try:
            _SPEC_DISK_CACHE.parent.mkdir(parents=True, exist_ok=True)
            existing = {}
            if _SPEC_DISK_CACHE.is_file():
                try:
                    loaded = json.loads(_SPEC_DISK_CACHE.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}
            existing[disk_key] = _spec_to_cache_dict(spec)
            _SPEC_DISK_CACHE.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return spec


def strip_external_links(xlsx_path: str | Path) -> dict[str, int]:
    """Remove all OOXML externalLinks parts, externalReferences, and external definedNames in-place."""
    import os
    import tempfile
    import xml.etree.ElementTree as ET
    import zipfile

    target = Path(xlsx_path).resolve()
    removed_parts = 0
    removed_rels = 0
    removed_names = 0
    had_ext_ref = False

    with zipfile.ZipFile(target, "r") as zin:
        has_any = any("externallink" in n.lower() for n in zin.namelist())
        wb_raw = zin.read("xl/workbook.xml") if "xl/workbook.xml" in zin.namelist() else b""
        if not has_any and b"externalReferences" not in wb_raw and b"[" not in wb_raw:
            return {"removed_parts": 0, "removed_rels": 0, "removed_names": 0}

        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".xlsx", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    name_lower = item.filename.lower()
                    if "externallink" in name_lower:
                        removed_parts += 1
                        continue
                    data = zin.read(item.filename)

                    if item.filename == "xl/workbook.xml":
                        text = data.decode("utf-8", errors="ignore")
                        if "externalReferences" in text:
                            had_ext_ref = True
                            text = re.sub(r"<externalReferences\b[^>]*>.*?</externalReferences>", "", text, flags=re.S)
                            text = re.sub(r"<externalReferences\b[^>]*/>", "", text)
                        def _drop_ext_dn(m: re.Match) -> str:
                            nonlocal removed_names
                            if "[" in m.group(0):
                                removed_names += 1
                                return ""
                            return m.group(0)
                        text = re.sub(r"<definedName\b[^>]*>.*?</definedName>", _drop_ext_dn, text, flags=re.S)
                        data = text.encode("utf-8")
                    elif item.filename == "xl/_rels/workbook.xml.rels":
                        text = data.decode("utf-8", errors="ignore")
                        def _drop_ext_rel(m: re.Match) -> str:
                            nonlocal removed_rels
                            if "externallink" in m.group(0).lower():
                                removed_rels += 1
                                return ""
                            return m.group(0)
                        text = re.sub(r"<Relationship\b[^>]*/>", _drop_ext_rel, text)
                        data = text.encode("utf-8")
                    elif item.filename == "[Content_Types].xml":
                        text = data.decode("utf-8", errors="ignore")
                        text = re.sub(r"<Override\b[^>]*externalLink[^>]*/>", "", text, flags=re.I)
                        data = text.encode("utf-8")

                    zout.writestr(item, data)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    if removed_parts or removed_rels or removed_names or had_ext_ref:
        os.replace(tmp_path, target)
    else:
        tmp_path.unlink(missing_ok=True)

    # 清理内存缓存以便重新探测
    with _SPEC_CACHE_LOCK:
        _SPEC_MEM_CACHE.clear()
    return {"removed_parts": removed_parts, "removed_rels": removed_rels, "removed_names": removed_names}
