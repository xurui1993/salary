"""Merge per-city invitation workbooks into one multi-city summary workbook (邀请记录汇总 + optional 风神线上拉线 + 骑手详情明细 + 线下内推)."""
from pathlib import Path

from fengshen_activity_trace import ONLINE_PUSH_HEADERS, ONLINE_PUSH_SHEET_TITLE
from fengshen_bill import BillCollectionError
from fengshen_excel_fast import fast_read_all_sheets
from fengshen_invite_enrichment import OFFLINE_REFERRAL_HEADERS, OFFLINE_REFERRAL_SHEET_TITLE
from fengshen_invite_progress import RIDER_DETAIL_HEADERS, RIDER_DETAIL_SHEET_TITLE
from fengshen_merchant_exports import HEADERS, HEADERS_38, write_invitation_workbook


def _date_sort_key(value) -> str:
    if value is None or value == "":
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value).strip()[:10]


def merge_invitation_workbooks(sources, target, scope):
    """Merge all city invitation workbooks (30 or 38 cols + optional 风神线上拉线 + 骑手详情明细 + 线下内推)."""
    sources = [Path(source) for source in sources]
    if len(sources) < 2:
        raise BillCollectionError("邀请记录汇总至少需要两个城市文件")
    target = Path(target)
    expected_header = None
    merged_rows = []
    merged_online_push = []
    has_detail_sheet = False
    merged_details = []
    has_offline_sheet = False
    merged_offline = []

    for source in sources:
        if source.is_symlink() or not source.is_file():
            raise BillCollectionError("邀请记录城市文件不可用，未生成汇总")
        sheets = fast_read_all_sheets(source)
        if not sheets or not sheets[0][1]:
            raise BillCollectionError("邀请记录城市文件表头不一致，未生成汇总")
        rows = sheets[0][1]
        header = [str(value or '').strip() for value in rows[0]]
        if header not in (HEADERS, HEADERS_38):
            raise BillCollectionError("邀请记录城市文件表头不一致，未生成汇总")
        if expected_header is None:
            expected_header = header
        elif header != expected_header:
            raise BillCollectionError("邀请记录城市文件表头不一致，未生成汇总")
        for row in rows[1:]:
            values = list(row)
            if len(values) > len(expected_header):
                raise BillCollectionError("邀请记录城市文件列数变化，未生成汇总")
            if len(values) < len(expected_header):
                values += [''] * (len(expected_header) - len(values))
            if not any(v not in (None, '') for v in values):
                continue
            merged_rows.append(values)

        sheet_map = {name: srows for name, srows in sheets[1:]}
        push_rows = sheet_map.get(ONLINE_PUSH_SHEET_TITLE)
        if push_rows:
            push_hdr = [str(value or '').strip() for value in push_rows[0]]
            if push_hdr != ONLINE_PUSH_HEADERS:
                raise BillCollectionError(f"{ONLINE_PUSH_SHEET_TITLE}子表表头不一致，未生成汇总")
            for row in push_rows[1:]:
                values = list(row)
                if len(values) > len(ONLINE_PUSH_HEADERS):
                    raise BillCollectionError(f"{ONLINE_PUSH_SHEET_TITLE}子表列数变化，未生成汇总")
                if len(values) < len(ONLINE_PUSH_HEADERS):
                    values += [''] * (len(ONLINE_PUSH_HEADERS) - len(values))
                if not any(v not in (None, '') for v in values):
                    continue
                merged_online_push.append(values)

        det_rows = sheet_map.get(RIDER_DETAIL_SHEET_TITLE)
        if det_rows:
            has_detail_sheet = True
            det_hdr = [str(value or '').strip() for value in det_rows[0]]
            if det_hdr != RIDER_DETAIL_HEADERS:
                raise BillCollectionError(f"{RIDER_DETAIL_SHEET_TITLE}子表表头不一致，未生成汇总")
            for row in det_rows[1:]:
                values = list(row)
                if len(values) > len(RIDER_DETAIL_HEADERS):
                    raise BillCollectionError(f"{RIDER_DETAIL_SHEET_TITLE}子表列数变化，未生成汇总")
                if len(values) < len(RIDER_DETAIL_HEADERS):
                    values += [''] * (len(RIDER_DETAIL_HEADERS) - len(values))
                if not any(v not in (None, '') for v in values):
                    continue
                merged_details.append(values)

        off_rows = sheet_map.get(OFFLINE_REFERRAL_SHEET_TITLE)
        if off_rows:
            has_offline_sheet = True
            off_hdr = [str(value or '').strip() for value in off_rows[0]]
            if off_hdr != OFFLINE_REFERRAL_HEADERS:
                raise BillCollectionError("线下内推子表表头不一致，未生成汇总")
            for row in off_rows[1:]:
                values = list(row)
                if len(values) > len(OFFLINE_REFERRAL_HEADERS):
                    raise BillCollectionError("线下内推子表列数变化，未生成汇总")
                if len(values) < len(OFFLINE_REFERRAL_HEADERS):
                    values += [''] * (len(OFFLINE_REFERRAL_HEADERS) - len(values))
                if not any(v not in (None, '') for v in values):
                    continue
                merged_offline.append(values)

    if has_offline_sheet:
        merged_offline.sort(key=lambda r: (_date_sort_key(r[2]), str(r[3] or "")), reverse=True)
    if has_detail_sheet:
        merged_details.sort(key=lambda r: (str(r[0] or ""), str(r[4] or ""), str(r[2] or ""), _date_sort_key(r[3])))

    write_invitation_workbook(
        target,
        merged_rows,
        sheet_title='邀请记录汇总',
        offline_rows=(merged_offline if has_offline_sheet else None),
        online_push_rows=(merged_online_push or None),
        rider_detail_rows=(merged_details if has_detail_sheet else None),
        include_progress=(expected_header == HEADERS_38),
    )
    return {
        'rows': len(merged_rows),
        'online_push_rows': len(merged_online_push),
        'rider_detail_rows': len(merged_details) if has_detail_sheet else 0,
        'offline_rows': len(merged_offline) if has_offline_sheet else 0,
        'sources': len(sources),
    }
