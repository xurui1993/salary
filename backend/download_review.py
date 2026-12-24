"""通用下载任务复核摘要构建器。

按下载项业务类型生成不同表头指标项与明细表，供下载中心/任务中心详情抽屉的「复核摘要」子页统一渲染：
- 小象通知附件类（xiaoxiang_attendance_detail / rider_order_detail）：
  优先使用采集阶段写入的 review_summary（含站点ID归并缺日明细、*店名称优先、附件溯源）；
  对历史已生成文件亦支持按需回扫成品工作簿生成同口径摘要。
- 风神运单/问题单/欺诈单类：展示运单批次数、采集行数、站点过滤与告警。
- 其他下载项：展示通用分项完成率、文件数、体积、耗时与分项明细表。
"""
from datetime import date
from pathlib import Path

from download_archive import LABELS as ARCHIVE_LABELS


def _fmt_bytes(num_bytes: int) -> str:
    n = int(num_bytes or 0)
    if n < 1024:
        return f'{n} B'
    if n < 1024 * 1024:
        return f'{n / 1024:.1f} KB'
    return f'{n / (1024 * 1024):.2f} MB'


def analyze_notice_workbook(path, start_str: str, end_str: str, label: str = '骑手出勤明细'):
    """从已生成的小象通知合并工作簿中提取与实时采集同口径的站点缺日复核摘要。"""
    from xiaoxiang_notice_data import (
        ATTENDANCE_DATASET,
        _DATASET_SPECS,
        _populate_notice_review_summary,
    )
    path = Path(path)
    if not path.is_file():
        return None
    spec_key = ATTENDANCE_DATASET if '出勤' in label else 'rider_order_detail'
    spec = _DATASET_SPECS[spec_key]
    try:
        first, last = date.fromisoformat(str(start_str)[:10]), date.fromisoformat(str(end_str)[:10])
    except ValueError:
        return None

    rows_all = None
    try:
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_path(str(path))
        if wb.sheet_names:
            rows_all = wb.get_sheet_by_index(0).to_python()
    except Exception:
        rows_all = None

    if rows_all is None:
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = book.active
            rows_all = [list(r) for r in sheet.iter_rows(values_only=True)]
        finally:
            book.close()

    if not rows_all:
        return None
    header = [str(c or '').strip() for c in rows_all[0]]
    records = rows_all[1:]
    coverage = {}
    audit_stats = {
        'scanned_notices': 0,
        'skipped_no_attachment_notices': 0,
        'pre_skipped_attachments': 0,
        'downloaded_attachments': 0,
        'merged_attachments': 0,
        'out_of_range_attachments': 0,
        'invalid_attachments': [],
    }
    _populate_notice_review_summary(coverage, header, records, spec, first, last, audit_stats, allow_leading_gap=False)
    summary = coverage.get('review_summary')
    if isinstance(summary, dict):
        # 历史回扫无通知扫描明细，移除 0/0 附件指标避免误导
        summary['metrics'] = [
            m for m in summary.get('metrics', [])
            if m.get('key') not in ('merged_attachments', 'invalid_attachments')
        ]
    return summary


