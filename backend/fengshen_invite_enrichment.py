"""Fast two-step enrichment for Fengshen invitation tables (线上拉新 / 骑士活动明细 / 风神账单→邀请记录).

Step 1 (Fengshen Staff Archive -> 18-digit ID cards):
  - Reuses 24-hour per-city local `rider_info` cache (`binding_sources_http.load_rider_info_cache`)
    with lightweight `id_map.json` sidecar (~0.02s load across 11 cities).
  - If any target cities lack a fresh 24-hour cache, triggers a single merged multi-city
    `rider_info_export` (1 SMS verification for all missing cities), splits & caches per city for 24h.
  - Merges ALL cached cities' `骑手ID -> 身份证号码` maps (handles cross-city transfers).
  - Degrades gracefully (leaves IDs & Lanorange blank) if SMS is cancelled/unavailable.

Step 2 (New Rider 18-digit ID card -> Lanorange Rider Archive 6 fields):
  - Uses silent non-interactive Lanorange auth (`lanorange_mdr` saved credentials; never hangs waiting
    for manual UI login).
  - 15-minute local full-index cache (`lanorange_archive_index/archive_index.json`, loads in ~0.08s).
  - On cold cache:
      * Multi-city or `rider_monthly`: runs `/admin/hr/archive/export` in a background thread at task
        start (`t=0`) overlapping with Fengshen exports (~0s added latency), reads only the 7 needed
        columns via Rust `fastexcel`/`python_calamine`, and saves the 15-min index cache.
      * Small single-city lookup (<= 25 unique ID cards) without active bulk prefetch: queries
        `/admin/hr/archive/page` concurrently (12 threads) and caches per-card for 15 min.
  - Duplicate ID cards in Lanorange prioritize: 在职 > 离职, then latest 入职日期.
  - Missing in Lanorange (when ID card is non-empty & Lanorange succeeded): 在职状态 = "蓝橙未入职",
    remaining 5 fields blank. Missing ID card or Lanorange unavailable: all 6 fields blank.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from fengshen_bill import atomic_json

ENRICH_HEADERS: tuple[str, ...] = (
    "老骑手身份证号码",
    "新骑手身份证号码",
    "在职状态",
    "骑手类型",
    "招聘来源",
    "是否寒暑假工",
    "入职日期",
    "推荐人/招聘人",
)
ENRICH_FILL_HEX = "DDEBF7"
# 1-based column indices W(23) .. AD(30) in the unified 30-column invitation sheet
INVITATION_ENRICH_FILLS: dict[int, str] = {col: ENRICH_FILL_HEX for col in range(23, 31)}
LANORANGE_UNJOINED = "蓝橙未入职"

LANORANGE_ARCHIVE_CACHE_TTL_SECONDS = 15 * 60
LANORANGE_ARCHIVE_CACHE_VERSION = 2
LANORANGE_SMALL_QUERY_THRESHOLD = 25

OFFLINE_REFERRAL_SHEET_TITLE = "线下内推"
OFFLINE_REFERRAL_HEADERS: list[str] = [
    "城市",
    "站点",
    "入职日期",
    "骑手ID",
    "姓名",
    "推荐人/招聘人",
    "推荐人身份证号",
    "身份证号",
    "在职状态",
    "骑手类型",
    "是否寒暑假工",
    "招聘来源",
]
OFFLINE_REFERRAL_SOURCES: frozenset[str] = frozenset({
    "骑手内推",
    "骑手自荐",
    "管理内推",
    "兼转全",
    "内推",
    "自荐（内推）",
    "自荐(内推)",
    "兼职转全职",
})
OFFLINE_REFERRAL_PROJECTS: frozenset[str] = frozenset({
    "淘闪专送",
    "淘闪城代",
    "淘闪高校",
    "淘宝闪购",
    "闪购城代",
    "闪购高校",
})

_ID_CARD_CLEAN_RE = re.compile(r"\s+")
_RIDER_ID_FLOAT_RE = re.compile(r"^(\d+)\.0+$")

_LANORANGE_LOCK = threading.Lock()


class LanorangeUnavailable(RuntimeError):
    """Raised when Lanorange silent auth or archive query fails (triggers graceful degradation)."""


def normalize_rider_id(value) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value).strip()
    text = str(value).strip()
    m = _RIDER_ID_FLOAT_RE.match(text)
    return m.group(1) if m else text


def normalize_id_card(value) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    text = _ID_CARD_CLEAN_RE.sub("", str(value)).upper()
    if not text or "*" in text or text in ("-", "--", "NONE", "NULL"):
        return ""
    return text


def archive_record_rank(status: str, entry_date: str) -> tuple[int, str]:
    """Duplicate-record priority: 在职 beats 离职, then latest 入职日期 wins."""
    st = str(status or "").strip()
    is_active = 1 if ("在职" in st and "离职" not in st) else 0
    ed = str(entry_date or "").strip()[:10]
    return (is_active, ed)


def _format_vacation(val) -> str:
    if val is None or str(val).strip() == "":
        return ""
    t = str(val).strip().lower()
    if t in ("1", "true", "yes", "是"):
        return "是"
    if t in ("0", "false", "no", "否"):
        return "否"
    return str(val).strip()


def _format_status(val) -> str:
    t = str(val or "").strip()
    low = t.lower()
    if low in ("1", "on_job", "active"):
        return "在职"
    if low in ("2", "0", "resigned", "inactive"):
        return "离职"
    return t


def _format_date10(val) -> str:
    if val is None or val == "":
        return ""
    if hasattr(val, "strftime"):
        return val.strftime("%Y-%m-%d")
    text = str(val).strip()
    return text[:10] if len(text) >= 10 else text


# ---------------------------------------------------------------------------
# Step 1: Fengshen Staff Archive (rider_info) 24h cache + sidecar id_map.json
# ---------------------------------------------------------------------------


def _extract_id_map_from_xlsx(path: Path) -> dict[str, str]:
    """Read `骑手ID -> 身份证` from a Fengshen rider_info xlsx via fast Rust reader."""
    path = Path(path)
    rows = None
    try:
        import fastexcel

        excel = fastexcel.read_excel(str(path))
        df = excel.load_sheet(0, header_row=0, dtypes="string").to_polars()
        cols = [str(c).strip() for c in df.columns]
        rid_c = next((c for c in cols if c in ("骑手ID", "骑手id", "knightId")), None)
        id_c = next((c for c in cols if c in ("身份证", "身份证号", "身份证号码")), None)
        if rid_c and id_c:
            id_map: dict[str, str] = {}
            for rid_v, card_v in zip(df[rid_c].to_list(), df[id_c].to_list()):
                rid = normalize_rider_id(rid_v)
                card = normalize_id_card(card_v)
                if rid and card:
                    id_map[rid] = card
            return id_map
    except Exception:
        pass

    from fengshen_excel_fast import fast_read_xlsx_sheet

    _, rows = fast_read_xlsx_sheet(path, sheet_index=0)
    if not rows:
        return {}
    hdr = [str(v or "").strip() for v in rows[0]]
    rid_idx = next((i for i, h in enumerate(hdr) if h in ("骑手ID", "骑手id", "knightId")), None)
    card_idx = next((i for i, h in enumerate(hdr) if h in ("身份证", "身份证号", "身份证号码")), None)
    if rid_idx is None or card_idx is None:
        return {}
    id_map = {}
    need = max(rid_idx, card_idx)
    for row in rows[1:]:
        if len(row) <= need:
            continue
        rid = normalize_rider_id(row[rid_idx])
        card = normalize_id_card(row[card_idx])
        if rid and card:
            id_map[rid] = card
    return id_map


def _load_or_build_sidecar_id_map(cache_dir: Path, data_path: Path, sha256: str) -> dict[str, str]:
    sidecar = cache_dir / "id_map.json"
    if sidecar.is_file():
        try:
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            if payload.get("sha256") == sha256 and isinstance(payload.get("map"), dict):
                return payload["map"]
        except (OSError, ValueError):
            pass
    id_map = _extract_id_map_from_xlsx(data_path)
    try:
        atomic_json(sidecar, {"sha256": sha256, "count": len(id_map), "map": id_map})
    except OSError:
        pass
    return id_map


def load_all_cached_fengshen_id_map(
    *,
    cache_root: Path | None = None,
    ttl_seconds: float | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Load merged `骑手ID -> 身份证号码` from ALL valid 24h cached Fengshen `rider_info` cities."""
    from binding_sources_http import RIDER_INFO_CACHE_TTL_SECONDS, SHARED_CACHE_ROOT, load_rider_info_cache

    root = Path(cache_root) if cache_root is not None else (SHARED_CACHE_ROOT / "fengshen_rider_info")
    ttl = RIDER_INFO_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    merged: dict[str, str] = {}
    cached_agencies: set[str] = set()
    if not root.is_dir():
        return merged, cached_agencies
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        ag = entry.name
        cached = load_rider_info_cache(ag, ttl_seconds=ttl) if cache_root is None else _load_dir_cache(entry, ag, ttl)
        if cached is None:
            continue
        data_path, meta = cached
        cached_agencies.add(ag)
        sha = str(meta.get("sha256") or "")
        city_map = _load_or_build_sidecar_id_map(entry, data_path, sha)
        merged.update(city_map)
    return merged, cached_agencies


