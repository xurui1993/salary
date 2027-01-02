"""小象超市灯塔「扣罚明细」按违规日期区间拉取、分类、同步月维度准时率并生成汇总/明细双工作簿，同时提供按月在线查询与筛选导出能力。"""
from __future__ import annotations

from collections import Counter
import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path
import threading
import time

import xlsxwriter

from excel_formatter import clamp_width, display_width
import xiaoxiang_lighthouse as xl

LIST_PATH = '/api/s/peisong/suppliergovernpenalty/list'
PAGE_LIMIT = 200
_API_MAX_ROWS = 10_000
_TZ = dt.timezone(dt.timedelta(hours=8))

_PENALTY_OBJECT_MAP = {10: '配送员', 20: '合作商'}

# 「问题单扣罚」保留列（订单号后加回「扣罚对象」，末尾为计算列「扣款金额」）
# 汇总表：扣罚分类 + 下述 16 列 = 17 列；明细表各分类子表：下述 16 列 + 是否剔除 + 剔除原因 = 18 列
COLUMNS = (
    ('violationDate', '违规日期'),
    ('siteName', '站点名称'),
    ('violatorId', '违规人id'),
    ('violatorName', '违规人姓名'),
    ('firstRuleName', '一级类目'),
    ('secondRuleName', '二级类目'),
    ('thirdRuleName', '三级类目'),
    ('fourthRuleName', '四级类目'),
    ('judgeOrderType', '判责单类型'),
    ('outOrderId', '订单号'),
    ('penaltyObjectType', '扣罚对象'),
    ('id', '扣罚id'),
    ('remark', '备注'),
    ('penaltyAmount', '扣罚金额'),
    ('goodsDamageAmount', '货损金额'),
    ('deductAmount', '扣款金额'),
)

# 原生「扣款明细」完整 28 列（与灯塔页面原始数据行 100% 一致）
RAW_COLUMNS = (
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

# 固定 6 个分类子表顺序（无数据时保留表头）
CATEGORY_ORDER = (
    '客诉',
    '督导扣罚',
    '刷单',
    '保温包',
    '违规补时',
    '虚假点送达',
)
OTHER_CATEGORY = '其他'
ONTIME_SHEET_NAME = '准时率'
BRUSH_DEDUCT_AMOUNT = Decimal('-20.00')

# 准时率子表精简 9 列（公式闭环：准时率 = 1 - (超时 + 预约提前送达) / 推配送单量；末尾含唯一「剔除编号」）
ONTIME_COLUMNS = (
    ('rider_id', '骑手ID'),
    ('rider_name', '骑手姓名'),
    ('site_name', '站点名称'),
    ('transport_push_order_cnt', '推配送单量'),
    ('transport_end_order_cnt', '总单量'),
    ('supplier_overtime_order_cnt', '合作商配送超时单量'),
    ('subscribe_partner_advance_arrive_order_cnt', '合作商预约单提前送达单量'),
    ('supplier_transport_ontime_rate', '合作商配送准时率'),
    ('exclude_code', '剔除编号'),
)
_ONTIME_INT_KEYS = frozenset({
    'rider_id',
    'transport_push_order_cnt',
    'transport_end_order_cnt',
    'supplier_overtime_order_cnt',
    'subscribe_partner_advance_arrive_order_cnt',
})
_ONTIME_RATE_KEYS = frozenset({
    'supplier_transport_ontime_rate',
})

# 分类扫描的原始文本字段（在删列前执行分类）
_CLASSIFY_SOURCE_KEYS = (
    'firstRuleName',
    'secondRuleName',
    'thirdRuleName',
    'fourthRuleName',
    'dataSourceName',
    'judgeOrderType',
    'remark',
)

# 关键词优先级匹配规则（经 2026 年 10-12 月 15,062 条全量数据校验）
CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('刷单', ('刷单',)),
    ('督导扣罚', ('督导',)),
    ('保温包', ('保温包', '循环物资')),
    ('违规补时', ('违规补时', '违规上报异常', '虚假申诉', '门店提前交接')),
    ('虚假点送达', ('虚假点送达',)),
    ('客诉', ('客诉',)),
)

_AMOUNT_KEYS = frozenset({'penaltyAmount', 'goodsDamageAmount', 'deductAmount'})
_INT_KEYS = frozenset({'penaltyTimes'})
_NUMERIC_ID_KEYS = frozenset({'id', 'poiId', 'siteId', 'violatorId', 'judgeOrderId', 'riskControlOrderId', 'otherOrderId'})
_LONG_TEXT_ID_KEYS = frozenset({'outOrderId'})
_DATETIME_KEYS = frozenset({'ctime'})
_DATE_KEYS = frozenset({'violationDate'})
_MONTH_KEYS = frozenset({'penaltyBillPeriod'})
_EXCLUSION_HEADER_LABELS = frozenset({'是否剔除', '剔除原因'})

# 5 分钟按月在线查询缓存（线程安全）
_MONTH_CACHE_TTL_SECONDS = 300
_MONTH_CACHE_LOCK = threading.Lock()
_MONTH_CACHE: dict[str, dict] = {}


def _xlsx_col_letter(col_idx: int) -> str:
    """0-based column index -> Excel column letter (0->A, 25->Z, 26->AA)."""
    result = []
    n = col_idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result.append(chr(ord('A') + rem))
    return ''.join(reversed(result))


def _ms_to_beijing_datetime(value) -> dt.datetime | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return dt.datetime.fromtimestamp(value / 1000.0, _TZ).replace(tzinfo=None)


def _ms_to_beijing_date(value) -> dt.date | None:
    moment = _ms_to_beijing_datetime(value)
    return moment.date() if moment is not None else None


def _to_excel_int_or_text(value):
    """<=15 位非前导零纯数字转常规整数，超长（防 Excel 15 位精度截断）或非纯数字保留文本。"""
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, int):
        return value if abs(value) < 10**15 else str(value)
    text = str(value).strip()
    if not text:
        return ''
    if text.isdigit() and len(text) <= 15 and (len(text) == 1 or not text.startswith('0')):
        return int(text)
    return text


def _parse_decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip()
    if not text:
        return None
    is_pct = text.endswith('%')
    if is_pct:
        text = text[:-1].strip()
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec / Decimal('100') if is_pct else dec


def _format_amount_decimal(row: dict, key: str) -> Decimal:
    raw = row.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return (Decimal(str(int(raw))) / Decimal('10000')).quantize(Decimal('0.01'))
    doc_val = row.get(key + 'Doc')
    if doc_val not in (None, ''):
        try:
            return Decimal(str(doc_val).strip()).quantize(Decimal('0.01'))
        except InvalidOperation:
            return Decimal('0.00')
    return Decimal('0.00')


