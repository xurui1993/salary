"""Delivery-fee bill aggregation into standard daily rider_detail CSV and truncation guards."""
from __future__ import annotations

from collections import Counter
import csv
import datetime as dt
from pathlib import Path

from fengshen_bill import BillCollectionError

RIDER_DETAIL_HEADERS = ['日期', '团队ID', '团队名称', '骑手ID', '骑手姓名', '有效完成单']
SINGLE_TEAM_EXPORT_CAP = 2000


def is_completed_order_detail(detail_text: str) -> bool:
    """Keep completed orders (including overtime completed) and exclude failed/cancelled/abnormal."""
    text = str(detail_text or '').strip()
    return text.startswith('完成单')


def aggregate_delivery_fee_to_rider_detail(
    delivery_csv: str | Path,
    output_csv: str | Path,
    start_date: str,
    end_date: str,
) -> dict:
    """Stream-aggregate delivery_fee CSV into standard daily rider_detail CSV.

    Output columns: 日期, 团队ID, 团队名称, 骑手ID, 骑手姓名, 有效完成单.
    Raw delivery rows are never copied into output workbooks.
    """
    source = Path(delivery_csv)
    target = Path(output_csv)
    if not source.is_file():
        raise BillCollectionError('配送费日账单文件不存在，无法聚合骑手详情')

    required = ('账单时间', '团队ID', '团队名称', '骑手ID', '骑手名称', '详情')
    counts: Counter[tuple[str, str, str, str]] = Counter()
    names: dict[tuple[str, str, str, str], str] = {}
    total_rows = 0
    kept_rows = 0
    excluded_status_rows = 0
    out_of_range_rows = 0

    with source.open(encoding='utf-8-sig', newline='', errors='replace') as stream:
        reader = csv.reader(stream)
        header = [str(col or '').strip() for col in next(reader, ())]
        missing = [col for col in required if col not in header]
        if missing:
            raise BillCollectionError('配送费日账单缺少必要列：' + '、'.join(missing))
        i_time = header.index('账单时间')
        i_tid = header.index('团队ID')
        i_tname = header.index('团队名称')
        i_kid = header.index('骑手ID')
        i_kname = header.index('骑手名称')
        i_detail = header.index('详情')
        need_len = max(i_time, i_tid, i_tname, i_kid, i_kname, i_detail) + 1

        for row in reader:
            if not row or not any(str(cell).strip() for cell in row):
                continue
            total_rows += 1
            if len(row) < need_len:
                raise BillCollectionError('配送费日账单行列结构不完整，无法聚合骑手详情')
            if not is_completed_order_detail(row[i_detail]):
                excluded_status_rows += 1
                continue
            day = str(row[i_time] or '').strip()[:10]
            if len(day) != 10 or day < start_date or day > end_date:
                out_of_range_rows += 1
                continue
            team_id = str(row[i_tid] or '').strip()
            team_name = str(row[i_tname] or '').strip()
            rider_id = str(row[i_kid] or '').strip()
            rider_name = str(row[i_kname] or '').strip()
            if not rider_id or not team_name:
                continue
            key = (day, team_id, team_name, rider_id)
            counts[key] += 1
            if rider_name and key not in names:
                names[key] = rider_name
            kept_rows += 1

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8-sig', newline='') as out:
            writer = csv.writer(out)
            writer.writerow(RIDER_DETAIL_HEADERS)
            for key in sorted(counts.keys()):
                day, team_id, team_name, rider_id = key
                writer.writerow([day, team_id, team_name, rider_id, names.get(key, ''), counts[key]])
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)

    riders = {key[3] for key in counts}
    days = sorted({key[0] for key in counts})
    return {
        'total_delivery_rows': total_rows,
        'completed_order_rows': kept_rows,
        'excluded_non_completed_rows': excluded_status_rows,
        'out_of_range_rows': out_of_range_rows,
        'aggregated_rows': len(counts),
        'riders': len(riders),
        'date_min': days[0] if days else None,
        'date_max': days[-1] if days else None,
    }


def find_truncated_teams(csv_path: str | Path, limit: int = SINGLE_TEAM_EXPORT_CAP) -> dict[str, int]:
    """Return {team_id: row_count} for any team hitting the platform per-team export cap."""
    by_team: Counter[str] = Counter()
    with Path(csv_path).open(encoding='utf-8-sig', newline='', errors='replace') as stream:
        reader = csv.reader(stream)
        header = [str(col or '').strip() for col in next(reader, ())]
        if '团队ID' not in header:
            return {}
        ti = header.index('团队ID')
        for row in reader:
            if len(row) > ti and row[ti]:
                by_team[str(row[ti]).strip()] += 1
    return {tid: cnt for tid, cnt in by_team.items() if cnt >= limit}


def split_date_range(start: str, end: str) -> tuple[tuple[str, str], tuple[str, str]] | None:
    """Split an inclusive ISO date range [start, end] into two non-empty halves."""
    first = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    if first >= last:
        return None
    mid = first + dt.timedelta(days=(last - first).days // 2)
    return (
        (first.isoformat(), mid.isoformat()),
        ((mid + dt.timedelta(days=1)).isoformat(), last.isoformat()),
    )


def merge_detail_csvs(parts: list[Path], target: Path) -> Path:
    """Merge multiple rider_detail CSV parts sharing the same header into target."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.merge.tmp')
    header = None
    try:
        with temporary.open('w', encoding='utf-8-sig', newline='') as out:
            writer = csv.writer(out)
            for part in parts:
                with Path(part).open(encoding='utf-8-sig', newline='', errors='replace') as src:
                    reader = csv.reader(src)
                    part_header = next(reader, None)
                    if not part_header:
                        continue
                    if header is None:
                        header = part_header
                        writer.writerow(header)
                    elif part_header != header:
                        raise BillCollectionError('分段骑手明细表头不一致，无法合并')
                    for row in reader:
                        if row:
                            writer.writerow(row)
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)