def _load_dir_cache(cache_dir: Path, agency_id: str, ttl_seconds: float):
    from binding_sources_http import _load_shared_cache

    return _load_shared_cache(
        cache_dir,
        "rider_info.xlsx",
        {"source": "fengshen_rider_info", "agency_id": str(agency_id)},
        ttl_seconds,
    )


def _split_and_cache_batch_rider_info(
    combined_path: Path,
    plans: list,
    scopes: dict,
    log,
) -> dict[str, str]:
    """Split a multi-city batch `rider_info` export by department, write 24h cache + sidecar per city."""
    from binding_sources_http import SHARED_CACHE_ROOT, save_rider_info_cache
    from fengshen_excel_fast import StyledWorkbookWriter, fast_read_xlsx_sheet

    dept_to_plan: dict[str, object] = {}
    for plan in plans:
        for team_name in scopes[plan.city][1].values():
            dept_to_plan[str(team_name).strip()] = plan

    _, rows = fast_read_xlsx_sheet(combined_path, sheet_index=0)
    if not rows:
        return {}
    header = [str(v or "").strip() for v in rows[0]]
    dept_idx = next((i for i, h in enumerate(header) if h == "部门"), None)
    rid_idx = next((i for i, h in enumerate(header) if h in ("骑手ID", "骑手id", "knightId")), None)
    card_idx = next((i for i, h in enumerate(header) if h in ("身份证", "身份证号", "身份证号码")), None)
    if rid_idx is None or card_idx is None:
        return {}

    per_city_rows: dict[str, list[list]] = {plan.city: [] for plan in plans}
    per_city_ids: dict[str, dict[str, str]] = {plan.city: {} for plan in plans}
    merged: dict[str, str] = {}
    need = max(rid_idx, card_idx, dept_idx or 0)
    for row in rows[1:]:
        if not any(v not in (None, "") for v in row):
            continue
        rid = normalize_rider_id(row[rid_idx]) if rid_idx < len(row) else ""
        card = normalize_id_card(row[card_idx]) if card_idx < len(row) else ""
        if rid and card:
            merged[rid] = card
        if dept_idx is not None and dept_idx < len(row):
            p = dept_to_plan.get(str(row[dept_idx] or "").strip())
            if p is not None:
                per_city_rows[p.city].append(list(row[:len(header)]))
                if rid and card:
                    per_city_ids[p.city][rid] = card

    tmp_dir = combined_path.parent / "_split_cache"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cached_count = 0
    for plan in plans:
        c_rows = per_city_rows.get(plan.city) or []
        if not c_rows:
            continue
        c_file = tmp_dir / f"骑手信息_{plan.agency_id}.xlsx"
        with StyledWorkbookWriter(c_file) as writer:
            writer.write_sheet("骑手信息", header, c_rows, parse_dates=False, autofilter=False)
        receipt = {
            "rows": len(c_rows),
            "format": "xlsx",
            "selected_team_ids": sorted(scopes[plan.city][1]),
            "team_agency_ids": scopes[plan.city][2],
        }
        save_rider_info_cache(plan.agency_id, c_file, receipt)
        # Immediately write sidecar id_map.json so next run loads in <5ms
        cache_dir = SHARED_CACHE_ROOT / "fengshen_rider_info" / str(plan.agency_id)
        meta_path = cache_dir / "cache_meta.json"
        if meta_path.is_file():
            try:
                sha = json.loads(meta_path.read_text(encoding="utf-8")).get("sha256", "")
                atomic_json(
                    cache_dir / "id_map.json",
                    {"sha256": sha, "count": len(per_city_ids[plan.city]), "map": per_city_ids[plan.city]},
                )
            except OSError:
                pass
        c_file.unlink(missing_ok=True)
        cached_count += 1
    log(f"[身份补全] 风神员工档案批量导出完成：共 {len(merged)} 名骑手身份证，已写入 {cached_count} 个城市 24 小时缓存")
    return merged


