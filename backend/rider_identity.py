"""Xiaoxiang rider identity resolution across Lighthouse, LanOrange, and application roster.

Priority for ID card resolution:
1. Lighthouse rider archive (by rider ID)
2. LanOrange rider archive (by rider ID, unique only)
3. LanOrange rider archive (by station + name, unique only; station supports exact,
   keyword map, and station_core normalization matching LanOrange price lookup)
4. Application roster fallback
"""
from __future__ import annotations

from collections import defaultdict
import os
from pathlib import Path
import re

from station_names import station_core


def _column(frame, names):
    for name in names:
        for column in frame.columns:
            if name in str(column):
                return column
    return None


def _exact_or_contains_column(frame, exact_names, contains_names=()):
    cols = list(frame.columns)
    for target in exact_names:
        for column in cols:
            if str(column).strip() == target:
                return column
    for name in contains_names:
        for column in cols:
            if name in str(column):
                return column
    return None


def _text(value) -> str:
    if value is None:
        return ''
    text = str(value).strip()
    return '' if text.lower() in ('', 'nan', 'none', 'nat') else text


def norm_rider_id(value) -> str:
    text = _text(value).strip("'\"")
    if text.endswith('.0') and text[:-2].isdigit():
        text = text[:-2]
    return re.sub(r'\s+', '', text)


def norm_idcard(value) -> str:
    text = _text(value).strip("'\"")
    return re.sub(r'\s+', '', text).upper()


def norm_name(value) -> str:
    return re.sub(r'\s+', '', _text(value))


def norm_site(value) -> str:
    text = _text(value)
    for ch in (' ', '\u3000', '\xa0', '\n', '\t', '\r'):
        text = text.replace(ch, '')
    return text


def _is_lanorange_archive(path: Path, columns=None) -> bool:
    name = path.name
    if '灯塔' in name:
        return False
    if '蓝橙' in name:
        return True
    if columns is not None:
        col_set = {str(c).strip() for c in columns}
        if {'项目', '在职状态', '骑手类型'}.issubset(col_set):
            return True
    return False


def _candidate_sites(station: str, sites_by_core: dict[str, set[str]] | None = None,
                     keyword_map: dict[str, str] | None = None) -> list[str]:
    """Return ordered candidate normalized station names matching LanOrange price station logic."""
    raw = norm_site(station)
    if not raw:
        return []
    candidates: list[str] = [raw]
    seen = {raw}

    def _add(site_name: str):
        s = norm_site(site_name)
        if s and s not in seen:
            seen.add(s)
            candidates.append(s)

    if keyword_map:
        mapped = keyword_map.get(raw)
        if mapped:
            _add(mapped)
        alt_raw = raw.replace('店', '站') if '店' in raw else raw.replace('站', '店')
        if alt_raw != raw:
            _add(alt_raw)
            mapped_alt = keyword_map.get(alt_raw)
            if mapped_alt:
                _add(mapped_alt)

    core = station_core(raw)
    if core and sites_by_core:
        for site_name in sorted(sites_by_core.get(core, ())):
            _add(site_name)

    return candidates


def resolve_lanorange_site_name_card(
    station: str,
    name: str,
    cards_by_site_name: dict[tuple[str, str], set[str] | str],
    sites_by_core: dict[str, set[str]] | None = None,
    keyword_map: dict[str, str] | None = None,
) -> str:
    """Resolve unique ID card by (station, name) with exact -> keyword/core station fallback.

    Supports both:
    - cards_by_site_name mapping (norm_site, norm_name) -> set[str] (preferred, preserves ambiguity)
    - cards_by_site_name mapping (norm_site, norm_name) -> str (single unique card)
    """
    n_name = norm_name(name)
    raw_site = norm_site(station)
    if not raw_site or not n_name or not cards_by_site_name:
        return ''

    def _extract_cards(site_key: str) -> set[str]:
        val = cards_by_site_name.get((site_key, n_name))
        if not val:
            return set()
        if isinstance(val, str):
            return {val}
        return {c for c in val if c}

    # 1. Exact station + name match
    exact_cards = _extract_cards(raw_site)
    if exact_cards:
        return next(iter(exact_cards)) if len(exact_cards) == 1 else ''

    # 2. Keyword map / store-station swap / station_core fallback
    fallback_sites = _candidate_sites(raw_site, sites_by_core=sites_by_core, keyword_map=keyword_map)[1:]
    if not fallback_sites:
        return ''

    # Try keyword-mapped stations first (before broader core group), then aggregate core candidates.
    matched_cards: set[str] = set()
    for cand_site in fallback_sites:
        matched_cards.update(_extract_cards(cand_site))
    return next(iter(matched_cards)) if len(matched_cards) == 1 else ''


