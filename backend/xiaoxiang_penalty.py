"""小象超市灯塔「扣罚明细」按违规日期区间拉取并按专送样式排版导出。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Border, Side
from openpyxl.utils import get_column_letter

from excel_formatter import (
    CENTER_ALIGNMENT,
    DEFAULT_FONT,
    HEADER_FILL,
    HEADER_FONT,
    clamp_width,
    display_width,
)
from excel_styles import prepared_write_only_rows
import xiaoxiang_lighthouse as xl

LIST_PATH = '/api/s/peisong/suppliergovernpenalty/list'
PAGE_LIMIT = 200
_TZ = dt.timezone(dt.timedelta(hours=8))
_THIN_SIDE = Side(style='thin', color='FFD9D9D9')
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_PENALTY_OBJECT_MAP = {10: '配送员', 20: '合作商'}

COLUMNS = (
    ('id', '扣罚id'),
    ('ctime', '创建时间'),
    ('firstRuleName', '一级类目'),
    ('secondRuleName', '二级类目'),
    ('thirdRuleName', '三级类目'),
    ('fourthRuleName', '四级类目'),
    ('penaltyTimes', '违规次数'),
    ('dataSourceName', '违规来源'),
    ('cityName', '城市'),
    ('poiId', '门店id'),
    ('siteId', '站点id'),
    ('siteName', '站点名称'),
    ('supplierName', '合作商名称'),
    ('penaltyObjectType', '扣罚对象'),
    ('violatorRoleName', '违规人员类型'),
    ('violatorId', '违规人id'),
    ('violatorName', '违规人姓名'),
    ('violationDate', '违规日期'),
    ('penaltyAmount', '扣罚金额'),
    ('goodsDamageAmount', '货损金额'),
    ('outOrderId', '订单号'),
    ('judgeOrderType', '判责单类型'),
    ('judgeOrderId', '判责单号'),
    ('riskControlOrderId', '风控单号'),
    ('otherOrderId', '其他单号'),
    ('penaltyBillPeriod', '扣罚账期'),
    ('remark', '备注'),
    ('creator', '制单人'),
)

_AMOUNT_KEYS = frozenset({'penaltyAmount', 'goodsDamageAmount'})
_INT_KEYS = frozenset({'penaltyTimes'})
_TEXT_ID_KEYS = frozenset({'id', 'poiId', 'siteId', 'violatorId', 'outOrderId', 'judgeOrderId', 'riskControlOrderId', 'otherOrderId'})


def _format_ms(value, fmt: str) -> str:
    if not isinstance(value, (int, float)) or value <= 0:
        return ''
    return dt.datetime.fromtimestamp(value / 1000.0, _TZ).strftime(fmt)


def _format_amount(row: dict, key: str):
    raw = row.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float((Decimal(str(int(raw))) / Decimal('10000')).quantize(Decimal('0.0001')))
    doc_val = row.get(key + 'Doc')
    if doc_val not in (None, ''):
        try:
            return float(Decimal(str(doc_val).strip()).quantize(Decimal('0.0001')))
        except InvalidOperation:
            return str(doc_val)
    return 0.0


def _row_values(row: dict) -> list:
    values = []
    for key, _ in COLUMNS:
        if key == 'ctime':
            values.append(_format_ms(row.get(key), '%Y-%m-%d %H:%M:%S'))
        elif key == 'violationDate':
            values.append(_format_ms(row.get(key), '%Y-%m-%d'))
        elif key == 'penaltyBillPeriod':
            values.append(_format_ms(row.get(key), '%Y-%m'))
        elif key == 'penaltyObjectType':
            desc = row.get('penaltyObjectTypeDesc')
            values.append(str(desc).strip() if desc else _PENALTY_OBJECT_MAP.get(row.get(key), str(row.get(key) or '')))
        elif key in _AMOUNT_KEYS:
            values.append(_format_amount(row, key))
        elif key in _INT_KEYS:
            v = row.get(key)
            values.append(int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else '')
        elif key in _TEXT_ID_KEYS:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
        else:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
    return values


def _date_range_ms(start_date: str, end_date: str) -> tuple[int, int]:
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first > last:
        raise xl.LighthouseError('开始日期不能晚于结束日期')
    start_dt = dt.datetime(first.year, first.month, first.day, 0, 0, 0, tzinfo=_TZ)
    end_dt = dt.datetime(last.year, last.month, last.day, 23, 59, 59, 999000, tzinfo=_TZ)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _fetch_all_rows(session, start_date: str, end_date: str, log, cancelled) -> tuple[list[dict], int]:
    start_ms, end_ms = _date_range_ms(start_date, end_date)
    rows: list[dict] = []
    total: int | None = None
    offset = 0
    while True:
        if cancelled is not None and cancelled.is_set():
            raise xl.LighthouseError('小象扣罚明细下载已取消')
        payload = {
            'violationDateTimeRange': {'startTime': start_ms, 'endTime': end_ms},
            'supplierId': xl.SUPPLIER_ID,
            'paging': {'needPagination': True, 'offset': offset, 'limit': PAGE_LIMIT},
        }
        response = session.post(xl.BASE + LIST_PATH, json=payload, timeout=30)
        if response.status_code in (401, 403):
            raise xl.SessionExpired('小象灯塔登录态已失效，请重新登录')
        if response.status_code != 200:
            raise xl.LighthouseError(f'小象扣罚明细接口返回异常（HTTP {response.status_code}）')
        try:
            body = response.json()
        except ValueError:
            raise xl.SessionExpired('小象灯塔会话已失效，返回非 JSON 页面') from None
        if not isinstance(body, dict) or body.get('code') != 0:
            msg = body.get('msg') or body.get('message') if isinstance(body, dict) else ''
            raise xl.LighthouseError(f'小象扣罚明细查询失败：{msg or "未知错误"}')
        data = body.get('data') if isinstance(body.get('data'), dict) else {}
        page_rows = data.get('penaltyList') if isinstance(data.get('penaltyList'), list) else []
        if total is None:
            total = int(data.get('total') or 0)
        rows.extend(item for item in page_rows if isinstance(item, dict))
        if not page_rows or len(rows) >= total:
            break
        offset += len(page_rows)
        if offset > 200_000:
            raise xl.LighthouseError('小象扣罚明细分页超出安全上限，已停止拉取')
    log(f'[下载] 小象灯塔扣罚明细（违规日期 {start_date} 至 {end_date}）：共 {len(rows)} / {total or 0} 条')
    return rows, total or 0


def write_formatted_penalty_workbook(rows: list[dict], target: Path) -> Path:
    """按专送统一排版标准写出扣罚明细工作簿（微软雅黑 10 号、居中、表头底色、冻结首行、自适应列宽）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    wb = Workbook(write_only=True)
    ws = wb.create_sheet('扣罚明细')
    prepared_write_only_rows(ws)
    ws.freeze_panes = 'A2'

    widths: dict[int, float] = {}
    header_cells = []
    for idx, (_, label) in enumerate(COLUMNS, 1):
        cell = WriteOnlyCell(ws, value=label)
        cell.font = HEADER_FONT
        cell.alignment = CENTER_ALIGNMENT
        cell.fill = HEADER_FILL
        cell.border = _CELL_BORDER
        widths[idx] = display_width(label)
        header_cells.append(cell)
    ws.append(header_cells)

    for row_idx, row in enumerate(rows, 1):
        values = _row_values(row)
        styled_row = []
        sample_width = row_idx <= 500
        for col_idx, ((key, _), val) in enumerate(zip(COLUMNS, values), 1):
            cell = WriteOnlyCell(ws, value=val)
            cell.font = DEFAULT_FONT
            cell.alignment = CENTER_ALIGNMENT
            cell.border = _CELL_BORDER
            if key in _AMOUNT_KEYS:
                cell.number_format = '0.00'
            elif key in _TEXT_ID_KEYS:
                cell.number_format = '@'
            if sample_width and val not in (None, ''):
                w = display_width(val)
                if w > widths.get(col_idx, 0.0):
                    widths[col_idx] = w
            styled_row.append(cell)
        ws.append(styled_row)

    for col_idx, raw_w in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = clamp_width(raw_w)

    try:
        wb.save(temporary)
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def generate_penalty_detail(start_date: str, end_date: str, directory: str | Path,
                            log=lambda *_: None, cancelled=None) -> Path:
    """下载并排版指定违规日期区间的小象超市灯塔扣罚明细。"""
    session = xl._authenticated_session('扣罚明细', False, True)
    try:
        rows, _ = _fetch_all_rows(session, start_date, end_date, log, cancelled)
    finally:
        session.close()
    target = Path(directory) / f'扣罚明细_{start_date}_{end_date}.xlsx'
    write_formatted_penalty_workbook(rows, target)
    log(f'[完成] 小象扣罚明细（{start_date} 至 {end_date}）：{len(rows)} 条，已按专送样式排版保存')
    return target