def _format_amount(row: dict, key: str):
    raw = row.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float((Decimal(str(int(raw))) / Decimal('10000')).quantize(Decimal('0.01')))
    doc_val = row.get(key + 'Doc')
    if doc_val not in (None, ''):
        try:
            return float(Decimal(str(doc_val).strip()).quantize(Decimal('0.01')))
        except InvalidOperation:
            return str(doc_val)
    return 0.0


def penalty_object_label(row: dict) -> str:
    desc = str(row.get('penaltyObjectTypeDesc') or '').strip()
    if desc:
        return desc
    raw = row.get('penaltyObjectType')
    return _PENALTY_OBJECT_MAP.get(raw, '' if raw is None else str(raw).strip())


def is_partner_penalty(row: dict) -> bool:
    """判断是否为「扣罚对象 = 合作商」的记录（仅用于统计区分，不再做前置剔除）。"""
    return penalty_object_label(row) == '合作商'


def classify_penalty_row(row: dict) -> str:
    """按优先级从原始全量字段关键词匹配分类，未命中落入「其他」。"""
    haystack = ' '.join(str(row.get(k) or '').strip() for k in _CLASSIFY_SOURCE_KEYS)
    for category, keywords in CATEGORY_RULES:
        if any(kw in haystack for kw in keywords):
            return category
    return OTHER_CATEGORY


def compute_deduct_amount_decimal(category: str, row: dict) -> Decimal:
    """计算扣款金额（负数）：刷单固定 -20.00，其余为 -(扣罚金额 + 货损金额)，0 保持 0.00。"""
    if category == '刷单':
        return BRUSH_DEDUCT_AMOUNT
    total = _format_amount_decimal(row, 'penaltyAmount') + _format_amount_decimal(row, 'goodsDamageAmount')
    if total == Decimal('0.00'):
        return Decimal('0.00')
    return (-total).quantize(Decimal('0.01'))


def _resolve_stamp_date_str(stamp: str | dt.date | dt.datetime | None = None) -> str:
    if stamp is None:
        return dt.datetime.now(_TZ).strftime('%Y%m%d')
    if isinstance(stamp, str):
        text = stamp.strip()
        if len(text) == 10:
            return dt.date.fromisoformat(text).strftime('%Y%m%d')
        parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
        return (parsed.astimezone(_TZ) if parsed.tzinfo else parsed).strftime('%Y%m%d')
    if isinstance(stamp, dt.datetime):
        return (stamp.astimezone(_TZ) if stamp.tzinfo else stamp).strftime('%Y%m%d')
    return stamp.strftime('%Y%m%d')


def prepare_ontime_rows(
    monthly_rows: list[dict],
    stamp: str | dt.date | dt.datetime | None = None,
) -> list[dict]:
    """保留全部有效月维度骑手（总单量 > 0，不再按 96.5% 过滤），按稳定序生成唯一「剔除编号」ZSL{YYYYMMDD}{seq:05d}。"""
    valid: list[tuple[Decimal, str, str, dict]] = []
    for row in monthly_rows or []:
        if not isinstance(row, dict):
            continue
        orders = _parse_decimal(row.get('transport_end_order_cnt'))
        if orders is None or orders <= 0:
            continue
        rate = _parse_decimal(row.get('supplier_transport_ontime_rate'))
        sort_rate = rate if rate is not None else Decimal('2')
        valid.append((
            sort_rate,
            str(row.get('site_name') or '').strip(),
            str(row.get('rider_id') or '').strip(),
            row,
        ))
    valid.sort(key=lambda item: (item[0], item[1], item[2]))
    date_tag = _resolve_stamp_date_str(stamp)
    result: list[dict] = []
    for seq, (_, _, _, row) in enumerate(valid, 1):
        enriched = dict(row)
        enriched['exclude_code'] = f'ZSL{date_tag}{seq:05d}'
        result.append(enriched)
    return result


def _row_values(row: dict, category: str = '', col_specs=COLUMNS) -> list:
    values = []
    for key, _ in col_specs:
        if key == 'deductAmount':
            values.append(float(compute_deduct_amount_decimal(category, row)))
        elif key == 'penaltyObjectType':
            values.append(penalty_object_label(row))
        elif key in _DATETIME_KEYS:
            values.append(_ms_to_beijing_datetime(row.get(key)))
        elif key in _DATE_KEYS:
            values.append(_ms_to_beijing_date(row.get(key)))
        elif key in _MONTH_KEYS:
            moment = _ms_to_beijing_datetime(row.get(key))
            values.append(moment.strftime('%Y-%m') if moment is not None else '')
        elif key in _AMOUNT_KEYS:
            values.append(_format_amount(row, key))
        elif key in _INT_KEYS:
            v = row.get(key)
            values.append(int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else '')
        elif key in _NUMERIC_ID_KEYS:
            values.append(_to_excel_int_or_text(row.get(key)))
        elif key in _LONG_TEXT_ID_KEYS:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
        else:
            v = row.get(key)
            values.append('' if v is None else str(v).strip())
    return values


def _ontime_row_values(row: dict, include_month: bool = False) -> list:
    values = []
    if include_month:
        values.append(str(row.get('__month__') or '').strip())
    for key, _ in ONTIME_COLUMNS:
        raw = row.get(key)
        if key in _ONTIME_INT_KEYS:
            values.append(_to_excel_int_or_text(raw))
        elif key in _ONTIME_RATE_KEYS:
            dec = _parse_decimal(raw)
            values.append(float(dec) if dec is not None else '')
        else:
            values.append('' if raw is None else str(raw).strip())
    return values


def _date_range_ms(start_date: str, end_date: str) -> tuple[int, int]:
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first > last:
        raise xl.LighthouseError('开始日期不能晚于结束日期')
    start_dt = dt.datetime(first.year, first.month, first.day, 0, 0, 0, tzinfo=_TZ)
    end_dt = dt.datetime(last.year, last.month, last.day, 23, 59, 59, 999000, tzinfo=_TZ)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _iter_month_ranges(start_date: str, end_date: str) -> list[tuple[str, str]]:
    """按自然月切分日期区间，避免跨多月查询触发接口单次 10,000 条分页上限。"""
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first > last:
        raise xl.LighthouseError('开始日期不能晚于结束日期')
    chunks: list[tuple[str, str]] = []
    cursor = first
    while cursor <= last:
        if cursor.month == 12:
            month_end = dt.date(cursor.year, 12, 31)
        else:
            month_end = dt.date(cursor.year, cursor.month + 1, 1) - dt.timedelta(days=1)
        seg_end = min(month_end, last)
        chunks.append((cursor.isoformat(), seg_end.isoformat()))
        cursor = seg_end + dt.timedelta(days=1)
    return chunks