def ensure_fengshen_id_map(
    client,
    riders_collector,
    city_agency_pairs: list[tuple[str, str]],
    root: Path,
    log=lambda msg: None,
) -> dict[str, str]:
    """Load 24h cached `骑手ID -> 身份证号码`; batch-export missing cities once if needed, degrading safely."""
    merged, cached_agencies = load_all_cached_fengshen_id_map()
    missing = [(c, str(ag)) for c, ag in city_agency_pairs if str(ag) and str(ag) not in cached_agencies]
    if not missing:
        if merged:
            log(f"[身份补全] 命中风神员工档案 24 小时缓存（免短信验证，共 {len(merged)} 名骑手身份证）")
        return merged
    if "unittest" in sys.modules or client is None or riders_collector is None:
        return merged

    import datetime as _dt

    today = _dt.date.today().isoformat()
    month = today[:7]
    plans = [
        SimpleNamespace(city=c, agency_id=ag, start=today, end=today, month=month)
        for c, ag in missing
    ]
    export_dir = Path(root) / "原始资料" / "_invite_rider_info"
    export_dir.mkdir(parents=True, exist_ok=True)

    prev_agency = getattr(client, "current_agency", None)
    try:
        # Collect teams per missing city so we can batch-export all missing cities in 1 SMS verification
        scopes: dict[str, tuple[str, dict, dict]] = {}
        valid_plans = []
        for plan in plans:
            try:
                client.select_city(plan.agency_id)
                teams, agencies = riders_collector._teams(plan)
                if teams:
                    scopes[plan.city] = (plan.agency_id, teams, agencies)
                    valid_plans.append(plan)
            except Exception as exc:
                log(f"[身份补全] 读取 {plan.city} 站点清单失败（跳过该城员工档案）：{exc}")

        if not valid_plans:
            return merged

        from batch_detail import _info_groups

        groups = _info_groups(valid_plans, scopes)
        log(f"[身份补全] 缺失 {len(valid_plans)} 城风神员工档案缓存，自动合并分 {len(groups)} 批拉取并缓存 24 小时...")
        for idx, group in enumerate(groups, 1):
            primary = group[0]
            teams, agencies = {}, {}
            for plan in group:
                teams.update(scopes[plan.city][1])
                agencies.update(scopes[plan.city][2])
            batch_dir = export_dir / f"batch_{idx}"
            try:
                client.select_city(primary.agency_id)
                info = riders_collector.rider_info_export(primary, batch_dir, teams, agencies)
                source_file = batch_dir / info["path"]
                if source_file.is_file():
                    extracted = _split_and_cache_batch_rider_info(source_file, group, scopes, log)
                    merged.update(extracted)
            except Exception as exc:
                log(f"[身份补全] 风神员工档案导出未完成（已降级保留已有缓存/留空，不阻塞主下载）：{exc}")
                break
        return merged
    finally:
        if prev_agency and getattr(client, "current_agency", None) != prev_agency:
            try:
                client.select_city(prev_agency)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Step 2: Lanorange Rider Archive (15-min index cache + silent auth + hybrid)
# ---------------------------------------------------------------------------


def _lanorange_cache_dir() -> Path:
    from binding_sources_http import SHARED_CACHE_ROOT

    return SHARED_CACHE_ROOT / "lanorange_archive_index"


