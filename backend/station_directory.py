"""Session-bound directory snapshots. Refresh is serialized and never submits exports."""
import copy
import json
from pathlib import Path
import re
import threading
import time
from datetime import datetime, timezone

_lock = threading.RLock()
_states = {}
_workers = {}
TTL = 300
CACHE_PATH = Path(__file__).resolve().parent / '.local_downloads' / 'station_directory_cache.json'


def _is_real_session_version(ver: object) -> bool:
    return isinstance(ver, str) and bool(re.fullmatch(r'[0-9a-f]{64}', ver))


def _cache_id(key: tuple[str, str]) -> str:
    return f"{key[0]}:{key[1]}"


def _load_disk_state(key: tuple[str, str], expected_version: str) -> dict | None:
    if not _is_real_session_version(expected_version) or not CACHE_PATH.is_file():
        return None
    try:
        raw = json.loads(CACHE_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(raw, dict):
        return None
    item = raw.get(_cache_id(key))
    if not isinstance(item, dict) or item.get('session_version') != expected_version:
        return None
    cities = item.get('cities')
    stations = item.get('stations')
    if not isinstance(cities, list) or not isinstance(stations, list) or not cities:
        return None
    now_mono = time.monotonic()
    verified = {
        c['id']: now_mono
        for c in cities
        if isinstance(c, dict) and c.get('id') and c.get('status') == 'ready'
    }
    state = {
        'platform': key[1],
        'session_version': expected_version,
        'cities': copy.deepcopy(cities),
        'stations': copy.deepcopy(stations),
        'status': 'ready' if all(c.get('status') == 'ready' for c in cities) else 'loading',
        'message': '',
        'fetched_at': str(item.get('fetched_at') or ''),
        '_started': now_mono,
        '_city_verified': verified,
    }
    if item.get('account_scope'):
        state['account_scope'] = copy.deepcopy(item['account_scope'])
    if isinstance(item.get('separation_cities'), list):
        state['separation_cities'] = list(item['separation_cities'])
    if isinstance(item.get('projects'), list):
        state['projects'] = copy.deepcopy(item['projects'])
    return state


def _save_disk_state(key: tuple[str, str], state: dict) -> None:
    ver = state.get('session_version')
    if not _is_real_session_version(ver) or not state.get('cities'):
        return
    if not any(c.get('status') == 'ready' for c in state.get('cities', [])):
        return
    try:
        from fengshen_bill import atomic_json
        existing = {}
        if CACHE_PATH.is_file():
            try:
                loaded = json.loads(CACHE_PATH.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError, UnicodeError):
                existing = {}
        payload = {
            'platform': state.get('platform'),
            'session_version': ver,
            'cities': state.get('cities', []),
            'stations': state.get('stations', []),
            'status': state.get('status', 'loading'),
            'fetched_at': state.get('fetched_at', ''),
        }
        if state.get('account_scope'):
            payload['account_scope'] = state['account_scope']
        if state.get('separation_cities'):
            payload['separation_cities'] = list(state['separation_cities'])
        if isinstance(state.get('projects'), list):
            payload['projects'] = state['projects']
        existing[_cache_id(key)] = payload
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(CACHE_PATH, existing)
    except Exception:
        pass


def _state_key(platform: str) -> tuple[str, str]:
    if platform in ('xiaoxiang', 'lanorange_mdr'):
        return ('shared', platform)
    from workspace_context import current_workspace
    return (current_workspace(), platform)


def _version(platform):
    from platform_auth_control import version
    return version(platform)


def _publish(platform, version, change):
    key = _state_key(platform)
    with _lock:
        if _states.get(key, {}).get('session_version') == version and _version(platform) == version:
            change(_states[key])
            _save_disk_state(key, _states[key])


def _scan(platform, version):
    from deduction_stations import catalog
    try:
        if platform == 'lanorange_mdr':
            import lanorange_mdr_directory as mdr_dir
            directory = mdr_dir.load(expected_version=version)
            cities = [dict(c) for c in directory.get('cities', [])]
            stations = [{**s, 'platform': platform} for s in directory.get('stations', [])]
            mdr_projects = list(directory.get('projects', []))
        else:
            first = catalog(platform)
            cities, stations = first['cities'], first['stations']
            if platform == 'fengshen':
                from fengshen_city_catalog import OFF_SHELF_CITIES
                if OFF_SHELF_CITIES:
                    cities = [c for c in cities if str(c.get('name') or '').strip() not in OFF_SHELF_CITIES]
                    allowed_ids = {c.get('id') for c in cities}
                    stations = [s for s in stations if s.get('city_id') in allowed_ids]
        def initial(state):
            if platform != 'lanorange_mdr' and first.get('account_scope'): state['account_scope'] = first['account_scope']
            if platform == 'lanorange_mdr': state['projects'] = mdr_projects
            existing = {c['id']: c for c in state['cities']}
            state.update(cities=[{**c, 'station_count': existing.get(c['id'], {}).get('station_count'), 'status': existing.get(c['id'], {}).get('status', 'pending')} for c in cities],
                         stations=state['stations'] if platform == 'fengshen' else stations)
        _publish(platform, version, initial)
        if platform == 'fengshen':
            for city in cities:
                if _version(platform) != version:
                    return
                try:
                    with _lock:
                        include = city['id'] in _states.get(_state_key(platform), {}).get('separation_cities', [])
                    result = catalog(platform, city['id'], include_separation=True) if include else catalog(platform, city['id'])
                    def success(state):
                        if result.get('account_scope'): state['account_scope'] = result['account_scope']
                        state['stations'] = [s for s in state['stations'] if s['city_id'] != city['id']] + result['stations']
                        state.setdefault('_city_verified', {})[city['id']] = time.monotonic()
                        next(c for c in state['cities'] if c['id'] == city['id']).update(station_count=len({s['id'] for s in result['stations']}), status='ready')
                    _publish(platform, version, success)
                except Exception as error:
                    def failure(state):
                        next(c for c in state['cities'] if c['id'] == city['id']).update(status='unavailable')
                    _publish(platform, version, failure)
                    if getattr(error, 'status_code', None) in (401, 403, 409):
                        raise
                # Yield between city scans so a waiting approval/export can take
                # the collection lock instead of starving behind the scan.
                time.sleep(0.15)
        else:
            def counts(state):
                for city in state['cities']:
                    city.update(station_count=len({s['id'] for s in stations if s['city_id'] == city['id']}), status='ready')
            _publish(platform, version, counts)
        _publish(platform, version, lambda state: state.update(status='ready', fetched_at=datetime.now(timezone.utc).isoformat()))
    except Exception as error:
        code = getattr(error, 'status_code', None)
        from binding_source_auth import SourceAuthenticationRequired
        auth_required = code in (401, 403) or isinstance(error, SourceAuthenticationRequired)
        def failed(state):
            detail = str(getattr(error, 'detail', ''))
            has_verified = bool(state.get('cities')) and any(c.get('status') == 'ready' for c in state['cities'])
            if code == 409 and has_verified and '恢复' not in detail:
                # 采集锁繁忙时保留已核实的同会话目录数据，后台稍后自动续刷
                state['status'] = 'ready' if all(c.get('status') == 'ready' for c in state['cities']) else 'loading'
                state['message'] = detail or '后台采集进行中，当前展示已缓存站点目录'
                state['_retry_at'] = time.monotonic() + 10
                return
            state.update(status='unavailable', message='请先完成平台登录后刷新' if auth_required else '目录暂不可用，请在当前采集或认证结束后刷新')
            if code == 409 and detail:
                state['message'] = detail
            if code == 409 and '恢复' not in detail and ('正在' in detail or '忙' in detail):
                state['_retry_at'] = time.monotonic() + 10
        _publish(platform, version, failed)
    finally:
        with _lock:
            _workers.pop(_state_key(platform), None)


def snapshot(platform, refresh=False):
    if platform not in ('fengshen', 'xiaoxiang', 'lanorange_mdr'):
        from fastapi import HTTPException
        raise HTTPException(400, '平台无效')
    version = _version(platform)
    key = _state_key(platform)
    with _lock:
        state = _states.get(key)
        changed = state is None or state['session_version'] != version
        if changed:
            restored = _load_disk_state(key, version) if not refresh else None
            if restored is not None:
                state = restored
                _states[key] = state
                changed = False
            else:
                state = {'platform': platform, 'session_version': version, 'cities': [], 'stations': [],
                         'status': 'loading', 'message': '', 'fetched_at': '', '_started': 0}
                _states[key] = state
        expired = time.monotonic() - state['_started'] > TTL or (state.get('_retry_at') is not None and time.monotonic() >= state['_retry_at'])
        if key not in _workers and (changed or refresh or expired or state['_started'] == 0 or (state['status']=='loading' and any(c['status']=='pending' for c in state['cities']))):
            from workspace_context import spawn_in_context
            # Keep previous visible data during a same-account refresh, mark it as refreshing.
            state.update(status='loading', message='', _started=time.monotonic())
            state.pop('_retry_at', None)
            worker = spawn_in_context(_scan, platform, version, name='station-directory-' + platform)
            _workers[key] = worker
            worker.start()
        result = copy.deepcopy({k: v for k, v in state.items() if not k.startswith('_')})
        if platform == 'fengshen':
            from fengshen_city_catalog import OFF_SHELF_CITIES
            if OFF_SHELF_CITIES and isinstance(result.get('cities'), list):
                result['cities'] = [c for c in result['cities'] if str(c.get('name') or '').strip() not in OFF_SHELF_CITIES]
        return result


def ready_directory(platform, city='', refresh=False):
    from parttime_source import SourceError
    if city and platform == 'xiaoxiang' and \
            not any(item['name'] == city or item['id'] == city for item in snapshot(platform)['cities']):
        # 小象批次的城市是平台伪名（如「小象」），按账号整目录交付。
        city = ''
    if city and platform in ('fengshen', 'xiaoxiang'):
        return current_city_directory(platform, city, True) if refresh else current_city_directory(platform, city)
    data = snapshot(platform)
    chosen = [c for c in data['cities'] if c['name'] == city or c['id'] == city]
    if (not city and data['status'] != 'ready') or (city and (len(chosen) != 1 or chosen[0]['status'] != 'ready')):
        raise SourceError('后台站点目录尚未完整同步，请同步完成后再确认扣款')
    return data


XIAOXIANG_TASK_WAIT_SECONDS = 60.0
XIAOXIANG_RETRY_SECONDS = 10.0


def wait_xiaoxiang_directory(timeout=None):
    """Task execution waits for Xiaoxiang's background whole-account scan."""
    from parttime_source import SourceError
    deadline = time.monotonic() + (XIAOXIANG_TASK_WAIT_SECONDS if timeout is None else timeout)
    data = snapshot('xiaoxiang')
    with _lock:
        worker = _workers.get(_state_key('xiaoxiang'))
    if not worker and data.get('status') != 'ready':
        data = snapshot('xiaoxiang', refresh=True)
    last_refresh = time.monotonic()
    while data.get('status') != 'ready':
        message = str(data.get('message') or '')
        if data.get('status') == 'unavailable' and ('请先完成平台登录' in message or '权限' in message):
            raise SourceError(message or '小象站点目录暂不可用，请检查平台连接后重试')
        if time.monotonic() >= deadline:
            raise SourceError('小象站点目录仍在同步，请稍后继续；本次资料已保留')
        time.sleep(0.5)
        data = snapshot('xiaoxiang')
        if data.get('status') == 'unavailable':
            with _lock:
                worker = _workers.get(_state_key('xiaoxiang'))
            if not worker and time.monotonic() - last_refresh >= XIAOXIANG_RETRY_SECONDS:
                last_refresh = time.monotonic()
                data = snapshot('xiaoxiang', refresh=True)
    return data


def current_city_directory(platform, city, refresh=False):
    """Payroll reads its own city directly; unrelated full-directory scans are optional."""
    from deduction_stations import catalog
    from parttime_source import SourceError
    version = _version(platform)
    key = _state_key(platform)
    with _lock:
        state = _states.get(key)
        if (state is None or state['session_version'] != version) and not refresh:
            restored = _load_disk_state(key, version)
            if restored is not None:
                state = restored
                _states[key] = state
        if state and state['session_version'] == version:
            chosen = [c for c in state['cities'] if c['id'] == city or c['name'] == city]
            if not refresh and len(chosen) == 1 and chosen[0]['status'] == 'ready' and state['status'] != 'unavailable':
                verified = state.get('_city_verified', {}).get(chosen[0]['id'], state.get('_started', 0))
                if time.monotonic() - verified < TTL:
                    return copy.deepcopy({k:v for k,v in state.items() if not k.startswith('_')})
            include = len(chosen) == 1 and chosen[0]['id'] in state.get('separation_cities', [])
        else:
            include = False
            chosen = []
        query_city = chosen[0]['id'] if len(chosen)==1 else city
    try:
        options = {'refresh': True} if refresh else {}
        if include: options['include_separation'] = True
        result = catalog(platform, query_city, **options)
    except Exception as error:
        code = getattr(error, 'status_code', 0)
        if code in (401,403):
            raise SourceError('本次城市资料需要平台登录，请完成登录后继续；已填金额保留') from None
        if code == 409:
            raise SourceError('本次城市资料正在排队，当前采集或认证结束后将自动继续') from None
        if code == 400:
            raise SourceError('申请城市无法匹配后台目录，请在高级选项中确认城市映射后重试') from None
        raise SourceError('本次城市站点读取暂未完成，请检查平台连接后重试；其他城市不影响本批次') from None
    choices = [c for c in result['cities'] if c['id'] == city or c['name'] == city]
    if len(choices) != 1:
        raise SourceError('申请城市无法唯一匹配后台城市，请在高级选项中确认城市映射')
    code = choices[0]['id']
    with _lock:
        if _version(platform) != version:
            raise SourceError('平台账号已变化，请重新读取本次城市')
        state = _states.get(key)
        if not state or state['session_version'] != version:
            state = {'platform':platform,'session_version':version,'cities':[],'stations':[], 'status':'loading','message':'','fetched_at':'','_started':time.monotonic()}
            _states[key] = state
        previous = {c['id']:c for c in state['cities']}
        state['cities'] = [{**c,'station_count':previous.get(c['id'],{}).get('station_count'),'status':previous.get(c['id'],{}).get('status','pending')} for c in result['cities']]
        state['stations'] = [s for s in state['stations'] if s['city_id'] != code] + result['stations']
        if result.get('account_scope'): state['account_scope'] = result['account_scope']
        next(c for c in state['cities'] if c['id']==code).update(status='ready',station_count=len({s['id'] for s in result['stations']}))
        state.setdefault('_city_verified', {})[code] = time.monotonic()
        state.update(message='',fetched_at=datetime.now(timezone.utc).isoformat())
        state['status'] = 'ready' if all(c['status']=='ready' for c in state['cities']) else 'loading'
        _save_disk_state(key, state)
        return copy.deepcopy({k:v for k,v in state.items() if not k.startswith('_')})


def sync_separation(city):
    from deduction_stations import catalog
    from fastapi import HTTPException
    version = _version('fengshen')
    result = catalog('fengshen', city, refresh=True, include_separation=True)
    choices = [c for c in result['cities'] if c['id'] == city or c['name'] == city]
    if len(choices) != 1:
        raise HTTPException(409, '无法唯一匹配后台城市')
    code = choices[0]['id']
    key = _state_key('fengshen')
    with _lock:
        state = _states.get(key)
        if not state or state['session_version'] != version or _version('fengshen') != version:
            raise HTTPException(409, '目录会话已变化，请重新同步')
        state.setdefault('separation_cities', [])
        if code not in state['separation_cities']: state['separation_cities'].append(code)
        state['stations'] = [s for s in state['stations'] if s['city_id'] != code] + result['stations']
        if result.get('account_scope'): state['account_scope'] = result['account_scope']
        for c in state['cities']:
            if c['id'] == code: c.update(status='ready', station_count=len(result['stations']))
        state['fetched_at'] = datetime.now(timezone.utc).isoformat()
        _save_disk_state(key, state)
        return copy.deepcopy(state)
