"""新蓝橙原始资料下载：分页总数核对 + 官方导出文件留存。"""
import hashlib
import json
import time
import zipfile
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

from binding_source_auth import SOURCES, SourceAuthenticationRequired
from binding_sources_http import authenticated
from fengshen_bill import BillCollectionError, atomic_json
from lanorange_mdr_catalog import (API_PREFIX, build_params, city_identity, dataset_meta,
                                   match_city)

SOURCE = 'lanorange_mdr'
MAX_BYTES = 512 * 1024 * 1024
TIMEOUT = (10, 300)
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_RETRY_ATTEMPTS = 3
_TRANSIENT_MSG_MARKERS = (
    '繁忙', '超时', '限流', '频繁', '过快', '稍后再试', '稍后重试',
    '系统异常', '服务异常', '暂不可用', 'too many requests', 'timeout',
    'busy', 'temporarily unavailable',
)


def _base(path):
    return 'https://' + SOURCES[SOURCE]['host'] + API_PREFIX + path


def _wait_retry(cancelled, seconds):
    if cancelled is not None:
        wait_fn = getattr(cancelled, 'wait', None)
        if callable(wait_fn):
            if wait_fn(seconds):
                raise BillCollectionError('新蓝橙下载已取消')
            return
        if cancelled.is_set():
            raise BillCollectionError('新蓝橙下载已取消')
    time.sleep(seconds)
    if cancelled is not None and cancelled.is_set():
        raise BillCollectionError('新蓝橙下载已取消')


def _is_transient_mdr_payload(code, message):
    lower = str(message or '').lower()
    if any(marker in lower for marker in ('暂无', '无数据', '没有数据', '无记录', '为空')):
        return False
    code_s = str(code or '').strip()
    if code_s in ('408', '425', '429', '502', '503', '504'):
        return True
    return any(marker in lower for marker in _TRANSIENT_MSG_MARKERS)


def clone_mdr_session(session):
    """Create a thread-safe keep-alive Session copying headers/cookies from an authenticated MDR session."""
    if not isinstance(session, requests.Session):
        return session, False
    cloned = requests.Session()
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
    cloned.mount('https://', adapter)
    cloned.mount('http://', adapter)
    cloned.headers.update(session.headers)
    for cookie in session.cookies:
        cloned.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
    return cloned, True