def normalize_city_short(value) -> str:
    text = str(value or "").strip()
    return text[:-1] if text.endswith("市") and len(text) > 1 else text


def extract_offline_referrals_from_rows(
    headers: list[str],
    rows: list[list],
) -> list[list]:
    """Extract all Taoshan/Fengshen full-time offline referral records from Lanorange archive rows.

    Strict filter (all 6 must hold):
      1. 项目 in OFFLINE_REFERRAL_PROJECTS (excludes 小象超市, 京速达, etc.)
      2. 招聘来源 in OFFLINE_REFERRAL_SOURCES
      3. 骑手类型 == '全职'
      4. 骑手ID non-empty
      5. 推荐人/招聘人 non-empty
      6. 推荐人身份证号 non-empty
    Returns 12-col rows sorted by 入职日期 descending.
    """
    cols = {str(h or "").strip(): i for i, h in enumerate(headers)}
    proj_i = cols.get("项目")
    city_i = cols.get("城市")
    site_i = next((cols[k] for k in ("站点", "站点名称", "团队名称") if k in cols), None)
    ed_i = cols.get("入职日期")
    rid_i = cols.get("骑手ID")
    name_i = next((cols[k] for k in ("姓名", "骑手姓名") if k in cols), None)
    ref_name_i = next((cols[k] for k in ("推荐人/招聘人", "推荐人", "推荐人姓名", "招聘人") if k in cols), None)
    ref_card_i = cols.get("推荐人身份证号")
    card_i = next((cols[k] for k in ("身份证号", "身份证", "身份证号码") if k in cols), None)
    st_i = cols.get("在职状态")
    rt_i = cols.get("骑手类型")
    vac_i = cols.get("是否寒暑假工")
    src_i = cols.get("招聘来源")
    if any(idx is None for idx in (rid_i, ref_name_i, ref_card_i, rt_i, src_i)):
        return []

    out: list[list] = []
    for row in rows:
        r_len = len(row)
        src = str(row[src_i] or "").strip() if src_i < r_len else ""
        if src not in OFFLINE_REFERRAL_SOURCES:
            continue
        rt = str(row[rt_i] or "").strip() if rt_i < r_len else ""
        if rt != "全职":
            continue
        if proj_i is not None:
            proj = str(row[proj_i] or "").strip() if proj_i < r_len else ""
            if proj not in OFFLINE_REFERRAL_PROJECTS:
                continue
        rid = normalize_rider_id(row[rid_i] if rid_i < r_len else None)
        if not rid:
            continue
        ref_name = str(row[ref_name_i] or "").strip() if ref_name_i < r_len else ""
        if not ref_name or ref_name in ("-", "--"):
            continue
        ref_card = normalize_id_card(row[ref_card_i] if ref_card_i < r_len else None)
        if not ref_card:
            continue
        city = normalize_city_short(row[city_i] if city_i is not None and city_i < r_len else "")
        site = str(row[site_i] or "").strip() if site_i is not None and site_i < r_len else ""
        entry_date = _format_date10(row[ed_i] if ed_i is not None and ed_i < r_len else "")
        name = str(row[name_i] or "").strip() if name_i is not None and name_i < r_len else ""
        id_card = normalize_id_card(row[card_i] if card_i is not None and card_i < r_len else None)
        status = _format_status(row[st_i] if st_i is not None and st_i < r_len else "")
        vac = _format_vacation(row[vac_i] if vac_i is not None and vac_i < r_len else "")
        out.append([
            city,
            site,
            entry_date,
            rid,
            name,
            ref_name,
            ref_card,
            id_card,
            status,
            rt,
            vac,
            src,
        ])
    out.sort(key=lambda r: (str(r[2] or ""), str(r[3] or "")), reverse=True)
    return out


def filter_offline_referrals(
    all_rows: list[list],
    *,
    city: str | None = None,
    target_months: set[str] | None = None,
) -> list[list]:
    """Filter cached offline referral rows by normalized city and optional `YYYY-MM` entry months."""
    city_filter = normalize_city_short(city) if city and city not in ("当前商家", "多城市", "全部城市") else ""
    out: list[list] = []
    for row in all_rows:
        if len(row) < 12:
            continue
        if city_filter and normalize_city_short(row[0]) != city_filter:
            continue
        if target_months is not None:
            ym = str(row[2] or "").strip()[:7]
            if ym not in target_months:
                continue
        out.append(list(row[:12]))
    out.sort(key=lambda r: (str(r[2] or ""), str(r[3] or "")), reverse=True)
    return out


def load_lanorange_bundle_cache(
    *,
    cache_dir: Path | None = None,
    ttl_seconds: float = LANORANGE_ARCHIVE_CACHE_TTL_SECONDS,
) -> tuple[dict[str, list[str]], list[list]] | None:
    """Load 15-min full Lanorange `(id_card_index, offline_referrals)` bundle if fresh (~0.08s)."""
    cdir = Path(cache_dir) if cache_dir is not None else _lanorange_cache_dir()
    idx_path = cdir / "archive_index.json"
    if not idx_path.is_file():
        return None
    try:
        payload = json.loads(idx_path.read_text(encoding="utf-8"))
        cached_at = payload.get("cached_at")
        if not isinstance(cached_at, (int, float)) or (time.time() - cached_at) > ttl_seconds:
            return None
        if payload.get("version") != LANORANGE_ARCHIVE_CACHE_VERSION:
            return None
        index = payload.get("index")
        offline = payload.get("offline_referrals")
        if isinstance(index, dict) and isinstance(offline, list):
            return index, offline
    except (OSError, ValueError):
        return None
    return None