def _fetch_single_range(session, start_date: str, end_date: str, cancelled) -> tuple[list[dict], int]:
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
        response = xl.request_with_retry(
            lambda: session.post(xl.BASE + LIST_PATH, json=payload, timeout=30),
            desc='小象扣罚明细',
            cancelled=cancelled,
        )
        if response.status_code in (401, 403):
            raise xl.SessionExpired('小象灯塔登录态已失效，请重新登录')
        if response.status_code != 200:
            raise xl.LighthouseError(f'小象扣罚明细接口返回异常（HTTP {response.status_code}）')
        if 'passport.meituan.com' in str(getattr(response, 'url', '') or '') \
                or 'text/html' in str(response.headers.get('content-type') or ''):
            raise xl.SessionExpired('小象灯塔会话已失效，请重新登录')
        try:
            body = response.json()
        except ValueError:
            raise xl.SessionExpired('小象灯塔会话已失效，返回非 JSON 页面') from None
        if not isinstance(body, dict) or body.get('code') != 0:
            if isinstance(body, dict) and body.get('code') == 5:
                raise xl.SessionExpired('小象灯塔登录态已失效，请重新登录')
            msg = body.get('msg') or body.get('message') if isinstance(body, dict) else ''
            raise xl.LighthouseError(f'小象扣罚明细查询失败：{msg or "未知错误"}')
        data = body.get('data') if isinstance(body.get('data'), dict) else {}
        page_rows = data.get('penaltyList') if isinstance(data.get('penaltyList'), list) else []
        if total is None:
            total = int(data.get('total') or 0)
            if total > _API_MAX_ROWS:
                return [], total
        rows.extend(item for item in page_rows if isinstance(item, dict))
        if not page_rows or len(rows) >= total:
            break
        offset += len(page_rows)
        if offset > _API_MAX_ROWS:
            raise xl.LighthouseError('小象扣罚明细分页超出安全上限，已停止拉取')
    return rows, total or 0


