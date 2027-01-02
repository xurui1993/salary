"""多城市风神骑手月度UB账单汇总：高速 calamine 读 + xlsxwriter 流式写，不生成汇总说明子表。"""
from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

from download_archive import archive_filename
from fengshen_activity_trace import (
    MONTHLY_ACTIVITY_SHEETS,
    _activity_sheet_extra_fills,
    _activity_sheet_highlight_cols,
)
from fengshen_bill import BillCollectionError
from fengshen_excel_fast import (
    StyledWorkbookWriter,
    fast_read_all_sheets,
)
from parttime_source import label

SUMMARY_CITY = '多城市汇总'
SUMMARY_SHEET_TITLE = '骑手月度账单汇总'
CITY_HEADER = '城市'
MAX_EXCEL_ROWS = 1_048_575


def _source_path(root, info):
    path = (root / info['relative_path']).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise BillCollectionError('汇总来源文件归属无效')
    if info.get('sha256') is not None:
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if (digest != info['sha256']
                or (info.get('bytes') is not None and path.stat().st_size != info['bytes'])):
            raise BillCollectionError('汇总来源文件完整性校验失败')
    return path


def _summary_sheet_title(part_index):
    if part_index <= 1:
        return SUMMARY_SHEET_TITLE
    return f'{SUMMARY_SHEET_TITLE}_{part_index}'


def _locate_ub_header_index(rows: list[list]) -> int:
    for idx, row in enumerate(rows[:12]):
        cleaned = [label(v) for v in row]
        if '账单ID' in cleaned and '骑手ID' in cleaned:
            return idx
    return 0


def _extract_city_bill_and_activities(path: Path) -> tuple[list[str], list[str], list[list], dict[str, tuple[list[str], list[list]]]]:
    all_sheets = fast_read_all_sheets(path)
    if not all_sheets or not all_sheets[0][1]:
        raise BillCollectionError('汇总来源缺少表头')
    bill_rows_raw = all_sheets[0][1]
    hdr_idx = _locate_ub_header_index(bill_rows_raw)
    raw_hdr = list(bill_rows_raw[hdr_idx])
    while raw_hdr and (raw_hdr[-1] is None or str(raw_hdr[-1]).strip() == ''):
        raw_hdr.pop()
    if not raw_hdr:
        raise BillCollectionError('汇总来源缺少表头')
    headers = [str(v).strip() if isinstance(v, str) else str(v or '') for v in raw_hdr]
    header_labels = [label(v) for v in headers]
    n_cols = len(headers)

    data_rows: list[list] = []
    for row in bill_rows_raw[hdr_idx + 1:]:
        if len(row) > n_cols and any(v not in (None, '') for v in row[n_cols:]):
            raise BillCollectionError('汇总来源存在无表头的数据列')
        row_slice = list(row[:n_cols])
        if any(v not in (None, '') for v in row_slice):
            data_rows.append(row_slice)

    act_map: dict[str, tuple[list[str], list[list]]] = {}
    for sname, srows in all_sheets[1:]:
        if sname not in MONTHLY_ACTIVITY_SHEETS or not srows:
            continue
        ahdr = [str(v or '').strip() for v in srows[0]]
        while ahdr and ahdr[-1] == '':
            ahdr.pop()
        if not ahdr:
            continue
        adata = [list(r[:len(ahdr)]) for r in srows[1:] if any(v not in (None, '') for v in r[:len(ahdr)])]
        if adata:
            act_map[sname] = (ahdr, adata)
    return headers, header_labels, data_rows, act_map