class IdentityResolver:
    """Four-tier Xiaoxiang rider identity resolver."""

    def __init__(
        self,
        lighthouse_by_rid: dict[str, dict] | None = None,
        lanorange_cards_by_rid: dict[str, set[str]] | None = None,
        lanorange_cards_by_site_name: dict[tuple[str, str], set[str]] | None = None,
        lanorange_sites_by_core: dict[str, set[str]] | None = None,
    ):
        self.lighthouse_by_rid: dict[str, dict] = lighthouse_by_rid or {}
        self._lc_cards_by_rid: dict[str, set[str]] = lanorange_cards_by_rid or {}
        self.lanorange_card_by_rid: dict[str, str] = {
            k: next(iter(v)) for k, v in self._lc_cards_by_rid.items() if len(v) == 1
        }
        self._lc_cards_by_site_name: dict[tuple[str, str], set[str]] = lanorange_cards_by_site_name or {}
        self.lanorange_sites_by_core: dict[str, set[str]] = lanorange_sites_by_core or {}

    @property
    def lighthouse_count(self) -> int:
        return len(self.lighthouse_by_rid)

    @property
    def lanorange_id_count(self) -> int:
        return len(self.lanorange_card_by_rid)

    def get_lighthouse(self, rider_id: str) -> dict:
        rid = norm_rider_id(rider_id)
        return self.lighthouse_by_rid.get(rid, {}) if rid else {}

    def resolve_idcard(
        self,
        rider_id: str = '',
        station: str = '',
        name: str = '',
        apply_idcard: str = '',
        keyword_map: dict[str, str] | None = None,
    ) -> str:
        rid = norm_rider_id(rider_id)
        # 1. Lighthouse archive (by rider ID)
        if rid:
            lh_card = norm_idcard(self.lighthouse_by_rid.get(rid, {}).get('idcard', ''))
            if lh_card:
                return lh_card
            # 2. LanOrange archive (by rider ID, unique only)
            lc_card = self.lanorange_card_by_rid.get(rid, '')
            if lc_card:
                return lc_card
        # 3. LanOrange archive (by station + name, unique only, with keyword/core station fallback)
        if station and name:
            sn_card = resolve_lanorange_site_name_card(
                station,
                name,
                self._lc_cards_by_site_name,
                sites_by_core=self.lanorange_sites_by_core,
                keyword_map=keyword_map,
            )
            if sn_card:
                return sn_card
        # 4. Application roster fallback
        return norm_idcard(apply_idcard)

    def resolve_phone(self, rider_id: str = '', apply_phone: str = '') -> str:
        rid = norm_rider_id(rider_id)
        if rid:
            lh_phone = _text(self.lighthouse_by_rid.get(rid, {}).get('phone', ''))
            if lh_phone:
                return lh_phone
        return _text(apply_phone)