def _fetch_range_adaptive(session, start_date: str, end_date: str, cancelled) -> tuple[list[dict], int]:
    rows, total = _fetch_single_range(session, start_date, end_date, cancelled)
    if total <= _API_MAX_ROWS:
        return rows, total
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if first >= last:
        raise xl.LighthouseError(f'小象扣罚明细单日（{start_date}）超过接口 10,000 条上限')
    mid = first + dt.timedelta(days=(last - first).days // 2)
    left_rows, left_total = _fetch_range_adaptive(session, first.isoformat(), mid.isoformat(), cancelled)
    right_rows, right_total = _fetch_range_adaptive(
        session, (mid + dt.timedelta(days=1)).isoformat(), last.isoformat(), cancelled
    )
    return left_rows + right_rows, left_total + right_total


def _fetch_all_rows(session, start_date: str, end_date: str, log, cancelled) -> tuple[list[dict], int]:
    import requests as _requests
    from concurrent.futures import ThreadPoolExecutor

    chunks = _iter_month_ranges(start_date, end_date)
    all_rows: list[dict] = []
    seen_ids: set[str] = set()
    total_reported = 0

    if len(chunks) > 1 and isinstance(session, _requests.Session):
        local = threading.local()
        created: list[_requests.Session] = []
        sess_lock = threading.Lock()

        def _worker_session():
            sess = getattr(local, 'session', None)
            if sess is None:
                sess = _requests.Session()
                adapter = _requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
                sess.mount('https://', adapter)
                sess.mount('http://', adapter)
                sess.headers.update(session.headers)
                for cookie in session.cookies:
                    sess.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
                local.session = sess
                with sess_lock:
                    created.append(sess)
            return sess

        def _fetch_chunk(seg):
            return _fetch_range_adaptive(_worker_session(), seg[0], seg[1], cancelled)

        try:
            with ThreadPoolExecutor(max_workers=min(4, len(chunks)), thread_name_prefix='xx-penalty') as pool:
                chunk_results = list(pool.map(_fetch_chunk, chunks))
        finally:
            for sess in created:
                try:
                    sess.close()
                except Exception:
                    pass
    else:
        chunk_results = [_fetch_range_adaptive(session, s, e, cancelled) for s, e in chunks]

    for seg_rows, seg_total in chunk_results:
        total_reported += seg_total
        for item in seg_rows:
            row_id = item.get('id')
            if row_id is not None:
                key = str(row_id)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
            all_rows.append(item)
    log(f'[下载] 小象灯塔扣罚明细（违规日期 {start_date} 至 {end_date}）：共 {len(all_rows)} / {total_reported} 条')
    return all_rows, total_reported


def prepare_classified_rows(rows: list[dict]) -> tuple[list[tuple[str, dict]], dict]:
    """全量保留所有扣罚记录并完成分类（不做合作商剔除，与灯塔页面行数完全一致）。"""
    classified: list[tuple[str, dict]] = []
    partner_rows = 0
    counts: Counter[str] = Counter()
    for row in rows:
        if is_partner_penalty(row):
            partner_rows += 1
        category = classify_penalty_row(row)
        classified.append((category, row))
        counts[category] += 1
    stats = {
        'total_raw': len(rows),
        'excluded_partner': 0,
        'partner_rows': partner_rows,
        'valid_rows': len(classified),
        'counts': dict(counts),
    }
    return classified, stats


def build_output_filenames(
    start_date: str,
    end_date: str,
    stamp: str | dt.date | dt.datetime | None = None,
) -> tuple[str, str]:
    """生成问题单扣罚汇总与明细文件名：{M}月问题单扣罚汇总{MMDD}.xlsx / {M}月问题单扣罚{MMDD}.xlsx。"""
    first = dt.date.fromisoformat(start_date)
    last = dt.date.fromisoformat(end_date)
    if (first.year, first.month) == (last.year, last.month):
        month_label = f'{first.month}月'
    else:
        month_label = f'{first.month}-{last.month}月'
    if stamp is None:
        mmdd = dt.datetime.now(_TZ).strftime('%m%d')
    elif isinstance(stamp, str):
        text = stamp.strip()
        if len(text) == 10:
            mmdd = dt.date.fromisoformat(text).strftime('%m%d')
        else:
            parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
            mmdd = (parsed.astimezone(_TZ) if parsed.tzinfo else parsed).strftime('%m%d')
    elif isinstance(stamp, dt.datetime):
        mmdd = stamp.astimezone(_TZ).strftime('%m%d') if stamp.tzinfo else stamp.strftime('%m%d')
    else:
        mmdd = stamp.strftime('%m%d')
    return (
        f'{month_label}问题单扣罚汇总{mmdd}.xlsx',
        f'{month_label}问题单扣罚{mmdd}.xlsx',
    )


def _create_data_formats(workbook: xlsxwriter.Workbook) -> dict:
    """对齐专送表头与排版标准：微软雅黑 10 号、居中、表头浅橙 #F8CBAD、剔除列纯黄 #FFFF00。"""
    base = {
        'font_name': '微软雅黑',
        'font_size': 10,
        'font_color': '#000000',
        'align': 'center',
        'valign': 'vcenter',
        'border': 1,
        'border_color': '#D9D9D9',
    }
    return {
        'header': workbook.add_format({**base, 'bold': True, 'bg_color': '#F8CBAD'}),
        'header_yellow': workbook.add_format({**base, 'bold': True, 'bg_color': '#FFFF00'}),
        'text': workbook.add_format({**base}),
        'text_at': workbook.add_format({**base, 'num_format': '@'}),
        'int': workbook.add_format({**base, 'num_format': '0'}),
        'amount': workbook.add_format({**base, 'num_format': '0.00'}),
        'percent': workbook.add_format({**base, 'num_format': '0.00%'}),
        'date': workbook.add_format({**base, 'num_format': 'yyyy-mm-dd'}),
        'datetime': workbook.add_format({**base, 'num_format': 'yyyy-mm-dd hh:mm:ss'}),
    }


def _display_value_for_width(val, is_percent: bool = False) -> str:
    if val is None or val == '':
        return ''
    if is_percent and isinstance(val, (int, float)):
        return f'{val * 100:.2f}%'
    if isinstance(val, dt.datetime):
        return val.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(val, dt.date):
        return val.strftime('%Y-%m-%d')
    if isinstance(val, float):
        return f'{val:.2f}'
    return str(val)


def _write_data_sheet(
    workbook: xlsxwriter.Workbook,
    sheet_name: str,
    col_specs: list[tuple[str, str]],
    row_records: list[tuple[str | None, dict]],
    formats: dict,
    *,
    include_category_first: bool = False,
    append_exclusion_cols: bool = False,
) -> None:
    ws = workbook.add_worksheet(sheet_name)
    ws.freeze_panes(1, 0)

    headers: list[str] = []
    keys: list[str] = []
    if include_category_first:
        headers.append('扣罚分类')
        keys.append('__category__')
    for k, label in col_specs:
        headers.append(label)
        keys.append(k)
    if append_exclusion_cols:
        headers.extend(('是否剔除', '剔除原因'))
        keys.extend(('__exclude_flag__', '__exclude_reason__'))

    ws.set_row(0, 22)
    widths: dict[int, float] = {}
    for col_idx, label in enumerate(headers):
        hdr_fmt = formats['header_yellow'] if label in _EXCLUSION_HEADER_LABELS else formats['header']
        ws.write(0, col_idx, label, hdr_fmt)
        widths[col_idx] = display_width(label)

    for row_idx, (category, raw_row) in enumerate(row_records, 1):
        base_vals = _row_values(raw_row, category=category or '', col_specs=col_specs)
        full_vals: list = []
        if include_category_first:
            full_vals.append(category or '')
        full_vals.extend(base_vals)
        if append_exclusion_cols:
            full_vals.extend(('', ''))

        sample_width = row_idx <= 500
        for col_idx, (key, val) in enumerate(zip(keys, full_vals)):
            if key in _DATETIME_KEYS:
                if isinstance(val, dt.datetime):
                    ws.write_datetime(row_idx, col_idx, val, formats['datetime'])
                else:
                    ws.write(row_idx, col_idx, '', formats['text'])
            elif key in _DATE_KEYS:
                if isinstance(val, dt.date):
                    ws.write_datetime(row_idx, col_idx, dt.datetime(val.year, val.month, val.day), formats['date'])
                else:
                    ws.write(row_idx, col_idx, '', formats['text'])
            elif key in _AMOUNT_KEYS:
                if isinstance(val, (int, float)):
                    ws.write_number(row_idx, col_idx, val, formats['amount'])
                else:
                    ws.write(row_idx, col_idx, val, formats['text'])
            elif key in _INT_KEYS or key in _NUMERIC_ID_KEYS:
                if isinstance(val, int) and not isinstance(val, bool):
                    ws.write_number(row_idx, col_idx, val, formats['int'])
                else:
                    ws.write_string(row_idx, col_idx, str(val or ''), formats['text_at'] if val else formats['text'])
            elif key in _LONG_TEXT_ID_KEYS:
                ws.write_string(row_idx, col_idx, str(val or ''), formats['text_at'])
            else:
                ws.write(row_idx, col_idx, '' if val is None else val, formats['text'])

            if sample_width and val not in (None, ''):
                w = display_width(_display_value_for_width(val))
                if w > widths.get(col_idx, 0.0):
                    widths[col_idx] = w

    if headers:
        ws.autofilter(0, 0, max(len(row_records), 1), len(headers) - 1)
    for col_idx, raw_w in widths.items():
        ws.set_column(col_idx, col_idx, clamp_width(raw_w))


def _write_ontime_sheet(
    workbook: xlsxwriter.Workbook,
    ontime_rows: list[dict],
    formats: dict,
    *,
    include_month: bool = False,
    append_exclusion_cols: bool = False,
) -> tuple[int, int]:
    """写出「准时率」子表（月维度骑手分析准时率 < 96.5%），返回 (site_col_idx, flag_col_idx)。"""
    ws = workbook.add_worksheet(ONTIME_SHEET_NAME)
    ws.freeze_panes(1, 0)

    headers: list[str] = []
    keys: list[str] = []
    if include_month:
        headers.append('月份')
        keys.append('__month__')
    for k, label in ONTIME_COLUMNS:
        headers.append(label)
        keys.append(k)
    if append_exclusion_cols:
        headers.extend(('是否剔除', '剔除原因'))
        keys.extend(('__exclude_flag__', '__exclude_reason__'))

    ws.set_row(0, 22)
    widths: dict[int, float] = {}
    for col_idx, label in enumerate(headers):
        hdr_fmt = formats['header_yellow'] if label in _EXCLUSION_HEADER_LABELS else formats['header']
        ws.write(0, col_idx, label, hdr_fmt)
        widths[col_idx] = display_width(label)

    for row_idx, raw_row in enumerate(ontime_rows, 1):
        vals = _ontime_row_values(raw_row, include_month=include_month)
        if append_exclusion_cols:
            vals.extend(('', ''))
        sample_width = row_idx <= 500
        for col_idx, (key, val) in enumerate(zip(keys, vals)):
            if key in _ONTIME_INT_KEYS:
                if isinstance(val, int) and not isinstance(val, bool):
                    ws.write_number(row_idx, col_idx, val, formats['int'])
                else:
                    ws.write_string(row_idx, col_idx, str(val or ''), formats['text'])
            elif key in _ONTIME_RATE_KEYS:
                if isinstance(val, (int, float)):
                    ws.write_number(row_idx, col_idx, val, formats['percent'])
                else:
                    ws.write(row_idx, col_idx, '', formats['text'])
            else:
                ws.write(row_idx, col_idx, '' if val is None else val, formats['text'])

            if sample_width and val not in (None, ''):
                w = display_width(_display_value_for_width(val, is_percent=(key in _ONTIME_RATE_KEYS)))
                if w > widths.get(col_idx, 0.0):
                    widths[col_idx] = w

    if headers:
        ws.autofilter(0, 0, max(len(ontime_rows), 1), len(headers) - 1)
    for col_idx, raw_w in widths.items():
        ws.set_column(col_idx, col_idx, clamp_width(raw_w))

    site_col_idx = keys.index('site_name')
    flag_col_idx = keys.index('__exclude_flag__') if '__exclude_flag__' in keys else len(keys)
    return site_col_idx, flag_col_idx


def _write_exclusion_board_sheet(
    workbook: xlsxwriter.Workbook,
    sheet_specs: list[dict],
) -> None:
    """在第 1 个子表写入带实时公式的「剔除看板」（支持各分类子表与「准时率」子表各自列位联动）。"""
    ws = workbook.add_worksheet('剔除看板')
    if not sheet_specs:
        return

    all_sites: set[str] = set()
    sheet_metas = []
    for spec in sheet_specs:
        site_counts: Counter[str] = Counter()
        site_key = spec['site_key']
        for r in spec['rows']:
            site = str(r.get(site_key) or '').strip()
            if site:
                all_sites.add(site)
                site_counts[site] += 1
        sheet_metas.append({
            'sheet_name': spec['sheet_name'],
            'label': spec['sheet_name'],
            'site_col_letter': _xlsx_col_letter(spec['site_col_idx']),
            'flag_col_letter': _xlsx_col_letter(spec['flag_col_idx']),
            'site_counts': site_counts,
            'total_rows': sum(site_counts.values()),
        })

    sites = sorted(all_sites)
    n = len(sheet_metas)

    base_font = {
        'font_name': '微软雅黑',
        'font_size': 10,
        'font_color': '#000000',
        'border': 1,
        'border_color': '#000000',
        'align': 'center',
        'valign': 'vcenter',
    }

    def _cell_fmt(bg=None, bold=False, num_format=None, left_med=False, right_med=False, top_med=False):
        props = {**base_font}
        if bg:
            props['bg_color'] = bg
        if bold:
            props['bold'] = True
        if num_format:
            props['num_format'] = num_format
        if left_med:
            props['left'] = 2
        if right_med:
            props['right'] = 2
        if top_med:
            props['top'] = 2
        return workbook.add_format(props)

    fmt_site_hdr = _cell_fmt(bg='#FFC000', bold=True, right_med=True)
    fmt_ratio_hdr = _cell_fmt(bg='#FFFF00', bold=True)
    fmt_total_hdr = _cell_fmt(bg='#5B9BD5', bold=True)
    fmt_excl_hdr = _cell_fmt(bg='#9BC2E6', bold=True)

    fmt_site_cell = _cell_fmt(right_med=True)
    fmt_pct = _cell_fmt(num_format='0.00%')
    fmt_pct_l = _cell_fmt(num_format='0.00%', left_med=True)
    fmt_pct_r = _cell_fmt(num_format='0.00%', right_med=True)
    fmt_pct_lr = _cell_fmt(num_format='0.00%', left_med=True, right_med=True)
    fmt_int = _cell_fmt(num_format='0')
    fmt_int_l = _cell_fmt(num_format='0', left_med=True)
    fmt_int_r = _cell_fmt(num_format='0', right_med=True)
    fmt_int_lr = _cell_fmt(num_format='0', left_med=True, right_med=True)

    fmt_sum_label = _cell_fmt(bg='#00B0F0', bold=True, right_med=True, top_med=True)
    fmt_sum_pct = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', top_med=True)
    fmt_sum_pct_l = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', left_med=True, top_med=True)
    fmt_sum_pct_r = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', right_med=True, top_med=True)
    fmt_sum_pct_lr = _cell_fmt(bg='#00B0F0', bold=True, num_format='0.00%', left_med=True, right_med=True, top_med=True)
    fmt_sum_int = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', top_med=True)
    fmt_sum_int_l = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', left_med=True, top_med=True)
    fmt_sum_int_r = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', right_med=True, top_med=True)
    fmt_sum_int_lr = _cell_fmt(bg='#00B0F0', bold=True, num_format='0', left_med=True, right_med=True, top_med=True)

    def _pick_edge(i, normal, left, right, both):
        if n == 1:
            return both
        if i == 0:
            return left
        if i == n - 1:
            return right
        return normal

    ws.set_row(0, 22)
    ws.set_row(1, 20)
    ws.merge_range(0, 0, 1, 0, '站点名称', fmt_site_hdr)
    if n == 1:
        ws.write(0, 1, '剔除比例', _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True))
        ws.write(0, 1 + n, '扣款总数量', _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True))
        ws.write(0, 1 + 2 * n, '剔除数量', _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True))
    else:
        ws.merge_range(0, 1, 0, n, '剔除比例', _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True))
        ws.merge_range(0, 1 + n, 0, 2 * n, '扣款总数量', _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True))
        ws.merge_range(0, 1 + 2 * n, 0, 3 * n, '剔除数量', _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True))

    for i, meta in enumerate(sheet_metas):
        ws.write(1, 1 + i, meta['label'], _pick_edge(
            i, fmt_ratio_hdr,
            _cell_fmt(bg='#FFFF00', bold=True, left_med=True),
            _cell_fmt(bg='#FFFF00', bold=True, right_med=True),
            _cell_fmt(bg='#FFFF00', bold=True, left_med=True, right_med=True),
        ))
        ws.write(1, 1 + n + i, meta['label'], _pick_edge(
            i, fmt_total_hdr,
            _cell_fmt(bg='#5B9BD5', bold=True, left_med=True),
            _cell_fmt(bg='#5B9BD5', bold=True, right_med=True),
            _cell_fmt(bg='#5B9BD5', bold=True, left_med=True, right_med=True),
        ))
        ws.write(1, 1 + 2 * n + i, meta['label'], _pick_edge(
            i, fmt_excl_hdr,
            _cell_fmt(bg='#9BC2E6', bold=True, left_med=True),
            _cell_fmt(bg='#9BC2E6', bold=True, right_med=True),
            _cell_fmt(bg='#9BC2E6', bold=True, left_med=True, right_med=True),
        ))

    for r_offset, site in enumerate(sites):
        row_idx = 2 + r_offset
        excel_row = row_idx + 1
        ws.set_row(row_idx, 19)
        ws.write(row_idx, 0, site, fmt_site_cell)
        for i, meta in enumerate(sheet_metas):
            quoted_sheet = "'" + meta['sheet_name'].replace("'", "''") + "'"
            site_col = meta['site_col_letter']
            flag_col = meta['flag_col_letter']
            tot_col = _xlsx_col_letter(1 + n + i)
            exc_col = _xlsx_col_letter(1 + 2 * n + i)
            cached_tot = meta['site_counts'].get(site, 0)

            ws.write_formula(
                row_idx, 1 + i,
                f'=IFERROR({exc_col}{excel_row}/{tot_col}{excel_row},0)',
                _pick_edge(i, fmt_pct, fmt_pct_l, fmt_pct_r, fmt_pct_lr),
                0.0,
            )
            ws.write_formula(
                row_idx, 1 + n + i,
                f'=COUNTIF({quoted_sheet}!${site_col}:${site_col},$A{excel_row})',
                _pick_edge(i, fmt_int, fmt_int_l, fmt_int_r, fmt_int_lr),
                cached_tot,
            )
            ws.write_formula(
                row_idx, 1 + 2 * n + i,
                f'=COUNTIFS({quoted_sheet}!${site_col}:${site_col},$A{excel_row},'
                f'{quoted_sheet}!${flag_col}:${flag_col},"是")',
                _pick_edge(i, fmt_int, fmt_int_l, fmt_int_r, fmt_int_lr),
                0,
            )

    sum_row_idx = 2 + len(sites)
    sum_excel_row = sum_row_idx + 1
    ws.set_row(sum_row_idx, 21)
    ws.write(sum_row_idx, 0, '合计', fmt_sum_label)
    for i, meta in enumerate(sheet_metas):
        tot_col = _xlsx_col_letter(1 + n + i)
        exc_col = _xlsx_col_letter(1 + 2 * n + i)
        f_sp = _pick_edge(i, fmt_sum_pct, fmt_sum_pct_l, fmt_sum_pct_r, fmt_sum_pct_lr)
        f_si = _pick_edge(i, fmt_sum_int, fmt_sum_int_l, fmt_sum_int_r, fmt_sum_int_lr)
        if sites:
            last_data_excel_row = 2 + len(sites)
            ws.write_formula(sum_row_idx, 1 + i, f'=IFERROR({exc_col}{sum_excel_row}/{tot_col}{sum_excel_row},0)', f_sp, 0.0)
            ws.write_formula(sum_row_idx, 1 + n + i, f'=SUM({tot_col}3:{tot_col}{last_data_excel_row})', f_si, meta['total_rows'])
            ws.write_formula(sum_row_idx, 1 + 2 * n + i, f'=SUM({exc_col}3:{exc_col}{last_data_excel_row})', f_si, 0)
        else:
            ws.write(sum_row_idx, 1 + i, 0.0, f_sp)
            ws.write(sum_row_idx, 1 + n + i, 0, f_si)
            ws.write(sum_row_idx, 1 + 2 * n + i, 0, f_si)

    site_width = max([display_width('站点名称')] + [display_width(s) for s in sites]) + 4
    ws.set_column(0, 0, min(max(site_width, 26), 48))
    for i, meta in enumerate(sheet_metas):
        col_w = max(display_width(meta['label']) + 3, 10.5)
        ws.set_column(1 + i, 1 + i, col_w)
        ws.set_column(1 + n + i, 1 + n + i, col_w)
        ws.set_column(1 + 2 * n + i, 1 + 2 * n + i, col_w)
    ws.freeze_panes(2, 1)


