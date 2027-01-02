"""小象灯塔通知附件批量合并导出（骑手订单明细 / 骑手出勤明细）。

数据来源为通知中心附件：
- 骑手订单明细：周通知「*骑手订单明细」中的【商配送】骑手订单明细（结算口径）-1/-2
  分片（两片行不相交，可直接合并）；【大网配送】等其余附件排除。
- 骑手出勤明细：日通知「*合作商数据下发」中的「骑手出勤明细_*.xlsx」（每期最多一份，
  个别通知缺失该附件时跳过）。

日期口径：通知标题日期与数据日期存在滞后/错位（如「10.28合作商数据下发」内数据是
10.27），因此统一按附件内日期列筛选——骑手订单明细按「业务日期」（YYYY-MM-DD，
平台个别周期曾改为 2026/10/18 斜杠格式，两种写法均识别）、
骑手出勤明细按「xxx.dt」（YYYYMMDD）。
覆盖口径：骑手订单明细仍严格校验区间内每一天都有数据，中段缺失直接报错拒绝交付；
骑手出勤明细缺日时导出已有数据，并在日志和文件名中标注缺失日期。
去重口径：多期通知可能重复覆盖同一数据日期（双发通知），按（日期, 骑手id）去重，
保留发布时间较新通知的数据。
数值口径：源附件全部为文本；编号/单量/时长等数值列转为数值，NULL、是/否、不考核
等保留原文本。
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import re
import uuid

import requests
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

import xiaoxiang_lighthouse
from excel_styles import prepared_write_only_rows, style_applier
from fengshen_bill import BillCollectionError, column_width, display_width
from xiaoxiang_board import DAILY_CENTER, DAILY_FONT, DAILY_HEADER_FILL
from xiaoxiang_lighthouse import LighthouseError, SessionExpired

BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')

ORDER_DATASET = 'rider_order_detail'
ATTENDANCE_DATASET = 'xiaoxiang_attendance_detail'

LIST_PAGE_LIMIT = 100
LIST_PAGE_GUARD = 50
FILE_ROW_GUARD = 500_000
HEADER_SCAN_ROWS = 20

# 11/13 起平台将“运力方”移到城市列之后，并去掉两项出勤列的前缀；
# 输出固定沿用旧表头，所有附件按列名归位，避免跨期文件列错位。
ATTENDANCE_CANONICAL_HEADER = (
    '合作商名称', '站点名称', '站点id', '运力方', 'xxx.dt', 'xxx.city_name',
    'xxx.poi_id', 'xxx.poi_name', 'xxx.天气状况', 'xxx.rider_id', 'xxx.rider_name',
    'xxx.arrange_def_name', 'xxx.首单接单时间', 'xxx.首次入店时间', 'xxx.排班开始时间',
    'xxx.最后一单送达时间', 'xxx.排班结束时间', 'xxx.休息开始时间', 'xxx.休息结束时间',
    'xxx.是否有效出勤', 'xxx.出勤状态', '出勤小时数不含休息', '排班小时数不含休息',
    '计划外出勤小时数', '午高峰完单', '晚高峰完单', '全天完单', 'bbb.全天工作时长',
    'bbb.午高峰工作时长', 'bbb.晚高峰工作时长', 'ccc.全天排班时长', 'ccc.午高峰排班时长',
    'ccc.晚高峰排班时长', 'ddd.是否新骑手', '全天是否出勤合格', '午高峰是否出勤合格',
    '晚高峰是否出勤合格', '有效运力折算系数',
)


def _parse_iso_date(value):
    """「业务日期」列：YYYY-MM-DD 或 YYYY/M/D 文本（容忍 datetime 单元格）。

    平台个别周期曾将附件日期改为「2026/10/18」斜杠格式，两种写法都必须识别。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        match = re.fullmatch(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', value.strip())
        if match:
            try:
                return date(*map(int, match.groups()))
            except ValueError:
                return None
    return None


def _parse_compact_date(value):
    """「xxx.dt」列：YYYYMMDD 文本（容忍 datetime 单元格）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'\d{8}', text):
            try:
                return date(int(text[:4]), int(text[4:6]), int(text[6:]))
            except ValueError:
                return None
    return None


def _numeric_cell(value):
    """数值列：整数文本转 int，小数文本转 float，其余（NULL 等）保留原文本。"""
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'-?\d{1,15}', text):
            return int(text)
        if re.fullmatch(r'-?\d{1,15}\.\d{1,10}', text):
            try:
                return float(text)
            except ValueError:
                return value
    return value


_ORDER_NUMERIC = frozenset({'站点id', '骑手id', '合作商id', '三方结算公司id', '城市id', '配送单量'})
_ATTENDANCE_NUMERIC = frozenset({
    'xxx.poi_id', 'xxx.rider_id',
    '出勤小时数不含休息', '排班小时数不含休息', '计划外出勤小时数',
    '午高峰完单', '晚高峰完单', '全天完单',
    'bbb.全天工作时长', 'bbb.午高峰工作时长', 'bbb.晚高峰工作时长',
    'ccc.全天排班时长', 'ccc.午高峰排班时长', 'ccc.晚高峰排班时长',
    'ddd.是否新骑手', '有效运力折算系数',
})

_DATASET_SPECS = {
    ORDER_DATASET: {
        'label': '骑手订单明细',
        'notice_keyword': '骑手订单明细',
        'attachment_keywords': ('【商配送】', '骑手订单明细'),
        'date_column': '业务日期',
        'date_parser': _parse_iso_date,
        'rider_column': '骑手id',
        'numeric_columns': _ORDER_NUMERIC,
        'missing_note': '通知中没有【商配送】骑手订单明细附件',
        'merge_mode': 'station_latest_notice',
        # 标题可能随时改名，附件驱动：按发布日期窗口扫描，再按附件名筛选。
        'attachment_driven': True,
        'attachment_label': '【商配送】骑手订单明细',
        # 通知可能延迟推送，前后各留 10 天。
        'publish_margin': 10,
    },
    ATTENDANCE_DATASET: {
        'label': '骑手出勤明细',
        'notice_keyword': '合作商数据下发',
        # 平台不同时期使用“合作商数据下发 / 合作商数据分发 / 0923数据分发”等标题，
        # 甚至改名为“11.19数据”“11.20-11.21 数据”；标题不再参与筛选，
        # 统一按发布日期窗口扫描，再以附件名是否含“骑手出勤明细”为准。
        'notice_keywords': ('合作商数据', '数据分发', '数据下发'),
        'notice_keyword_label': '合作商数据 / 数据分发 / 数据下发',
        'attachment_driven': True,
        'attachment_label': '骑手出勤明细',
        'attachment_keywords': ('骑手出勤明细',),
        'allow_partial': True,
        'canonical_header': ATTENDANCE_CANONICAL_HEADER,
        'column_aliases': {'是否有效出勤': 'xxx.是否有效出勤',
                           '出勤状态': 'xxx.出勤状态'},
        'date_column': 'xxx.dt',
        'date_parser': _parse_compact_date,
        'rider_column': 'xxx.rider_id',
        'numeric_columns': _ATTENDANCE_NUMERIC,
        'missing_note': '通知中没有骑手出勤明细附件',
        # 通知可能延迟推送，且存在多期合并通知（如 1016-1018），前后各留 10 天。
        'publish_margin': 10,
    },
}


def _publish_date(record):
    value = record.get('publishTime')
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000, BEIJING).date()
    return None


def _notice_records(session, supplier_id, cancelled=None):
    records, offset = [], 0
    for _ in range(LIST_PAGE_GUARD):
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('已取消')
        data = xiaoxiang_lighthouse._post(
            session, xiaoxiang_lighthouse.LIST_PATH,
            {'supplierId': supplier_id, 'paging': {'offset': offset, 'limit': LIST_PAGE_LIMIT}})
        page = data.get('noticeRecordList')
        if not isinstance(page, list):
            raise LighthouseError('通知列表数据结构无效，页面可能已改版')
        records.extend(item for item in page if isinstance(item, dict))
        total = data.get('total')
        offset += len(page)
        if not page or (isinstance(total, int) and offset >= total):
            break
    else:
        raise LighthouseError('通知列表分页超出保护上限，未发布文件')
    return records


def list_keyword_notices(session, spec, start, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID,
                         cancelled=None):
    """兼容旧口径：按标题关键字缩小通知范围（附件驱动模式不再使用）。"""
    keywords = spec.get('notice_keywords') or (spec['notice_keyword'],)
    floor = start - timedelta(days=spec['publish_margin'])
    matched = [item for item in _notice_records(session, supplier_id, cancelled)
               if any(keyword in str(item.get('title') or '') for keyword in keywords)
               and (_publish_date(item) is None or _publish_date(item) >= floor)]
    matched.sort(key=lambda item: (item.get('publishTime') or 0, item.get('id') or 0))
    return matched


def list_notices_by_window(session, spec, start, end, supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID,
                           cancelled=None, log=None):
    """附件驱动：按发布日期窗口扫描通知，完全不依赖标题。

    发布日期早于数据日期、通知可能延迟推送，窗口前后各留 publish_margin 天；
    上限不超过今天，避免把未来通知纳入。真正的数据筛选仍由附件名和附件内日期列完成。
    """
    margin = timedelta(days=spec['publish_margin'])
    floor, ceiling = start - margin, end + margin
    today = datetime.now(BEIJING).date()
    if ceiling > today:
        ceiling = today
    if ceiling < floor:
        ceiling = floor
    matched = [item for item in _notice_records(session, supplier_id, cancelled)
               if _publish_date(item) is None or floor <= _publish_date(item) <= ceiling]
    matched.sort(key=lambda item: (item.get('publishTime') or 0, item.get('id') or 0))
    if log:
        log('[进度] 扫描 {} 至 {} 发布的 {} 期通知，按附件名匹配「{}」'.format(
            floor.isoformat(), ceiling.isoformat(), len(matched),
            spec.get('attachment_label') or spec['label']))
    return matched


def select_notice_attachments(detail, spec):
    """筛选通知内关键字附件（.xlsx），返回 [(fileName, fileUrl)]。"""
    picked = []
    for item in detail.get('fileInfoList') or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get('fileName') or '').strip()
        url = str(item.get('fileUrl') or '').strip()
        if not name or not url:
            continue
        if all(keyword in name for keyword in spec['attachment_keywords']) \
                and name.lower().endswith('.xlsx'):
            picked.append({'fileName': name, 'fileUrl': url})
    return picked


def _download_attachment(url, target, cancelled=None):
    """通知附件直链下载（S3 公网地址，带重试与完整性校验；结构由 _load_table 校验）。"""
    target = Path(target)
    xiaoxiang_lighthouse.download_with_retry(
        url, target, desc='附件下载', cancelled=cancelled,
    )
    return target


def _load_table(path, spec, log=None):
    """读取附件为 (header, rows)，附件行数超保护上限时拒绝。

    优先使用 python-calamine（Rust 引擎，比 openpyxl 快 10~20 倍）；不可用时回退 openpyxl。
    附件前可能新增标题/说明行，因此在前 HEADER_SCAN_ROWS 行内按
    日期列和骑手列自动定位表头，而不是固定认为第一行就是表头。
    """
    path = Path(path)
    raw_rows = None
    try:
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_path(str(path))
        if wb.sheet_names:
            raw_rows = wb.get_sheet_by_index(0).to_python()
    except Exception:
        raw_rows = None

    if raw_rows is not None:
        if len(raw_rows) > FILE_ROW_GUARD + HEADER_SCAN_ROWS:
            raise LighthouseError('附件行数超出保护上限：{}'.format(path.name))
        prefix = [list(r) for r in raw_rows[:HEADER_SCAN_ROWS]]
        header_index = None
        for index, row in enumerate(prefix):
            values = [str(value).strip() if value is not None else '' for value in row]
            if spec['date_column'] in values and spec['rider_column'] in values:
                header_index = index
                break
        if header_index is None:
            header_index = 0
        header = prefix[header_index] if prefix else []
        if not header:
            raise LighthouseError('附件没有数据表头：{}'.format(path.name))
        if header_index and log:
            log('[提示] 附件表头位于第 {} 行，已自动定位：{}'.format(header_index + 1, path.name))
        rows = [list(r) for r in raw_rows[header_index + 1:]]
        if len(rows) > FILE_ROW_GUARD:
            raise LighthouseError('附件行数超出保护上限：{}'.format(path.name))
        return header, rows

    book = load_workbook(path, read_only=True)
    try:
        sheet = book[book.sheetnames[0]]
        sheet.reset_dimensions()
        iterator = sheet.iter_rows(values_only=True)
        prefix = []
        for _ in range(HEADER_SCAN_ROWS):
            try:
                prefix.append(list(next(iterator)))
            except StopIteration:
                break
        header_index = None
        for index, row in enumerate(prefix):
            values = [str(value).strip() if value is not None else '' for value in row]
            if spec['date_column'] in values and spec['rider_column'] in values:
                header_index = index
                break
        if header_index is None:
            header_index = 0
        header = prefix[header_index] if prefix else []
        if not header:
            raise LighthouseError('附件没有数据表头：{}'.format(path.name))
        if header_index and log:
            log('[提示] 附件表头位于第 {} 行，已自动定位：{}'.format(header_index + 1, path.name))
        rows = [list(row) for row in prefix[header_index + 1:]]
        for row in iterator:
            rows.append(list(row))
            if len(rows) > FILE_ROW_GUARD:
                raise LighthouseError('附件行数超出保护上限：{}'.format(path.name))
    finally:
        book.close()
    return header, rows


def _sort_rider(value):
    if isinstance(value, int):
        return (0, value, '')
    text = str(value or '').strip()
    if re.fullmatch(r'\d{1,15}', text):
        return (0, int(text), '')
    return (1, 0, text)


def _column_mapping(source_header, canonical_header, aliases, label):
    canonical_index = {name: index for index, name in enumerate(canonical_header)}
    source_keys = [aliases.get(name, name) for name in source_header]
    unknown = [name for name in source_keys if name not in canonical_index]
    missing = [name for name in canonical_header if name not in source_keys]
    if unknown or missing or len(source_keys) != len(canonical_header):
        details = []
        if missing:
            details.append('缺少：' + '、'.join(missing[:10]) + ('等' if len(missing) > 10 else ''))
        if unknown:
            details.append('无法识别：' + '、'.join(unknown[:10]) + ('等' if len(unknown) > 10 else ''))
        raise LighthouseError('{}附件列与标准表头不一致（{}）'.format(label, '；'.join(details)))
    return [canonical_index[name] for name in source_keys]


def collect_notice_rows(session, spec, start, end,
                        supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID,
                        log=None, cancelled=None, temp_dir=None, all_dates=False,
                        coverage=None):
    """下载各期附件并合并。

    订单明细：同一通知内保留全部记录；多期通知同键（日期+骑手+站点）以最新通知为准。
    出勤明细：沿用（日期, 骑手id）去重。
    """
    log = log or (lambda message, *args, **kwargs: None)
    label = spec['label']
    station_mode = spec.get('merge_mode') == 'station_latest_notice'
    if spec.get('attachment_driven'):
        notices = list_notices_by_window(session, spec, start, end, supplier_id, cancelled, log)
    else:
        notices = list_keyword_notices(session, spec, start, supplier_id, cancelled)
        log('[进度] 匹配到 {} 期「{}」通知'.format(
            len(notices), spec.get('notice_keyword_label') or spec['notice_keyword']))
    canonical = spec.get('canonical_header')
    header = list(canonical) if canonical else None
    date_index = rider_index = site_index = site_name_index = None
    aliases = spec.get('column_aliases') or {}
    if header is not None:
        if spec['date_column'] not in header or spec['rider_column'] not in header:
            raise LighthouseError('{}标准表头缺少关键列：{}、{}'.format(
                label, spec['date_column'], spec['rider_column']))
        date_index, rider_index = header.index(spec['date_column']), header.index(spec['rider_column'])
        if station_mode:
            site_index = header.index('站点id') if '站点id' in header else None
            site_name_index = header.index('站点名称') if '站点名称' in header else None
    merged = {}
    skipped_notices = 0
    with TemporaryDirectory(prefix='xiaoxiang_notice_') as owned_dir:
        temp_root = Path(temp_dir or owned_dir)
        # 1. 并发查询发布窗口内通知详情，快速定位含目标附件的通知（保持原发布时间顺序）
        def _fetch_detail(notice):
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(label))
            detail = xiaoxiang_lighthouse.notice_detail(session, notice['id'], supplier_id)
            return notice, select_notice_attachments(detail, spec)

        notice_attachments = []
        if notices:
            detail_workers = min(6, len(notices))
            if detail_workers > 1:
                with ThreadPoolExecutor(max_workers=detail_workers, thread_name_prefix='xx-notice-detail') as pool:
                    detail_results = list(pool.map(_fetch_detail, notices))
            else:
                detail_results = [_fetch_detail(notices[0])]
            for notice, attachments in detail_results:
                if not attachments:
                    skipped_notices += 1
                    continue
                notice_attachments.append((notice, attachments))

        # 1.5 按附件名/通知标题显式日期预筛，避免下载明显在周期外的旧附件：
        # - 周通知「骑手订单明细」：按显式区间 YYYY.MM.DD-YYYY.MM.DD 预筛
        # - 日通知「骑手出勤明细」：按附件名中明确的 _YYYYMMDD.xlsx 预筛，前后保留 ±2 天安全余量防延迟推送误杀
        def _parse_explicit_date_range(text: str, ref_start: date, ref_end: date):
            m = re.search(
                r'(?:(?P<y1>20\d{2})\.)?(?P<m1>\d{1,2})\.(?P<d1>\d{1,2})\s*[-~至—]\s*(?:(?P<y2>20\d{2})\.)?(?P<m2>\d{1,2})\.(?P<d2>\d{1,2})',
                str(text or ''),
            )
            if not m:
                return None
            try:
                m1, d1 = int(m.group('m1')), int(m.group('d1'))
                m2, d2 = int(m.group('m2')), int(m.group('d2'))
                y1 = int(m.group('y1')) if m.group('y1') else ref_start.year
                y2 = int(m.group('y2')) if m.group('y2') else y1
                if not m.group('y1') and not m.group('y2'):
                    # 处理跨年边界（如核算 2027-01，附件为 12.25-12.31 或 12.28-1.3）
                    if m1 == 12 and ref_start.month == 1:
                        y1 = ref_start.year - 1
                        y2 = ref_start.year if m2 == 1 else y1
                    elif m1 == 1 and ref_end.month == 12:
                        y1 = ref_end.year + 1
                        y2 = y1
                    elif m2 < m1:
                        y2 = y1 + 1
                a_start = date(y1, m1, d1)
                a_end = date(y2, m2, d2)
                if a_end < a_start:
                    return None
                return a_start, a_end
            except ValueError:
                return None

        def _parse_attachment_compact_date(file_name: str):
            m = re.search(r'_(20\d{2})(\d{2})(\d{2})\.xlsx', str(file_name or ''))
            if not m:
                return None
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None

        is_order_detail_spec = spec.get('notice_keyword') == '骑手订单明细'
        is_attendance_spec = spec.get('label') == '骑手出勤明细'
        prefilter_by_name = (is_order_detail_spec or is_attendance_spec) and (not all_dates)
        att_margin = timedelta(days=2)
        filtered_notice_attachments = []
        pre_skipped_files = 0
        for notice, attachments in notice_attachments:
            if not prefilter_by_name:
                filtered_notice_attachments.append((notice, attachments))
                continue
            kept = []
            for att in attachments:
                if is_order_detail_spec:
                    rng = (
                        _parse_explicit_date_range(att.get('fileName', ''), start, end)
                        or _parse_explicit_date_range(notice.get('title', ''), start, end)
                    )
                    if rng is not None and (rng[1] < start or rng[0] > end):
                        pre_skipped_files += 1
                        continue
                elif is_attendance_spec:
                    att_dt = _parse_attachment_compact_date(att.get('fileName', ''))
                    if att_dt is not None and (att_dt < start - att_margin or att_dt > end + att_margin):
                        pre_skipped_files += 1
                        continue
                kept.append(att)
            if kept:
                filtered_notice_attachments.append((notice, kept))
        if pre_skipped_files:
            log('[预筛] 按附件名日期跳过 {} 个不在 {} 至 {} 范围内的历史附件'.format(
                pre_skipped_files, start.isoformat(), end.isoformat()))
        notice_attachments = filtered_notice_attachments

        # 2. 并发下载并解析全部命中附件（公网 S3 直链 + calamine 解析），随后严格按通知发布顺序合并去重
        flat_tasks = [
            (n_idx, a_idx, notice, attachment)
            for n_idx, (notice, attachments) in enumerate(notice_attachments)
            for a_idx, attachment in enumerate(attachments)
        ]

        def _download_and_parse(task_item):
            n_idx, a_idx, _notice, attachment = task_item
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(label))
            target = temp_root / (uuid.uuid4().hex + '.xlsx')
            _download_attachment(attachment['fileUrl'], target)
            rows_header, rows = _load_table(target, spec, log)
            return n_idx, a_idx, attachment, rows_header, rows

        parsed_by_notice = {}
        if flat_tasks:
            for notice, attachments in notice_attachments:
                log('[进度] {}：下载 {} 个附件'.format(notice.get('title'), len(attachments)))
            dl_workers = min(4, len(flat_tasks))
            if dl_workers > 1:
                with ThreadPoolExecutor(max_workers=dl_workers, thread_name_prefix='xx-notice-dl') as pool:
                    parsed_items = list(pool.map(_download_and_parse, flat_tasks))
            else:
                parsed_items = [_download_and_parse(flat_tasks[0])]
            for n_idx, a_idx, attachment, rows_header, rows in parsed_items:
                parsed_by_notice.setdefault(n_idx, []).append((a_idx, attachment, rows_header, rows))

        audit_stats = {
            'scanned_notices': len(notices),
            'skipped_no_attachment_notices': skipped_notices,
            'pre_skipped_attachments': pre_skipped_files,
            'downloaded_attachments': len(flat_tasks),
            'merged_attachments': 0,
            'out_of_range_attachments': 0,
            'invalid_attachments': [],
        }

        for n_idx, (notice, _attachments) in enumerate(notice_attachments):
            if cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(label))
            notice_title = str(notice.get('title') or '').strip()
            notice_rows = {}
            for _a_idx, attachment, rows_header, rows in sorted(parsed_by_notice.get(n_idx, []), key=lambda x: x[0]):
                if spec['date_column'] not in rows_header or spec['rider_column'] not in rows_header:
                    log('[跳过] {}（附件缺少关键列）'.format(attachment['fileName']))
                    audit_stats['invalid_attachments'].append({
                        'notice': notice_title,
                        'file': attachment['fileName'],
                        'reason': '缺少关键列（{} / {}）'.format(spec['date_column'], spec['rider_column']),
                    })
                    continue
                local_date_index = rows_header.index(spec['date_column'])
                in_range = [
                    row for row in rows
                    if local_date_index < len(row)
                    and (parsed := spec['date_parser'](row[local_date_index])) is not None
                    and start <= parsed <= end
                ]
                if not in_range:
                    log('[跳过] {}（附件数据日期不在范围内）'.format(attachment['fileName']))
                    audit_stats['out_of_range_attachments'] += 1
                    continue
                audit_stats['merged_attachments'] += 1
                if header is None:
                    header = list(rows_header)
                    if spec['date_column'] not in header or spec['rider_column'] not in header:
                        raise LighthouseError('{}附件缺少关键列：{}、{}'.format(
                            label, spec['date_column'], spec['rider_column']))
                    date_index, rider_index = header.index(spec['date_column']), header.index(spec['rider_column'])
                    if station_mode:
                        site_index = header.index('站点id') if '站点id' in header else None
                        site_name_index = header.index('站点名称') if '站点名称' in header else None
                mapping = _column_mapping(rows_header, header, aliases, label)
                identity = mapping == list(range(len(header)))
                for source_row in in_range:
                    if identity:
                        row = source_row
                    else:
                        row = [None] * len(header)
                        for source_index, target_index in enumerate(mapping):
                            if source_index < len(source_row):
                                row[target_index] = source_row[source_index]
                    row_date = spec['date_parser'](row[date_index]) if date_index < len(row) else None
                    if row_date is None or not start <= row_date <= end:
                        continue
                    rider = row[rider_index] if rider_index < len(row) else None
                    if station_mode:
                        site = ''
                        if site_index is not None and site_index < len(row):
                            site = str(row[site_index] or '').strip()
                        if not site and site_name_index is not None and site_name_index < len(row):
                            site = str(row[site_name_index] or '').strip()
                        key = (row_date, _sort_rider(rider), site)
                        notice_rows.setdefault(key, []).append(row)
                    else:
                        merged[(row_date, _sort_rider(rider))] = row
            if station_mode:
                for key, rows in notice_rows.items():
                    merged[key] = rows
    if skipped_notices:
        log('[进度] 另有 {} 期通知不含匹配附件，已跳过'.format(skipped_notices))
    if not merged:
        raise LighthouseError('{} 范围内没有可合并的{}数据'.format(
            label, spec.get('attachment_label') or spec.get('notice_keyword_label') or spec['notice_keyword']))
    _check_date_coverage(merged, spec, start, end, log, allow_leading_gap=all_dates,
                         coverage=coverage)
    if station_mode:
        records = [row for key in sorted(merged, key=lambda item: (item[0], item[1], item[2]))
                   for row in merged[key]]
    else:
        records = [merged[key] for key in sorted(merged, key=lambda item: (item[0], item[1]))]
    if coverage is not None:
        _populate_notice_review_summary(
            coverage, header, records, spec, start, end, audit_stats, allow_leading_gap=all_dates
        )
    return header, records


def _choose_preferred_site_name(names):
    """同一站点id下优先归属后缀/含「店」的站点名（如 小象超市-万丰店-SZ0318），否则取最新名称。"""
    cleaned = [str(n).strip() for n in names if str(n or '').strip()]
    if not cleaned:
        return '—'
    for candidate in reversed(cleaned):
        if '店-' in candidate or candidate.endswith('店'):
            return candidate
    for candidate in reversed(cleaned):
        if '店' in candidate:
            return candidate
    return cleaned[-1]


def _populate_notice_review_summary(coverage, header, records, spec, start, end, audit_stats, allow_leading_gap=False):
    """基于合并后的明细生成结构化复核摘要（按站点id归并，统一归属*店名称）。"""
    label = spec.get('label') or '通知附件'
    date_idx = header.index(spec['date_column']) if spec['date_column'] in header else None
    site_id_idx = next((i for i, h in enumerate(header) if h in ('站点id', '站点ID', '门店id', '门店ID')), None)
    site_name_idx = next((i for i, h in enumerate(header) if h in ('站点名称', '门店名称', '配送站点name', '团队名称')), None)

    expected_start = (coverage.get('first') if allow_leading_gap and coverage.get('first') else start)
    expected_days = []
    cur = expected_start
    while cur <= end:
        expected_days.append(cur)
        cur += timedelta(days=1)
    expected_set = set(expected_days)
    total_expected_days = len(expected_days)

    def _parse_any_date(val):
        if val is None:
            return None
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        parsed = spec['date_parser'](val)
        if parsed is not None:
            return parsed
        text = str(val).strip()
        if len(text) >= 10:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                pass
        return None

    global_dates = set()
    by_site = {}
    site_names_seen = {}
    for row in records:
        parsed_dt = _parse_any_date(row[date_idx]) if (date_idx is not None and date_idx < len(row)) else None
        if parsed_dt is not None:
            global_dates.add(parsed_dt)
        sid = str(row[site_id_idx] or '').strip() if (site_id_idx is not None and site_id_idx < len(row)) else ''
        sname = str(row[site_name_idx] or '').strip() if (site_name_idx is not None and site_name_idx < len(row)) else ''
        key = sid or sname
        if not key:
            continue
        if parsed_dt is not None:
            by_site.setdefault(key, set()).add(parsed_dt)
        if sname:
            names_list = site_names_seen.setdefault(key, [])
            if not names_list or names_list[-1] != sname:
                names_list.append(sname)

    missing_site_rows = []
    for key, covered_dates in by_site.items():
        miss = sorted(expected_set - covered_dates)
        if not miss:
            continue
        preferred_name = _choose_preferred_site_name(site_names_seen.get(key) or [key])
        missing_site_rows.append((
            len(miss),
            key,
            [
                key if site_id_idx is not None else '—',
                preferred_name,
                '{}/{}'.format(len(covered_dates & expected_set), total_expected_days),
                len(miss),
                _missing_text(miss, reference=expected_start, compact=True),
            ],
        ))
    missing_site_rows.sort(key=lambda item: (-item[0], item[1]))
    site_gap_table_rows = [item[2] for item in missing_site_rows]

    global_missing = sorted(expected_set - global_dates)
    invalid_atts = list(audit_stats.get('invalid_attachments') or [])
    has_issue = bool(global_missing or site_gap_table_rows or invalid_atts)

    notes = []
    if global_missing:
        notes.append('全局缺失 {} 天：{}'.format(len(global_missing), _missing_text(global_missing, reference=expected_start, compact=True)))
    if site_gap_table_rows:
        sample = '、'.join('{}（缺{}天）'.format(r[1], r[3]) for r in site_gap_table_rows[:5])
        if len(site_gap_table_rows) > 5:
            sample += ' 等{}个站点'.format(len(site_gap_table_rows))
        notes.append('共 {} 个站点存在日期缺失：{}（经核查源附件未包含对应日期记录，系平台未推送或站点未营业）'.format(
            len(site_gap_table_rows), sample))
    if invalid_atts:
        notes.append('有 {} 个通知附件因缺少关键列被跳过，请核查附件溯源明细'.format(len(invalid_atts)))
    if not notes:
        notes.append('所选周期内全部 {} 个站点、{} 天数据完整，无缺失日期与异常跳过附件。'.format(
            len(by_site), total_expected_days))

    metrics = [
        {
            'key': 'date_coverage',
            'label': '全局覆盖天数',
            'value': '{}/{}'.format(len(global_dates & expected_set), total_expected_days),
            'unit': '天',
            'tone': 'warn' if global_missing else 'ok',
            'note': '账期 {} 至 {}'.format(expected_start.isoformat(), end.isoformat()),
        },
        {
            'key': 'total_sites',
            'label': '覆盖站点数',
            'value': len(by_site),
            'unit': '个',
            'tone': 'default',
            'note': '按站点ID归并（统一归属「店」后缀名称）',
        },
        {
            'key': 'missing_sites',
            'label': '缺日站点数',
            'value': len(site_gap_table_rows),
            'unit': '个',
            'tone': 'warn' if site_gap_table_rows else 'ok',
            'note': '存在单站日期缺口的站点数量',
        },
        {
            'key': 'total_rows',
            'label': '有效明细行数',
            'value': len(records),
            'unit': '行',
            'tone': 'default',
            'note': '已按通知发布顺序去重合并，无补空行',
        },
        {
            'key': 'merged_attachments',
            'label': '入表附件 / 扫描通知',
            'value': '{}/{}'.format(audit_stats.get('merged_attachments', 0), audit_stats.get('scanned_notices', 0)),
            'unit': '份',
            'tone': 'default',
            'note': '预筛跳过 {} 份，范围外跳过 {} 份'.format(
                audit_stats.get('pre_skipped_attachments', 0),
                audit_stats.get('out_of_range_attachments', 0),
            ),
        },
        {
            'key': 'invalid_attachments',
            'label': '异常跳过附件',
            'value': len(invalid_atts),
            'unit': '份',
            'tone': 'danger' if invalid_atts else 'ok',
            'note': '缺少关键日期/骑手列的异常附件数',
        },
    ]

    tables = [
        {
            'key': 'site_date_gaps',
            'title': '站点日期缺失明细',
            'description': '按站点ID归并统计（优先展示「店」后缀名称），用于核查平台漏推送或站点停运缺口',
            'columns': ['站点ID', '站点名称', '覆盖天数', '缺失天数', '缺失日期'],
            'rows': site_gap_table_rows,
            'empty_text': '全部站点在所选周期内均无缺失日期',
        },
    ]
    if invalid_atts:
        tables.append({
            'key': 'invalid_attachments',
            'title': '异常跳过附件明细',
            'description': '以下通知附件因缺少关键列被跳过，建议人工核对源通知',
            'columns': ['通知标题', '附件文件名', '跳过原因'],
            'rows': [[item['notice'] or '—', item['file'], item['reason']] for item in invalid_atts],
            'empty_text': '无异常跳过附件',
        })

    coverage['site_missing_count'] = len(site_gap_table_rows)
    coverage['invalid_attachment_count'] = len(invalid_atts)
    coverage['review_summary'] = {
        'version': 1,
        'kind': 'xiaoxiang_notice',
        'title': '{}数据完整性复核摘要'.format(label),
        'status': 'warning' if has_issue else 'ok',
        'period': {'start': expected_start.isoformat(), 'end': end.isoformat()},
        'metrics': metrics,
        'tables': tables,
        'notes': notes,
    }


def _date_groups(days):
    groups = []
    for day in sorted(set(days)):
        if groups and day == groups[-1][1] + timedelta(days=1):
            groups[-1] = (groups[-1][0], day)
        else:
            groups.append((day, day))
    return groups


def _range_text(first, last, reference=None, compact=False):
    if first == last:
        if compact and reference is not None and first.year == reference.year:
            return first.strftime('%m-%d')
        return first.isoformat()
    if compact and reference is not None and first.year == last.year == reference.year:
        return '{}~{}'.format(first.strftime('%m-%d'), last.strftime('%m-%d'))
    return '{}~{}'.format(first.isoformat(), last.isoformat())


def _missing_text(days, reference=None, compact=False, max_length=None):
    groups = _date_groups(days)
    parts = [_range_text(first, last, reference, compact) for first, last in groups]
    if max_length is not None:
        accepted, used = [], 0
        for part in parts:
            extra = len(part) + (1 if accepted else 0)
            if used + extra > max_length:
                break
            accepted.append(part)
            used += extra
        if len(accepted) < len(parts):
            parts = accepted
            text = '、'.join(parts)
            return '{}等{}天'.format(text, len(set(days)))
    return '、'.join(parts)


def _filename_missing_suffix(days, reference):
    if not days:
        return ''
    return '（缺{}）'.format(_missing_text(days, reference, compact=True, max_length=36))


def _check_date_coverage(merged, spec, start, end, log, allow_leading_gap=False, coverage=None):
    """校验日期覆盖；出勤明细允许缺日导出，其余通知附件仍拒绝中段缺口。

    全量模式下允许平台数据晚于请求起点开始；coverage 会写入实际首尾日期与缺失日期。
    """
    covered = {key[0] for key in merged}
    first = min(covered)
    last = max(covered)
    check_start = first if allow_leading_gap else start
    gaps = []
    day = check_start
    while day <= last:
        if day not in covered:
            gaps.append(day)
        day += timedelta(days=1)
    trailing = []
    day = last + timedelta(days=1)
    while day <= end:
        trailing.append(day)
        day += timedelta(days=1)
    missing = gaps + trailing
    if coverage is not None:
        coverage.update(first=first, last=last, missing=missing)
    if spec.get('allow_partial'):
        if missing:
            log('[警告] {} 缺失 {} 天：{}；已导出其余日期'.format(
                spec['label'], len(missing),
                _missing_text(missing, max_length=240)))
        return
    if gaps:
        shown = '、'.join(item.isoformat() for item in gaps[:10]) + ('等' if len(gaps) > 10 else '')
        raise LighthouseError('{} {} 至 {} 中以下日期在全部通知附件中均无数据：{}。'
                              '已拒绝生成不完整文件，请核查源附件日期格式或通知是否完整'
                              .format(spec['label'], start.isoformat(), end.isoformat(), shown))
    if last < end:
        log('[警告] {} 至 {} 暂无数据（可能尚未发布）'.format((last + timedelta(days=1)).isoformat(),
                                                        end.isoformat()))


def _convert_row(row, header, spec, date_index):
    """数值列转数值，日期列统一为 ISO 格式；其余保留原文本。"""
    numeric_columns = spec['numeric_columns']
    values = []
    for index, name in enumerate(header):
        value = row[index] if index < len(row) else None
        if value is None:
            value = ''
        elif index == date_index:
            parsed = spec['date_parser'](value)
            value = parsed.isoformat() if parsed is not None else str(value)
        elif name in numeric_columns:
            value = _numeric_cell(value)
        elif not isinstance(value, str):
            value = str(value)
        values.append(value)
    return values


def write_notice_workbook(header, records, spec, target, cancelled=None):
    """系统标准样式：微软雅黑 10、居中、自适应列宽、冻结首行、表头浅橙底色。"""
    import xlsxwriter

    if not records:
        raise LighthouseError('没有可写入的{}数据'.format(spec['label']))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(spec['label']))
    label = spec['label']
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.{}_'.format(label) + uuid.uuid4().hex + '.xlsx')
    widths = [display_width(name) for name in header]
    date_col_idx = header.index(spec['date_column']) if spec['date_column'] in header else None
    converted = [_convert_row(row, header, spec, date_col_idx) for row in records]
    for values in converted[:2000]:
        for index, value in enumerate(values):
            widths[index] = max(widths[index], display_width(value))
    workbook = xlsxwriter.Workbook(str(temporary), {
        'constant_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
        'remove_timezone': True,
    })
    closed = False
    try:
        sheet = workbook.add_worksheet(label)
        sheet.freeze_panes(1, 0)
        hdr_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
            'bg_color': '#FDEADA',
        })
        cell_fmt = workbook.add_format({
            'font_name': '微软雅黑', 'font_size': 10,
            'align': 'center', 'valign': 'vcenter',
        })
        for index, width in enumerate(widths):
            sheet.set_column(index, index, column_width(width))
        for col_idx, name in enumerate(header):
            sheet.write_string(0, col_idx, str(name), hdr_fmt)
        for row_idx, values in enumerate(converted, start=1):
            if row_idx & 255 == 0 and cancelled is not None and cancelled.is_set():
                raise LighthouseError('{}已取消'.format(label))
            for col_idx, value in enumerate(values):
                if value is None:
                    sheet.write_blank(row_idx, col_idx, None, cell_fmt)
                elif isinstance(value, bool):
                    sheet.write_boolean(row_idx, col_idx, value, cell_fmt)
                elif isinstance(value, (int, float)):
                    sheet.write_number(row_idx, col_idx, value, cell_fmt)
                else:
                    sheet.write_string(row_idx, col_idx, str(value), cell_fmt)
        if cancelled is not None and cancelled.is_set():
            raise LighthouseError('{}已取消'.format(label))
        workbook.close()
        closed = True
        os.replace(temporary, target)
    finally:
        if not closed:
            try:
                workbook.close()
            except Exception:
                pass
        temporary.unlink(missing_ok=True)
    return {'rows': len(converted), 'columns': len(header)}


def _session():
    """复用系统通道保存的小象灯塔会话；不可用时提示先认证。"""
    from xiaoxiang_source_auth import AUTH
    try:
        state = xiaoxiang_lighthouse.load_state()
    except LighthouseError as exc:
        AUTH.invalidate()
        raise BillCollectionError('小象灯塔会话不可用（{}），请先在系统通道完成小象灯塔认证'.format(exc)) from None
    if state is None:
        AUTH.invalidate()
        raise BillCollectionError('尚未保存小象灯塔会话，请先在系统通道完成小象灯塔认证')
    session = xiaoxiang_lighthouse.session_from_state(state)
    session.headers.update({'Origin': xiaoxiang_lighthouse.BASE,
                            'Referer': xiaoxiang_lighthouse.BASE + '/rideroms/notice.html'})
    return session


def _actual_date_range(header, records, spec):
    if spec['date_column'] not in header:
        return None
    index = header.index(spec['date_column'])
    dates = [spec['date_parser'](row[index]) for row in records if index < len(row)]
    dates = [value for value in dates if value is not None]
    return (min(dates), max(dates)) if dates else None


def generate_notice_merge(dataset, start, end, directory, log=None, cancelled=None,
                          supplier_id=xiaoxiang_lighthouse.SUPPLIER_ID, all_dates=False,
                          coverage=None):
    """合并指定日期范围的骑手订单明细/骑手出勤明细通知附件，返回工作簿路径。"""
    spec = _DATASET_SPECS[dataset]
    label = spec['label']
    log = log or (lambda message, *args, **kwargs: None)
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        raise LighthouseError('{}日期区间无效：{} 至 {}'.format(label, start, end)) from None
    if first > last:
        raise LighthouseError('{}开始日期不能晚于结束日期'.format(label))
    if cancelled is not None and cancelled.is_set():
        raise LighthouseError('{}已取消'.format(label))
    session = _session()
    log('[下载] 正在查询小象灯塔{}（{} 至 {}，按附件数据日期筛选）'.format(label, start, end))
    coverage = {} if coverage is None else coverage
    try:
        header, records = collect_notice_rows(
            session, spec, first, last, supplier_id, log, cancelled, all_dates=all_dates,
            coverage=coverage)
    except SessionExpired:
        from xiaoxiang_source_auth import AUTH
        AUTH.invalidate()
        raise
    finally:
        session.close()
    name_first, name_last = first, last
    if all_dates:
        actual = _actual_date_range(header, records, spec)
        if actual is not None:
            name_first, name_last = actual
    if name_first == name_last:
        stem = '{}_{}'.format(label, name_first.isoformat())
    else:
        stem = '{}_{}_{}'.format(label, name_first.isoformat(), name_last.isoformat())
    suffix = _filename_missing_suffix(coverage.get('missing') or [], name_first) \
        if spec.get('allow_partial') else ''
    target = Path(directory) / '{}{}.xlsx'.format(stem, suffix)
    info = write_notice_workbook(header, records, spec, target, cancelled)
    log('[校验] {}：{} 行 / {} 列'.format(label, info['rows'], info['columns']))
    return target