def load_identity_resolver(folder, read_excel=None) -> IdentityResolver:
    """Load Lighthouse and LanOrange rider archives from source folder into an IdentityResolver."""
    paths = [
        Path(root) / name
        for root, _, files in os.walk(folder)
        for name in sorted(files)
        if not name.startswith('~$')
        and ('骑手档案' in name or '员工档案' in name)
        and name.lower().endswith(('.xlsx', '.xls', '.csv'))
    ]
    if not paths:
        return IdentityResolver()

    if read_excel is None:
        import pandas as pd

        def _default_read(path):
            p = Path(path)
            if p.suffix.lower() == '.csv':
                for enc in ('utf-8-sig', 'gb18030', 'utf-8'):
                    try:
                        return pd.read_csv(p, dtype=object, encoding=enc)
                    except UnicodeError:
                        continue
                return pd.read_csv(p, dtype=object)
            try:
                return pd.read_excel(p, sheet_name=0, dtype=object, engine='calamine')
            except Exception:
                return pd.read_excel(p, sheet_name=0, dtype=object)

        read_excel = _default_read

    lighthouse_by_rid: dict[str, dict] = {}
    lc_cards_by_rid: dict[str, set[str]] = defaultdict(set)
    lc_cards_by_site_name: dict[tuple[str, str], set[str]] = defaultdict(set)
    lc_sites_by_core: dict[str, set[str]] = defaultdict(set)

    # Process Lighthouse files before LanOrange files for determinism.
    sorted_paths = sorted(paths, key=lambda p: (1 if '蓝橙' in p.name else 0, str(p)))
    for path in sorted_paths:
        try:
            frame = read_excel(path)
        except Exception:
            continue
        if frame is None or not hasattr(frame, 'columns'):
            continue

        is_lc = _is_lanorange_archive(path, frame.columns)
        rid_col = _exact_or_contains_column(frame, ('骑手ID', '骑手id', '骑手编号'), ('骑手ID', '骑手id', '骑手编号'))
        name_col = _exact_or_contains_column(frame, ('姓名', '骑手姓名'), ('姓名', '骑手姓名'))
        id_col = _exact_or_contains_column(frame, ('身份证号', '身份证号码', '身份证'), ('身份证号', '身份证'))
        phone_col = _exact_or_contains_column(frame, ('手机号', '手机号码', '电话号'), ('手机号', '手机号码', '电话号'))
        station_col = _exact_or_contains_column(frame, ('所属站点', '站点名称', '站点', '团队名称'), ('所属站点', '站点名称', '站点'))
        proj_col = _exact_or_contains_column(frame, ('项目',), ())

        if is_lc:
            if id_col is None:
                continue
            for _, row in frame.iterrows():
                if proj_col is not None:
                    proj = _text(row[proj_col])
                    if proj and '小象' not in proj:
                        continue
                card = norm_idcard(row[id_col])
                if not card:
                    continue
                rid = norm_rider_id(row[rid_col]) if rid_col is not None else ''
                if rid:
                    lc_cards_by_rid[rid].add(card)
                site_raw = _text(row[station_col]) if station_col is not None else ''
                site_key = norm_site(site_raw)
                r_name = norm_name(row[name_col]) if name_col is not None else ''
                if site_key:
                    core = station_core(site_key)
                    if core:
                        lc_sites_by_core[core].add(site_key)
                    if r_name:
                        lc_cards_by_site_name[(site_key, r_name)].add(card)
        else:
            if rid_col is None:
                continue
            for _, row in frame.iterrows():
                rid = norm_rider_id(row[rid_col])
                if not rid:
                    continue
                info = lighthouse_by_rid.setdefault(rid, {})
                for key, column, cleaner in (
                    ('name', name_col, _text),
                    ('idcard', id_col, norm_idcard),
                    ('phone', phone_col, _text),
                    ('station', station_col, _text),
                ):
                    value = cleaner(row[column]) if column is not None else ''
                    if value and not info.get(key):
                        info[key] = value

    return IdentityResolver(
        lighthouse_by_rid=lighthouse_by_rid,
        lanorange_cards_by_rid=dict(lc_cards_by_rid),
        lanorange_cards_by_site_name=dict(lc_cards_by_site_name),
        lanorange_sites_by_core=dict(lc_sites_by_core),
    )


def load_archive(folder, read_excel=None):
    """Backward-compatible helper returning Lighthouse rider archive dict keyed by rider ID."""
    return load_identity_resolver(folder, read_excel=read_excel).lighthouse_by_rid