def write_summary_workbook(
    classified_rows: list[tuple[str, dict]],
    target: Path,
    *,
    ontime_rows: list[dict] | None = None,
    include_ontime_month: bool = False,
) -> Path:
    """写出汇总工作簿（子表「扣款明细汇总」+ 子表「准时率」）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_data_sheet(
            wb,
            '扣款明细汇总',
            list(COLUMNS),
            classified_rows,
            formats,
            include_category_first=True,
            append_exclusion_cols=False,
        )
        _write_ontime_sheet(
            wb,
            ontime_rows or [],
            formats,
            include_month=include_ontime_month,
            append_exclusion_cols=False,
        )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def write_detail_workbook(
    classified_rows: list[tuple[str, dict]],
    target: Path,
    *,
    ontime_rows: list[dict] | None = None,
    include_ontime_month: bool = False,
) -> Path:
    """写出明细工作簿（第 1 子表「剔除看板」+ 固定 6 分类子表 + 「准时率」子表 + 如有则追加「其他」子表）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')

    grouped: dict[str, list[dict]] = {cat: [] for cat in CATEGORY_ORDER}
    other_rows: list[dict] = []
    for cat, raw_row in classified_rows:
        if cat in grouped:
            grouped[cat].append(raw_row)
        else:
            other_rows.append(raw_row)

    penalty_site_col_idx = next(i for i, (k, _) in enumerate(COLUMNS) if k == 'siteName')
    penalty_flag_col_idx = len(COLUMNS)
    ontime_site_col_idx = (1 if include_ontime_month else 0) + next(
        i for i, (k, _) in enumerate(ONTIME_COLUMNS) if k == 'site_name'
    )
    ontime_flag_col_idx = (1 if include_ontime_month else 0) + len(ONTIME_COLUMNS)

    board_specs: list[dict] = []
    for cat in CATEGORY_ORDER:
        board_specs.append({
            'sheet_name': cat,
            'rows': grouped[cat],
            'site_key': 'siteName',
            'site_col_idx': penalty_site_col_idx,
            'flag_col_idx': penalty_flag_col_idx,
        })
    board_specs.append({
        'sheet_name': ONTIME_SHEET_NAME,
        'rows': ontime_rows or [],
        'site_key': 'site_name',
        'site_col_idx': ontime_site_col_idx,
        'flag_col_idx': ontime_flag_col_idx,
    })
    if other_rows:
        board_specs.append({
            'sheet_name': OTHER_CATEGORY,
            'rows': other_rows,
            'site_key': 'siteName',
            'site_col_idx': penalty_site_col_idx,
            'flag_col_idx': penalty_flag_col_idx,
        })

    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_exclusion_board_sheet(wb, board_specs)
        for cat in CATEGORY_ORDER:
            _write_data_sheet(
                wb,
                cat,
                list(COLUMNS),
                [(cat, r) for r in grouped[cat]],
                formats,
                include_category_first=False,
                append_exclusion_cols=True,
            )
        _write_ontime_sheet(
            wb,
            ontime_rows or [],
            formats,
            include_month=include_ontime_month,
            append_exclusion_cols=True,
        )
        if other_rows:
            _write_data_sheet(
                wb,
                OTHER_CATEGORY,
                list(COLUMNS),
                [(OTHER_CATEGORY, r) for r in other_rows],
                formats,
                include_category_first=False,
                append_exclusion_cols=True,
            )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def write_penalty_workbooks(
    rows: list[dict],
    start_date: str,
    end_date: str,
    directory: str | Path,
    stamp: str | dt.date | dt.datetime | None = None,
    *,
    ontime_rows: list[dict] | None = None,
    include_ontime_month: bool = False,
) -> tuple[Path, Path, dict]:
    """基于已拉取的扣罚与月维度准时率记录生成汇总与明细双工作簿。"""
    classified, stats = prepare_classified_rows(rows)
    prepared_ontime = prepare_ontime_rows(ontime_rows or [], stamp=stamp)
    stats['ontime_rows'] = len(prepared_ontime)
    summary_name, detail_name = build_output_filenames(start_date, end_date, stamp=stamp)
    out_dir = Path(directory)
    summary_path = write_summary_workbook(
        classified,
        out_dir / summary_name,
        ontime_rows=prepared_ontime,
        include_ontime_month=include_ontime_month,
    )
    detail_path = write_detail_workbook(
        classified,
        out_dir / detail_name,
        ontime_rows=prepared_ontime,
        include_ontime_month=include_ontime_month,
    )
    return summary_path, detail_path, stats


