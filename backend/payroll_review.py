"""Explain existing payroll evidence; never change salary calculations or approve it."""
import datetime as dt
from pathlib import Path

from openpyxl import load_workbook
from parttime_source import identifier

METRICS = (
    ('riders', '引擎统计人数', '人', '沿用引擎原口径，不与申请行数直接相减'),
    ('orders', '配送记录数', '条', '沿用引擎导入统计，不代表去重完成单量'),
    ('no_price', '无单价人数', '人', '请在下方无单价与未绑定明细文本框中查看'),
    ('unbound', '未绑定记录', '条', '请在下方无单价与未绑定明细文本框中查看'),
    ('intercepted', '拦截记录', '条', '请查看工作簿的拦截溯源及日维度单量拦截'),
)


def application_summary(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book['申请名单']
        sheet.reset_dimensions()
        rows = iter(sheet.iter_rows(values_only=True))
        headers = [str(value or '').strip() for value in next(rows)]
        index = headers.index('骑手ID')
        riders, seen, duplicates, count = set(), {}, [], 0
        for number, row in enumerate(rows, 2):
            if not any(value is not None and str(value).strip() for value in row):
                continue
            count += 1
            riders.add(identifier(row[index]))
            key = tuple(value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else str(value) if value is not None else '' for value in row)
            if key in seen:
                duplicates.append({'row': number, 'same_as': seen[key]})
            else:
                seen[key] = number
        return {'records': count, 'unique_riders': len(riders), 'duplicate_rows': duplicates,
                'file': Path(path).name, 'sheet': '申请名单'}
    finally:
        book.close()


def metric_value(stats, key):
    batches = list(stats['batch_stats'].values()) if isinstance(stats, dict) and isinstance(stats.get('batch_stats'), dict) else [stats]
    values = [batch.get(key) if isinstance(batch, dict) else None for batch in batches]
    if not values or any(type(value) is not int or value < 0 for value in values):
        return None
    return sum(values)


def detail_rows(stats, key, max_cols=4):
    batches = list(stats['batch_stats'].values()) if isinstance(stats, dict) and isinstance(stats.get('batch_stats'), dict) else [stats]
    rows = []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        raw = batch.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, (list, tuple)):
                vals = [str(v if v is not None else '').strip() for v in list(item)[:max_cols]]
                if any(vals):
                    rows.append(vals)
    return rows


def build_review(state, stats, application=None):
    no_price_rows = detail_rows(stats, 'no_price_details')
    unbound_rows = detail_rows(stats, 'unbound_details')
    roster_check_rows = detail_rows(stats, 'roster_check_details', max_cols=5)
    has_no_price_details = isinstance(stats, dict) and (
        'no_price_details' in stats
        or (isinstance(stats.get('batch_stats'), dict)
            and any(isinstance(b, dict) and 'no_price_details' in b for b in stats['batch_stats'].values()))
    )
    metrics = [{'key': 'applicants', 'label': '申请记录数', 'value': state['plan'].get('applicants'), 'unit': '条', 'note': '预检通过的申请行数，同一骑手可能存在多行'}]
    for key, label, unit, note in METRICS:
        val = len(no_price_rows) if (key == 'no_price' and has_no_price_details) else metric_value(stats, key)
        metrics.append({'key': key, 'label': label, 'value': val, 'unit': unit, 'note': note})
    issues = []
    zero_stations = state.get('automatic_deductions', {}).get('zero_stations', [])
    if zero_stations:
        issues.append({'code':'automatic_zero_deductions','label':'无扣款配置站点按零扣款计算','count':len(zero_stations),'location':'、'.join(zero_stations)})
    if application:
        metrics.insert(1, {'key': 'unique_applicants', 'label': '申请骑手去重数', 'value': application['unique_riders'], 'unit': '人', 'note': '仅按申请名单骑手ID去重，不等于输出覆盖人数'})
        if application['duplicate_rows']:
            issues.append({'code': 'duplicate_application', 'label': '申请名单存在完全相同的行', 'count': len(application['duplicate_rows']),
                           'location': application['file'] + ' / 申请名单', 'rows': application['duplicate_rows']})
    else:
        issues.append({'code': 'application_unknown', 'label': '申请名单去重情况未统计，请复核原表'})
    for metric in metrics:
        if metric['value'] is None:
            issues.append({'code': 'unknown_' + metric['key'], 'label': metric['label'] + '未提供统计'})
        elif metric['key'] in ('no_price', 'unbound', 'intercepted') and metric['value'] > 0:
            issues.append({'code': metric['key'], 'label': metric['label'] + '需复核', 'count': metric['value'], 'location': metric['note']})
    sources = []
    for kind, item in state['items'].items():
        files = item.get('files') or ([item] if item.get('file') else [])
        sources.append({'kind': kind, 'label': item['label'], 'status': item['status'],
                        'files': [{'name': Path(file['file']).as_posix() if not Path(file['file']).is_absolute() and '..' not in Path(file['file']).parts else Path(file['file']).name,
                                   'sha256': file.get('sha256')} for file in files]})
        if item['status'] == 'omitted':
            issues.append({'code': 'omitted_' + kind, 'label': '本批次确认不提供：' + item['label']})
        elif item['status'] != 'ready':
            issues.append({'code': 'source_' + kind, 'label': '资料状态需核对：' + item['label']})
    return {'version': 2, 'status': 'pending_review', 'batch_id': state['id'],
            'created_at': dt.datetime.now(dt.timezone.utc).isoformat(), 'city': state['plan']['city'],
            'start': state['plan'].get('display_start') or state['plan']['start'],
            'end': state['plan'].get('display_end') or state['plan']['end'], 'metrics': metrics,
            'issues': issues, 'sources': sources, 'application': application,
            'no_price_details': no_price_rows,
            'unbound_details': unbound_rows,
            'roster_check_details': roster_check_rows,
            'template': {'name': state['plan']['template'], 'sha256': state.get('template_hash')},
            'deduction_version': state.get('deductions', {}).get('version'),
            'input_check': '按可读取资料执行；未进行站点归属、SHA256及跨来源一致性校验' if state.get('input_policy')=='readable_delivery_v1' else '运行前已按保存的SHA256校验输入；不代表业务数据本身准确完整',
            'money_check': '待用Excel/WPS重算并人工核对金额；系统未确认发薪或业务验收'}


def payroll_workbooks(output):
    """Return main payroll workbook, plus legacy exceptions workbook when present."""
    paths = sorted(path for path in Path(output).rglob('*.xlsx') if path.is_file() and not path.is_symlink() and not path.name.startswith(('~$', '.')))
    special = [path for path in paths if '蓝橙无单价&未绑名单' in path.name]
    main = [path for path in paths if path not in special]
    if len(main) != 1 or len(special) > 1:
        raise ValueError('核算结果应包含一份主工资表')
    return (main[0], special[0]) if special else (main[0],)