def load_lanorange_index_cache(
    *,
    cache_dir: Path | None = None,
    ttl_seconds: float = LANORANGE_ARCHIVE_CACHE_TTL_SECONDS,
) -> dict[str, list[str]] | None:
    """Load 15-minute full Lanorange `id_card -> [6 fields]` index if fresh (~0.08s)."""
    bundle = load_lanorange_bundle_cache(cache_dir=cache_dir, ttl_seconds=ttl_seconds)
    return bundle[0] if bundle is not None else None


def save_lanorange_index_cache(
    index: dict[str, list[str]],
    *,
    raw_rows: int = 0,
    offline_referrals: list[list] | None = None,
    cache_dir: Path | None = None,
) -> None:
    cdir = Path(cache_dir) if cache_dir is not None else _lanorange_cache_dir()
    try:
        with _LANORANGE_LOCK:
            cdir.mkdir(parents=True, exist_ok=True)
            atomic_json(
                cdir / "archive_index.json",
                {
                    "version": LANORANGE_ARCHIVE_CACHE_VERSION,
                    "cached_at": time.time(),
                    "raw_rows": raw_rows,
                    "unique_cards": len(index),
                    "offline_count": len(offline_referrals or []),
                    "index": index,
                    "offline_referrals": offline_referrals or [],
                },
            )
    except OSError:
        pass


def _load_small_card_cache(
    *,
    cache_dir: Path | None = None,
    ttl_seconds: float = LANORANGE_ARCHIVE_CACHE_TTL_SECONDS,
) -> dict[str, list[str] | None]:
    cdir = Path(cache_dir) if cache_dir is not None else _lanorange_cache_dir()
    path = cdir / "card_cache.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        entries = payload.get("entries")
        if not isinstance(entries, dict):
            return {}
        return {
            k: v["val"]
            for k, v in entries.items()
            if isinstance(v, dict) and isinstance(v.get("ts"), (int, float)) and (now - v["ts"]) <= ttl_seconds
        }
    except (OSError, ValueError):
        return {}


def _save_small_card_cache(
    new_entries: dict[str, list[str] | None],
    *,
    cache_dir: Path | None = None,
    ttl_seconds: float = LANORANGE_ARCHIVE_CACHE_TTL_SECONDS,
) -> None:
    if not new_entries:
        return
    cdir = Path(cache_dir) if cache_dir is not None else _lanorange_cache_dir()
    path = cdir / "card_cache.json"
    now = time.time()
    try:
        with _LANORANGE_LOCK:
            cdir.mkdir(parents=True, exist_ok=True)
            existing = {}
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8")).get("entries") or {}
                    existing = {
                        k: v for k, v in raw.items()
                        if isinstance(v, dict) and isinstance(v.get("ts"), (int, float)) and (now - v["ts"]) <= ttl_seconds
                    }
                except (OSError, ValueError):
                    existing = {}
            for k, val in new_entries.items():
                existing[k] = {"ts": now, "val": val}
            atomic_json(path, {"entries": existing})
    except OSError:
        pass


def build_lanorange_index_from_rows(
    headers: list[str],
    rows: list[list],
) -> dict[str, list[str]]:
    """Build deduplicated `id_card -> [在职状态, 骑手类型, 招聘来源, 是否寒暑假工, 入职日期, 推荐人/招聘人]`."""
    cols = {str(h or "").strip(): i for i, h in enumerate(headers)}
    card_i = next((cols[k] for k in ("身份证号", "身份证", "身份证号码") if k in cols), None)
    if card_i is None:
        return {}
    st_i = cols.get("在职状态")
    rt_i = cols.get("骑手类型")
    src_i = cols.get("招聘来源")
    vac_i = cols.get("是否寒暑假工")
    ed_i = cols.get("入职日期")
    ref_i = next((cols[k] for k in ("推荐人/招聘人", "推荐人", "推荐人姓名", "招聘人") if k in cols), None)

    best_rank: dict[str, tuple[int, str]] = {}
    index: dict[str, list[str]] = {}
    for row in rows:
        r_len = len(row)
        if card_i >= r_len:
            continue
        card = normalize_id_card(row[card_i])
        if not card:
            continue
        status = _format_status(row[st_i] if st_i is not None and st_i < r_len else "")
        entry_date = _format_date10(row[ed_i] if ed_i is not None and ed_i < r_len else "")
        rank = archive_record_rank(status, entry_date)
        prev = best_rank.get(card)
        if prev is not None and prev >= rank:
            continue
        best_rank[card] = rank
        index[card] = [
            status,
            str(row[rt_i] or "").strip() if rt_i is not None and rt_i < r_len else "",
            str(row[src_i] or "").strip() if src_i is not None and src_i < r_len else "",
            _format_vacation(row[vac_i] if vac_i is not None and vac_i < r_len else ""),
            entry_date,
            str(row[ref_i] or "").strip() if ref_i is not None and ref_i < r_len else "",
        ]
    return index