def generate_penalty_workbooks(
    start_date: str,
    end_date: str,
    directory: str | Path,
    log=lambda *_: None,
    cancelled=None,
    stamp: str | dt.date | dt.datetime | None = None,
) -> tuple[Path, Path]:
    """下载、分类扣罚明细并同步拉取月维度骑手分析准时率(<96.5%)，生成汇总与明细双工作簿。"""
    session = xl._authenticated_session('扣罚明细', False, True)
    try:
        rows, _ = _fetch_all_rows(session, start_date, end_date, log, cancelled)
    finally:
        session.close()

    # 严格同步拉取同月份月维度骑手分析；若知了看板登录失效直接报错，不产出残缺文件
    import xiaoxiang_board as xb
    monthly_fetched = xb.fetch_rider_monthly_range(start_date, end_date, log=log, cancelled=cancelled)
    months_data = monthly_fetched['months']
    include_ontime_month = len(months_data) > 1
    merged_monthly_rows: list[dict] = []
    for ym, m_rows in months_data:
        for r in m_rows:
            if include_ontime_month:
                merged_monthly_rows.append({**r, '__month__': ym})
            else:
                merged_monthly_rows.append(r)

    summary_path, detail_path, stats = write_penalty_workbooks(
        rows,
        start_date,
        end_date,
        directory,
        stamp=stamp,
        ontime_rows=merged_monthly_rows,
        include_ontime_month=include_ontime_month,
    )
    ordered_parts = [f"{cat} {stats['counts'].get(cat, 0)}" for cat in CATEGORY_ORDER]
    if stats['counts'].get(OTHER_CATEGORY, 0):
        ordered_parts.append(f"{OTHER_CATEGORY} {stats['counts'][OTHER_CATEGORY]}")
    ordered_parts.append(f"准时率 {stats['ontime_rows']}")
    log(
        f"[完成] 小象问题单扣罚（{start_date} 至 {end_date}）：全量 {stats['valid_rows']} 条"
        f"（含合作商 {stats['partner_rows']} 条；{'、'.join(ordered_parts)}），"
        f"已生成 {summary_path.name} 与 {detail_path.name}"
    )
    return summary_path, detail_path


