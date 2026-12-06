"""新蓝橙原始资料下载：分页总数核对 + 官方导出文件留存。"""
import hashlib
import json
import time
import zipfile
from pathlib import Path

import requests

from binding_source_auth import SOURCES, SourceAuthenticationRequired
from binding_sources_http import authenticated
from fengshen_bill import BillCollectionError, atomic_json
from lanorange_mdr_catalog import (API_PREFIX, build_params, city_identity, dataset_meta,
                                   match_city)

SOURCE = 'lanorange_mdr'
MAX_BYTES = 512 * 1024 * 1024
TIMEOUT = (10, 300)


def _base(path):
    return 'https://' + SOURCES[SOURCE]['host'] + API_PREFIX + path


def _json(session, path, params, log=None):
    response = session.get(_base(path), params=params, timeout=TIMEOUT, allow_redirects=False)
    if response.status_code in (401, 403):
        raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
    if response.status_code != 200:
        raise BillCollectionError(f'新蓝橙查询失败（HTTP {response.status_code}）')
    try:
        payload = response.json()
    except ValueError:
        raise BillCollectionError('新蓝橙查询返回内容无法解析，请检查平台状态') from None
    if not isinstance(payload, dict):
        raise BillCollectionError('新蓝橙查询响应结构异常')
    code = str(payload.get('code'))
    if code == '401':
        raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
    if code not in ('200', '0'):
        message = str(payload.get('msg') or payload.get('message') or '查询失败')
        raise BillCollectionError('新蓝橙查询失败：' + message[:120])
    return payload.get('data')


def platform_cities(log, cancelled):
    with authenticated(SOURCE, log, cancelled) as session:
        try:
            import lanorange_mdr_directory as mdr_dir
            rows = mdr_dir.platform_rows(log, cancelled)
            if isinstance(rows, list) and rows:
                return rows
        except SourceAuthenticationRequired:
            raise
        except Exception:
            pass
        rows = _json(session, '/admin/base/project/cities', [], log)
        if isinstance(rows, list) and rows and all(not isinstance(item, dict) for item in rows):
            area_rows = _json(session, '/admin/base/area/cities', [], log)
            ref = {}
            for item in area_rows if isinstance(area_rows, list) else ():
                if isinstance(item, dict):
                    cid = item.get('id') if item.get('id') is not None else item.get('cityId')
                    cname = item.get('areaName') or item.get('cityName') or item.get('name')
                    if cid is not None and cname:
                        ref[str(cid)] = str(cname)
            rows = [{'id': str(item), 'cityName': ref.get(str(item), str(item))} for item in rows]
    if not isinstance(rows, list):
        raise BillCollectionError('新蓝橙城市清单结构异常，未提交导出')
    return rows


def resolve_city(log, cancelled, city):
    rows = platform_cities(log, cancelled)
    matched = match_city(rows, city)
    if matched is None:
        raise BillCollectionError(f'新蓝橙未找到城市“{city}”，请确认平台授权范围')
    city_id, project_code = city_identity(matched)
    if city_id is None:
        raise BillCollectionError(f'新蓝橙城市“{city}”编号异常，未提交导出')
    return city_id, project_code


def _detect_extension(response, fallback='.xlsx'):
    disposition = str(response.headers.get('Content-Disposition') or '')
    lowered = disposition.lower()
    for ext in ('.xlsx', '.xlsm', '.xls', '.csv'):
        if ext in lowered:
            return ext
    content_type = str(response.headers.get('Content-Type') or '').lower()
    if 'text/csv' in content_type or 'application/csv' in content_type:
        return '.csv'
    if 'application/vnd.ms-excel' in content_type and 'openxml' not in content_type:
        return '.xls'
    return fallback


def _extract_total(page):
    if isinstance(page, list):
        return len(page)
    if isinstance(page, dict):
        for key in ('total', 'totalCount', 'count'):
            val = page.get(key)
            if type(val) is int and val >= 0:
                return val
            if isinstance(val, str) and val.strip().isdigit():
                return int(val.strip())
    return None