def _parse_lanorange_export_xlsx(path: Path) -> tuple[dict[str, list[str]], list[list], int]:
    """Read ONLY the 13 needed columns from the 87k-row Lanorange export in ONE single Rust pass."""
    path = Path(path)
    wanted = (
        "项目", "城市", "站点", "入职日期", "骑手ID", "姓名",
        "推荐人/招聘人", "推荐人身份证号", "身份证号",
        "在职状态", "骑手类型", "是否寒暑假工", "招聘来源",
    )
    try:
        import fastexcel

        excel = fastexcel.read_excel(str(path))
        probe = excel.load_sheet(0, header_row=0, n_rows=0)
        avail = set(probe.column_names)
        use_cols = [c for c in wanted if c in avail]
        if "身份证号" in use_cols:
            df = excel.load_sheet(0, header_row=0, use_columns=use_cols, dtypes="string").to_polars()
            col_lists = [df[c].to_list() for c in use_cols]
            n_rows = df.height
            rows = [list(t) for t in zip(*col_lists)]
            return (
                build_lanorange_index_from_rows(use_cols, rows),
                extract_offline_referrals_from_rows(use_cols, rows),
                n_rows,
            )
    except Exception:
        pass

    from python_calamine import CalamineWorkbook

    cwb = CalamineWorkbook.from_path(str(path))
    all_rows = cwb.get_sheet_by_index(0).to_python(skip_empty_area=False)
    if not all_rows:
        return {}, [], 0
    hdr = [str(v or "").strip() for v in all_rows[0]]
    body = all_rows[1:]
    return (
        build_lanorange_index_from_rows(hdr, body),
        extract_offline_referrals_from_rows(hdr, body),
        len(body),
    )


def _silent_lanorange_session(log=lambda msg: None, cancelled=None):
    """Open an authenticated `lanorange_mdr` session silently (saved session or saved password).

    NEVER blocks waiting for interactive browser login — raises `LanorangeUnavailable` immediately
    so Fengshen downloads degrade cleanly if Lanorange is unconfigured or offline.
    """
    from binding_source_auth import AUTH, SourceAuthenticationRequired, client, identity

    source = "lanorange_mdr"
    if cancelled is not None and cancelled.is_set():
        raise LanorangeUnavailable("任务已取消")

    def _try_open():
        sess = client(source)
        try:
            identity(source, sess)
            return sess
        except Exception:
            sess.close()
            raise

    try:
        return _try_open()
    except SourceAuthenticationRequired:
        pass
    except Exception as exc:
        raise LanorangeUnavailable(f"蓝橙连接异常：{exc}") from None

    # Attempt silent refresh with saved credentials (never pops browser / never waits 900s)
    try:
        refreshed = AUTH.refresh(source)
    except Exception as exc:
        raise LanorangeUnavailable(f"蓝橙静默刷新失败：{exc}") from None
    if not refreshed:
        raise LanorangeUnavailable("蓝橙登录态未就绪或已失效（请在授权管理中登录后重试）")
    try:
        return _try_open()
    except Exception as exc:
        raise LanorangeUnavailable(f"蓝橙静默登录后仍不可用：{exc}") from None


def fetch_lanorange_bundle(
    root: Path,
    log=lambda msg: None,
    cancelled=None,
) -> tuple[dict[str, list[str]], list[list]]:
    """Fetch full Lanorange archive via `/admin/hr/archive/export` and cache both index & offline referrals for 15 min."""
    cached = load_lanorange_bundle_cache()
    if cached is not None:
        log(f"[蓝橙档案] 命中 15 分钟全量索引缓存（{len(cached[0])} 人 / 线下内推 {len(cached[1])} 条，免重复导出）")
        return cached

    from lanorange_mdr_download import _export

    t0 = time.perf_counter()
    ev = cancelled if cancelled is not None else threading.Event()
    session = _silent_lanorange_session(log, ev)
    tmp_dir = Path(root) / "原始资料" / "_lanorange_archive_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_xlsx = tmp_dir / f"archive_{os.getpid()}_{threading.get_ident()}.xlsx"
    try:
        out_path = _export(session, "/admin/hr/archive/export", [("postType", "rider")], tmp_xlsx, ev)
        t1 = time.perf_counter()
        index, offline_rows, total_rows = _parse_lanorange_export_xlsx(out_path)
        t2 = time.perf_counter()
        save_lanorange_index_cache(index, raw_rows=total_rows, offline_referrals=offline_rows)
        log(
            f"[蓝橙档案] 全量直采完成（{total_rows} 行 → {len(index)} 唯一身份证 / 线下内推 {len(offline_rows)} 条，"
            f"导出 {t1 - t0:.1f}s + 解析 {t2 - t1:.1f}s，已缓存 15 分钟）"
        )
        return index, offline_rows
    except LanorangeUnavailable:
        raise
    except Exception as exc:
        raise LanorangeUnavailable(f"蓝橙全量骑手档案导出失败：{exc}") from None
    finally:
        session.close()
        try:
            tmp_xlsx.unlink(missing_ok=True)
            for p in tmp_dir.glob(tmp_xlsx.stem + ".*"):
                p.unlink(missing_ok=True)
        except OSError:
            pass


def fetch_lanorange_full_index(
    root: Path,
    log=lambda msg: None,
    cancelled=None,
) -> dict[str, list[str]]:
    return fetch_lanorange_bundle(root, log=log, cancelled=cancelled)[0]