def _json(session, path, params, log=None, cancelled=None):
    for attempt in range(_RETRY_ATTEMPTS):
        if attempt:
            _wait_retry(cancelled, 1.5 * attempt)
        if cancelled is not None and cancelled.is_set():
            raise BillCollectionError('新蓝橙下载已取消')
        try:
            response = session.get(_base(path), params=params, timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException:
            if attempt < _RETRY_ATTEMPTS - 1:
                if log:
                    log(f'[重试] 新蓝橙查询连接波动，正在进行第 {attempt + 2}/{_RETRY_ATTEMPTS} 次重试')
                continue
            raise BillCollectionError(f'新蓝橙接口连接失败或超时（已重试 {_RETRY_ATTEMPTS} 次），请检查网络后重试') from None
        if response.status_code in (401, 403):
            raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
        if response.status_code in _RETRYABLE_STATUS:
            if attempt < _RETRY_ATTEMPTS - 1:
                if log:
                    log(f'[重试] 新蓝橙查询返回 HTTP {response.status_code}，正在进行第 {attempt + 2}/{_RETRY_ATTEMPTS} 次重试')
                continue
            raise BillCollectionError(f'新蓝橙查询失败（HTTP {response.status_code}）')
        if response.status_code != 200:
            raise BillCollectionError(f'新蓝橙查询失败（HTTP {response.status_code}）')
        try:
            payload = response.json()
        except ValueError:
            if attempt < _RETRY_ATTEMPTS - 1:
                continue
            raise BillCollectionError('新蓝橙查询返回内容无法解析，请检查平台状态') from None
        if not isinstance(payload, dict):
            raise BillCollectionError('新蓝橙查询响应结构异常')
        code = str(payload.get('code'))
        if code == '401':
            raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
        if code not in ('200', '0'):
            message = str(payload.get('msg') or payload.get('message') or '查询失败')
            if _is_transient_mdr_payload(code, message) and attempt < _RETRY_ATTEMPTS - 1:
                if log:
                    log(f'[重试] 新蓝橙查询繁忙（{message[:60]}），正在进行第 {attempt + 2}/{_RETRY_ATTEMPTS} 次重试')
                continue
            raise BillCollectionError('新蓝橙查询失败：' + message[:120])
        return payload.get('data')
    raise BillCollectionError('新蓝橙查询失败，请稍后重试')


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


def _export(session, path, params, target, cancelled, log=None):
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

    class _RetryableExportError(Exception):
        pass

    def _stream_download(response, method_name):
        if response.status_code in (401, 403):
            raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
        if response.status_code in _RETRYABLE_STATUS:
            raise _RetryableExportError(f'HTTP {response.status_code}')
        if response.status_code != 200:
            raise BillCollectionError(f'新蓝橙导出失败（HTTP {response.status_code}）')
        content_type = str(response.headers.get('Content-Type') or '').lower()
        if 'json' in content_type or 'html' in content_type:
            detail = ''
            if 'json' in content_type:
                raw_text = response.text[:300]
                detail = raw_text[:200]
                try:
                    err_json = json.loads(raw_text)
                    if isinstance(err_json, dict):
                        err_code = str(err_json.get('code') or '')
                        err_msg = str(err_json.get('msg') or err_json.get('message') or '')
                        if err_code == '401':
                            raise SourceAuthenticationRequired('新蓝橙登录已失效，请重新登录认证')
                        if _is_transient_mdr_payload(err_code, err_msg):
                            raise _RetryableExportError(err_msg[:80] or f'code={err_code}')
                except (ValueError, TypeError):
                    pass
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
        expected_len = str(response.headers.get('Content-Length') or '').strip()
        if expected_len.isdigit() and written != int(expected_len):
            raise _RetryableExportError('文件传输未完整结束')
        temporary.replace(final_target)
        atomic_json(ledger, {'source': SOURCE, 'endpoint': path, 'method': method_name, 'params': params,
                             'submission_state': 'submitted', 'bytes': written})
        return final_target

    for attempt in range(_RETRY_ATTEMPTS):
        if attempt:
            _wait_retry(cancelled, 1.5 * attempt)
        if cancelled.is_set():
            raise BillCollectionError('新蓝橙下载已取消，提交回执已保留')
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
        except _RetryableExportError as exc:
            if temporary.exists():
                temporary.unlink(missing_ok=True)
            if attempt < _RETRY_ATTEMPTS - 1:
                if log:
                    log(f'[重试] 新蓝橙导出暂未完成（{exc}），正在进行第 {attempt + 2}/{_RETRY_ATTEMPTS} 次重试')
                continue
            raise BillCollectionError(f'新蓝橙导出失败（{exc}），请稍后重试') from None
        except requests.RequestException:
            if temporary.exists():
                temporary.unlink(missing_ok=True)
            if attempt < _RETRY_ATTEMPTS - 1:
                if log:
                    log(f'[重试] 新蓝橙导出连接中断，正在进行第 {attempt + 2}/{_RETRY_ATTEMPTS} 次重试')
                continue
            raise BillCollectionError(f'新蓝橙导出连接中断或超时（已重试 {_RETRY_ATTEMPTS} 次），请稍后重试') from None
        finally:
            if temporary.exists():
                temporary.unlink(missing_ok=True)
    raise BillCollectionError('新蓝橙导出失败，请稍后重试')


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
            project_code=None, months=None, session=None):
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

    def _run_with_session(active_session):
        page = _json(active_session, meta['page'], params + [('pageNum', '1'), ('pageSize', '1')], log, cancelled)
        total = _extract_total(page)
        if type(total) is not int or total < 0:
            raise BillCollectionError('新蓝橙分页总数未确认，未提交导出')
        atomic_json(directory / 'query_receipt.json',
                    {'dataset': dataset, 'endpoint': meta['page'], 'params': params, 'query_total': total})
        log(f'[下载] 新蓝橙{label}：{city}，页面总数 {total} 条')
        try:
            return total, _export(active_session, meta['export'], params, directory / (label + '.xlsx'), cancelled, log)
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
                return total, None
            raise

    if session is not None:
        cloned, owned = clone_mdr_session(session)
        try:
            total, target = _run_with_session(cloned)
        finally:
            if owned:
                cloned.close()
    else:
        with authenticated(SOURCE, log, cancelled) as fresh_session:
            total, target = _run_with_session(fresh_session)
    if target is None:
        return None
    verified = verify_file(target, cancelled)
    atomic_json(receipt_path, {
        'dataset': dataset, 'label': label, 'status': 'validated', 'city': city,
        'city_id': city_id, 'project_code': project_code, 'months': list(months or []),
        'params': params, 'query_total': total, 'validation': 'integrity',
        'transport': 'http', 'original_unchanged': True, 'payroll_executed': False, **verified})
    log(f'[完成] 新蓝橙{label}：{city} 原始文件已校验，页面总数 {total} 条')
    return target