def build_rider_monthly_summaries(root, config, files, items, cancelled, report=None):
    if 'rider_monthly' not in config.get('datasets', ()) or len(config.get('cities', ())) < 2:
        return []
    report = report or (lambda _message: None)
    root = Path(root).resolve()
    wanted = [value for value in items if value.get('dataset') == 'rider_monthly']
    city_order = {city: index for index, city in enumerate(config['cities'])}
    results = []
    for month in sorted({value['start'][:7] for value in wanted}):
        if cancelled.is_set():
            return results
        selected = [value for value in wanted if value['start'][:7] == month]
        successful = {value['city'] for value in selected if value.get('status') == 'success'}
        by_city = {}
        for info in files:
            if (info.get('dataset') == 'rider_monthly' and info.get('artifact_role') != 'summary'
                    and info.get('start', '')[:7] == month and info.get('city') in successful):
                by_city.setdefault(info['city'], info)
        sources = sorted(by_city.values(),
                         key=lambda value: (city_order.get(value['city'], len(city_order)), value['city']))
        if not sources:
            continue
        if len(sources) != len(successful) or {value['city'] for value in sources} != successful:
            raise BillCollectionError('多城市骑手月度账单的成功城市成品不完整')
        if len(sources) < 2:
            continue
        first, last = selected[0]['start'], selected[0]['end']
        if any(value['start'] != first or value['end'] != last for value in selected):
            raise BillCollectionError('同月各城市骑手月度账单周期不一致，未生成汇总')
        source_paths = [(value['city'], _source_path(root, value)) for value in sources]
        name = archive_filename(SUMMARY_CITY, 'rider_monthly', first, last, suffix='.xlsx',
                                stamp=config.get('archive_created_at'))
        target = root / name
        if target.exists():
            raise BillCollectionError('汇总文件已存在，未覆盖')

        merged_headers: list[str] | None = None
        expected_labels: list[str] | None = None
        merged_bill_rows: list[list] = []
        merged_acts: dict[str, tuple[list[str], list[list]]] = {}

        if cancelled.is_set():
            raise BillCollectionError('下载任务已取消，未生成汇总')
        from concurrent.futures import ThreadPoolExecutor
        workers = min(4, len(source_paths))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='ub-sum-read') as pool:
                extracted = list(pool.map(lambda item: _extract_city_bill_and_activities(item[1]), source_paths))
        else:
            extracted = [_extract_city_bill_and_activities(p) for _, p in source_paths]

        for position, ((city, _path), (headers, header_labels, data_rows, act_map)) in enumerate(zip(source_paths, extracted), 1):
            if cancelled.is_set():
                raise BillCollectionError('下载任务已取消，未生成汇总')
            report(f'[汇总] 正在合并 {city}（{position}/{len(source_paths)}）')
            if merged_headers is None:
                merged_headers = headers
                expected_labels = header_labels
            elif header_labels != expected_labels:
                raise BillCollectionError('多城市骑手月度账单表头不一致，未生成汇总')
            for r in data_rows:
                merged_bill_rows.append([str(city), *r])
            for sname, (ahdr, adata) in act_map.items():
                if sname not in merged_acts:
                    merged_acts[sname] = (ahdr, list(adata))
                elif merged_acts[sname][0] == ahdr:
                    merged_acts[sname][1].extend(adata)

        if not merged_headers:
            raise BillCollectionError('汇总来源缺少表头')

        temporary = root / ('.汇总临时_' + uuid.uuid4().hex + '.xlsx')
        try:
            with StyledWorkbookWriter(temporary) as writer:
                full_headers = [CITY_HEADER, *merged_headers]
                if not merged_bill_rows:
                    writer.write_sheet(_summary_sheet_title(1), full_headers, [], parse_dates=True, autofilter=True)
                else:
                    for part_idx, offset in enumerate(range(0, len(merged_bill_rows), MAX_EXCEL_ROWS), start=1):
                        chunk = merged_bill_rows[offset:offset + MAX_EXCEL_ROWS]
                        writer.write_sheet(
                            _summary_sheet_title(part_idx),
                            full_headers,
                            chunk,
                            parse_dates=True,
                            autofilter=True,
                        )
                # Append merged native activity sheets (NO 汇总说明 sheet!)
                for sname in MONTHLY_ACTIVITY_SHEETS:
                    if sname not in merged_acts:
                        continue
                    ahdr, arows = merged_acts[sname]
                    if not arows:
                        continue
                    writer.write_sheet(
                        sname,
                        ahdr,
                        arows,
                        highlight_cols=_activity_sheet_highlight_cols(sname, ahdr),
                        extra_fills=_activity_sheet_extra_fills(sname, ahdr),
                        parse_dates=True,
                        autofilter=True,
                    )
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink(missing_ok=True)

        with target.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        report(f'[汇总] 多城市骑手月度账单已生成：{name}')
        results.append({
            'city': SUMMARY_CITY,
            'dataset': 'rider_monthly',
            'start': first,
            'end': last,
            'name': name,
            'relative_path': str(target.relative_to(root)),
            'bytes': target.stat().st_size,
            'sha256': digest,
            'artifact_role': 'summary',
        })
    return results