def _export(session, path, params, target, cancelled):
    target = Path(target)
    if target.exists():
        target.unlink()
    ledger = target.parent / 'http_submission.json'
    started = time.time()
    with ledger.open('w', encoding='utf-8') as stream:
        json.dump({'source': SOURCE, 'endpoint': path, 'params': params,
                   'submission_state': 'unknown', 'transport': 'http', 'started_at': started},
                  stream, ensure_ascii=False)
    temporary = target.with_suffix(target.suffix + '.part')
    def _stream_download(response, method_name):
        if response.status_code in (401, 403):
            raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
        if response.status_code != 200:
            raise BillCollectionError(f'新蓝橙导出失败（HTTP {response.status_code}）')
        content_type = str(response.headers.get('Content-Type') or '').lower()
        if 'json' in content_type or 'html' in content_type:
            detail = response.text[:200] if 'json' in content_type else ''
            raise BillCollectionError('新蓝橙导出未返回文件' + (f'：{detail}' if detail else ''))
        ext = _detect_extension(response, target.suffix or '.xlsx')
        final_target = target.with_suffix(ext)
        if final_target != target and final_target.exists():
            final_target.unlink()
        written = 0
        with temporary.open('wb') as stream:
            for chunk in response.iter_content(1024 * 256):
                if cancelled.is_set():
                    raise BillCollectionError('新蓝橙下载已取消，提交回执已保留')
                if not chunk:
                    continue
                written += len(chunk)
                if written > MAX_BYTES:
                    raise BillCollectionError('新蓝橙导出文件超过大小限制')
                stream.write(chunk)
        if written == 0:
            raise BillCollectionError('新蓝橙导出文件为空')
        temporary.replace(final_target)
        atomic_json(ledger, {'source': SOURCE, 'endpoint': path, 'method': method_name, 'params': params,
                             'submission_state': 'submitted', 'bytes': written})
        return final_target

    try:
        need_post = False
        with session.get(_base(path), params=params, stream=True, timeout=TIMEOUT,
                         allow_redirects=False) as response:
            if response.status_code == 405 and hasattr(session, 'post'):
                need_post = True
            else:
                return _stream_download(response, 'GET')
        if need_post:
            with session.post(_base(path), params=params, stream=True, timeout=TIMEOUT,
                              allow_redirects=False) as response:
                return _stream_download(response, 'POST')
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def verify_file(path, cancelled):
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise BillCollectionError('新蓝橙导出文件缺失或为空')
    suffix = path.suffix.lower()
    if suffix in ('.xlsx', '.xlsm') or zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    raise BillCollectionError('新蓝橙导出工作簿损坏')
                names = archive.namelist()
                if not any(name.startswith('xl/worksheets/') for name in names):
                    raise BillCollectionError('新蓝橙导出文件缺少工作表')
        except zipfile.BadZipFile:
            raise BillCollectionError('新蓝橙导出文件无法读取') from None
    elif suffix == '.xls':
        header = path.read_bytes()[:8]
        if not header.startswith(b'\xd0\xcf\x11\xe0'):
            raise BillCollectionError('新蓝橙导出 XLS 文件格式无效')
    elif suffix != '.csv':
        raise BillCollectionError('新蓝橙导出文件格式无法识别')
    if cancelled.is_set():
        raise BillCollectionError('新蓝橙校验已取消，原始文件已保留')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'path': path.name, 'bytes': path.stat().st_size, 'sha256': digest}


def collect(dataset, directory, log, cancelled, resume=None, *, city, city_id=None,
            project_code=None, months=None):
    meta = dataset_meta(dataset)
    label = meta['label']
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    receipt_path = directory / 'source_receipt.json'
    if resume:
        source = Path(resume)
        try:
            info = json.loads((source / 'source_receipt.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise BillCollectionError('新蓝橙原始文件恢复凭据无法读取') from None
        if info.get('dataset') != dataset or info.get('status') not in ('validated', 'empty') or info.get('city') != city:
            raise BillCollectionError('新蓝橙原始文件恢复凭据不符')
        if info.get('status') == 'empty' and info.get('query_total') == 0 and not info.get('path'):
            atomic_json(receipt_path, info)
            log(f'[恢复] 新蓝橙{label}：{city} 原记录为 0 条无数据，跳过重复下载')
            return None
        path = source / info['path']
        verified = verify_file(path, cancelled)
        if verified['sha256'] != info.get('sha256') or verified['bytes'] != info.get('bytes'):
            raise BillCollectionError('新蓝橙原始文件校验失败，不能复用')
        target = directory / path.name
        target.write_bytes(path.read_bytes())
        atomic_json(receipt_path, info)
        log('[恢复] 仅复用已完成新蓝橙原始导出，不重新下载')
        return target
    from lanorange_mdr_catalog import ALL_CITIES
    if not city_id and city not in (ALL_CITIES, '全部城市', '', None):
        city_id, project_code = resolve_city(log, cancelled, city)
    params = build_params(dataset, months=months, city_id=city_id, project_code=project_code)
    with authenticated(SOURCE, log, cancelled) as session:
        page = _json(session, meta['page'], params + [('pageNum', '1'), ('pageSize', '1')], log)
        total = _extract_total(page)
        if type(total) is not int or total < 0:
            raise BillCollectionError('新蓝橙分页总数未确认，未提交导出')
        atomic_json(directory / 'query_receipt.json',
                    {'dataset': dataset, 'endpoint': meta['page'], 'params': params, 'query_total': total})
        log(f'[下载] 新蓝橙{label}：{city}，页面总数 {total} 条')
        try:
            target = _export(session, meta['export'], params, directory / (label + '.xlsx'), cancelled)
        except BillCollectionError as exc:
            if total == 0 and not cancelled.is_set() and ('未返回文件' in str(exc) or '导出文件为空' in str(exc)):
                atomic_json(receipt_path, {
                    'dataset': dataset, 'label': label, 'status': 'empty', 'empty': True,
                    'city': city, 'city_id': city_id, 'project_code': project_code,
                    'months': list(months or []), 'params': params, 'query_total': 0,
                    'path': None, 'bytes': 0, 'empty_reason': str(exc),
                    'validation': 'empty_query', 'transport': 'http',
                    'original_unchanged': True, 'payroll_executed': False,
                })
                log(f'[无数据] 新蓝橙{label}：{city} 页面总数 0 条，平台未生成导出文件，按无数据完成')
                return None
            raise
    verified = verify_file(target, cancelled)
    atomic_json(receipt_path, {
        'dataset': dataset, 'label': label, 'status': 'validated', 'city': city,
        'city_id': city_id, 'project_code': project_code, 'months': list(months or []),
        'params': params, 'query_total': total, 'validation': 'integrity',
        'transport': 'http', 'original_unchanged': True, 'payroll_executed': False, **verified})
    log(f'[完成] 新蓝橙{label}：{city} 原始文件已校验，页面总数 {total} 条')
    return target