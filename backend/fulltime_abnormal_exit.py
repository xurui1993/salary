"""Lanorange exit-process matching & N-3 active abnormal evaluation for full-time payroll.

Implements the agreed Phase 2 rules:
1. Tiered identity matching:
   - `lcmdr_exit` (骑手离职) & `lcmdr_exit_batch` (批量离职): Rider ID -> ID card via `lcmdr_archive`.
   - `lcmdr_exit_report` (离职报备, no ID/ID card): (Name + Normalized Station) -> unique Name fallback.
2. Time window & return-rider handling:
   - Covers `prev_month_1st .. latest` (previous month + settlement month + next-month check period)
     to catch offboarded riders who run orders without re-onboarding.
   - If `lcmdr_archive` shows active status (`在职`) with a newer `入职日期`, exit records earlier than
     that onboarding date are ignored.
3. Multi-record / multi-type formatting:
   - Sorted descending by date, deduplicated, joined with Chinese semicolon `；`.
   - Format matches `abnormal_riders.py`: `【档案状态】类型：日期审批(类别)`.
   - Rejected / cancelled / withdrawn records are NOT counted as valid exit processes,
     but remain visible in `蓝橙离职流程备注` for finance audit.
   - Riders with a valid exit process who still have active orders (>= N-3) get `(疑似回流复跑)` appended.
4. N-3 3-state abnormal evaluation (N = latest order date in rider_detail_next / rider_detail):
   - `last_active_date >= N - 3` -> `正常`
   - `last_active_date < N - 3` and has valid exit -> `异常-有离职流程`
   - `last_active_date < N - 3` and no valid exit -> `异常-无离职流程（重点预警）`
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

import pandas as pd

from abnormal_riders import normalize_date

_INVALID_APPROVAL_MARKERS = ("驳回", "撤销", "取消", "作废", "拒绝", "不通过", "撤回")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("none", "nan", "nat") else s


def _norm_rid(val: Any) -> str:
    s = _clean_str(val)
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".", 1)[0]
    return s


def _norm_station(name: str) -> str:
    s = _clean_str(name).replace("（", "(").replace("）", ")").replace(" ", "")
    s = re.sub(r"(?:_新专送|-新专送|-UB|_UB)$", "", s, flags=re.IGNORECASE)
    return s.replace("-", "").replace("_", "").lower()


def _find_col(cols: list[str], exacts: tuple[str, ...], contains: tuple[str, ...] = ()) -> str | None:
    norm_map = {re.sub(r"\s+", "", str(c)).lower(): c for c in cols}
    for cand in exacts:
        k = re.sub(r"\s+", "", cand).lower()
        if k in norm_map:
            return norm_map[k]
    for sub in contains:
        ns = re.sub(r"\s+", "", sub).lower()
        for k, orig in norm_map.items():
            if ns and ns in k:
                return orig
    return None


def _parse_iso_date(val: Any) -> dt.date | None:
    s = normalize_date(val)
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _prev_month_first_day(month: str) -> dt.date | None:
    m = re.match(r"^(\d{4})-(\d{1,2})", str(month or "").strip())
    if not m:
        return None
    y, mon = int(m.group(1)), int(m.group(2))
    py, pm = (y - 1, 12) if mon == 1 else (y, mon - 1)
    return dt.date(py, pm, 1)


def _is_valid_approval(status_text: str) -> bool:
    s = _clean_str(status_text)
    if not s:
        return True
    return not any(marker in s for marker in _INVALID_APPROVAL_MARKERS)


def _extract_rider_active_dates(
    detail_frames: list[pd.DataFrame],
) -> tuple[dt.date | None, dict[str, dt.date]]:
    """Return (global_latest_date_N, {rider_id: rider_last_active_date}) for rows with orders > 0."""
    global_max: dt.date | None = None
    rider_last: dict[str, dt.date] = {}

    for df in detail_frames:
        if df is None or df.empty:
            continue
        cols = [str(c) for c in df.columns]
        rid_col = _find_col(cols, ("骑手ID", "骑手id", "配送员ID"), ("骑手id",))
        date_col = _find_col(cols, ("日期", "统计日期", "账单日期", "跑单日期", "考核日期"), ("日期",))
        ord_col = _find_col(cols, ("有效完成单", "完成单量", "总单量", "完成单", "单量"), ("完成单", "单量"))
        if not (rid_col and date_col):
            continue
        rids = df[rid_col].tolist()
        dates = df[date_col].tolist()
        ords = df[ord_col].tolist() if ord_col else [1] * len(df)
        for r_val, d_val, o_val in zip(rids, dates, ords):
            rid = _norm_rid(r_val)
            if not rid:
                continue
            if ord_col:
                try:
                    if float(o_val or 0) <= 0:
                        continue
                except (TypeError, ValueError):
                    continue
            d_obj = _parse_iso_date(d_val)
            if d_obj is None:
                continue
            if global_max is None or d_obj > global_max:
                global_max = d_obj
            prev = rider_last.get(rid)
            if prev is None or d_obj > prev:
                rider_last[rid] = d_obj

    return global_max, rider_last


def compute_abnormal_and_exit_remarks(
    roster: list[dict[str, str]],
    frames: dict[str, pd.DataFrame],
    *,
    month: str = "",
) -> dict[str, Any]:
    """Evaluate `是否异常` (N-3 3-state) and `蓝橙离职流程备注` for every rider in `roster`."""
    window_start = _prev_month_first_day(month)

    # 1. Build archive index: rider_id -> {id_card, work_status, onboard_date}, id_card -> set(rider_ids)
    archive_by_rid: dict[str, dict[str, Any]] = {}
    id_card_to_rids: dict[str, set[str]] = {}
    arc_df = frames.get("lcmdr_archive")
    if arc_df is None or arc_df.empty:
        arc_df = frames.get("lcmdr_rider_archive")
    if arc_df is not None and not arc_df.empty:
        cols = [str(c) for c in arc_df.columns]
        rid_c = _find_col(cols, ("骑手ID", "骑手id", "人员ID"), ("骑手id",))
        idc_c = _find_col(cols, ("身份证号", "身份证", "证件号"), ("身份证", "证件"))
        st_c = _find_col(cols, ("在职状态", "人员状态", "合作状态", "状态"), ("在职", "状态"))
        onb_c = _find_col(cols, ("入职日期", "合作日期", "首跑日期"), ("入职", "合作日期"))
        for _, row in arc_df.iterrows():
            rid = _norm_rid(row.get(rid_c)) if rid_c else ""
            idc = _clean_str(row.get(idc_c)).upper() if idc_c else ""
            st = _clean_str(row.get(st_c)) if st_c else ""
            onb = _parse_iso_date(row.get(onb_c)) if onb_c else None
            if rid:
                prev = archive_by_rid.get(rid)
                # Keep newest onboarding record when rider appears multiple times in archive
                if prev is None or (onb and (prev["onboard_date"] is None or onb >= prev["onboard_date"])):
                    archive_by_rid[rid] = {
                        "id_card": idc or (prev["id_card"] if prev else ""),
                        "work_status": st or (prev["work_status"] if prev else ""),
                        "onboard_date": onb or (prev["onboard_date"] if prev else None),
                    }
            if idc and rid:
                id_card_to_rids.setdefault(idc, set()).add(rid)

    # 2. Build roster name indices for `lcmdr_exit_report` (which has no ID / ID card)
    name_station_to_rids: dict[tuple[str, str], set[str]] = {}
    name_to_rids: dict[str, set[str]] = {}
    roster_rids: set[str] = set()
    for p in roster:
        rid = _norm_rid(p.get("rider_id"))
        nm = _clean_str(p.get("rider_name"))
        tm = _norm_station(p.get("team", ""))
        if not rid:
            continue
        roster_rids.add(rid)
        if nm:
            name_to_rids.setdefault(nm, set()).add(rid)
            if tm:
                name_station_to_rids.setdefault((nm, tm), set()).add(rid)

    # 3. Collect exit records from 3 Lanorange sources
    # Each entry per rid: (date_sort_key, remark_str, is_valid_approval)
    records_by_rid: dict[str, list[tuple[dt.date, str, bool]]] = {}

    def _add_record(rid: str, rec_date: dt.date | None, kind_label: str, approval: str, category: str) -> None:
        if not rid or rid not in roster_rids:
            return
        # Window filter: prev_month_1st .. latest
        if window_start is not None and rec_date is not None and rec_date < window_start:
            return
        arc = archive_by_rid.get(rid, {})
        arc_status = arc.get("work_status") or "未知"
        onb_date = arc.get("onboard_date")
        # Return-rider guard: if currently 在职 with a newer onboarding date, ignore old pre-onboard exit
        if "在职" in arc_status and "离" not in arc_status and onb_date and rec_date and rec_date < onb_date:
            return
        d_str = rec_date.isoformat() if rec_date else ""
        cat_part = f"({category})" if category else ""
        text = f"【{arc_status}】{kind_label}：{d_str}{approval}{cat_part}"
        is_valid = _is_valid_approval(approval)
        records_by_rid.setdefault(rid, []).append((rec_date or dt.date(1900, 1, 1), text, is_valid))

    # 3a. 骑手离职 (lcmdr_exit) & 批量离职 (lcmdr_batch_exit / 兼容别名 lcmdr_exit_batch)
    for ds_keys, kind_label, date_cands, app_cands, cat_cands in (
        (
            ("lcmdr_exit",),
            "骑手离职",
            ("解除申请日期", "离职日期", "申请日期", "提交时间"),
            ("审核状态", "审批状态", "状态"),
            ("解除合作类别", "离职类型", "离职原因", "类型"),
        ),
        (
            ("lcmdr_batch_exit", "lcmdr_exit_batch"),
            "批量离职",
            ("最后跑单日", "解除申请日期", "离职日期", "提交时间"),
            ("状态", "审核状态", "审批状态"),
            ("解除合作类别", "离职类型", "类型"),
        ),
    ):
        df = None
        for k in ds_keys:
            cand = frames.get(k)
            if cand is not None and not cand.empty:
                df = cand
                break
        if df is None or df.empty:
            continue
        cols = [str(c) for c in df.columns]
        rid_c = _find_col(cols, ("骑手ID", "骑手id", "人员ID"), ("骑手id",))
        idc_c = _find_col(cols, ("身份证号", "身份证", "证件号"), ("身份证", "证件"))
        date_c = _find_col(cols, date_cands, ("日期", "时间", "跑单日"))
        app_c = _find_col(cols, app_cands, ("审核", "审批", "状态"))
        cat_c = _find_col(cols, cat_cands, ("类别", "类型", "原因"))
        for _, row in df.iterrows():
            rid = _norm_rid(row.get(rid_c)) if rid_c else ""
            idc = _clean_str(row.get(idc_c)).upper() if idc_c else ""
            rec_date = _parse_iso_date(row.get(date_c)) if date_c else None
            approval = _clean_str(row.get(app_c)) if app_c else ""
            category = _clean_str(row.get(cat_c)) if cat_c else ""

            matched_rids: set[str] = set()
            if rid and rid in roster_rids:
                matched_rids.add(rid)
            elif idc and idc in id_card_to_rids:
                matched_rids.update(r for r in id_card_to_rids[idc] if r in roster_rids)
            for m_rid in matched_rids:
                _add_record(m_rid, rec_date, kind_label, approval, category)

    # 3b. 离职报备 (lcmdr_exit_report — no rider_id / id_card; match Name + Station -> unique Name fallback)
    rep_df = frames.get("lcmdr_exit_report")
    if rep_df is not None and not rep_df.empty:
        cols = [str(c) for c in rep_df.columns]
        name_c = _find_col(cols, ("发起人", "骑手姓名", "姓名", "离职员工"), ("发起人", "姓名"))
        st_c = _find_col(cols, ("站点名称", "团队名称", "站点", "归属"), ("站点", "团队"))
        date_c = _find_col(cols, ("提交时间", "报备日期", "申请日期", "创建时间"), ("时间", "日期"))
        app_c = _find_col(cols, ("审批状态", "审核状态", "状态"), ("审批", "审核", "状态"))
        cat_c = _find_col(cols, ("离职类型", "报备类型", "解除合作类别"), ("类型", "类别"))
        for _, row in rep_df.iterrows():
            nm = _clean_str(row.get(name_c)) if name_c else ""
            if not nm:
                continue
            st_norm = _norm_station(row.get(st_c)) if st_c else ""
            rec_date = _parse_iso_date(row.get(date_c)) if date_c else None
            approval = _clean_str(row.get(app_c)) if app_c else ""
            category = _clean_str(row.get(cat_c)) if cat_c else ""

            matched_rids = set()
            if st_norm and (nm, st_norm) in name_station_to_rids:
                matched_rids.update(name_station_to_rids[(nm, st_norm)])
            elif nm in name_to_rids and len(name_to_rids[nm]) == 1:
                matched_rids.update(name_to_rids[nm])
            for m_rid in matched_rids:
                _add_record(m_rid, rec_date, "离职报备", approval, category)

    # 4. Evaluate N-3 abnormal state & format final remarks
    latest_n, rider_last_active = _extract_rider_active_dates([
        frames.get("rider_detail_next", pd.DataFrame()),
        frames.get("rider_detail", pd.DataFrame()),
    ])
    cutoff = (latest_n - dt.timedelta(days=3)) if latest_n is not None else None

    result_by_rid: dict[str, dict[str, Any]] = {}
    counts = {"normal": 0, "abnormal_with_exit": 0, "abnormal_no_exit": 0, "with_remark": 0}

    for rid in roster_rids:
        recs = records_by_rid.get(rid, [])
        recs_sorted = sorted(recs, key=lambda x: x[0], reverse=True)
        seen_txt: set[str] = set()
        uniq_texts: list[str] = []
        has_valid_exit = False
        for _, txt, is_v in recs_sorted:
            if is_v:
                has_valid_exit = True
            if txt not in seen_txt:
                seen_txt.add(txt)
                uniq_texts.append(txt)

        last_d = rider_last_active.get(rid)
        is_recent = bool(cutoff is None or (last_d is not None and last_d >= cutoff))

        if is_recent:
            abn_status = "正常"
            counts["normal"] += 1
            if has_valid_exit:
                uniq_texts.append("(疑似回流复跑)")
        elif has_valid_exit:
            abn_status = "异常-有离职流程"
            counts["abnormal_with_exit"] += 1
        else:
            abn_status = "异常-无离职流程（重点预警）"
            counts["abnormal_no_exit"] += 1

        remark = "；".join(uniq_texts)
        if remark:
            counts["with_remark"] += 1
        result_by_rid[rid] = {
            "abnormal_status": abn_status,
            "exit_remark": remark,
            "has_valid_exit": has_valid_exit,
            "last_active_date": last_d.isoformat() if last_d else "",
        }

    return {
        "latest_date_n": latest_n.isoformat() if latest_n else "",
        "cutoff_date": cutoff.isoformat() if cutoff else "",
        "by_rid": result_by_rid,
        "counts": counts,
    }