def build_download_review_summary(run: dict) -> dict | None:
    """为下载任务生成通用复核摘要，按业务类型自动适配表头指标项与明细表。"""
    if not isinstance(run, dict):
        return None
    files = [f for f in (run.get('files') or []) if isinstance(f, dict)]
    items = [it for it in (run.get('items') or []) if isinstance(it, dict)]

    # 1. 若有文件已自带专属业务复核摘要（如小象出勤/订单明细），优先返回
    embedded = [f['review_summary'] for f in files if isinstance(f.get('review_summary'), dict)]
    if len(embedded) == 1 and len(files) == 1:
        return embedded[0]
    if embedded:
        # 多文件场景合并指标与表格
        primary = dict(embedded[0])
        tables = list(primary.get('tables') or [])
        notes = list(primary.get('notes') or [])
        for extra in embedded[1:]:
            tables.extend(extra.get('tables') or [])
            notes.extend(extra.get('notes') or [])
        primary['tables'] = tables
        primary['notes'] = list(dict.fromkeys(notes))
        if any(e.get('status') == 'warning' for e in embedded):
            primary['status'] = 'warning'
        return primary

    datasets = list(run.get('datasets') or [])
    start = str(run.get('start') or '')
    end = str(run.get('end') or '')
    total_items = len(items)
    ok_items = sum(1 for it in items if it.get('status') == 'success')
    err_items = sum(1 for it in items if it.get('status') == 'error')
    warn_items = [it for it in items if it.get('warning')]
    total_bytes = sum(int(f.get('bytes') or 0) for f in files)
    has_issue = bool(err_items or warn_items or run.get('warning') or run.get('error'))

    # 2. 风神运单/问题单/欺诈单专属指标
    order_prog = run.get('order_progress') if isinstance(run.get('order_progress'), dict) else None
    if order_prog and any(ds in ('problem', 'fraud') for ds in datasets):
        metrics = [
            {
                'key': 'items_ok',
                'label': '完成分项',
                'value': f'{ok_items}/{total_items}',
                'unit': '项',
                'tone': 'danger' if err_items else 'ok',
                'note': f'账期 {start} 至 {end}',
            },
            {
                'key': 'order_batches',
                'label': '运单子批次',
                'value': f"{order_prog.get('processed', 0)}/{order_prog.get('batches', 0)}",
                'unit': '批',
                'tone': 'default',
                'note': f"原始下载 {_fmt_bytes(order_prog.get('download_bytes', 0))}",
            },
            {
                'key': 'order_rows',
                'label': '采集运单数',
                'value': int(order_prog.get('processed_rows') or 0),
                'unit': '单',
                'tone': 'default',
                'note': '实时平台采集',
            },
            {
                'key': 'files_count',
                'label': '产出文件',
                'value': len(files),
                'unit': '个',
                'tone': 'default',
                'note': f'合计 {_fmt_bytes(total_bytes)}',
            },
        ]
    else:
        # 3. 其他下载项通用指标
        metrics = [
            {
                'key': 'items_ok',
                'label': '完成分项',
                'value': f'{ok_items}/{total_items}',
                'unit': '项',
                'tone': 'danger' if err_items else 'ok',
                'note': f'账期 {start} 至 {end}' if start and end else '全量快照',
            },
            {
                'key': 'files_count',
                'label': '产出文件',
                'value': len(files),
                'unit': '个',
                'tone': 'default',
                'note': f'合计 {_fmt_bytes(total_bytes)}',
            },
            {
                'key': 'warning_count',
                'label': '告警 / 异常',
                'value': len(warn_items) + err_items,
                'unit': '项',
                'tone': 'warn' if (warn_items or err_items) else 'ok',
                'note': '含数据缺口或抓取失败分项',
            },
            {
                'key': 'elapsed',
                'label': '任务耗时',
                'value': run.get('elapsed_seconds') if run.get('elapsed_seconds') is not None else '—',
                'unit': 's' if run.get('elapsed_seconds') is not None else '',
                'tone': 'default',
                'note': f"任务状态：{run.get('status') or '—'}",
            },
        ]

    detail_rows = []
    for it in items:
        ds = str(it.get('dataset') or '')
        ds_label = ARCHIVE_LABELS.get(ds, ds)
        status_map = {'success': '成功', 'error': '失败', 'cancelled': '已取消'}
        st_text = status_map.get(str(it.get('status') or ''), str(it.get('status') or '—'))
        note_text = str(it.get('warning') or it.get('error') or '正常').strip()
        elapsed = it.get('elapsed_seconds')
        detail_rows.append([
            str(it.get('city') or '全部城市'),
            ds_label,
            f"{it.get('start') or start} ~ {it.get('end') or end}",
            st_text,
            f'{elapsed}s' if isinstance(elapsed, (int, float)) else '—',
            note_text,
        ])

    notes = []
    if run.get('warning'):
        notes.append(str(run['warning']))
    if run.get('error'):
        notes.append(str(run['error']))
    if not notes:
        notes.append(f'共 {total_items} 个采集分项，成功 {ok_items} 项，产出 {len(files)} 个文件。')

    return {
        'version': 1,
        'kind': 'generic_download',
        'title': '下载任务复核摘要',
        'status': 'warning' if has_issue else 'ok',
        'period': {'start': start, 'end': end},
        'metrics': metrics,
        'tables': [
            {
                'key': 'item_audit',
                'title': '分项采集复核明细',
                'description': '记录各城市与资料项的采集状态、耗时与告警说明',
                'columns': ['城市', '资料项', '账期', '状态', '耗时', '复核说明'],
                'rows': detail_rows,
                'empty_text': '暂无分项采集记录',
            }
        ],
        'notes': notes,
    }
