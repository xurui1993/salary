"""Read-only Baize merchant/region identity for the two business accounts."""
import threading
import time

import binding_source_auth

CACHE_SECONDS = 30
_CACHE_LOCK = threading.Lock()
_cache = {'at': 0, 'value': None, 'key': None}
_type_cache = {}
TYPE_LABELS = {'xiaoxiang': '商翼（小象超市）', 'shanggou': '商翼（闪购）'}


def invalidate_cache():
    """Clear cached merchant/region identity immediately after account switches or logouts."""
    with _CACHE_LOCK:
        _cache.update(at=0, value=None, key=None)
        _type_cache.clear()


def _text(value):
    return str(value or '').strip()


def _query(session, path, params=None):
    response = session.get('https://merchant.shangyiworker.com/prod-api/' + path,
                           params=params or {}, timeout=30)
    if response.status_code != 200:
        raise ValueError(str(response.status_code))
    return binding_source_auth._response_json(response)


def _paths_key(paths):
    parts = []
    for path in paths:
        resolved = str(path)
        try:
            stat = path.stat()
            parts.append((resolved, stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((resolved, 0, 0))
    return tuple(parts)


def _key():
    return _paths_key((binding_source_auth.session_path('baize'), binding_source_auth.state_path('baize')))


def _probe_session(session):
    identity = binding_source_auth.identity('baize', session)
    user = identity.get('user') if isinstance(identity, dict) else {}
    user = user if isinstance(user, dict) else {}
    merchant = _query(session, 'web/merchantInfo/queryList', {'pageNum': 1, 'pageSize': 20})
    merchant_rows = merchant.get('data') if isinstance(merchant, dict) else None
    merchant = merchant_rows[0] if isinstance(merchant_rows, list) and merchant_rows else {}
    merchant = merchant if isinstance(merchant, dict) else {}
    groups = _query(session, 'web/merchantGroup/queryList', {'pageNum': 1, 'pageSize': 500})
    rows = groups.get('data') if isinstance(groups, dict) else None
    rows = rows if isinstance(rows, list) else []
    regions = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _text(row.get('groupName') or row.get('name'))
        if name and name not in regions:
            regions.append(name)
    organization = _text(merchant.get('merName') or merchant.get('shortName') or
                         merchant.get('agentName'))
    label = _text(user.get('nickName') or user.get('userName')) or organization
    identity_text = ' '.join([organization, _text(merchant.get('shortName')),
                              _text(merchant.get('regAreaName')),
                              _text(merchant.get('openAreaName')), *regions])
    account_type = 'xiaoxiang' if '小象超市' in identity_text else 'shanggou' if regions or organization else 'unknown'
    return {
        'state': 'ready',
        'account_type': account_type,
        'account_label': label,
        'organization': organization,
        'regions': regions,
        'region_text': '、'.join(regions[:12]),
        'merchant_name': organization,
    }


def _client_from_dir(directory):
    token = binding_source_auth.load_token_from_path('baize', directory / 'baize.dpapi')
    if not token:
        raise binding_source_auth.SourceAuthenticationRequired('商翼槽位尚未登录')
    state_file = directory / 'baize.storage'
    state = binding_source_auth.load_state_from_path('baize', state_file) if state_file.exists() else None
    return binding_source_auth.client('baize', token=token, state=state)


def _candidate_dirs(account_type):
    """Return ordered session directories matching account_type without switching global active slot."""
    import platform_account_pool as pool
    primary_files = [binding_source_auth.session_path('baize'), binding_source_auth.state_path('baize')]
    manifest = pool.load_manifest('baize', primary_files)
    active_slot_id = manifest.get('active_slot_id')
    pdir = pool.pool_dir('baize', primary_files)
    slots = [
        slot for slot in (manifest.get('accounts') or [])
        if isinstance(slot, dict)
        and slot.get('account_type') == account_type
        and isinstance(slot.get('slot_id'), str)
    ]
    slots.sort(
        key=lambda slot: (
            slot.get('slot_id') == active_slot_id,
            slot.get('state') == 'ready',
            slot.get('updated_at') or '',
        ),
        reverse=True,
    )
    dirs = []
    seen = set()
    for slot in slots:
        slot_id = slot['slot_id']
        if slot_id == active_slot_id:
            cand = primary_files[0].parent
            if (cand / 'baize.dpapi').exists() and str(cand) not in seen:
                seen.add(str(cand))
                dirs.append((slot_id, cand))
        slot_dir = pdir / slot_id
        if (slot_dir / 'baize.dpapi').exists() and str(slot_dir) not in seen:
            seen.add(str(slot_dir))
            dirs.append((slot_id, slot_dir))
    if not dirs and primary_files[0].exists():
        # 兼容尚未建立账号池清单的历史单槽位：仅在真正探活核验 account_type 匹配后才会被接受。
        dirs.append((active_slot_id or 'primary', primary_files[0].parent))
    return dirs


def snapshot_for_type(account_type, force=False):
    """Probe the dedicated Baize slot for account_type without mutating global active_slot_id."""
    label_name = TYPE_LABELS.get(account_type, '商翼')
    candidates = _candidate_dirs(account_type)
    watch_paths = []
    for _, directory in candidates:
        watch_paths.extend((directory / 'baize.dpapi', directory / 'baize.storage'))
    key = _paths_key(watch_paths)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _type_cache.get(account_type)
        if not force and cached is not None and cached['key'] == key and now - cached['at'] < CACHE_SECONDS:
            return dict(cached['value'])
    result = {
        'state': 'login_required',
        'account_type': account_type,
        'account_label': '',
        'organization': '',
        'regions': [],
        'region_text': '',
        'merchant_name': '',
        'message': f'{label_name}尚未登录或会话已失效，请在系统连接中登录对应账号',
    }
    for slot_id, directory in candidates:
        session = None
        try:
            session = _client_from_dir(directory)
            info = _probe_session(session)
            if info.get('account_type') == account_type:
                result = {**info, 'slot_id': slot_id, 'message': ''}
                break
        except Exception:
            continue
        finally:
            if session is not None:
                session.close()
    with _CACHE_LOCK:
        _type_cache[account_type] = {'at': now, 'value': dict(result), 'key': key}
    return result


def open_session_for_type(account_type):
    """Open an isolated authenticated requests.Session for the requested Baize account_type."""
    from fengshen_bill import BillCollectionError
    label_name = TYPE_LABELS.get(account_type, '商翼')
    candidates = _candidate_dirs(account_type)
    last_reason = None
    for slot_id, directory in candidates:
        session = None
        try:
            session = _client_from_dir(directory)
            info = _probe_session(session)
            if info.get('account_type') == account_type:
                return session, {**info, 'slot_id': slot_id}
            last_reason = f"槽位身份为 {info.get('account_type') or 'unknown'}，与所需 {account_type} 不符"
            session.close()
            session = None
        except Exception as exc:
            last_reason = type(exc).__name__
            if session is not None:
                session.close()
                session = None
    detail = f'{label_name}尚未登录或会话已失效，请在系统连接中重新登录对应账号后重试'
    if last_reason and '不符' in last_reason:
        detail = f'{label_name}账号类型不匹配（{last_reason}），请在系统连接中确认并登录对应账号'
    raise BillCollectionError(detail)


def snapshot(force=False):
    key = _key()
    now = time.monotonic()
    with _CACHE_LOCK:
        if not force and _cache['value'] is not None and _cache['key'] == key and now - _cache['at'] < CACHE_SECONDS:
            return dict(_cache['value'])
    value = {'state': 'signed_out', 'account_type': 'unknown', 'account_label': '',
             'organization': '', 'regions': [], 'region_text': '', 'merchant_name': ''}
    try:
        session = binding_source_auth.client('baize')
        try:
            value.update(_probe_session(session))
        finally:
            session.close()
    except Exception:
        value.update(state='unknown', account_type='unknown')
    with _CACHE_LOCK:
        _cache.update(at=now, value=dict(value), key=key)
    return value