def fetch_lanorange_cards_targeted(
    id_cards: list[str],
    log=lambda msg: None,
    cancelled=None,
) -> dict[str, list[str]]:
    """Fast targeted concurrent lookup for <=25 unique ID cards via `/admin/hr/archive/page`."""
    from requests.adapters import HTTPAdapter
    from lanorange_mdr_download import _json
    from lanorange_rider_archive import PAGE_PATH, normalize_archive_row

    unique = sorted({normalize_id_card(c) for c in id_cards if normalize_id_card(c)})
    if not unique:
        return {}
    card_cache = _load_small_card_cache()
    result: dict[str, list[str]] = {}
    missing: list[str] = []
    for card in unique:
        if card in card_cache:
            if card_cache[card] is not None:
                result[card] = card_cache[card]
        else:
            missing.append(card)
    if not missing:
        return result

    ev = cancelled if cancelled is not None else threading.Event()
    session = _silent_lanorange_session(log, ev)
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    session.mount("https://", adapter)
    new_cache: dict[str, list[str] | None] = {}
    try:
        def _query_one(card: str):
            if ev.is_set():
                return card, None
            data = _json(
                session,
                PAGE_PATH,
                [("postType", "rider"), ("keyword", card), ("pageNum", "1"), ("pageSize", "20")],
            )
            raw_items = (data.get("list") or data.get("records") or data.get("rows") or []) if isinstance(data, dict) else []
            best_r = None
            best_vals = None
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                norm = normalize_archive_row(raw)
                if normalize_id_card(norm.get("idCard")) != card:
                    continue
                rank = archive_record_rank(norm.get("status", ""), norm.get("entryDate", ""))
                if best_r is None or rank > best_r:
                    best_r = rank
                    best_vals = [
                        norm.get("status", ""),
                        norm.get("riderType", ""),
                        norm.get("recruitSource", ""),
                        norm.get("vacationWorker", ""),
                        norm.get("entryDate", ""),
                        norm.get("referrerName", ""),
                    ]
            return card, best_vals

        with ThreadPoolExecutor(max_workers=min(12, len(missing)), thread_name_prefix="lo-id") as pool:
            for card, vals in pool.map(_query_one, missing):
                new_cache[card] = vals
                if vals is not None:
                    result[card] = vals
        _save_small_card_cache(new_cache)
        return result
    except LanorangeUnavailable:
        raise
    except Exception as exc:
        raise LanorangeUnavailable(f"蓝橙精准查询失败：{exc}") from None
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Row enrichment & Task-scoped parallel coordinator
# ---------------------------------------------------------------------------


def enrich_invitation_rows_30(
    rows: list[list],
    *,
    id_map: dict[str, str] | None = None,
    lanorange_index: dict[str, list[str]] | None = None,
    lanorange_available: bool = False,
) -> list[list]:
    """Append or overwrite columns W-AD (8 cols) on 22-col or 30-col invitation rows."""
    imap = id_map or {}
    lidx = lanorange_index or {}
    out: list[list] = []
    for row in rows:
        base = list(row[:22])
        while len(base) < 22:
            base.append("")
        er_id = normalize_rider_id(base[2])
        ee_id = normalize_rider_id(base[4])
        er_card = imap.get(er_id, "")
        ee_card = imap.get(ee_id, "")
        if ee_card:
            rec = lidx.get(ee_card)
            if rec is not None:
                lo_6 = list(rec[:6])
                while len(lo_6) < 6:
                    lo_6.append("")
            elif lanorange_available:
                lo_6 = [LANORANGE_UNJOINED, "", "", "", "", ""]
            else:
                lo_6 = ["", "", "", "", "", ""]
        else:
            lo_6 = ["", "", "", "", "", ""]
        out.append([*base, er_card, ee_card, *lo_6])
    return out