def write_raw_penalty_workbook(rows: list[dict], target: Path) -> Path:
    """写出原生「扣款明细」单表工作簿（完整 28 列、与灯塔页面行 100% 一致、保留专送表头与字体排版）。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_data_sheet(
            wb,
            '扣款明细',
            list(RAW_COLUMNS),
            [(None, r) for r in rows],
            formats,
            include_category_first=False,
            append_exclusion_cols=False,
        )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def generate_raw_penalty_workbook(
    start_date: str,
    end_date: str,
    directory: str | Path,
    log=lambda *_: None,
    cancelled=None,
) -> Path:
    """下载并生成原生「扣款明细」工作簿（28 列全量原生行，不依赖知了看板）。"""
    session = xl._authenticated_session('扣款明细', False, True)
    try:
        rows, _ = _fetch_all_rows(session, start_date, end_date, log, cancelled)
    finally:
        session.close()
    target = Path(directory) / f'扣款明细_{start_date}_{end_date}.xlsx'
    write_raw_penalty_workbook(rows, target)
    log(f'[完成] 小象原生扣款明细（{start_date} 至 {end_date}）：共 {len(rows)} 条，已保存 {target.name}')
    return target


def generate_penalty_detail(
    start_date: str,
    end_date: str,
    directory: str | Path,
    log=lambda *_: None,
    cancelled=None,
) -> Path:
    """兼容旧单文件签名：返回明细工作簿路径（同时生成汇总工作簿）。"""
    _, detail_path = generate_penalty_workbooks(
        start_date, end_date, directory, log=log, cancelled=cancelled
    )
    return detail_path


# ---------------------------------------------------------------------------
# 灯塔查询 → 扣款明细：按月实时拉取 + 5 分钟缓存 + 组合筛选 + 筛选结果导出
# ---------------------------------------------------------------------------

def _month_date_bounds(month_str: str) -> tuple[str, str]:
    text = str(month_str or '').strip()
    if len(text) != 7 or text[4] != '-':
        raise ValueError('月份格式必须为 YYYY-MM')
    year, month = int(text[:4]), int(text[5:7])
    if not (2020 <= year <= 2100 and 1 <= month <= 12):
        raise ValueError('月份超出有效范围')
    first = dt.date(year, month, 1)
    if month == 12:
        last = dt.date(year, 12, 31)
    else:
        last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    return first.isoformat(), last.isoformat()


def serialize_classified_record(category: str, row: dict) -> dict:
    """将单条已分类扣罚记录序列化为前端查询展示字典。"""
    ctime_dt = _ms_to_beijing_datetime(row.get('ctime'))
    vdate = _ms_to_beijing_date(row.get('violationDate'))
    penalty_dec = _format_amount_decimal(row, 'penaltyAmount')
    damage_dec = _format_amount_decimal(row, 'goodsDamageAmount')
    deduct_dec = compute_deduct_amount_decimal(category, row)
    return {
        'category': category,
        'id': '' if row.get('id') is None else str(row.get('id')).strip(),
        'ctime': ctime_dt.strftime('%Y-%m-%d %H:%M:%S') if ctime_dt else '',
        'firstRuleName': str(row.get('firstRuleName') or '').strip(),
        'secondRuleName': str(row.get('secondRuleName') or '').strip(),
        'thirdRuleName': str(row.get('thirdRuleName') or '').strip(),
        'fourthRuleName': str(row.get('fourthRuleName') or '').strip(),
        'penaltyTimes': int(row.get('penaltyTimes') or 0) if isinstance(row.get('penaltyTimes'), (int, float)) else 0,
        'dataSourceName': str(row.get('dataSourceName') or '').strip(),
        'cityName': str(row.get('cityName') or '').strip(),
        'siteName': str(row.get('siteName') or '').strip(),
        'violatorId': '' if row.get('violatorId') is None else str(row.get('violatorId')).strip(),
        'violatorName': str(row.get('violatorName') or '').strip(),
        'violationDate': vdate.isoformat() if vdate else '',
        'penaltyObject': penalty_object_label(row),
        'penaltyAmount': float(penalty_dec),
        'goodsDamageAmount': float(damage_dec),
        'deductAmount': float(deduct_dec),
        'outOrderId': '' if row.get('outOrderId') is None else str(row.get('outOrderId')).strip(),
        'judgeOrderType': str(row.get('judgeOrderType') or '').strip(),
        'judgeOrderId': '' if row.get('judgeOrderId') is None else str(row.get('judgeOrderId')).strip(),
        'remark': str(row.get('remark') or '').strip(),
        '_penalty_dec': penalty_dec,
        '_damage_dec': damage_dec,
        '_deduct_dec': deduct_dec,
    }


def fetch_month_penalty_cached(month: str, *, force_refresh: bool = False) -> dict:
    """按月拉取小象扣罚明细（自动剔除合作商并分类），服务端缓存 5 分钟。"""
    start_date, end_date = _month_date_bounds(month)
    now = time.monotonic()
    if not force_refresh:
        with _MONTH_CACHE_LOCK:
            entry = _MONTH_CACHE.get(month)
            if entry and (now - entry['fetched_mono']) < _MONTH_CACHE_TTL_SECONDS:
                return entry

    session = xl._authenticated_session('扣罚明细', False, True)
    try:
        raw_rows, _ = _fetch_all_rows(session, start_date, end_date, lambda *_: None, None)
    finally:
        session.close()

    classified, stats = prepare_classified_rows(raw_rows)
    items = [serialize_classified_record(cat, r) for cat, r in classified]
    cities = sorted({it['cityName'] for it in items if it['cityName']})
    city_sites: dict[str, list[str]] = {}
    all_sites_set: set[str] = set()
    for it in items:
        s = it['siteName']
        c = it['cityName']
        if s:
            all_sites_set.add(s)
            if c:
                city_sites.setdefault(c, set()).add(s)
    city_sites_sorted = {c: sorted(v) for c, v in city_sites.items()}

    entry = {
        'month': month,
        'start_date': start_date,
        'end_date': end_date,
        'fetched_mono': time.monotonic(),
        'fetched_at': dt.datetime.now(_TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'stats': stats,
        'classified': classified,
        'items': items,
        'cities': cities,
        'sites': sorted(all_sites_set),
        'city_sites': city_sites_sorted,
    }
    with _MONTH_CACHE_LOCK:
        _MONTH_CACHE[month] = entry
    return entry


def filter_penalty_items(
    items: list[dict],
    *,
    categories: list[str] | None = None,
    city: str = '',
    site: str = '',
    penalty_object: str = '',
    violator_id: str = '',
    violator_name: str = '',
    order_id: str = '',
    judge_order_id: str = '',
) -> tuple[list[dict], dict]:
    """组合筛选并精确累加金额（Decimal）。"""
    cat_set = {c.strip() for c in (categories or []) if c and c.strip()}
    city_q = city.strip()
    site_q = site.strip()
    obj_q = penalty_object.strip()
    vid_q = violator_id.strip()
    vname_q = violator_name.strip().lower()
    oid_q = order_id.strip()
    jid_q = judge_order_id.strip()

    matched: list[dict] = []
    penalty_sum = Decimal('0.00')
    damage_sum = Decimal('0.00')
    cat_counts: Counter[str] = Counter()

    for it in items:
        if cat_set and it['category'] not in cat_set:
            continue
        if city_q and it['cityName'] != city_q:
            continue
        if site_q and site_q.lower() not in it['siteName'].lower():
            continue
        if obj_q and it.get('penaltyObject', '') != obj_q:
            continue
        if vid_q and vid_q not in it['violatorId']:
            continue
        if vname_q and vname_q not in it['violatorName'].lower():
            continue
        if oid_q and oid_q not in it['outOrderId']:
            continue
        if jid_q and jid_q not in it['judgeOrderId']:
            continue
        matched.append(it)
        penalty_sum += it['_penalty_dec']
        damage_sum += it['_damage_dec']
        cat_counts[it['category']] += 1

    summary = {
        'matched_rows': len(matched),
        'penalty_amount_sum': float(penalty_sum.quantize(Decimal('0.01'))),
        'goods_damage_sum': float(damage_sum.quantize(Decimal('0.01'))),
        'category_counts': {
            **{cat: cat_counts.get(cat, 0) for cat in CATEGORY_ORDER},
            OTHER_CATEGORY: cat_counts.get(OTHER_CATEGORY, 0),
        },
    }
    return matched, summary


def export_filtered_penalty_workbook(
    classified: list[tuple[str, dict]],
    matched_ids: set[str],
    target: Path,
) -> Path:
    """按当前筛选命中的扣罚记录导出单表 Excel（复用专送浅橙表头与常规数值/日期格式）。"""
    filtered_pairs = [
        (cat, row) for cat, row in classified
        if str(row.get('id') or '').strip() in matched_ids
    ]
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + target.name + '.tmp')
    wb = xlsxwriter.Workbook(str(temporary), {'constant_memory': False})
    try:
        formats = _create_data_formats(wb)
        _write_data_sheet(
            wb,
            '扣款明细查询导出',
            list(COLUMNS),
            filtered_pairs,
            formats,
            include_category_first=True,
            append_exclusion_cols=False,
        )
        wb.close()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)
