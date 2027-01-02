"""任务创建前的登录态预检：只读探测涉及平台，未就绪则拒绝创建并返回集中认证清单。

探测复用 platform_auth_control.check（真实只读 HTTPS、20 秒缓存、不启动浏览器）。
只保证登录态有效；风神导出短信验证仍可能在执行中出现，沿用任务内等待兜底。
"""
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException

LABELS = {'fengshen': '风神', 'lanorange_mdr': '新蓝橙', 'baize': '商翼',
          'xiaoxiang': '灯塔'}
BAIZE_TYPE_LABELS = {'xiaoxiang': '商翼（小象超市）', 'shanggou': '商翼（闪购）'}


def baize_account_type_for_datasets(datasets, explicit=None):
    if explicit in ('xiaoxiang', 'shanggou'):
        return explicit
    items = set(datasets or ())
    if 'xiaoxiang_abnormal_followup' in items:
        return 'xiaoxiang'
    if 'payment_binding' in items or 'abnormal_followup' in items:
        return 'shanggou'
    return None


def platforms_for_datasets(datasets):
    from download_service import expand_followup_datasets, XIAOXIANG_SELECTION, BAIZE_DATASET
    from lanorange_mdr_catalog import DATASETS as lanorange_mdr
    platforms = set()
    for kind in expand_followup_datasets(datasets or ()):
        if kind in lanorange_mdr:
            platforms.add('lanorange_mdr')
        elif kind in XIAOXIANG_SELECTION:
            platforms.add('xiaoxiang')
        elif kind == BAIZE_DATASET:
            platforms.add('baize')
        elif kind == 'payment_binding':
            platforms.update(('fengshen', 'lanorange_mdr', 'baize'))
        elif kind == 'offline_referrals':
            platforms.add('lanorange_mdr')
        elif kind == 'abnormal_riders':
            # 仅读取新蓝橙成品生成，依赖项已在 expand 中覆盖。
            continue
        else:
            platforms.add('fengshen')
    return platforms


def probe(platforms, deep_xiaoxiang=False, baize_account_type=None):
    from platform_auth_control import check

    def inspect(source):
        try:
            if source == 'baize' and baize_account_type in ('xiaoxiang', 'shanggou'):
                import baize_accounts
                state = baize_accounts.snapshot_for_type(baize_account_type, force=False)
                status = state.get('state')
                ready = status == 'ready' and state.get('account_type') == baize_account_type
                return {
                    'source': source,
                    'account_type': baize_account_type,
                    'label': BAIZE_TYPE_LABELS[baize_account_type],
                    'state': status,
                    'ready': ready,
                    'message': state.get('message', ''),
                }
            state = check(source, deep=source == 'xiaoxiang' and deep_xiaoxiang)
            status = state.get('state')
            ready = status == 'ready' or (status == 'partial' and source == 'xiaoxiang' and not deep_xiaoxiang)
            return {'source': source, 'label': LABELS[source], 'state': status,
                    'ready': ready, 'message': state.get('message', '')}
        except HTTPException as exc:
            return {'source': source, 'label': LABELS[source], 'state': 'busy',
                    'ready': False, 'message': str(exc.detail)}
        except Exception:
            return {'source': source, 'label': LABELS[source], 'state': 'unknown',
                    'ready': False, 'message': '登录态检查未完成，请检查网络后重试'}

    import contextvars
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(contextvars.copy_context().run, inspect, src) for src in sorted(platforms)]
        return [f.result() for f in futures]


def ensure_ready(platforms, deep_xiaoxiang=False, baize_account_type=None):
    entries = probe(platforms, deep_xiaoxiang, baize_account_type=baize_account_type)
    if any(not entry['ready'] for entry in entries):
        raise HTTPException(409, {'code': 'AUTH_PREFLIGHT_REQUIRED',
                                  'message': '请先完成涉及平台的登录认证，认证齐备后任务将自动继续',
                                  'platforms': entries})
    return entries


def gate_datasets(datasets, baize_account_type=None):
    datasets = list(datasets or ())
    from download_service import (
        RIDER_DAILY_DATASET,
        XIAOXIANG_PENALTY_DATASET,
        XIAOXIANG_RIDER_MONTHLY_DATASET,
    )
    resolved_type = baize_account_type_for_datasets(datasets, explicit=baize_account_type)
    need_board = any(
        ds in (RIDER_DAILY_DATASET, XIAOXIANG_RIDER_MONTHLY_DATASET, XIAOXIANG_PENALTY_DATASET)
        for ds in datasets
    )
    ensure_ready(platforms_for_datasets(datasets),
                 deep_xiaoxiang=need_board,
                 baize_account_type=resolved_type)