class InviteEnrichmentContext:
    """Task-scoped coordinator overlapping Lanorange archive fetch with Fengshen API work."""

    def __init__(
        self,
        *,
        client=None,
        riders_collector=None,
        city_agency_pairs: list[tuple[str, str]] | None = None,
        root: Path | None = None,
        log=lambda msg: None,
        cancelled=None,
        static_id_map: dict[str, str] | None = None,
        static_lanorange_index: dict[str, list[str]] | None = None,
        static_offline_referrals: list[list] | None = None,
    ) -> None:
        self.client = client
        self.riders_collector = riders_collector
        self.city_agency_pairs = list(city_agency_pairs or [])
        self.root = Path(root) if root is not None else Path.cwd()
        self.log = log
        self.cancelled = cancelled
        self._lock = threading.Lock()
        self._id_map: dict[str, str] | None = dict(static_id_map) if static_id_map is not None else None
        self._lanorange_index: dict[str, list[str]] | None = (
            dict(static_lanorange_index) if static_lanorange_index is not None else None
        )
        self._offline_referrals: list[list] | None = (
            list(static_offline_referrals) if static_offline_referrals is not None else None
        )
        self._lanorange_available: bool = static_lanorange_index is not None
        self._lanorange_failed: bool = False
        self._prefetch_thread: threading.Thread | None = None

    def start_lanorange_prefetch(self) -> None:
        """Kick off background Lanorange bulk bundle fetch at task start (`t=0`) to hide latency."""
        if "unittest" in sys.modules or (self._lanorange_index is not None and self._offline_referrals is not None):
            return
        cached = load_lanorange_bundle_cache()
        if cached is not None:
            self._lanorange_index, self._offline_referrals = cached
            self._lanorange_available = True
            self.log(f"[蓝橙档案] 命中 15 分钟全量索引缓存（{len(self._lanorange_index)} 人 / 线下内推 {len(self._offline_referrals)} 条）")
            return
        if self._prefetch_thread is not None:
            return

        def _worker():
            try:
                idx, offline = fetch_lanorange_bundle(self.root, log=self.log, cancelled=self.cancelled)
                with self._lock:
                    self._lanorange_index = idx
                    self._offline_referrals = offline
                    self._lanorange_available = True
            except Exception as exc:
                with self._lock:
                    self._lanorange_failed = True
                    self._lanorange_available = False
                self.log(f"[蓝橙档案] 后台预取失败（已降级留空，不阻塞主下载）：{exc}")

        self._prefetch_thread = threading.Thread(target=_worker, name="lo-archive-prefetch", daemon=True)
        self._prefetch_thread.start()

    def _get_id_map(self, city: str = "", agency_id: str = "") -> dict[str, str]:
        with self._lock:
            if self._id_map is not None:
                return self._id_map
        pairs = list(self.city_agency_pairs)
        if city and agency_id and not any(str(ag) == str(agency_id) for _, ag in pairs):
            pairs.append((city, str(agency_id)))
        id_map = ensure_fengshen_id_map(
            self.client,
            self.riders_collector,
            pairs,
            self.root,
            log=self.log,
        )
        with self._lock:
            self._id_map = id_map
        return id_map

    def _get_lanorange_for_cards(self, needed_cards: list[str]) -> tuple[dict[str, list[str]], bool]:
        if not needed_cards:
            return {}, False
        if self._prefetch_thread is not None:
            self._prefetch_thread.join()
        with self._lock:
            if self._lanorange_index is not None:
                return self._lanorange_index, self._lanorange_available
            if self._lanorange_failed:
                return {}, False

        if "unittest" in sys.modules:
            return {}, False

        cached = load_lanorange_bundle_cache()
        if cached is not None:
            with self._lock:
                self._lanorange_index, self._offline_referrals = cached
                self._lanorange_available = True
            return cached[0], True

        try:
            unique_cards = sorted({normalize_id_card(c) for c in needed_cards if normalize_id_card(c)})
            if len(unique_cards) <= LANORANGE_SMALL_QUERY_THRESHOLD:
                idx = fetch_lanorange_cards_targeted(unique_cards, log=self.log, cancelled=self.cancelled)
                return idx, True
            idx, offline = fetch_lanorange_bundle(self.root, log=self.log, cancelled=self.cancelled)
            with self._lock:
                self._lanorange_index = idx
                self._offline_referrals = offline
                self._lanorange_available = True
            return idx, True
        except Exception as exc:
            with self._lock:
                self._lanorange_failed = True
                self._lanorange_available = False
            self.log(f"[蓝橙档案] 匹配降级留空（不阻塞主下载）：{exc}")
            return {}, False

    def get_offline_referrals(
        self,
        *,
        city: str = "",
        target_months: set[str] | None = None,
    ) -> list[list]:
        """Return filtered 12-col 线下内推 rows from the shared 15-min Lanorange bundle (degrades to [] cleanly)."""
        if self._prefetch_thread is not None:
            self._prefetch_thread.join()
        with self._lock:
            offline = self._offline_referrals
            failed = self._lanorange_failed
        if offline is None:
            if failed or "unittest" in sys.modules:
                return []
            cached = load_lanorange_bundle_cache()
            if cached is not None:
                with self._lock:
                    self._lanorange_index, self._offline_referrals = cached
                    self._lanorange_available = True
                    offline = cached[1]
            else:
                try:
                    idx, offline = fetch_lanorange_bundle(self.root, log=self.log, cancelled=self.cancelled)
                    with self._lock:
                        self._lanorange_index = idx
                        self._offline_referrals = offline
                        self._lanorange_available = True
                except Exception as exc:
                    with self._lock:
                        self._lanorange_failed = True
                        self._lanorange_available = False
                    self.log(f"[线下内推] 蓝橙档案不可用，已降级输出空表头（不阻塞主下载）：{exc}")
                    return []
        return filter_offline_referrals(offline, city=city, target_months=target_months)

    def enrich_rows(self, rows: list[list], *, city: str = "", agency_id: str = "") -> list[list]:
        if not rows:
            return []
        id_map = self._get_id_map(city=city, agency_id=agency_id)
        needed_cards = [
            id_map[normalize_rider_id(r[4])]
            for r in rows
            if len(r) > 4 and normalize_rider_id(r[4]) in id_map
        ]
        lanorange_index, lanorange_ok = self._get_lanorange_for_cards(needed_cards)
        return enrich_invitation_rows_30(
            rows,
            id_map=id_map,
            lanorange_index=lanorange_index,
            lanorange_available=lanorange_ok,
        )

    def close(self) -> None:
        if self._prefetch_thread is not None and self._prefetch_thread.is_alive():
            self._prefetch_thread.join(timeout=2.0)


def write_offline_referrals_workbook(
    target: Path,
    rows: list[list],
    *,
    sheet_title: str = OFFLINE_REFERRAL_SHEET_TITLE,
) -> Path:
    """Write standalone 12-col `线下内推` workbook via fast streaming OOXML."""
    from fengshen_excel_fast import StyledWorkbookWriter

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with StyledWorkbookWriter(target) as writer:
        writer.write_sheet(
            sheet_title,
            OFFLINE_REFERRAL_HEADERS,
            rows,
            parse_dates=True,
            autofilter=True,
        )
    return target


def load_or_fetch_offline_referrals(
    root: Path,
    *,
    cancelled=None,
    log=lambda msg: None,
) -> list[list]:
    """Load full 12-col Taoshan offline referrals from 15-min Lanorange bundle cache or live export."""
    cached = load_lanorange_bundle_cache()
    if cached is not None:
        log(f"[线下内推] 命中蓝橙档案 15 分钟共享缓存（全量线下内推 {len(cached[1])} 条）")
        return cached[1]
    _, offline = fetch_lanorange_bundle(Path(root), log=log, cancelled=cancelled)
    return offline
