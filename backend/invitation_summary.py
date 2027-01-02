"""Merge per-city invitation workbooks into one multi-city summary workbook (fast calamine + xlsxwriter)."""
from pathlib import Path

from fengshen_bill import BillCollectionError
from fengshen_excel_fast import fast_read_all_sheets
from fengshen_merchant_exports import HEADERS, write_invitation_workbook


def merge_invitation_workbooks(sources, target, scope):
    """Merge all city invitation workbooks into one single-sheet summary workbook."""
    sources = [Path(source) for source in sources]
    if len(sources) < 2:
        raise BillCollectionError("邀请记录汇总至少需要两个城市文件")
    target = Path(target)
    merged_rows = []
    for source in sources:
        if source.is_symlink() or not source.is_file():
            raise BillCollectionError("邀请记录城市文件不可用，未生成汇总")
        sheets = fast_read_all_sheets(source)
        if not sheets or not sheets[0][1]:
            raise BillCollectionError("邀请记录城市文件表头不一致，未生成汇总")
        rows = sheets[0][1]
        header = [str(value or '').strip() for value in rows[0]]
        if header != HEADERS:
            raise BillCollectionError("邀请记录城市文件表头不一致，未生成汇总")
        for row in rows[1:]:
            values = list(row)
            if len(values) > len(HEADERS):
                raise BillCollectionError("邀请记录城市文件列数变化，未生成汇总")
            if len(values) < len(HEADERS):
                values += [''] * (len(HEADERS) - len(values))
            if not any(v not in (None, '') for v in values):
                continue
            merged_rows.append(values)
    write_invitation_workbook(target, merged_rows, sheet_title='邀请记录汇总')
    return {'rows': len(merged_rows), 'sources': len(sources)}
